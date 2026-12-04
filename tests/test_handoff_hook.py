"""Context guard hook and native hook entry point tests."""

import errno
import hashlib
import io
import json
import socket
from urllib.error import HTTPError, URLError
from unittest import mock

try:
    from ._handoff_support import (
        SERVICE, HandoffFixture, checkpoint, planner, subagent_bootstrap, telemetry, tool_call, tool_result,
    )
except ImportError:
    from _handoff_support import (
        SERVICE, HandoffFixture, checkpoint, planner, subagent_bootstrap, telemetry, tool_call, tool_result,
    )


class HookTests(HandoffFixture):
    def noise_plan(self, tokens=80000, *, remote=0, reads=0, subagent=None):
        calls = [tool_call("run_command", CommandLine=json.dumps("ssh host")) for _ in range(remote)]
        calls.extend(tool_call("read_file", Path=f"/workspace/item-{index}") for index in range(reads))
        if subagent:
            calls.append(tool_call("invoke_subagent", TypeName=json.dumps(subagent)))
        return planner(tokens, calls=calls)

    def hook_with_transcript(self, *rows):
        self.write_transcript(*rows)
        return self.hook()

    def message(self, result, *, hook_metadata=False):
        self.assertEqual(len(result.get("injectSteps", [])), 1, result)
        message = result["injectSteps"][0]["systemMessage"]
        if not hook_metadata:
            self.assertNotIn("metadata", message)
        return message

    def assert_band(self, result, band):
        message = self.message(result)["systemMessage"]
        self.assertTrue(message.startswith(f"[codex-context-handoff:{band}] 上下文 "), message)
        self.assertIn(" tokens（", message)
        return message

    def assert_nudge(self, result, nudge, *fragments):
        message = self.message(result)["systemMessage"]
        self.assertTrue(message.startswith(f"[codex-context-handoff:{nudge}] "), message)
        for fragment in fragments:
            self.assertIn(fragment, message)

    def assert_suppressed(self, *absent_keys, event="PreInvocation", **fields):
        self.assertEqual(self.hook(event, **fields), {})
        self.assertEqual(self.state().keys() & set(absent_keys), set())

    def assert_hop_limit_notice(self, band, *fragments):
        message = self.message(self.hook())["systemMessage"]
        self.assertTrue(message.startswith(f"[codex-context-handoff:{band}] 上下文 "), message)
        self.assertNotIn("handoff.sh create", message)
        self.assertNotIn("`/handoff`", message)
        for fragment in ("已达接力跳数上限", "/compact", *fragments):
            self.assertIn(fragment, message)

    def test_compliant_read_slices_suppress_both_nudges_until_cumulative_threshold(self):
        def slices(count, distinct, length=50):
            return [tool_call("view_file", file_path=f"/project/file-{index % distinct}", limit=length)
                    for index in range(count)]

        self.assertEqual(self.hook_with_transcript(planner(80000, calls=slices(6, 6))), {})
        self.write_transcript(planner(80000, calls=slices(16, 6)))
        self.save_state(checkpoint_epoch=0, fired_nudges=["read_noise"], read_noise_l1_reads=8)
        self.assertEqual(self.hook(), {})
        for calls in (slices(8, 8), slices(8, 1, 200)):
            self.save_state()
            self.write_transcript(planner(80000, calls=calls))
            message = self.message(self.hook())["systemMessage"]
            self.assertIn("read_noise]", message)
            self.assertIn("累计和跨文件", message)
            self.assertNotIn("整文件 read_file", message)

    def test_ls_rpc_backoff_is_address_scoped_and_cleared_on_success(self):
        self.write_transcript(planner(100))
        for failure in (HTTPError("http://127.0.0.1:1", 403, "Forbidden", {}, None),
                        URLError(ConnectionRefusedError(errno.ECONNREFUSED, "fixture")),
                        TimeoutError("fixture timeout"), PermissionError(errno.EPERM, "fixture")):
            with self.subTest(failure=type(failure).__name__):
                self.save_state()
                self.environ["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:1"
                with mock.patch("codex_orch.context_hook.build_opener") as opener, \
                        mock.patch("codex_orch.context_hook.time.time", return_value=1000) as clock:
                    rpc = opener.return_value.open
                    rpc.side_effect = [failure, failure, io.BytesIO(b'{"conversationMetadata":{"id":"fixture"}}')]
                    self.assertEqual(self.hook(), {})
                    self.assertEqual(self.state()["ls_rpc_unavailable_until"], 1300)
                    self.assertEqual(self.state()["ls_rpc_unavailable_address"], "http://127.0.0.1:1")
                    self.environ["ANTIGRAVITY_LS_ADDRESS"] = "http://127.0.0.1:1/prefix"
                    self.assertEqual(self.hook(), {})
                    self.assertEqual(rpc.call_count, 1)
                    clock.return_value = 1300
                    self.assertEqual(self.hook(), {})
                    self.assertEqual(rpc.call_count, 2)
                    self.assertEqual(self.state()["ls_rpc_unavailable_until"], 1600)
                    self.environ["ANTIGRAVITY_LS_ADDRESS"] = "https://127.0.0.1:2"
                    self.assertEqual(self.hook(), {})
                    self.assertEqual(rpc.call_count, 3)
                    state = self.state()
                    self.assertTrue(state["is_root"])
                    self.assertNotIn("ls_rpc_unavailable_until", state)
                    self.assertNotIn("ls_rpc_unavailable_address", state)

    def test_ls_rpc_redirect_and_malformed_json_retry_without_backoff(self):
        self.write_transcript(planner(100))
        self.environ["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:1"
        with mock.patch("codex_orch.context_hook.build_opener") as opener:
            rpc = opener.return_value.open
            rpc.side_effect = [HTTPError("http://127.0.0.1:1", 302, "Redirect", {}, None),
                               io.BytesIO(b"malformed"), io.BytesIO(b'{"conversationId":"fixture"}')]
            for _ in range(2):
                self.assert_suppressed("ls_rpc_unavailable_until")
            self.assertEqual(self.hook(), {})
            self.assertEqual(rpc.call_count, 3)
            self.assertTrue(self.state()["is_root"])

    def test_remote_noise_thresholds_rearm_after_checkpoint_and_skip_remote_runner(self):
        single = self.noise_plan(remote=1)
        four = self.noise_plan(remote=4)
        delegated = self.noise_plan(remote=4, subagent="Remote-Runner")
        for case, before, after, fragments in (
            ("count", (self.noise_plan(remote=3),), (four,), ("4 次", "1 个", "remote-runner", 'Model="flash"')),
            ("streak", (), (checkpoint(2), single, single, planner(80000), single), ("3 次", "3 个")),
            ("delegated", (delegated,), (delegated, checkpoint(2), four), ("remote-runner",)),
        ):
            with self.subTest(case=case):
                if case == "delegated":
                    self.save_state()
                if before:
                    self.assertEqual(self.hook_with_transcript(*before), {})
                self.assert_nudge(self.hook_with_transcript(*after), "remote_noise", *fragments)
                self.assertEqual(self.hook(), {})
                self.assertEqual(self.state()["fired_nudges"], ["remote_noise"])
                self.assertEqual(self.state()["checkpoint_epoch"], int(case != "count"))

    def test_read_noise_requires_both_thresholds_and_skips_existing_research(self):
        for plan in (self.noise_plan(30719, reads=8), self.noise_plan(reads=7),
                     self.noise_plan(reads=8, subagent="Research")):
            self.assertEqual(self.hook_with_transcript(plan), {})
        self.write_transcript(self.noise_plan(reads=8, subagent="Research"),
                              checkpoint(2), self.noise_plan(reads=8))
        self.assert_nudge(self.hook(), "read_noise", "8 次", "80,000 tokens", "research",
                          "8 次未限定范围", "请停止继续整文件 read_file", "StartLine/EndLine")
        self.assertEqual(self.hook(), {})
        self.assertEqual(self.state()["fired_nudges"], ["read_noise"])

    def test_read_noise_routes_bounded_research(self):
        for nudge, reads in (("read_noise", 8), ("read_noise_l2", 16)):
            result = self.hook_with_transcript(self.noise_plan(40000, reads=reads))
            self.assertEqual(list(result), ["injectSteps"])
            self.assert_nudge(
                result, nudge, "定向 rg", 'invoke_subagent(TypeName="research", Model="flash")',
                "目标文件或符号", "<= 6", "<= 200", "<= 8", "path:line", "未解决的问题",
                'Model="inherit"', "跨模块架构或状态流审计", "范围和停止条件",
            )

    def test_read_noise_model_relative_floor(self):
        for epoch, (model, floor) in enumerate(
            (("gpt-oss-120b", 9600), ("gemini-3-1-pro-high", 15360))
        ):
            with self.subTest(model=model):
                prefix = [checkpoint(index) for index in range(epoch)]
                for tokens in (floor - 1, floor):
                    row = self.noise_plan(tokens, reads=8)
                    row["model"] = model
                    self.write_transcript(*prefix, row)
                    result = self.hook(modelName=model)
                    if tokens == floor:
                        self.assert_nudge(result, "read_noise", f"{floor:,} tokens")
                    else:
                        self.assertEqual(result, {})

    def test_read_noise_spike_requires_previous_counted_read(self):
        denied = (
            planner(1000, index=10, calls=[tool_call("read_file", Path="/workspace/data.txt", StartLine=1, EndLine=500)]),
            tool_result("ERROR", index=11, error="tool call denied by pre-tool hook: codex-read-guard"),
            planner(31000, index=12),
        )
        for case, rows in (
            ("no read", (planner(1000), planner(26000))),
            ("below spike", (self.noise_plan(1000, reads=1), planner(25999))),
            ("denied", denied),
        ):
            with self.subTest(case=case):
                self.assertEqual(self.hook_with_transcript(*rows), {})
                if case == "denied":
                    read = self.read_telemetry()
                    self.assertEqual((read.read_file_count, read.reads_since_last_research, read.read_file_est_bytes,
                                      read.last_turn_delta_tokens, read.last_turn_had_read_file),
                                     (0, 0, 0, 30000, False))
        self.assert_nudge(self.hook_with_transcript(self.noise_plan(1000, reads=1), planner(26000)),
                          "read_noise", "单步激增 +25,000 tokens", "1 次")

    def test_read_noise_l2_rearms_and_reports_effective_soft_budget(self):
        for case, tokens, prefix, budget, counts in (
            ("ignored L1", 40000, (), "115,200 tokens soft budget", ("16 次", "40,000 tokens", "rg/python3")),
            ("research drift", 40000, (self.noise_plan(40000, reads=20, subagent="Research"),
                                      self.noise_plan(40000, reads=11, subagent="RESEARCH")),
             "180,500 tokens soft budget", ("47 次", "16 次", "40,000 tokens")),
            ("bundled cap", 160000, (), "290K soft budget", ("16 次",)),
        ):
            with self.subTest(case=case), mock.patch.object(
                telemetry, "resolve_model_context_limit", wraps=telemetry.resolve_model_context_limit,
            ) as limit:
                self.save_state()
                if case == "bundled cap":
                    limit.return_value = 1_000_000
                if prefix:
                    self.environ["CODEX_HANDOFF_SOFT_TOKENS"] = "180500"
                    below_threshold = ((tokens, 15), (30719, 16))
                else:
                    self.environ.pop("CODEX_HANDOFF_SOFT_TOKENS", None)
                    self.assert_nudge(self.hook_with_transcript(self.noise_plan(tokens, reads=8)), "read_noise", "8 次")
                    self.assertEqual(self.state()["read_noise_l1_reads"], 8)
                    below_threshold = ((tokens, 15),)
                for previous_tokens, reads in below_threshold:
                    self.assertEqual(self.hook_with_transcript(*prefix, self.noise_plan(previous_tokens, reads=reads)), {})
                self.assert_nudge(self.hook_with_transcript(*prefix, self.noise_plan(tokens, reads=16)),
                                  "read_noise_l2", *counts, budget)
                if prefix:
                    self.assertEqual(self.state()["fired_nudges"], ["read_noise_l2"])
                self.assertEqual(self.hook(), {})
                self.assertEqual(self.hook_with_transcript(checkpoint(2), planner(tokens)), {})
                self.assertNotIn("read_noise_l1_reads", self.state())
                self.assertEqual(self.state()["fired_nudges"], [])
                self.assert_nudge(self.hook_with_transcript(checkpoint(2), self.noise_plan(tokens, reads=8)), "read_noise", "8 次")

    def test_vertical_then_remote_then_read_each_inject_once(self):
        self.assert_band(self.hook_with_transcript(self.noise_plan(120000, remote=4, reads=12)), "soft")
        self.assert_nudge(self.hook(), "remote_noise", "remote-runner")
        self.assert_nudge(self.hook(), "read_noise", "research")
        self.assertEqual(self.hook(), {})

    def test_noise_controls_are_independent_and_opt_outs_are_not_recorded(self):
        self.write_transcript(self.noise_plan(170000, remote=4))
        self.environ["CODEX_NOISE_NUDGE"] = "off"
        self.assert_band(self.hook(), "hard")
        self.assertEqual(self.hook(), {})
        self.environ["CODEX_HANDOFF_MODE"] = "off"
        self.save_state()
        self.assertEqual(self.hook(), {})
        self.assertEqual(self.state(), {})

        self.environ["CODEX_NOISE_NUDGE"] = "on"
        for prompt in ("不用子代理", "别用子代理", "不要子代理", "主循环直跑", "关闭降噪提醒",
                       "skip noise nudge", "NO NOISE NUDGE", "disable noise nudge", "no subagent",
                       "  /Compact", "/handoff"):
            with self.subTest(prompt=prompt):
                self.assert_suppressed("fired_nudges", lastUserInput=prompt)
        self.assert_nudge(self.hook(), "remote_noise", "remote-runner")
        self.assertNotIn("fired_bands", self.state())
        self.assertEqual(self.hook(), {})
        self.assert_nudge(self.hook_with_transcript(checkpoint(2), self.noise_plan(170000, remote=4)),
                          "remote_noise", "remote-runner")

        self.environ.pop("CODEX_HANDOFF_MODE")
        self.save_state()
        self.assert_band(self.hook(lastUserInput="no subagent"), "hard")
        self.assertEqual(self.hook(lastUserInput="no subagent"), {})
        self.assert_nudge(self.hook(lastUserInput="skip handoff"), "remote_noise", "remote-runner")

    def test_preinvocation_fires_soft_then_hard_once_and_resets_after_checkpoint(self):
        soft = planner(120000)
        hard = planner(170000, index=2)
        self.write_transcript(soft)
        message = self.assert_band(self.hook(), "soft")
        self.assertIn("上下文 120,000 / 256,000 tokens", message)
        self.assertIn("Context pressure is rising", message)
        next_turn = "继续第二步"
        self.assertEqual(self.hook(lastUserInput=next_turn), {})
        self.assertEqual(self.state()["last_seen_user_hash"], telemetry.hash_user_input(next_turn))
        self.assert_band(self.hook_with_transcript(soft, hard), "hard")
        self.assertEqual(self.hook(), {})
        self.assertEqual(self.state()["fired_bands"], ["soft", "hard"])
        self.assertEqual(self.hook_with_transcript(soft, hard, checkpoint(3)), {})
        self.assertEqual(self.state()["checkpoint_epoch"], 1)
        self.assertEqual(self.state()["fired_bands"], [])
        self.assert_band(self.hook_with_transcript(soft, hard, checkpoint(3), planner(120000, index=4)), "soft")

    def test_soft_notice_respects_mode_epoch_and_hop_limit(self):
        soft = planner(120000)
        for mode in ("auto", "propose", "off"):
            with self.subTest(mode=mode):
                self.environ["CODEX_HANDOFF_MODE"] = mode
                self.save_state(is_root=True)
                result = self.hook_with_transcript(soft)
                if mode == "off":
                    self.assertEqual(result, {})
                    self.assertEqual(self.state().get("fired_bands", []), [])
                    continue
                message = self.assert_band(result, "soft")
                if mode == "auto":
                    self.assertIn("keep file reads and tool output focused", message)
                    self.assertNotIn("/handoff", message)
                    self.assertNotIn("receipts", message)
                else:
                    for fragment in (">= 10 turns or a new phase", "next safe completed milestone",
                                     "proactively offer `/handoff` or `/compact`"):
                        self.assertIn(fragment, message)
                self.assertEqual(self.hook(), {})
                self.assert_band(self.hook_with_transcript(soft, checkpoint(2), planner(120000, index=3)), "soft")

        self.environ["CODEX_HANDOFF_MODE"] = "auto"
        self.save_state(is_root=True, hop_index=12)
        self.write_transcript(soft)
        self.assert_hop_limit_notice("soft", "max_hops", "/compact")
        self.assertEqual(self.hook(), {})

        self.save_state(is_root=True)
        hard = planner(170000)
        self.assert_band(self.hook_with_transcript(hard), "hard")
        self.assertEqual(self.state()["fired_bands"], ["soft", "hard"])
        self.assertEqual(self.hook(), {})
        self.assertEqual(self.hook_with_transcript(hard, planner(120000, index=2)), {})

    def test_preinvocation_respects_hop_limit_and_keeps_pressure_urgency(self):
        with self.subTest(scenario="pressure urgency"):
            calls = self.start_conversation_stub(tags=["codex-handoff", "chain:abc", "hop:12", "handoff-mode:auto"])
            for inherited in (False, True):
                self.environ["CODEX_HANDOFF_MODE"] = "" if inherited else "auto"
                for band, tokens, urgency in (
                    ("hard", 170000, "Pause at a safe point."),
                    ("emergency", 210000, "Avoid starting additional work."),
                ):
                    with self.subTest(inherited=inherited, band=band):
                        if inherited:
                            self.save_state()
                        else:
                            self.save_state(is_root=True, hop_index=12)
                        self.write_transcript(planner(tokens))
                        self.assert_hop_limit_notice(band, urgency, "--max-hops")
                        self.assertEqual(self.state()["hop_index"], 12)
                        if inherited:
                            self.assertEqual(self.state()["chain_handoff_mode"], "auto")
            self.assert_rpc_methods(calls, "GetConversation", "GetConversation")
        with self.subTest(scenario="soft pressure and fatigue"):
            self.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
            self.environ["CODEX_HANDOFF_MODE"] = "auto"
            self.save_state(hop_index=12)
            self.write_transcript(planner(120000))
            self.assert_hop_limit_notice("soft", "已达接力跳数上限，可用 /compact 压缩")
            self.write_transcript(planner(120000), checkpoint(2), checkpoint(3))
            self.assert_hop_limit_notice("checkpoint_fatigue", "已多次压缩", "Ask the user", "--max-hops")
        with self.subTest(scenario="below maximum"):
            self.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
            self.environ["CODEX_HANDOFF_MODE"] = "auto"
            self.save_state(hop_index=11)
            self.write_transcript(planner(170000))
            self.assertIn("handoff.sh create --packet <packet> --resume-mode auto",
                          self.assert_band(self.hook(), "hard"))

    def test_checkpoint_fatigue_fires_once(self):
        self.write_transcript(planner(200000), checkpoint(2), checkpoint(3))
        self.assertIn("已多次压缩", self.assert_band(self.hook(), "checkpoint_fatigue"))
        self.assertEqual(self.hook(lastUserInput="继续实验"), {})

    def test_auto_soft_band_with_checkpoint_fatigue_directs_handoff(self):
        self.environ["CODEX_HANDOFF_MODE"] = "auto"
        self.write_transcript(planner(120000), checkpoint(2), checkpoint(3), planner(120000, index=4))
        message = self.assert_band(self.hook(), "checkpoint_fatigue")
        self.assertIn("handoff.sh create --packet <packet> --resume-mode auto", message)
        self.assertEqual(self.hook(), {})

    def test_hook_metadata_opt_in_envelopes(self):
        status = "上下文 120,000 / 256,000 tokens（46.9%），可用 /handoff 接力或 /compact 压缩。"
        for value, kind, row, metadata in (
            *((value, "soft", planner(120000), {"band": "soft", "user_markdown": status})
              for value in ("1", "true", " YeS ")),
            ("true", "remote_noise", self.noise_plan(remote=4), {"nudge": "remote_noise"}),
            ("true", "post_handoff", planner(120000), {}),
        ):
            with self.subTest(value=value, kind=kind):
                self.environ["CODEX_HANDOFF_HOOK_METADATA"] = value
                self.write_transcript(row)
                self.save_state(**({
                    "handed_off": True, "handed_off_epoch": 0, "handed_off_turn_input": "继续当前任务",
                    "handed_off_to": "successor-1",
                } if kind == "post_handoff" else {}))
                message = self.message(self.hook(), hook_metadata=True)
                prefix = f"[codex-context-handoff:{kind}] "
                self.assertTrue(message["systemMessage"].startswith(prefix + (status + " " if kind == "soft" else "")))
                if kind == "remote_noise":
                    metadata["user_markdown"] = message["systemMessage"].split("] ", 1)[1]
                self.assertEqual(message["metadata"], {"source": "codex-context-handoff", **metadata})

    def test_commands_opt_outs_and_off_suppress_context_notices(self):
        self.write_transcript(planner(170000))
        for prompt in ("  /compact", "/HANDOFF", "本轮不要接力", "please skip handoff", "don't use it, no handoff"):
            with self.subTest(prompt=prompt):
                self.assert_suppressed("fired_bands", lastUserInput=prompt)
                self.assertEqual(self.state()["last_seen_user_hash"], telemetry.hash_user_input(prompt))
        self.environ["CODEX_HANDOFF_MODE"] = " OfF "
        self.assertEqual(self.hook(), {})
        self.environ["CODEX_HANDOFF_MODE"] = "propose"
        self.assert_band(self.hook(), "hard")

    def test_subagent_transcript_suppresses_notices_offline(self):
        self.environ.pop("ANTIGRAVITY_CSRF_TOKEN")
        self.environ["CODEX_HANDOFF_MODE"] = "auto"
        cases = (
            ("read_noise", "PreInvocation", self.noise_plan(reads=12)),
            ("remote_noise", "PreInvocation", self.noise_plan(remote=4)),
            ("hard", "PreInvocation", planner(170000)),
            ("fatigue", "PreInvocation", planner(100)),
            ("auto_handoff", "Stop", planner(170000)),
        )
        for notice, event, work in cases:
            with self.subTest(notice=notice):
                self.save_state()
                checkpoints = (checkpoint(1), checkpoint(2)) if notice == "fatigue" else ()
                self.write_transcript(subagent_bootstrap(), *checkpoints, work)
                self.assert_suppressed("fired_nudges", "last_seen_user_hash", "fired_bands",
                                       "fatigue_fired", "stop_nudged_epoch", event=event)
                self.assertIs(self.state()["is_root"], False)

    def test_subagent_transcript_repairs_stale_state_without_rpc(self):
        self.environ.update(ANTIGRAVITY_LS_ADDRESS="http://127.0.0.1:1", CODEX_HANDOFF_MODE="auto")
        self.save_state(hop_index=2, chain_handoff_mode="auto")
        self.write_transcript(subagent_bootstrap(), planner(170000))
        with mock.patch("codex_orch.context_hook._resolve_is_root") as lookup:
            self.assertEqual(self.hook("Stop"), {})
            self.assertEqual(self.hook(), {})
        lookup.assert_not_called()
        state = self.state()
        self.assertIs(state["is_root"], False)
        self.assertEqual((state["hop_index"], state["chain_handoff_mode"]), (2, "auto"))
        for key in ("fired_nudges", "last_seen_user_hash", "stop_nudged_epoch"):
            self.assertNotIn(key, state)

    def test_payload_classifies_children_offline_and_preserves_root_notices(self):
        self.environ.pop("ANTIGRAVITY_CSRF_TOKEN")
        self.write_transcript(planner(170000))
        child_fields = (
            ("parentConversationId", " parent "), ("parent_conversation_id", "parent"),
            ("rootConversationId", " root "), ("root_conversation_id", "root"),
            ("isSubagent", True), ("is_subagent", True),
        )
        root_fields = {
            "parentConversationId": " ", "parent_conversation_id": ["parent"],
            "rootConversationId": f" {self.cid} ", "root_conversation_id": 42,
            "isSubagent": "true", "is_subagent": 1, "metadata": [{"isSubagent": True}],
        }
        for fields, child in (
            *((fields, True) for key, value in child_fields for fields in ({key: value}, {"metadata": {key: value}})),
            (root_fields, False),
        ):
            with self.subTest(fields=fields):
                self.save_state()
                notice = self.hook(**fields)
                if child:
                    self.assertEqual(notice, {})
                    self.assertIs(self.state()["is_root"], False)
                else:
                    self.assert_band(notice, "hard")
                    self.assertNotIn("is_root", self.state())

    def test_child_is_skipped_and_cached_using_conversation_service(self):
        calls = self.start_conversation_stub(root="different-root")
        self.assertEqual(self.hook_with_transcript(self.noise_plan(170000, remote=10, reads=20)), {})
        self.assertNotIn("fired_nudges", self.state())
        self.assertIs(self.state()["is_root"], False)
        self.assertNotIn("last_seen_user_hash", self.state())
        self.assertEqual(self.hook(), {})
        self.assertEqual([(path, body) for path, _, body in calls],
                         [(SERVICE + "GetConversation", {"conversationId": self.cid})])
        self.assert_rpc_headers(calls)

    def test_live_rpc_failures_keep_notices_and_do_not_cache_root(self):
        self.write_transcript(planner(120000))
        with self.subTest(failure="unreachable"):
            self.environ["ANTIGRAVITY_LS_ADDRESS"] = "http://127.0.0.1:1"
            with mock.patch.object(socket, "create_connection",
                                   side_effect=PermissionError(errno.EPERM, "network disabled")):
                self.assert_band(self.hook(), "soft")
                self.assertNotIn("is_root", self.state())
            calls = self.start_conversation_stub(root="different-root")
            self.assertEqual(self.hook_with_transcript(planner(170000, index=2)), {})
            self.assertIs(self.state()["is_root"], False)
            self.assert_rpc_headers(calls)

        for status, response in ((200, ["unexpected JSON shape"]), (302, {"location": "/redirected"})):
            with self.subTest(status=status):
                self.save_state()
                self.write_transcript(planner(120000))
                calls = self.start_conversation_stub(status, body=response)
                self.assert_band(self.hook(), "soft")
                self.assertNotIn("is_root", self.state())
                self.assert_rpc_methods(calls, "GetConversation")
                self.assert_rpc_headers(calls)

    def test_hook_state_update_preserves_concurrent_handoff_commit(self):
        self.environ["CODEX_HANDOFF_MODE"] = "auto"
        self.write_transcript(planner(170000))

        def dispatch(_path, _body):
            telemetry.update_conversation_state(
                self.cid, lambda state: state.update(
                    handed_off=True, handed_off_epoch=0, handed_off_to="concurrent-successor",
                ), environ=self.environ,
            )
            return 200, {"id": self.cid, "metadata": {"rootConversationId": self.cid}}

        self.start_service(dispatch)
        self.assertEqual(self.hook("Stop"), {})
        state = self.state()
        self.assertIs(state["is_root"], True)
        self.assertIs(state["handed_off"], True)
        self.assertEqual(state["handed_off_epoch"], 0)
        self.assertEqual(state["handed_off_to"], "concurrent-successor")
        self.assertNotIn("stop_nudged_epoch", state)

    def test_hook_never_persists_raw_user_input_plaintext(self):
        self.write_transcript(planner(120000))
        prompt = "use key sk-secretpromptvalue123456"
        self.save_state(last_seen_user_input="legacy-user-secret", handed_off_turn_input="legacy-turn-secret")
        self.assert_band(self.hook(lastUserInput=prompt), "soft")
        path = self.state_path()
        persisted = path.read_text(encoding="utf-8")
        for raw in ("sk-secretpromptvalue123456", "last_seen_user_input", "handed_off_turn_input",
                    "legacy-user-secret", "legacy-turn-secret"):
            self.assertNotIn(raw, persisted)
        self.assertEqual(json.loads(persisted)["last_seen_user_hash"],
                         hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:24])

    def test_same_turn_hand_off_reminder_fires_once_then_new_prompt_clears_reminder(self):
        turn = "执行这一轮"
        self.write_transcript(planner(170000))
        self.assert_band(self.hook(lastUserInput=turn), "hard")
        self.save_state(**dict(self.state(), handed_off=True, handed_off_epoch=0,
                               handed_off_turn_input=turn, handed_off_to="successor-1"))
        reminder = self.message(self.hook(lastUserInput=turn))
        self.assertIn("Handoff to successor-1 already succeeded", reminder["systemMessage"])
        self.assertIn("Do not invoke any more mutating tools", reminder["systemMessage"])
        self.assertEqual(self.hook(lastUserInput=turn), {})
        self.assertIs(self.state()["handed_off"], True)
        next_turn = "现在启动下一项任务"
        self.assertEqual(self.hook(lastUserInput=next_turn), {})
        self.assertIs(self.state()["handed_off"], True)
        self.assertIs(self.state()["post_handoff_turn_active"], False)
        self.assertIs(self.state()["post_handoff_reminded"], False)
        self.assertEqual(self.state()["last_seen_user_hash"], telemetry.hash_user_input(next_turn))

    def test_native_hook_cli_fails_open_and_emits_readable_chinese(self):
        self.assertEqual(json.loads(self.native_hook('{"hookEventName":')), {})
        self.write_transcript(planner(120000))
        stdout = self.native_hook(json.dumps({
            "hookEventName": "PreInvocation", "conversationId": self.cid,
            "transcriptPath": str(self.transcript), "lastUserInput": "继续当前任务",
        }))
        self.assertIn("上下文", stdout)
        self.assert_band(json.loads(stdout), "soft")

    def test_compaction_preserves_same_turn_warning_and_rearms_verified_stop(self):
        self.environ["CODEX_HANDOFF_MODE"] = "auto"
        self.write_transcript(checkpoint(2), planner(170000, index=3))
        user = "same original turn"
        self.save_state(is_root=True, handed_off=True, handed_off_epoch=0, post_handoff_turn_active=True,
                        handed_off_turn_hash=telemetry.hash_user_input(user))
        self.assertIn("Handoff to successor already succeeded",
                      self.message(self.hook(lastUserInput=user))["systemMessage"])
        self.assertEqual(self.hook(lastUserInput=user), {})
        self.assertEqual(self.hook("Stop")["decision"], "continue")

    def test_stop_suppresses_pending_and_unverified_root_while_preinvocation_fails_open(self):
        self.environ.update(CODEX_HANDOFF_MODE="auto", ANTIGRAVITY_LS_ADDRESS="http://nonlocal.example")
        self.write_transcript(planner(170000))
        self.save_state(is_root=True, pending_handoff={"attempt_tag": "attempt:123456789abc"})
        self.assert_suppressed("stop_nudged_epoch", event="Stop")
        self.save_state()
        with mock.patch("codex_orch.context_hook.build_opener") as opener:
            self.assertEqual(self.hook("Stop"), {})
            self.assert_band(self.hook(), "hard")
            opener.assert_not_called()
        self.assertNotIn("is_root", self.state())
        self.assertNotIn("stop_nudged_epoch", self.state())

    def test_stop_nudges_once_per_epoch_with_no_last_user_input(self):
        self.write_transcript(planner(170000))
        self.assert_suppressed("stop_nudged_epoch", event="Stop")
        self.environ["CODEX_HANDOFF_MODE"] = " AuTo "
        self.save_state(is_root=True)
        result = self.hook("Stop")
        self.assertEqual(result["decision"], "continue")
        self.assertIn("handoff.sh create --packet", result["reason"])
        self.assertEqual(self.state()["stop_nudged_epoch"], 0)
        self.assertEqual(self.hook("Stop"), {})
        self.write_transcript(planner(170000), checkpoint(2), planner(170000, index=3))
        self.assertEqual(self.hook("Stop", lastUserInput=None)["decision"], "continue")
        self.assertEqual(self.state()["stop_nudged_epoch"], 1)

    def test_stop_inherits_auto_and_honors_explicit_overrides(self):
        self.write_transcript(planner(170000))
        with self.subTest(source="RPC tags"):
            calls = self.start_conversation_stub(tags=["codex-handoff", "chain:example", "hop:2", "handoff-mode:auto"])
            result = self.hook("Stop")
            self.assertEqual(result["decision"], "continue")
            self.assertIn("--resume-mode auto", result["reason"])
            self.assertEqual(self.state()["chain_handoff_mode"], "auto")
            self.assertEqual(self.hook("Stop"), {})
            self.assert_rpc_methods(calls, "GetConversation")
        for override, decision in (("", "continue"), ("invalid", "continue"), ("propose", None), ("off", None)):
            with self.subTest(source="state", override=override):
                self.save_state(chain_handoff_mode="auto", is_root=True)
                self.environ["CODEX_HANDOFF_MODE"] = override
                self.assertEqual(self.hook("Stop").get("decision"), decision)

    def test_successor_at_max_hops_syncs_hop_from_tags_and_skips_stop_continue(self):
        self.environ.update(CODEX_HANDOFF_MODE="auto", CODEX_HANDOFF_MAX_HOPS="5")
        self.write_transcript(planner(170000))
        calls = self.start_conversation_stub(tags=["codex-handoff", "chain:abc", "hop:5", "hop:0", "hop:invalid"])
        self.assertEqual(self.hook("Stop"), {})
        state = self.state()
        self.assertIs(state["is_root"], True)
        self.assertEqual(state["hop_index"], 5)
        self.assertEqual(state["chain_id"], "abc")
        self.assertNotIn("stop_nudged_epoch", state)
        self.assertEqual(self.hook("Stop"), {})
        self.assert_rpc_methods(calls, "GetConversation")

    def test_auto_stop_requires_idle_no_tool_call_pressure_and_available_hop(self):
        self.environ["CODEX_HANDOFF_MODE"] = "auto"
        self.write_transcript(planner(120000))
        self.assertEqual(self.hook("Stop"), {})
        self.write_transcript(planner(170000))
        for fields in ({"continuationActive": True}, {"fullyIdle": False}, {"terminationReason": "TOOL_CALL"},
                       {"lastUserInput": "本轮不用接力"}):
            with self.subTest(fields=fields):
                self.assert_suppressed("stop_nudged_epoch", event="Stop", **fields)
        for state in ({"handed_off": True}, {"hop_index": 12}, {"hop_index": 13}):
            with self.subTest(state=state):
                self.save_state(**state)
                self.assert_suppressed("stop_nudged_epoch", event="Stop")
        self.save_state(hop_index=4, handed_off=False, is_root=True)
        self.assertEqual(self.hook("Stop")["decision"], "continue")
