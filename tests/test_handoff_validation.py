"""Packet validation, runtime snapshots, and handoff inspection tests."""

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

try:
    from ._handoff_support import (
        MOCK_CSRF, SERVICE, HandoffFixture, checkpoint, handoff, planner, subagent_bootstrap, tool_call,
    )
except ImportError:
    from _handoff_support import (
        MOCK_CSRF, SERVICE, HandoffFixture, checkpoint, handoff, planner, subagent_bootstrap, tool_call,
    )


class HandoffValidationAndInspectTests(HandoffFixture):
    def assert_invalid(self, content, message, *, workspaces=(), shim=False):
        args = ["--packet", self.write_packet(content)]
        for workspace in workspaces:
            args.extend(("--workspace", workspace))
        for operation in ("validate", "create"):
            with self.subTest(operation=operation):
                result = self.invoke(operation, *args, exit_code=2, shim=shim)
                self.assertFalse(result["valid"])
                self.assertTrue(any(message in error for error in result["errors"]), result)
        self.assertFalse((self.transcript.parent / "handoff").exists())

    def test_create_shim_includes_explicit_dispatch_in_manifest_and_packet(self):
        run = self.dispatch_summary("explicit", terminal=True)
        result = self.create("--dry-run", "--dispatch-run-dir", run, "--out-dir", self.root / "out", shim=True)
        packet = Path(result["packet_path"]).read_text()
        manifest = Path(result["manifest_path"]).read_text()
        dispatch = json.loads(manifest)["runtime_snapshot"]["dispatch_runs"]
        section = packet.split("## 9. Deterministic Runtime Snapshot\n\n```json\n", 1)[1]
        self.assertEqual(json.loads(section.split("```", 1)[0])["dispatch_runs"], dispatch)
        self.assertEqual(len(dispatch), 1)
        self.assertEqual((dispatch[0]["run_id"], dispatch[0]["run_dir"], dispatch[0]["terminal"]),
                         ("explicit", str(run), True))
        self.assertTrue(dispatch[0]["controller_alive"])
        self.assertEqual(dispatch[0]["hosts"], {
            "worker": {"state": "ready", "free_gpu_ids": [1], "leased_gpu_ids": [0],
                       "draining_for": "job-[REDACTED]"},
        })
        self.assertNotIn(MOCK_CSRF, packet + manifest)
        self.assertNotIn('"credentials"', packet + manifest)

    def test_dispatch_registry_discovery_skips_terminal_and_uses_state_fallback(self):
        active = self.dispatch_summary("active")
        terminal = self.dispatch_summary("terminal", terminal=True, updated_at=90)
        stale = self.dispatch_summary("stale", terminal=True)
        fallback = self.root / "fallback"
        fallback.mkdir()
        (fallback / "state.json").write_text(json.dumps({
            "run_id": "fallback", "tasks": {"job": {"state": "relaying"}},
            "hosts": {"worker": {"state": "ready", "draining_for": "job"}},
        }))
        registry = Path(self.environ["PLUGIN_DATA"]) / "dispatch_runs.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"version": "1", "runs": {
            path.name: {"run_dir": str(path), "terminal": path == terminal, "updated_at": 50}
            for path in (active, terminal, stale, fallback, self.root / "missing")
        }}))
        with self.forbid_subprocesses():
            discovered = handoff.collect_dispatch_runs_snapshot(environ=self.environ)
            self.assertEqual([run["run_id"] for run in discovered], ["fallback", "active"])
            self.assertEqual(discovered[0]["task_counts"], {"relaying": 1})
            self.assertFalse(discovered[0]["controller_alive"])
            self.assertNotIn(MOCK_CSRF, json.dumps(discovered))
            self.assertEqual(handoff.collect_dispatch_runs_snapshot(environ={}), [])
            self.assertEqual(handoff.collect_dispatch_runs_snapshot(
                environ={"CODEX_ORCH_PLUGIN_DATA": f" {registry.parent} ", "ANTIGRAVITY_CSRF_TOKEN": MOCK_CSRF},
            ), discovered)
            explicit = handoff.collect_dispatch_runs_snapshot(
                dispatch_run_dirs=[active, terminal], environ=self.environ,
            )
            self.assertEqual([run["run_id"] for run in explicit], ["fallback", "active", "terminal"])

    def test_dispatch_controller_uses_pid_only_during_boot_without_required_lock(self):
        pid = os.getpid()
        lock = self.root / "controller.lock"
        for has_lock, metadata, alive in (
            (False, {"pid": pid, "lock_backed": True}, False),
            (True, {"lock_backed": False}, True), (True, {"lock_backed": True}, False), (True, {}, False),
        ):
            with self.subTest(has_lock=has_lock, metadata=metadata), mock.patch.object(handoff.os, "kill") as kill:
                if has_lock:
                    lock.touch()
                self.write_controller_metadata(self.root, **metadata)
                self.assertIs(handoff._controller_alive(self.root, pid), alive)
                if alive:
                    kill.assert_called_once_with(pid, 0)
                    kill.side_effect = ProcessLookupError
                    self.assertFalse(handoff._controller_alive(self.root, pid))
                else:
                    kill.assert_not_called()

    def test_dispatch_controller_checks_recorded_process_start(self):
        pid = os.getpid()
        proc_stat = Path(f"/proc/{pid}/stat")
        read_text = Path.read_text

        def read_stat(path, *args, **kwargs):
            if path == proc_stat:
                return f"{pid} (controller ) name) S {'0 ' * 18}123 456"
            return read_text(path, *args, **kwargs)

        with mock.patch("codex_orch.process_identity.sys.platform", "linux"), \
                mock.patch.object(Path, "read_text", read_stat), self.forbid_subprocesses():
            for mode in ({"lock_backed": False}, {}):
                with self.subTest(mode=mode):
                    self.write_controller_metadata(self.root, pid=pid, process_start="456", **mode)
                    self.assertFalse(handoff._controller_alive(self.root, pid))
                    self.write_controller_metadata(self.root, pid=pid, process_start="123", **mode)
                    self.assertTrue(handoff._controller_alive(self.root, pid))

    def test_dispatch_controller_checks_ps_identity_and_preserves_lease_when_unavailable(self):
        pid = os.getpid()
        start = "Mon Nov 23 19:43:28 2026"
        command = ["ps", "-o", "lstart=", "-p", str(pid)]
        with mock.patch("codex_orch.process_identity.sys.platform", "darwin"), \
                mock.patch("codex_orch.process_identity.subprocess.run") as ps:
            for lock_backed in (False, True):
                with self.subTest(lock_backed=lock_backed), (self.root / "controller.lock").open("wb") as lock:
                    self.write_controller_metadata(self.root, pid=pid, process_start=start, lock_backed=lock_backed)
                    if lock_backed:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                    ps.reset_mock(side_effect=True)
                    ps.return_value = subprocess.CompletedProcess(command, 0, f"  {start}\n")
                    self.assertTrue(handoff._controller_alive(self.root, pid))
                    ps.assert_called_once_with(command, capture_output=True, text=True, timeout=2.0, check=False)
                    ps.return_value = subprocess.CompletedProcess(command, 0, "Tue Nov 24 19:43:28 2026\n")
                    self.assertFalse(handoff._controller_alive(self.root, pid))
                    ps.return_value = subprocess.CompletedProcess(command, 1, "")
                    self.assertTrue(handoff._controller_alive(self.root, pid))
                    ps.side_effect = subprocess.TimeoutExpired(command, 2.0)
                    self.assertTrue(handoff._controller_alive(self.root, pid))
                if lock_backed:
                    self.assertFalse(handoff._controller_alive(self.root, pid))

    def test_dispatch_snapshot_scopes_registry_and_probes_controller_lock(self):
        owner = self.dispatch_summary("owner", updated_at=10)
        overlapping = self.dispatch_summary("overlapping", updated_at=11)
        foreign = self.dispatch_summary("foreign", updated_at=99)
        legacy = self.dispatch_summary("legacy", updated_at=90)
        root = Path(self.environ["PLUGIN_DATA"])
        root.mkdir()
        registry = root / "dispatch_runs.json"
        registry.write_text(json.dumps({"runs": {
            "owner": {"run_dir": str(owner), "conversation_id": self.cid},
            "overlapping": {"run_dir": str(overlapping), "conversation_id": "another",
                            "workspace_dir": str(self.workspace / "subdir")},
            "foreign": {"run_dir": str(foreign), "conversation_id": "another",
                        "workspace_dir": str(self.root / "foreign-workspace")},
            "legacy": {"run_dir": str(legacy)},
        }}))
        options = dict(workspaces=[self.workspace], conversation_id=self.cid, environ=self.environ)
        self.write_controller_metadata(owner)
        with (owner / "controller.lock").open("wb") as lock, self.forbid_subprocesses():
            fcntl.flock(lock, fcntl.LOCK_EX)
            runs = handoff.collect_dispatch_runs_snapshot(**options)
            self.assertEqual([run["run_id"] for run in runs], ["overlapping", "owner", "legacy"])
            self.assertTrue(runs[1]["controller_alive"])
            fcntl.flock(lock, fcntl.LOCK_UN)
            runs = handoff.collect_dispatch_runs_snapshot(**options)
            self.assertFalse(runs[1]["controller_alive"])
            self.assertTrue(runs[2]["controller_alive"])
            pinned = handoff.collect_dispatch_runs_snapshot(
                **options, dispatch_run_dirs=[foreign], max_entries=1,
            )
            self.assertEqual([run["run_id"] for run in pinned], ["foreign"])
        snapshot = handoff.collect_runtime_snapshot(**options)
        self.assertNotIn("dispatch_registry_error", snapshot)
        self.assertEqual([run["run_id"] for run in snapshot["dispatch_runs"]],
                         ["overlapping", "owner", "legacy"])
        registry.write_text("{")
        snapshot = handoff.collect_runtime_snapshot(
            conversation_id=self.cid, dispatch_run_dirs=[foreign], environ=self.environ,
        )
        self.assertIn("JSONDecodeError", snapshot["dispatch_registry_error"])
        self.assertEqual([run["run_id"] for run in snapshot["dispatch_runs"]], ["foreign"])

    def test_runtime_snapshot_preserves_small_text_and_bounds_large_snapshots(self):
        for value in (" M tracked.txt", "先\r\nsecond\n"):
            with self.subTest(text=value):
                self.assertEqual(handoff._truncate_snapshot_text(
                    value, max_lines=25, max_bytes=2048, hint="full list"), value)
        with self.subTest(text="oversized", includes="worktrees and artifacts"):
            status = "\n".join(f" M {idx:02d}-" + "界" * 40 for idx in range(30))
            diff = "\n".join(f"file-{idx:02d} | 1 +" for idx in range(32))
            worktrees = [{"path": f"/work/{idx:02d}"} for idx in range(12)]
            artifacts = self.root / "artifacts"
            for idx in range(14):
                child = artifacts / f"{idx:02d}"
                child.mkdir(parents=True)
                (child / "summary.json").write_text("{}")
            for idx in range(16):
                (self.transcript.parent / f"{idx:02d}.md").touch()
            with mock.patch.multiple(
                handoff, _git_root=mock.Mock(return_value=self.workspace), _git=mock.Mock(return_value=mock.Mock(
                    stdout=b"oid\nsubject")), _git_text=mock.Mock(side_effect=[diff, "main", status]),
                _worktrees=mock.Mock(return_value=worktrees),
            ):
                snapshot = handoff.collect_runtime_snapshot(
                    workspaces=[self.workspace], artifact_dirs=[artifacts],
                    conversation_id=self.cid, app_data_dir=self.app,
                )
            workspace = snapshot["workspaces"][0]
            status_lines = workspace["status_porcelain"].splitlines()
            self.assertLessEqual(len(workspace["status_porcelain"].encode("utf-8")), 2048)
            self.assertEqual(status_lines[:-1], status.splitlines()[:len(status_lines) - 1])
            self.assertEqual(status_lines[-1],
                             f"... ({31 - len(status_lines)} more lines truncated; run git status --short for full list)")
            diff_lines = workspace["diff_stat"].splitlines()
            self.assertEqual(diff_lines[:-1], diff.splitlines()[:24])
            self.assertEqual(diff_lines[-1], "... (8 more lines truncated; run git diff --stat for full list)")
            self.assertEqual(workspace["worktrees"], worktrees[:10] + [{"truncated_count": 2}])
            for listing, count, marker in (
                (snapshot["artifact_dirs"][0]["artifacts"], 13, {"truncated_count": 2}),
                (snapshot["conversation_artifacts"], 16, "... (1 more conversation artifacts truncated)"),
            ):
                self.assertEqual((len(listing), listing[-1]), (count, marker))

    def test_validate_and_create_reject_invalid_packets(self):
        valid = self.packet_text()
        maximum = (valid + "x" * (24576 - len(valid.encode("utf-8")))).encode("utf-8")
        self.packet.write_bytes(maximum)
        self.assertTrue(self.invoke("validate", "--packet", self.packet)["valid"])
        for case, content, message in (
            ("missing", self.packet_text(omit=8), "Missing packet section 8"),
            ("short section", self.packet_text(section2="Short"), "section 2 must have at least 10"),
            ("comment", valid + "\n<!-- fill this in -->", "unresolved HTML comments or placeholders"),
            ("placeholder", valid + "\n<TODO>", "unresolved HTML comments or placeholders"),
            ("too small", "x" * 399, "400–24576 bytes"),
            ("too large", valid.ljust(24577, "x"), "400–24576 bytes"),
            ("API key", valid + "\nAPI fixture sk-0123456789abcdef", "unredacted secret"),
            ("CSRF value", valid + "\nLiteral token " + MOCK_CSRF, "unredacted secret"),
            ("CSRF assignment", valid + "\nANTIGRAVITY_CSRF_TOKEN=another-fixture-token", "unredacted secret"),
        ):
            with self.subTest(case=case):
                self.assert_invalid(content, message)

    def test_validate_shell_smoke(self):
        # Run from the fixture directory and check the flags before delegating to the real Python.
        python = self.root / "python3"
        python.write_text(
            '#!/bin/sh\n[ "$1" = -I ] && [ "$2" = -B ] || exit 99\nexec "$HANDOFF_TEST_PYTHON" "$@"\n',
            encoding="utf-8",
        )
        python.chmod(0o700)
        extra_env = {
            "PATH": os.pathsep.join((str(self.root), self.environ.get("PATH", os.defpath))),
            "HANDOFF_TEST_PYTHON": sys.executable,
        }
        self.write_packet(self.packet_text())
        result = self.invoke("validate", "--packet", self.packet, shim=True, extra_env=extra_env)
        self.assertTrue(result["valid"])
        self.assertEqual(result["sections"], list(range(1, 9)))
        self.write_packet(self.packet_text(omit=8))
        result = self.invoke("validate", "--packet", self.packet, exit_code=2, shim=True, extra_env=extra_env)
        self.assertFalse(result["valid"])
        self.assertTrue(any("Missing packet section 8" in error for error in result["errors"]), result)

    def test_validate_ignores_slash_commands_in_path_sections(self):
        real_path = self.root / "sub dir" / "real.py"
        real_path.parent.mkdir()
        real_path.touch()
        self.packet.write_text(self.packet_text(
            section6=f"Use /handoff, `/impl`, or `/handoff --resume-mode auto`. Open `{real_path}:12-34`.",
            section7="See `/handoff --workspace /tmp/nonexistent`, `/review/`, "
                     f"`/handoff///`, and [cmd](/dag). Read [doc](<{real_path}#L10-L20>).",
        ), encoding="utf-8")

        result = self.invoke("validate", "--packet", self.packet)
        self.assertTrue(result["valid"], result)
        self.assertEqual(result["referenced_paths"], [str(real_path)])

    def test_packet_accepts_chinese_text_and_only_validates_local_concrete_paths(self):
        workspace = self.root / "codex workspace"
        workspace.mkdir()
        spaced = workspace / "real.py"
        spaced.touch()
        bare = self.root / "plain.py"
        bare.touch()
        content = self.packet_text(
            section3="中" * 6500,
            section6=f'查看{bare}:7，确认 "{spaced}" 和 `{spaced}:12-34`。',
            section7=f"参见 [artifact]({spaced.as_uri()}#L2-L3)。"
                     f"忽略 {self.root}/runs/{{a,b}}/state.json、{self.root}/run*/out、"
                     f"{self.root}/run?/out 和 {self.root}/<run>/out。"
                     "远程在 /mnt/cpfs/run/state.json、ulanqab:/shared/result 和 user@host:/shared/result。"
                     f"运行 `{self.root}/remote_dispatch.sh status --run-dir /tmp/not-local` 或 "
                     "`bash ./remote_dispatch.sh status --run-dir /tmp/not-local`。",
        )
        valid, errors, info = self.validate_packet(content)
        self.assertTrue(valid, errors)
        self.assertGreater(info["size_bytes"], 20000)
        self.assertLess(info["size_bytes"], 24576)
        self.assertEqual(info["referenced_paths"], sorted(map(str, (bare, spaced))))

    def test_packet_masks_fences_and_checks_workspace_relative_paths(self):
        src = self.workspace / "src"
        src.mkdir()
        target = src / "valid.py"
        target.touch()
        options = {"workspaces": [self.workspace]}
        draft = self.packet_text(
            section6="Use `src/valid.py:12` and [target](src/valid.py#L12).\n"
                     "```md\n## 6. Example heading\n## 9. Fenced snapshot\n`src/ignored.py`\n```",
            section7="~~~text\n[missing](src/ignored.py)\n~~~\n"
                     "See [docs](https://example.invalid/src/file.py), run `python src/tool.py`, "
                     "and keep `src/*.py` or `/compact` for later.",
        )
        valid, errors, info = self.validate_packet(draft, **options)
        self.assertTrue(valid, errors)
        self.assertEqual(info["referenced_paths"], [str(target)])
        valid, errors, _ = self.validate_packet(
            draft.replace("src/valid.py#L12", "src/missing.py") + "\n ## 9.\n", **options,
        )
        self.assertFalse(valid)
        self.assertTrue(any("section 9 is reserved" in error for error in errors), errors)
        self.assertTrue(any(str(src / "missing.py") in error for error in errors), errors)

    def test_short_csrf_literals_preserve_json_keys_and_explicit_headers_redact(self):
        for token in ("a", "ok"):
            env = {"ANTIGRAVITY_CSRF_TOKEN": token}
            with self.subTest(token=token):
                data = handoff._safe_data({
                    "fallback_prompt_path": "ok",
                    "header": f"x-antigravity-csrf-token: {token}",
                    "assignment": f"ANTIGRAVITY_CSRF_TOKEN={token}",
                }, env)
                self.assertEqual(data["fallback_prompt_path"], "ok")
                self.assertNotEqual(data["header"], f"x-antigravity-csrf-token: {token}")
                self.assertNotEqual(data["assignment"], f"ANTIGRAVITY_CSRF_TOKEN={token}")

    def test_secret_diagnostics_report_only_line_and_category_for_credentials(self):
        clean = self.packet_text()
        line = clean.count("\n") + 2
        for suffix, diagnostic, leaked, token in (
            ("Bearer fixture-token-123", "(token/credential pattern) [Bearer token]", "fixture-token-123", MOCK_CSRF),
            (MOCK_CSRF, "(CSRF token)", MOCK_CSRF, MOCK_CSRF),
            ("Authorization:\n  Basic YWJjZA==", "(token/credential pattern) [Authorization/API-Key header]",
             "YWJjZA==", MOCK_CSRF),
            ("fixture", None, None, "fixture"),
            ("fixture8", "(CSRF token)", "fixture8", "fixture8"),
        ):
            with self.subTest(diagnostic=diagnostic, token_length=len(token)):
                valid, errors, _ = self.validate_packet(
                    clean + "\n" + suffix, environ={**self.environ, "ANTIGRAVITY_CSRF_TOKEN": token},
                )
                self.assertIs(valid, diagnostic is None, errors)
                if diagnostic is None:
                    self.assertEqual(errors, [])
                else:
                    self.assertEqual(errors, [f"Packet contains an unredacted secret: line {line} {diagnostic}"])
                    self.assertNotIn(leaked, errors[0])

    def test_packet_secret_rules_and_safe_locations(self):
        from codex_orch.env import packet_secret_findings, redact_packet_secrets, redact_secrets

        identifier = "mask-observed-touch"
        clean = self.packet_text(section6=f"Keep the identifier `{identifier}` in the evidence.")
        draft = self.write_packet(clean)
        self.assertTrue(self.invoke("validate", "--packet", draft)["valid"])
        result = self.invoke("create", "--packet", draft, "--dry-run")
        packet = Path(result["packet_path"])
        self.assertEqual(packet.name, "handoff-hop-02.md")
        self.assertIn(f"`{identifier}`", packet.read_text(encoding="utf-8"))
        self.assertEqual(redact_packet_secrets(identifier), identifier)
        self.assertNotIn(identifier, redact_secrets(identifier))
        self.assertEqual(redact_secrets("xsk-Ab12Cd34Ef56"), "x[REDACTED]")

        line = clean.count("\n") + 2
        openai = "OpenAI-style key"
        cases = [
            ("sk-observed-touch", "sk-observed-touch", openai),
            ("foo_sk-Ab12Cd34Ef56", "sk-Ab12Cd34Ef56", openai),
            ("xsk-1234567890ab", "sk-1234567890ab", openai),
            ("ésk-observed-touch", "sk-observed-touch", openai),
            ("foo_sk-observed-touch", "sk-observed-touch", openai),
            ("Authorization: Basic abcdefghijk", "abcdefghijk", "Authorization/API-Key header"),
            ("X-API-Key: fixture-header-value", "fixture-header-value", "Authorization/API-Key header"),
            ("Bearer fixture-bearer-value", "fixture-bearer-value", "Bearer token"),
            ("https://fixture-user:fixture-password@example.invalid", "fixture-password", "URL credentials"),
            ("x-antigravity-csrf-token: fixture-assignment-value", "fixture-assignment-value", "CSRF token assignment"),
            ("ghp_fixtureGitHubValue", "ghp_fixtureGitHubValue", "GitHub token"),
            ("lin_api_fixtureLinearValue", "lin_api_fixtureLinearValue", "Linear API key"),
            ("AIza" + "a" * 20, "AIza" + "a" * 20, "Google API key"),
            ("mask-observed-xoxb-fixture", "xoxb-fixture", "Slack token"),
            ("AKIA" + "1" * 16, "AKIA" + "1" * 16, "AWS access key"),
            (MOCK_CSRF, MOCK_CSRF, None),
        ]
        for prefix in ("proj", "svcacct", "admin", "live", "test", "ant"):
            key = f"sk-{prefix}-abcdefghijkl"
            cases.append((f"x{key}", key, openai))
        cases.append(("foo_sk-proj-abcdefghijkl", "sk-proj-abcdefghijkl", openai))
        for index, (reference, secret, rule) in enumerate(cases):
            with self.subTest(case=index):
                draft = self.write_packet(clean + "\n" + reference)
                expected = f"line {line} (token/credential pattern) [{rule}]" if rule else f"line {line} (CSRF token)"
                for operation in ("validate", "create"):
                    response = self.invoke(operation, "--packet", draft, exit_code=2)
                    self.assertEqual(response["errors"], ["Packet contains an unredacted secret: " + expected])
                    self.assertNotIn(secret, json.dumps(response))
                if rule:
                    self.assertNotIn(secret, redact_packet_secrets(reference))
        overlap = "mask-observed-xoxb-fixture"
        self.assertEqual(packet_secret_findings(overlap), [(overlap.index("xoxb"), "Slack token")])
        self.assertEqual(redact_packet_secrets(overlap), "mask-observed-[REDACTED]")

    def test_bootstrap_prompt_includes_overview_inline_every_third_hop(self):
        for hop_index, expects_overview in ((2, False), (3, True), (4, False), (6, True)):
            with self.subTest(hop_index=hop_index):
                prompt = handoff.build_bootstrap_prompt(
                    packet_path=self.packet, manifest_path=self.root / "handoff-manifest.json",
                    prev_conversation_id=self.cid, prev_transcript_path=str(self.transcript),
                    chain_id=self.chain, hop_index=hop_index, max_hops=6, resume_mode="auto",
                )
                step, footer = prompt.splitlines()[-2:]
                self.assertTrue(step.startswith("3. auto"))
                self.assertEqual("《当前研究主线与里程碑状态速览》" in step, expects_overview)
                if expects_overview:
                    for fragment in ("<= 15 行", "新增术语人话说明", "复杂度自检"):
                        self.assertIn(fragment, step)
                self.assertEqual(json.loads(footer)["hop_index"], hop_index)

    def test_handoff_parses_flat_and_nested_conversation_metadata(self):
        attempt = "attempt:123456789abc"
        tags = [attempt, "chain:existing-chain", "hop:2"]
        for response in (
            {"conversationMetadata": {"conversationId": "next", "tags": tags}},
            {"conversationMetadata": {"conversationId": "next", "metadata": {"tags": tags}}},
        ):
            with self.subTest(response=response):
                conversation = handoff._conversation(response)
                self.assertEqual(handoff._chain_position(self.cid, conversation, {}), ("existing-chain", 2))
                with mock.patch.object(handoff, "_rpc", return_value={"conversations": [response]}):
                    self.assertEqual(handoff._reconcile_create(attempt, self.cid, self.environ), "next")

    def test_non_git_bootstrap_uses_workspace_verification_and_preserves_step_three(self):
        self.service()
        for mode in ("pause", "auto"):
            with self.subTest(mode=mode):
                result = self.create("--dry-run", "--workspace", self.workspace, "--resume-mode", mode,
                                     "--out-dir", self.root / mode)
                prompt = Path(result["fallback_prompt_path"]).read_text(encoding="utf-8")
                self.assertNotIn("git rev-parse HEAD", prompt)
                self.assertNotIn("git status --short", prompt)
                self.assertIn("\n2. 核对当前工作目录及第 9 节快照中记录的工作区路径。", prompt)
                self.assertIn(f"\n3. {mode}", prompt)

    def test_reference_ownership_and_declared_workspaces(self):
        missing = Path("/tmp") / f"{self.root.name}-missing" / "run.json"
        for reference in (str(missing), missing.as_uri()):
            with self.subTest(reference=reference):
                draft = self.write_packet(self.packet_text(section7=f"Artifact at {reference}"))
                result = self.invoke("validate", "--packet", draft, exit_code=2)
                error, = result["errors"]
                self.assertTrue(error.startswith(f"Referenced path does not exist: {missing}"))
                for hint in ("host:/path", "ARX3:/tmp/...", "`*/suffix`"):
                    self.assertIn(hint, error)
                self.assertEqual(len(error.splitlines()), 1)
        valid, errors, info = self.validate_packet(self.packet_text(
            section7=f"Remote artifact ARX3:{missing}. Suffix `*/plots/keyframes`.",
        ))
        self.assertTrue(valid, errors)
        self.assertEqual(info["referenced_paths"], [])

        child = self.workspace / "bundle"
        evidence = child / "plots" / "keyframes"
        evidence.mkdir(parents=True)
        content = self.packet_text(section6="Evidence is at `plots/keyframes`.")
        valid, errors, _ = self.validate_packet(content, workspaces=(self.workspace,))
        self.assertFalse(valid)
        error, = errors
        self.assertIn(f"Declared workspace roots checked: {self.workspace}", error)
        self.assertIn("--workspace <subdir>", error)
        qualified = content.replace("plots/keyframes", "bundle/plots/keyframes")
        for packet, roots in ((content, (self.workspace, child)), (qualified, (self.workspace,))):
            valid, errors, info = self.validate_packet(packet, workspaces=roots)
            self.assertTrue(valid, errors)
            self.assertEqual(info["referenced_paths"], [str(evidence)])

    def test_web_routes_are_ignored_but_local_and_explicit_paths_are_validated(self):
        text = self.packet_text(
            section7="Poll /api/v1/status and open `/plots/keyframes` or [the UI](/plots/keyframes).",
        )
        draft = self.write_packet(text)
        self.assertEqual(self.invoke("validate", "--packet", draft)["referenced_paths"], [])
        self.assertEqual(self.invoke("create", "--packet", draft, "--dry-run")["status"], "dry_run")

        missing = self.workspace / "plots" / "keyframes"
        uri = "file:///plots/" + self.root.name
        for reference in (str(missing), uri):
            with self.subTest(reference=reference):
                draft = self.write_packet(text.replace("Poll ", f"Read `{reference}`. Poll "))
                result = self.invoke("validate", "--packet", draft, "--workspace", self.workspace, exit_code=2)
                self.assertIn("Referenced path does not exist", result["errors"][0])
                self.invoke("create", "--packet", draft, "--workspace", self.workspace, "--dry-run", exit_code=2)

        mounted_workspace = Path("/mnt/cpfs/team/project")
        mounted_artifact = mounted_workspace / "missing.json"
        self.assertEqual(list(handoff._referenced_paths(
            f"`/plots/keyframes` and `{mounted_artifact}`", (mounted_workspace,),
        )), [mounted_artifact])

    def test_validate_and_create_reject_missing_path_references(self):
        self.environ["HOME"] = str(self.root)
        given_workspace = "/mnt/cpfs/codex-handoff-missing"
        for section, reference, expected, workspaces in (
            (6, f"`{self.root / 'missing.py'}`", self.root / "missing.py", ()),
            (7, f"[evidence]({self.root / 'missing.json'})", self.root / "missing.json", ()),
            (7, "`~/missing-fixture.py`", self.root / "missing-fixture.py", ()),
            (7, f"`{(self.root / 'missing fixture.py').as_uri()}`", self.root / "missing fixture.py", ()),
            (7, f"`{(Path('/') / self.root.name).as_uri()}`", Path("/") / self.root.name, ()),
            (7, f"`{self.root / 'missing-dir/file.py'}`", self.root / "missing-dir/file.py", ()),
            (6, f"`file://{given_workspace}`", given_workspace, ()),
            (6, f"`{given_workspace}/file.py`", f"{given_workspace}/file.py", (given_workspace,)),
            (6, f"`{self.root / 'codex-handoff-missing/file.py'}`", self.root / "codex-handoff-missing/file.py", ()),
        ):
            with self.subTest(section=section, reference=reference, workspaces=workspaces):
                self.assert_invalid(self.packet_text(**{f"section{section}": f"Open {reference} for evidence."}),
                                    f"Referenced path does not exist: {expected}", workspaces=workspaces)

    def test_validate_and_create_reject_git_conflicts(self):
        file = self.init_git()
        for issue in ("conflict markers", "unmerged index"):
            with self.subTest(issue=issue):
                if issue == "conflict markers":
                    file.write_text("<<<<<<< HEAD\nconflict\n", encoding="utf-8")
                    message = "Git conflict markers"
                else:
                    file.write_text("baseline\n", encoding="utf-8")
                    oid = self.git("rev-parse", "HEAD:tracked.txt")
                    self.git("update-index", "--force-remove", "tracked.txt")
                    index = "".join(f"100644 {oid} {stage}\ttracked.txt\n" for stage in (1, 2, 3))
                    self.git("update-index", "--index-info", input_data=index)
                    message = "Git index has unmerged entries"
                self.assert_invalid(self.packet_text(), message, workspaces=[self.workspace])

    def test_inspect_reports_telemetry_assessment_config_and_state(self):
        self.write_transcript(checkpoint(1), planner(154000, index=2, cache=16000))
        self.save_state(checkpoint_epoch=1, handed_off=False, fired_bands=["soft"], hop_index=2)
        value = self.invoke("inspect", extra_env={
            "CODEX_HANDOFF_MODE": " AuTo ", "CODEX_HANDOFF_MAX_HOPS": "7",
        })
        self.assertEqual(value["conversation_id"], self.cid)
        self.assert_fields(value["telemetry"], transcript_path=str(self.transcript), active_tokens=170000,
                           last_planner_step_index=2)
        self.assert_fields(value["assessment"], checkpoint_epoch=1, band="hard", context_limit=256000)
        self.assertEqual(value["config"], {"mode": "auto", "max_hops": 7})
        self.assertEqual(value["state"], {
            "checkpoint_epoch": 1, "handed_off": False, "fired_bands": ["soft"], "hop_index": 2,
        })

    def test_inspect_classifies_subagent_offline_without_writing_state(self):
        self.environ.pop("ANTIGRAVITY_CSRF_TOKEN")
        self.write_transcript(subagent_bootstrap(), planner(170000))
        value = self.invoke("inspect")
        self.assertIs(value["telemetry"]["is_subagent"], True)
        self.assertEqual(value["state"], {"is_root": False})
        self.assertFalse(self.state_dir.exists())

    def test_inspect_reports_tool_activity_and_effective_mode(self):
        self.write_transcript(planner(85000, calls=[
            tool_call("run_command", CommandLine=json.dumps("ssh host")),
            tool_call("manage_task", Action="status"),
            tool_call("read_file", Path="/workspace/input.txt"),
            tool_call("invoke_subagent", TypeName="Research"),
        ]))
        expected_activity = {
            "remote_cmd_count": 1, "remote_turn_streak": 1,
            "read_file_count": 1, "invoked_subagents": ["research"],
        }
        self.assertEqual(self.invoke("inspect")["effective_mode"], "propose")
        self.save_state(chain_handoff_mode="auto", fired_nudges=["remote_noise"])
        for override, effective_mode in (("", "auto"), ("invalid", "auto"), ("propose", "propose"), ("off", "off")):
            with self.subTest(override=override):
                value = self.invoke("inspect", extra_env={"CODEX_HANDOFF_MODE": override})
                self.assertEqual(value["effective_mode"], effective_mode)
                self.assertEqual(value["tool_activity"], expected_activity)
                self.assertEqual(value["state"], {
                    "chain_handoff_mode": "auto", "fired_nudges": ["remote_noise"],
                })

    def test_inspect_resolves_tags_without_writing_missing_state(self):
        expected_state = {
            "is_root": True, "chain_id": "abc", "hop_index": 2, "chain_handoff_mode": "auto",
        }
        calls = self.start_conversation_stub(tags=["codex-handoff", "chain:abc", "hop:2", "handoff-mode:auto"])
        for override, mode in (("", "auto"), ("propose", "propose")):
            with self.subTest(override=override):
                value = self.invoke("inspect", extra_env={"CODEX_HANDOFF_MODE": override})
                self.assertEqual(value["effective_mode"], mode)
                self.assertEqual(value["state"], expected_state)
                self.assertFalse(self.state_dir.exists())
        self.assertEqual([(path, body) for path, _, body in calls],
                         [(SERVICE + "GetConversation", {"conversationId": self.cid})] * 2)
        self.assert_rpc_headers(calls)

        self.save_state(hop_index=3, chain_handoff_mode="propose")
        value = self.invoke("inspect")
        self.assertEqual(value["effective_mode"], "propose")
        self.assertEqual(value["state"], {**expected_state, "hop_index": 3, "chain_handoff_mode": "propose"})
        self.assertEqual(self.state(), {"hop_index": 3, "chain_handoff_mode": "propose"})
        self.assertEqual(len(calls), 3)

        for is_root in (True, False):
            self.save_state(is_root=is_root)
            self.assertEqual(self.invoke("inspect")["state"], {"is_root": is_root})
        for invalid_env in ({"ANTIGRAVITY_LS_ADDRESS": ""}, {"ANTIGRAVITY_CSRF_TOKEN": ""}):
            self.save_state()
            self.assertEqual(self.invoke("inspect", extra_env=invalid_env)["state"], {})
        self.assertEqual(self.invoke("inspect", "--conversation-id", "../invalid")["state"], {})
        self.assertEqual(len(calls), 3)

    def test_normalizes_all_trailing_handoff_title_forms(self):
        for suffix in ("| [接力 #2]", "· (接力 #2)", "— [Hop 2]", "- (hOP 2)", "[Hop 1] — [接力 #2]"):
            with self.subTest(suffix=suffix):
                self.assertEqual(handoff.normalize_handoff_title("  实验  状态  " + suffix, 3), "实验 状态 [接力 #3]")
        self.assertEqual(handoff.normalize_handoff_title("[接力 #2]", 3), "Codex Orchestrator Session [接力 #3]")

    def test_legacy_metadata_fields_and_optional_ids(self):
        source = self.source(projectId="legacy-project", environmentId="legacy-environment",
                             rootConversationId=self.cid)
        for field in ("projectId", "environmentId", "rootConversationId"):
            del source["metadata"][field]
        calls = self.service(source)
        self.create()
        self.assertEqual(calls[1][2]["projectId"], "legacy-project")
        self.assertEqual(calls[1][2]["environmentId"], "legacy-environment")
        # Explicitly empty metadata takes precedence over populated legacy fields.
        source["metadata"].update(projectId="", environmentId="")
        calls.clear()
        self.create("--force", extra_env={"CODEX_HANDOFF_ARCHIVE_OLD": " yes "})
        self.assertNotIn("projectId", calls[1][2])
        self.assertNotIn("environmentId", calls[1][2])
        self.assertEqual(calls[3][2]["annotations"], {"tags": ["existing", "handoff-completed"], "archived": True})
        self.assertNotIn("archived", calls[3][2])
