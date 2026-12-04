"""Handoff creation, reservations, reconciliation, and state sharing tests."""

import errno
import fcntl
import http.client
import json
import os
import time
import shutil
import socket
from pathlib import Path
from urllib.error import HTTPError, URLError
from unittest import mock

try:
    from ._handoff_support import (
        MOCK_CSRF, MODEL, SERVICE, HandoffFixture, checkpoint, handoff, planner, subagent_bootstrap, telemetry,
    )
except ImportError:
    from _handoff_support import (
        MOCK_CSRF, MODEL, SERVICE, HandoffFixture, checkpoint, handoff, planner, subagent_bootstrap, telemetry,
    )


class HandoffLifecycleTests(HandoffFixture):
    def test_unchanged_state_skips_rewrite_and_fsync_after_durable_child_write(self):
        options = {"environ": self.environ}
        with mock.patch.object(telemetry.os, "fsync", wraps=os.fsync) as fsync:
            state, result = telemetry.update_conversation_state(
                self.cid, lambda state: state.setdefault("is_root", False), **options,
            )
            path = telemetry.state_file_path(self.cid, **options)
            before = path.stat()
            self.assertEqual(state, {"is_root": False})
            self.assertIs(result, False)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), state)
            fsync.assert_called_once()

            self.assertEqual(telemetry.update_conversation_state(
                self.cid, lambda state: state.setdefault("is_root", False), **options,
            ), ({"is_root": False}, False))
            fsync.assert_called_once()
            after = path.stat()
            self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))

            telemetry.update_conversation_state(self.cid, lambda state: state.update(fired_bands=[]), **options)
            telemetry.update_conversation_state(self.cid, lambda state: state["fired_bands"].append("soft"), **options)
            self.assertEqual(telemetry.load_conversation_state(self.cid, **options)["fired_bands"], ["soft"])
            self.assertEqual(fsync.call_count, 3)

    def test_gc_preserves_fresh_excluded_active_and_locked_state(self):
        options = {"environ": self.environ}
        stale = time.time() - 604801
        paths = {}
        for cid in ("stale", "missing-lock", "fresh", "excluded", "active", "locked"):
            telemetry.update_conversation_state(cid, lambda state: state.update(is_root=False), **options)
            path = telemetry.state_file_path(cid, **options)
            lock = path.with_suffix(".json.lock")
            paths[cid] = (path, lock)
            if cid != "fresh":
                os.utime(path, (stale, stale))
            if cid != "active":
                os.utime(lock, (stale, stale))
        paths["missing-lock"][1].unlink()
        with telemetry.conversation_state_lock("locked", **options):
            os.utime(paths["locked"][1], (stale, stale))
            telemetry.prune_stale_conversation_state(exclude="excluded", **options)
            for cid in ("fresh", "excluded", "active", "locked"):
                self.assertTrue(all(path.exists() for path in paths[cid]), cid)
            for cid in ("stale", "missing-lock"):
                self.assertFalse(any(path.exists() for path in paths[cid]), cid)

    def test_dispatch_snapshot_uses_workspace_root_across_hops(self):
        directory = Path(self.environ["PLUGIN_DATA"])
        directory.mkdir(exist_ok=True)
        run_dir = self.root / "dispatch"
        run_dir.mkdir()
        nested = self.workspace / "experiments"
        nested.mkdir()
        entries = {
            str(run_dir): {"run_dir": str(run_dir), "run_id": "training",
                           "workspace_dir": str(self.root / "launch-cwd"), "workspace_root": str(self.workspace),
                           "conversation_id": "previous-conversation", "terminal": False},
        }
        other = self.root / "foreign"
        other.mkdir()
        entries[str(other)] = {"run_dir": str(other), "workspace_root": str(self.root / "workspace-other")}
        (other / "summary.json").write_text('{"run_id": "foreign"}')
        (directory / "dispatch_runs.json").write_text(json.dumps({"runs": entries}))
        (run_dir / "summary.json").write_text(json.dumps({
            "queue_name": "daily",
            "active_tasks": [
                {"id": f"run-{index}", "state": "running", "host": "batch", "nodes": 2, "gpus": 8,
                 "external_job_id": "remote-1", "last_log_line": "Bearer abcdefghijk " + "x" * 220,
                 "command": "unneeded"} for index in range(9)
            ],
            "recent_failures": [
                {"id": f"failed-{index}", "host": "batch", "failure_reason": "password=private",
                 "last_log_line": "worker exited"} for index in range(5)
            ],
        }))
        for conversation in ("second-conversation", "third-conversation"):
            result = handoff.collect_dispatch_runs_snapshot(
                environ=self.environ, workspaces=[nested], conversation_id=conversation)
            run, = result
            self.assertEqual((run["run_id"], run["queue_name"]), ("training", "daily"))
            self.assertEqual((len(run["active_tasks"]), len(run["recent_failures"])), (8, 4))
            task = run["active_tasks"][0]
            self.assertEqual((task["nodes"], task["gpus"], task["external_job_id"]), (2, 8, "remote-1"))
            self.assertEqual(len(task["last_log_line"]), 200)
            self.assertNotIn("command", task)
            self.assertNotIn("abcdefghijk", json.dumps(run))
            self.assertEqual(run["recent_failures"][0]["failure_reason"], "[REDACTED]")

    def test_state_strict_reads_preserve_corruption(self):
        options = {"environ": self.environ, "strict": True}
        self.assertEqual(telemetry.load_conversation_state(self.cid, create=False, **options), {})
        path, updater = self.state_path(), mock.Mock()
        for content in (b"{", b"[]", b"\xff", b"[" * 1500 + b"]" * 1500):
            with self.subTest(content=content[:5]):
                path.write_bytes(content)
                self.assertEqual(self.state(), {})
                with self.assertRaises(telemetry.ConversationStateError):
                    telemetry.update_conversation_state(self.cid, updater, environ=self.environ)
                self.assertEqual(path.read_bytes(), content)
        updater.assert_not_called()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("unreadable")), \
                self.assertRaises(telemetry.ConversationStateError):
            telemetry.load_conversation_state(self.cid, **options)

    def test_hook_and_shell_share_handoff_state_when_plugin_data_is_hook_only(self):
        self.service()
        self.write_transcript(planner(170000))
        plugin_data = self.app / "plugin_data" / "codex-orchestrator"
        state_dir = plugin_data / "handoff_state"
        state_path = state_dir / f"{self.cid}.json"
        self.environ["PLUGIN_DATA"] = str(plugin_data)
        turn = "/handoff 接续实验"
        turn_hash = telemetry.hash_user_input(turn)
        payload = json.dumps({
            "hookEventName": "PreInvocation", "conversationId": self.cid,
            "transcriptPath": str(self.transcript), "lastUserInput": turn,
        })
        self.assertEqual(json.loads(self.native_hook(payload)), {})
        self.assertEqual(self.read_json(state_path)["last_seen_user_hash"], turn_hash)

        del self.environ["PLUGIN_DATA"]
        self.assertEqual(telemetry.handoff_state_dir(self.environ), state_dir)
        # The socket-pair HTTP mock is local to this process. The shell can still read its commit.
        receipt = self.create(shim=not self.service_uses_socketpair)
        if self.service_uses_socketpair:
            duplicate = self.create(shim=True, exit_code=2)
            self.assertIn("already exists", duplicate["error"])
        self.assertEqual(receipt["new_conversation_id"], "successor-1")
        state = self.read_json(state_path)
        self.assertEqual(state["handed_off_turn_hash"], turn_hash)
        self.assertTrue(state["handed_off"])
        inspected = self.invoke("inspect", shim=True)["state"]
        self.assertTrue(inspected["handed_off"])
        self.assertEqual(inspected["handed_off_to"], receipt["new_conversation_id"])
        self.assertEqual(inspected["hop_index"], state["hop_index"])

        self.environ["PLUGIN_DATA"] = str(plugin_data)
        self.assertEqual(self.hook(lastUserInput=turn), {"injectSteps": [{"systemMessage": {
            "systemMessage": "[codex-context-handoff:post_handoff] Handoff to successor-1 already succeeded. "
                             "Do not invoke any more mutating tools. Output the final handoff receipt now.",
        }}]})
        self.assertEqual(self.hook(lastUserInput=turn), {})

    def test_create_persists_canonical_artifacts_and_successor_can_handoff_again(self):
        calls = self.service(self.source(
            rootConversationId="wrong-legacy-root", parentConversationId="wrong-legacy-parent",
            projectId="wrong-legacy-project", environmentId="wrong-legacy-environment",
        ))
        file = self.init_git()
        file.write_text("changed\n", encoding="utf-8")
        self.write_transcript(planner(170000))
        self.assertEqual(self.hook(lastUserInput="/handoff 接续实验"), {})
        turn_hash = telemetry.hash_user_input("/handoff 接续实验")
        self.assertEqual(self.state()["last_seen_user_hash"], turn_hash)
        calls.clear()
        result = self.create("--workspace", self.workspace, "--resume-mode", "auto")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["new_conversation_id"], "successor-1")
        self.assert_rpc_methods(calls, "GetConversation", "CreateConversation",
                                "UpdateConversation", "UpdateConversation")
        self.assert_rpc_headers(calls)
        self.assertEqual(calls[0][2], {"conversationId": self.cid})
        create = calls[1][2]
        self.assert_fields(create, projectId="project-nested", environmentId="environment-nested",
                           model=MODEL, title="研究任务 [接力 #2]")
        self.assertEqual(create["tags"][:-1], [
            "codex-handoff", f"chain:{self.chain}", "hop:2", f"from:{self.cid[:8]}", "handoff-mode:auto",
        ])
        self.assertRegex(create["tags"][-1], r"^attempt:[0-9a-f]{12}$")
        self.assertEqual(calls[2][2], {
            "conversationId": "successor-1", "annotations": {"conversationGroupId": "group-1"},
        })
        self.assertEqual(calls[3][2], {
            "conversationId": self.cid, "annotations": {"tags": ["existing", "handoff-completed"]},
        })

        out = self.transcript.parent / "handoff"
        packet = out / "handoff-hop-02.md"
        manifest_path = out / "handoff-manifest.json"
        receipt_path = out / "handoff-receipt.json"
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        self.assert_fields(result, packet_path=str(packet), manifest_path=str(manifest_path),
                           receipt_path=str(receipt_path))
        manifest_text = manifest_path.read_text(encoding="utf-8")
        self.assertIn("研究任务 [接力 #2]", manifest_text)
        manifest = json.loads(manifest_text)
        packet_text = packet.read_text(encoding="utf-8")
        _, snapshot = packet_text.split("## 9. Deterministic Runtime Snapshot\n\n```json\n")
        self.assertEqual(json.loads(snapshot.removesuffix("```\n")), manifest["runtime_snapshot"])
        workspace = manifest["runtime_snapshot"]["workspaces"][0]
        self.assertEqual(workspace["head_oid"], self.git("rev-parse", "HEAD"))
        self.assertEqual(workspace["status_porcelain"], " M tracked.txt")
        self.assert_fields(manifest["assessment"], band="hard", active_tokens=170000, context_limit=256000)
        for path in (receipt_path, self.pointer):
            self.assertEqual(self.read_json(path), result)
        self.assertEqual(self.state()["handed_off_turn_hash"], turn_hash)
        self.assertEqual(self.state("successor-1"), {
            "conversation_id": "successor-1", "is_root": True, "chain_id": self.chain, "hop_index": 2,
            "chain_handoff_mode": "auto",
        })

        prompt = create["prompt"][0]["text"]
        self.assertTrue(prompt.startswith(
            f"[Codex Orchestrator Session Handoff — Chain {self.chain} · Hop 2/12]\n"
            f"上一会话：conversation://{self.cid}\n"
        ))
        read_step, sanity_step, resume_step, footer = prompt.splitlines()[-4:]
        self.assertTrue(read_step.startswith("1. "))
        for fragment in ("本步仅用", "read_file", str(packet), "禁止再读 `handoff-manifest.json`",
                         "禁止预读第 6 节", "Active Working Set", "扫描整个仓库或通读",
                         str(self.transcript), "只在需要时查询"):
            self.assertIn(fragment, read_step)
        self.assertNotIn(str(manifest_path), read_step)
        self.assertTrue(sanity_step.startswith(
            "2. 在 3 秒内运行 `git rev-parse HEAD` 和 `git status --short`，与第 9 节快照核对。"))
        for fragment in ("第 6 节证据锚点", "StartLine", "EndLine", "明确的未解决问题",
                         "`research`", 'Model="flash"', 'Model="inherit"'):
            self.assertIn(fragment, sanity_step)
        self.assertTrue(resume_step.startswith("3. auto"))
        for fragment in ("第 1 节约束", "第 2 节", "Immediate Next Atomic Action", "无需重复确认",
                         "remote-runner", "首轮即并行派发"):
            self.assertIn(fragment, resume_step)
        expected = {
            "prev_conversation_id": self.cid, "prev_transcript_path": str(self.transcript),
            "chain_id": self.chain, "hop_index": 2, "max_hops": 12, "resume_mode": "auto",
        }
        self.assertEqual(footer, json.dumps(expected, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        calls.clear()
        result = self.create("--conversation-id", "successor-1", "--archive-old", "--resume-mode", "pause")
        self.assertEqual(result["hop_index"], 3)
        self.assertEqual(calls[1][2]["title"], "研究任务 [接力 #3]")
        self.assertNotIn("handoff-mode:auto", calls[1][2]["tags"])
        self.assertNotIn("chain_handoff_mode", self.state("successor-2"))
        self.assertEqual(calls[3][2], {
            "conversationId": "successor-1",
            "annotations": {"tags": ["existing", "handoff-completed"], "archived": True},
        })
        pause_step, footer = calls[1][2]["prompt"][0]["text"].splitlines()[-2:]
        self.assertTrue(pause_step.startswith("3. pause"))
        for fragment in ("不超过 5 行中文", "第 8 节待决事项", "等待用户确认"):
            self.assertIn(fragment, pause_step)
        self.assertEqual(json.loads(footer)["resume_mode"], "pause")
        self.assertEqual(self.read_json(self.pointer)["hop_index"], 3)

    def test_chain_intent_survives_create_and_reconciliation(self):
        cases = (
            ("inherited auto", "auto", None, None, "auto"),
            ("untagged manual", None, None, None, None),
            ("explicit pause", "auto", "auto", "pause", None),
            ("explicit auto", "propose", None, "auto", "auto"),
            ("inherited propose", "propose", "auto", None, "propose"),
            ("auto tag fallback", None, "auto", None, "auto"),
            ("propose tag fallback", None, "propose", None, "propose"),
        )
        self.environ["ANTIGRAVITY_LS_ADDRESS"] = "http://127.0.0.1:8000"
        for index, (case, stored, tagged, flag, expected) in enumerate(cases):
            for reconcile in (False, True):
                with self.subTest(case=case, reconcile=reconcile):
                    parent = {"is_root": True, "chain_id": self.chain}
                    if stored:
                        parent["chain_handoff_mode"] = stored
                    self.save_state(**parent)
                    source_tags = [f"handoff-mode:{tagged}"] if tagged else []
                    successor = {"id": f"successor-{index}-{int(reconcile)}"}
                    attempts = []
                    payloads = []
                    visible = False

                    def rpc(method, payload, _environ):
                        if method == "GetConversation":
                            return {"id": self.cid, "metadata": {"tags": source_tags}}
                        if method == "CreateConversation":
                            attempts.append(self.state()["pending_handoff"])
                            payloads.append(payload)
                            successor["tags"] = payload["tags"]
                            if reconcile:
                                raise URLError("response unavailable")
                            return {"conversation": successor}
                        if method == "ListConversations":
                            return {"conversations": [successor] if visible else []}
                        self.assertEqual(method, "UpdateConversation")
                        return {}

                    args = ("--resume-mode", flag) if flag else ()
                    mode = flag or "pause"
                    with mock.patch.object(handoff, "_rpc", side_effect=rpc):
                        result = self.create(*args, exit_code=7 if reconcile else 0)
                        pending, = attempts
                        self.assertEqual(pending["resume_mode"], mode)
                        self.assertEqual(pending["chain_handoff_mode"], expected)
                        self.assertEqual(result["resume_mode"], mode)
                        self.assertEqual(self.read_json(result["manifest_path"])["resume_mode"], mode)
                        payload, = payloads
                        self.assertIn(f"\n3. {mode}：", payload["prompt"][0]["text"])
                        self.assertEqual([tag for tag in payload["tags"] if tag.startswith("handoff-mode:")],
                                         [f"handoff-mode:{expected}"] if expected else [])
                        if reconcile:
                            self.assertEqual(result["status"], "create_outcome_unknown")
                            visible = True
                            result = self.create(*args, exit_code=2)
                            self.assertIn(f"already created successor {successor['id']}", result["error"])
                    self.assertTrue(result["successor_state_seeded"])
                    seeded = self.state(successor["id"])
                    if expected is None:
                        self.assertNotIn("chain_handoff_mode", seeded)
                    else:
                        self.assertEqual(seeded["chain_handoff_mode"], expected)
                    self.assertNotIn("pending_handoff", self.state())
                    self.assertEqual(len(attempts), 1)

        self.save_state(is_root=True, pending_handoff={
            "attempt_tag": "attempt:123456789abc", "epoch": 0, "chain_id": self.chain,
            "hop_index": 2, "resume_mode": "auto", "phase": "sending",
        })
        with mock.patch.object(handoff, "_rpc", return_value={"conversations": [
            {"id": "legacy-successor", "tags": ["attempt:123456789abc"]},
        ]}) as rpc:
            result = self.create(exit_code=2)
        self.assertEqual(rpc.call_args.args[0], "ListConversations")
        self.assertTrue(result["successor_state_seeded"])
        self.assertEqual(self.state("legacy-successor")["chain_handoff_mode"], "auto")

    def test_model_400_retries_with_tier_and_records_receipt(self):
        exact = "gemini-4-neon-xhigh"
        calls = self.service(reject_model=exact)
        result = self.create("--model", exact)
        creates = [body for path, _, body in calls if path == SERVICE + "CreateConversation"]
        self.assertEqual([request["model"] for request in creates], [exact, "pro"])
        self.assertEqual(creates[1], dict(creates[0], model="pro"))
        receipt = self.read_json(result["receipt_path"])
        self.assert_fields(receipt, model_requested=exact, model_used="pro")
        self.assertIs(receipt["model_fallback_applied"], True)

    def test_create_guards_child_and_max_hops_before_sending(self):
        source = self.source()
        calls = self.service(source)
        for metadata, error in (
            ({"rootConversationId": "another-root", "parentConversationId": ""}, "--allow-child"),
            ({"rootConversationId": self.cid, "parentConversationId": "another-parent"}, "--allow-child"),
            ({"parentConversationId": "", "tags": [f"chain:{self.chain}", "hop:12"]},
             "Next hop 13 exceeds the maximum of 12"),
        ):
            with self.subTest(metadata=metadata):
                source["metadata"].update(metadata)
                calls.clear()
                self.assertIn(error, self.create(exit_code=2)["error"])
                self.assert_rpc_methods(calls, "GetConversation")
        with self.subTest(source="transcript"):
            self.write_transcript(subagent_bootstrap(), planner(170000, index=2))
            source["metadata"]["tags"] = [f"chain:{self.chain}", "hop:1"]
            calls.clear()
            self.assertIn("--allow-child", self.create(exit_code=2)["error"])
            self.assert_rpc_methods(calls, "GetConversation")
            self.assertNotIn("pending_handoff", self.state())
        with self.subTest(source="RPC with allow-child"):
            self.write_transcript(planner(170000))
            source["metadata"]["parentConversationId"] = "another-parent"
            self.assertEqual(self.create("--allow-child")["status"], "ok")
            self.assertIs(self.state()["is_root"], False)

    def test_duplicate_same_epoch_requires_force_and_new_epoch_allows_create(self):
        calls = self.service()
        self.write_transcript(planner(170000))
        self.create()
        count = len(calls)
        self.assertIn("already exists", self.create(exit_code=2)["error"])
        self.assertEqual(len(calls), count)
        self.assertEqual(self.create("--force")["status"], "ok")
        self.write_transcript(planner(170000), checkpoint(2))
        self.assertEqual(self.create()["checkpoint_epoch"], 1)

    def test_new_user_message_preserves_same_epoch_duplicate_create_guard(self):
        calls = self.service()
        self.write_transcript(planner(170000))
        self.hook(lastUserInput="/handoff")
        result = self.create()
        self.assertIs(self.state()["post_handoff_turn_active"], True)
        self.hook(lastUserInput="Start the next task")
        state = self.state()
        self.assertIs(state["post_handoff_turn_active"], False)
        self.assertIs(state["handed_off"], True)
        self.assertEqual(state["handed_off_to"], result["new_conversation_id"])
        self.assertEqual(state["handed_off_epoch"], result["checkpoint_epoch"])
        call_count = len(calls)
        self.assertIn("already exists", self.create(exit_code=2)["error"])
        self.assertEqual(len(calls), call_count)

    def test_create_timeout_marks_outcome_unknown_and_reconciles(self):
        self.write_transcript(planner(170000))
        for immediately_visible in (False, True):
            with self.subTest(immediately_visible=immediately_visible):
                self.save_state()
                visible = immediately_visible
                attempts = []

                def dispatch(path, body):
                    if path == SERVICE + "GetConversation":
                        return 200, self.source()
                    if path == SERVICE + "CreateConversation":
                        attempts.append(self.state()["pending_handoff"])
                        return 200, {"id": "existing-successor"}
                    if path == SERVICE + "ListConversations":
                        return 200, {"conversations": [
                            {"id": self.cid},
                            {"id": "different-attempt", "metadata": {"tags": ["attempt:000000000000"]}},
                            {"id": "existing-successor", "metadata": {"tags": body["tags"]}},
                        ] if visible else []}
                    return 200, {}

                calls = self.start_service(dispatch)
                load = json.load

                def read_response(response):
                    if response.geturl().endswith(SERVICE + "CreateConversation"):
                        raise TimeoutError(errno.ETIMEDOUT, "response timed out")
                    return load(response)

                with mock.patch.object(handoff.json, "load", side_effect=read_response):
                    result = self.create("--resume-mode", "auto", exit_code=0 if visible else 7)
                self.assertEqual(attempts[0]["resume_mode"], "auto")
                tag = result.get("attempt_tag") or attempts[0]["attempt_tag"]
                self.assertRegex(tag, r"^attempt:[0-9a-f]{12}$")
                if immediately_visible:
                    self.assertEqual(result["status"], "ok")
                    self.assertTrue(result["reconciled_after_timeout"])
                    self.assertEqual(result["new_conversation_id"], "existing-successor")
                else:
                    self.assertEqual(result["status"], "create_outcome_unknown")
                    self.assertIs(result["reconciliation_required"], True)
                    self.assertNotIn("fallback_prompt_path", result)
                    self.assertFalse(Path(result["receipt_path"]).with_name("handoff-bootstrap.txt").exists())
                    self.assertEqual(self.read_json(result["receipt_path"]), result)
                    self.assertEqual(self.state()["pending_handoff"], attempts[0])
                    self.assertIn("unknown outcome", self.create(exit_code=2)["error"])
                    visible = True
                    self.assertIn("already created successor existing-successor", self.create(exit_code=2)["error"])
                self.assertNotIn("pending_handoff", self.state())
                self.assertEqual(self.state()["handed_off_to"], "existing-successor")
                self.assertEqual(self.state("existing-successor")["chain_handoff_mode"], "auto")
                creates = [body for path, _, body in calls if path == SERVICE + "CreateConversation"]
                self.assertEqual(len(creates), 1)
                self.assertIn(tag, creates[0]["tags"])
                lookups = [body for path, _, body in calls if path == SERVICE + "ListConversations"]
                query = {"tags": [tag], "pageSize": 5, "includeArchived": True}
                self.assertEqual(lookups, [query] * (1 if immediately_visible else 3))

    def test_corrupt_state_blocks_create_and_is_visible_to_inspect(self):
        self.assertFalse(self.state_dir.exists())
        self.assertNotIn("state_corrupt", self.invoke("inspect"))
        self.assertFalse(self.state_dir.exists())
        path = self.state_path()
        path.write_text("{")
        self.assertIs(self.invoke("inspect")["state_corrupt"], True)
        with mock.patch.object(handoff, "_rpc") as rpc:
            result = self.create(exit_code=2)
        self.assertIn("Cannot read conversation state", result["error"])
        rpc.assert_not_called()
        self.write_transcript(planner(170000))
        self.assertEqual(self.hook(), {})
        self.assertEqual(path.read_text(), "{")

    def test_create_holds_no_source_lock_during_external_work_and_preserves_fresh_state(self):
        def update_source(phase):
            path = self.state_path()
            with path.with_name(path.name + ".lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock, fcntl.LOCK_UN)
            telemetry.update_conversation_state(
                self.cid, lambda state: state.update(last_hook_phase=phase), environ=self.environ,
            )

        def rpc(method, _payload, _env):
            update_source(method)
            if method == "GetConversation":
                self.assertEqual(self.state()["pending_handoff"]["phase"], "preparing")
                return self.source()
            if method == "CreateConversation":
                self.assertEqual(self.state()["pending_handoff"]["phase"], "sending")
                return {"id": "test-successor"}
            self.assertEqual(self.state()["handed_off_to"], "test-successor")
            return {}

        original_snapshot = handoff.collect_runtime_snapshot

        def snapshot(**options):
            update_source("snapshot")
            return original_snapshot(**options)

        original_seed = handoff._seed_successor

        def seed(*args, **kwargs):
            self.assertEqual(self.state()["last_hook_phase"], "CreateConversation")
            update_source("seed")
            return original_seed(*args, **kwargs)

        with mock.patch.multiple(handoff, _rpc=rpc, collect_runtime_snapshot=snapshot, _seed_successor=seed):
            result = self.create()
        self.assertIs(result["successor_state_seeded"], True)
        self.assertEqual(self.state()["last_hook_phase"], "UpdateConversation")

    def test_preparing_reservation_blocks_duplicate_and_rolls_back_only_if_unchanged(self):
        replacement = {"pending_handoff": {"attempt_tag": "attempt:123456789abc", "phase": "preparing"},
                       "fired_bands": ["hard"]}

        def snapshot(**_options):
            if replace_reservation:
                self.save_state(**replacement)
            else:
                nested = self.create(exit_code=2)
                self.assertIn("unknown outcome", nested["error"])
                self.assertEqual(nested["attempt_tag"], self.state()["pending_handoff"]["attempt_tag"])
            raise OSError("snapshot failed")

        for replace_reservation in (False, True):
            with self.subTest(replace_reservation=replace_reservation), \
                    mock.patch.object(handoff, "_rpc", return_value=self.source()) as rpc, \
                    mock.patch.object(handoff, "collect_runtime_snapshot", side_effect=snapshot), \
                    mock.patch.object(handoff, "_reconcile_create", return_value=None):
                self.assertIn("snapshot failed", self.create(exit_code=1)["error"])
                self.assertEqual([call.args[0] for call in rpc.call_args_list], ["GetConversation"])
                if replace_reservation:
                    self.assertEqual(self.state(), replacement)
                else:
                    self.assertNotIn("pending_handoff", self.state())
        self.save_state()
        self.assertEqual(self.create("--dry-run")["status"], "dry_run")
        self.assertNotIn("pending_handoff", self.state())

    def test_post_send_ambiguous_failures_reconcile_and_preserve_pending(self):
        failures = [
            TimeoutError(), URLError(OSError(errno.ETIMEDOUT, "timed out")),
            http.client.IncompleteRead(b"{}"), http.client.BadStatusLine("bad"),
            http.client.RemoteDisconnected(), ConnectionResetError(), BrokenPipeError(),
            ConnectionAbortedError(), json.JSONDecodeError("bad", "", 0),
            UnicodeDecodeError("utf8", b"\xff", 0, 1, "bad"), RecursionError(),
            [], {}, {"conversation": []}, {"id": "../invalid"}, {"id": self.cid},
            *(HTTPError("http://localhost", code, "failed", {}, None)
              for code in (408, 500, 502, 503, 504)),
        ]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__, code=getattr(failure, "code", None)):
                self.save_state()

                def rpc(method, payload, _env):
                    if method == "GetConversation":
                        return self.source()
                    if method == "ListConversations":
                        self.assertEqual(payload["tags"], [self.state()["pending_handoff"]["attempt_tag"]])
                        return {"conversations": []}
                    self.assertEqual(method, "CreateConversation")
                    if isinstance(failure, Exception):
                        raise failure
                    return failure

                with mock.patch.object(handoff, "_rpc", side_effect=rpc) as client:
                    result = self.create(exit_code=7)
                self.assertEqual(result["status"], "create_outcome_unknown")
                self.assertTrue(result["reconciliation_required"])
                self.assertNotIn("fallback_prompt_path", result)
                self.assertEqual(result["attempt_tag"], self.state()["pending_handoff"]["attempt_tag"])
                self.assertEqual([call.args[0] for call in client.call_args_list],
                                 ["GetConversation", "CreateConversation", "ListConversations"])

    def test_definitive_create_errors_clear_reservation_without_reconciliation(self):
        for code in (302, 400, 401, 404, 405, 409, 413, 422, 429):
            with self.subTest(code=code), mock.patch.object(handoff, "_rpc", side_effect=[
                self.source(), HTTPError("http://localhost", code, "rejected", {}, None),
            ]) as rpc:
                self.assertEqual(self.create("--model", "pro", exit_code=1)["status"], "error")
                self.assertEqual(rpc.call_count, 2)
                self.assertNotIn("pending_handoff", self.state())

    def test_prior_reconciliation_survives_compaction_and_seeds_outside_source_lock(self):
        attempt = "attempt:123456789abc"
        self.write_transcript(checkpoint(2), planner(170000, index=3))
        self.save_state(pending_handoff={
            "attempt_tag": attempt, "epoch": 0, "chain_id": self.chain, "hop_index": 2,
            "resume_mode": "auto", "phase": "sending", "created_at": "2026-01-01T00:00:00+00:00",
        })

        def rpc(method, payload, _env):
            self.assertEqual(method, "ListConversations")
            self.assertEqual(payload["tags"], [attempt])
            telemetry.update_conversation_state(
                self.cid, lambda state: state.update(fired_bands=["soft"]), environ=self.environ,
            )
            return {"conversations": [{"id": "existing", "tags": [attempt]}]}

        successor = self.state_path("existing")
        successor.write_text("[]")
        with mock.patch.object(handoff, "_rpc", side_effect=rpc):
            result = self.create(exit_code=2)
        self.assertIn("already created successor existing", result["error"])
        self.assertIs(result["successor_state_seeded"], False)
        self.assertIn("could not be seeded", result["warning"])
        self.assertEqual(successor.read_text(), "[]")
        self.assertEqual(self.state()["handed_off_epoch"], 0)
        self.assertEqual(self.state()["fired_bands"], ["soft"])
        self.assertNotIn("pending_handoff", self.state())

    def test_reconciliation_verifies_full_tags_and_requires_unique_ids(self):
        attempt = "attempt:123456789abc"
        rows = [
            {"id": "verified", "metadata": {"tags": None}, "tags": [attempt]},
            {"id": "verified", "tags": [attempt]},
            {"id": "unverified"},
        ]
        for tags, expected in ((None, "verified"), (["other"], "verified"), ([attempt], None)):
            with self.subTest(tags=tags), mock.patch.object(handoff, "_rpc", side_effect=[
                {"conversations": rows}, {"id": "unverified", "metadata": {"tags": tags}},
            ]) as rpc:
                self.assertEqual(handoff._reconcile_create(attempt, self.cid, self.environ), expected)
                self.assertEqual(rpc.call_args.args[:2], ("GetConversation", {"conversationId": "unverified"}))
        with mock.patch.object(handoff, "_rpc", side_effect=[
            {"conversations": [{"id": "unverified"}]}, http.client.RemoteDisconnected(),
        ]):
            self.assertIsNone(handoff._reconcile_create(attempt, self.cid, self.environ))

    def test_ls_url_input_is_rejected_before_an_opener_is_built(self):
        for addr in (
            "http://nonlocal.example:1234", "ftp://localhost:1234", "http://localhost:65536",
            "http://localhost:", "http://localhost:no-port", "http://localhost:1234?",
            "http://localhost:1234#", "http://user:pass@localhost:1234", "http://[::1]suffix",
        ):
            self.environ["ANTIGRAVITY_LS_ADDRESS"] = addr
            with self.subTest(addr=addr), mock.patch.object(handoff, "build_opener") as opener:
                self.assertEqual(self.create(exit_code=2)["status"], "preflight_failed")
                opener.assert_not_called()
                self.assertNotIn("pending_handoff", self.state())
        for addr in ("127.8.0.1:1234", "http://[::1]:1234", "https://localhost:1234"):
            self.assertTrue(telemetry.language_server_url({"ANTIGRAVITY_LS_ADDRESS": addr}).startswith("http"))
        self.assertEqual(telemetry.language_server_url({
            "ANTIGRAVITY_LS_ADDRESS": "https://nonlocal.example:1234",
            "CODEX_HANDOFF_ALLOW_NONLOCAL_LS": " YeS ",
        }), "https://nonlocal.example:1234")

    def test_unavailable_rpc_preserves_fallback_and_redacts_credentials(self):
        cases = ("missing-env", "forbidden-get", "forbidden-create", "refused")
        for case in cases:
            with self.subTest(case=case):
                extra = {"ANTIGRAVITY_LS_ADDRESS": ""}
                transport = mock.patch.object(
                    socket, "create_connection", side_effect=ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
                )
                if case == "refused":
                    with transport:
                        result = self.create("--title", "恢复 " + MOCK_CSRF, exit_code=7,
                                             extra_env={"ANTIGRAVITY_LS_ADDRESS": "http://127.0.0.1:1"})
                    self.assertIn("could not reach", result["error"])
                else:
                    if case.startswith("forbidden"):
                        def dispatch(path, _body):
                            if case == "forbidden-create" and path == SERVICE + "GetConversation":
                                return 200, self.source(annotations={"title": "恢复 " + MOCK_CSRF})
                            return 403, {"message": MOCK_CSRF}

                        self.start_service(dispatch)
                        extra = {}
                    result = self.create("--title", "恢复 " + MOCK_CSRF, exit_code=7, extra_env=extra)
                    self.assertIn("forbidden" if extra == {} else "missing", result["error"])
                self.assertEqual(result["status"], "ls_api_unreachable")
                out = self.transcript.parent / "handoff"
                for name in ("handoff-hop-02.md", "handoff-manifest.json", "handoff-bootstrap.txt",
                             "handoff-receipt.json"):
                    text = (out / name).read_text(encoding="utf-8")
                    self.assertTrue(text)
                    self.assertNotIn(MOCK_CSRF, text)
                self.assertFalse(self.pointer.exists())
                self.assertFalse(self.state().get("handed_off"))
                self.assertNotIn("pending_handoff", self.state())
                shutil.rmtree(out)

    def test_output_directory_default_explicit_and_manual_fallback(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}), \
                mock.patch.object(handoff, "_HANDOFFS", self.root / "handoffs"):
            default = handoff._output_dir(None, self.chain, 2, cid=self.cid, environ={})
            self.assertEqual(default, self.root / ".gemini" / "antigravity" / "brain" / self.cid / "handoff")
            explicit = self.root / "explicit"
            self.assertEqual(handoff._output_dir(explicit, self.chain, 2, cid=self.cid), explicit)
            manual = handoff._output_dir(None, self.chain, 2)
            self.assertEqual(manual.parent, self.root / "handoffs" / self.chain)
            self.assertTrue(manual.name.startswith("hop-02-"))
            with self.assertRaises(ValueError):
                handoff._output_dir(None, self.chain, 2, cid="../invalid", environ={})
