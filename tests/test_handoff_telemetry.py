"""Transcript telemetry, cursor recovery, and handoff configuration tests."""

import json
import os
from pathlib import Path
from unittest import mock

try:
    from ._handoff_support import (
        MOCK_CSRF, MODEL, HandoffFixture, checkpoint, planner, subagent_bootstrap, telemetry, tool_call, tool_result,
    )
except ImportError:
    from _handoff_support import (
        MOCK_CSRF, MODEL, HandoffFixture, checkpoint, planner, subagent_bootstrap, telemetry, tool_call, tool_result,
    )

from codex_orch.env import build_child_env, plugin_data_dir, redact_secrets
from codex_orch.host_adapter import is_safe_temp_or_config_path
from codex_orch.profiles import DEFAULT_CONTEXT_HANDOFF, load_profiles, resolve_context_handoff_config


class TelemetryTests(HandoffFixture):
    def setUp(self):
        super().setUp()
        self.config = resolve_context_handoff_config(load_profiles(), environ=self.environ)

    def assert_telemetry(self, telemetry_result, **expected):
        self.assertEqual({name: getattr(telemetry_result, name) for name in expected}, expected)

    def assessment(self):
        return telemetry.evaluate_context_band(self.read_telemetry(), self.config)

    def assert_state_directory(self, environ, expected):
        with mock.patch.object(telemetry, "ensure_private_dir", return_value=expected) as ensure:
            self.assertEqual(telemetry.handoff_state_dir(environ), expected)
            ensure.assert_called_once_with(expected)

    def test_denied_read_does_not_affect_successful_read_or_research(self):
        path = self.root / "data.txt"
        path.write_bytes(b"x" * 20481)
        calls = [
            tool_call("read_file", Path=str(path)),
            tool_call("read_file", Path=str(path), StartLine=1, EndLine=80),
            tool_call("invoke_subagent", TypeName="research"),
        ]
        self.write_transcript(
            planner(1000, index=10, calls=calls),
            tool_result("ERROR", index=11, error="tool call denied by pre-tool hook: codex-read-guard"),
            tool_result("DONE", index=12),
            tool_result("DONE", index=13),
            planner(6000, index=14),
        )
        result = self.read_telemetry()
        self.assert_telemetry(
            result,
            read_file_count=1, read_file_unbounded_count=0, read_file_duplicate_count=0, read_file_est_bytes=4800,
            reads_since_last_research=0, invoked_subagents=("research",), last_turn_had_read_file=True,
        )

    def test_read_results_match_and_flush_at_transcript_boundaries(self):
        bounded = tool_call("read_file", Path="/workspace/data.txt", StartLine=1, EndLine=2)
        unbounded = tool_call("read_file", Path="/workspace/data.txt")
        plugin_doc = tool_call("read_file", Path="/work/.gemini/config/plugins/example/rules/AGENTS.md")
        sequential = [bounded, tool_call("read_file", Path="/workspace/denied.txt")]
        indexed = planner(1000, index=10, calls=[unbounded])
        for case, rows, tail, expected in (
            ("interleaved EOF", (
                planner(1000, index=10, calls=[bounded, plugin_doc]),
                {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "step_index": 11, "status": "ERROR"},
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "ERROR"},
                tool_result("ERROR", index=11, source="SYSTEM_SDK"),
                tool_result("error", index=12), tool_result("ERROR", index=13),
            ), {}, dict(read_file_count=1, read_file_est_bytes=120, plugin_doc_read_count=0)),
            ("indexed before tail", (indexed, tool_result("ERROR", index=11), planner(3000, index=12)),
             {"tail_bytes": 1}, dict(read_file_count=0, last_turn_had_read_file=False)),
            ("planner and EOF", (planner(1000, calls=[bounded]), planner(3000, calls=[bounded])),
             {}, dict(read_file_count=2, read_file_duplicate_count=1, read_file_est_bytes=240,
                      reads_since_last_research=2, last_turn_had_read_file=True)),
            ("checkpoint", (indexed, tool_result("ERROR", index=11), checkpoint(12),
                            planner(1000, index=13, calls=[unbounded]), tool_result("RUNNING", index=14)),
             {}, dict(checkpoint_epoch=1, read_file_count=1, read_file_duplicate_count=0)),
        ):
            with self.subTest(case=case):
                self.write_transcript(*rows)
                self.assert_telemetry(self.read_telemetry(**tail), **expected)
        for index in (None, 10):
            with self.subTest(case="sequential", planner_index=index):
                row = planner(1000, index=index, calls=sequential)
                if index is None:
                    del row["stepIndex"]
                self.write_transcript(row, tool_result("DONE"), {"type": "SYSTEM_MESSAGE", "source": "SYSTEM"},
                                      tool_result("ERROR"))
                self.assert_telemetry(self.read_telemetry(tail_bytes=1), read_file_count=1,
                                      read_file_unbounded_count=0, read_file_est_bytes=120,
                                      reads_since_last_research=1)

    def test_fast_skip_keeps_unicode_escaped_early_rows(self):
        escaped_checkpoint = json.dumps(checkpoint(2)).replace("CHECKPOINT", r"\u0043HECKPOINT")
        escaped_planner = json.dumps(planner(1000, calls=[tool_call("read_file", Path="/fragment")]))
        escaped_planner = escaped_planner.replace("PLANNER_RESPONSE", r"\u0050LANNER_RESPONSE")
        self.write_transcript(planner(500, calls=[tool_call("read_file", Path="/old")]),
                              escaped_checkpoint, escaped_planner, planner(26000))
        self.assert_telemetry(self.read_telemetry(tail_bytes=1), checkpoint_epoch=1, read_file_count=1,
                              last_turn_had_read_file=True, last_turn_delta_tokens=25000)

    def test_read_and_view_file_hygiene_resets_per_checkpoint(self):
        data = self.root / "data.txt"
        data.write_bytes(b"x" * 100)
        reads = [
            tool_call("read_file", Path=str(data), StartLine=1),
            tool_call("read_file", file_path=str(data.parent) + "/./data.txt", start_line=2, end_line=4),
            tool_call("read_file", AbsolutePath=str(data), offset=1, limit=2),
            *(tool_call("read_file", path=path) for path in (
                "/work/.gemini/config/plugins/example/rules/AGENTS.md",
                "/work/.gemini/antigravity/builtin/skills/a/SKILL.md",
                "/work/codex-orchestrator/skills/a/references/example.md",
                "/work/handoff/packet.md", "/tmp/codex-orchestrator/draft.md",
            )),
            tool_call("invoke_subagent", TypeName="rEsEaRcH"), tool_call("read_file", path="/missing.txt"),
        ]
        read_rows = (planner(500, cache=500, calls=reads), planner(16000, cache=10000))
        view_calls = [
            tool_call("view_file", file_path="/project/a.txt", offset=10, limit=50),
            tool_call("view_file", AbsolutePath="/project/b.txt", StartLine=5, EndLine=205),
            tool_call("read_file", Path="/project/a.txt", EndLine=200),
        ]
        for case, rows, expected in (
            ("read", read_rows, dict(
                read_file_count=4, read_file_unbounded_count=2, read_file_duplicate_count=2, read_file_est_bytes=400,
                plugin_doc_read_count=3, last_turn_delta_tokens=25000, last_turn_had_read_file=True,
                reads_since_last_research=1,
            )),
            ("read after checkpoint", (*read_rows, checkpoint(3), planner(900, calls=reads[:1])), dict(
                read_file_count=1, read_file_unbounded_count=1, read_file_duplicate_count=0, read_file_est_bytes=100,
                plugin_doc_read_count=0, last_turn_delta_tokens=0, last_turn_had_read_file=False,
                reads_since_last_research=1, invoked_subagents=(),
            )),
            ("view", (planner(100, calls=view_calls), planner(200)), dict(
                read_file_count=3, read_file_duplicate_count=1, read_file_distinct_count=2,
                read_file_over_200_count=1, read_file_unbounded_count=0, last_turn_had_read_file=True,
            )),
            ("view after checkpoint", (planner(100, calls=[tool_call("view_file", Path="/project/a", limit=201)]),
                                       checkpoint(2), planner(200)),
             dict(read_file_distinct_count=0, read_file_over_200_count=0)),
        ):
            with self.subTest(case=case):
                self.write_transcript(*rows)
                self.assert_telemetry(self.read_telemetry(), **expected)

    def test_plugin_data_and_state_directory_resolution(self):
        home_data = self.root / ".gemini" / "antigravity"
        home_data.mkdir(parents=True)
        foreign = self.root / "plugin_data" / "agy-powertools"
        fallback = Path("/tmp/codex-orchestrator")
        override = self.root / "override"
        app_data = self.app / "plugin_data" / "codex-orchestrator"
        local_home = {"HOME": f" {self.root} ", "PLUGIN_DATA": f" {foreign} "}
        own = foreign.with_name("codex-orchestrator")
        for env, plugin, state in (
            ({}, fallback / "plugin-data", fallback / "handoff-state"),
            ({"PLUGIN_DATA": str(foreign)}, fallback / "plugin-data", fallback / "handoff-state"),
            (local_home, home_data / "plugin_data" / "codex-orchestrator", None),
            ({**local_home, "ANTIGRAVITY_APP_DATA_DIR": f" {self.app} "}, app_data, None),
            ({**local_home, "ANTIGRAVITY_APP_DATA_DIR": str(self.app), "PLUGIN_DATA": f" {own} "}, own, None),
            ({**local_home, "PLUGIN_DATA": str(foreign), "CODEX_ORCH_PLUGIN_DATA": f" {override} "}, override,
             override / "handoff_state"),
        ):
            with self.subTest(env=env), mock.patch.object(Path, "home", side_effect=AssertionError("Host home consulted")):
                self.assertEqual(plugin_data_dir(env), plugin)
                if state is not None:
                    self.assert_state_directory(env, state)
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}, clear=True):
            self.assert_state_directory({"PLUGIN_DATA": " ~/codex-orchestrator ",
                                         "ANTIGRAVITY_APP_DATA_DIR": str(self.app)},
                                        self.root / "codex-orchestrator" / "handoff_state")
            self.assert_state_directory({"PLUGIN_DATA": " ", "ANTIGRAVITY_APP_DATA_DIR": " ~/app "},
                                        app_data / "handoff_state")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(Path, "home", return_value=self.root):
            self.assertEqual(plugin_data_dir(), home_data / "plugin_data" / "codex-orchestrator")

    def test_telemetry_preserves_planner_tokens_behind_large_tool_output(self):
        response = planner(350000, model="gemini-4-hydrogen-high")
        tool_output = {"type": "GENERIC", "stepIndex": 2, "output": "x" * (512 * 1024)}
        self.write_transcript(response, tool_output)
        with mock.patch.object(telemetry, "_parse_transcript_row",
                               wraps=telemetry._parse_transcript_row) as decode:
            result = self.read_telemetry()
        self.assert_telemetry(result, active_tokens=350000, active_model=response["model"],
                              recent_models=(response["model"],), last_planner_step_index=1)
        self.assertEqual(telemetry.evaluate_context_band(result, self.config).band, "soft")
        self.assertEqual(decode.call_count, 1)

    def test_transcript_quality_and_malformed_inputs_fail_open(self):
        self.write_transcript(checkpoint(1))
        self.assertEqual(self.read_telemetry().telemetry_quality, "no_planner")
        self.write_transcript(planner(200), '{"type":"GENERIC"', planner(300))
        degraded = self.read_telemetry(tail_bytes=20)
        self.assert_telemetry(degraded, telemetry_quality="degraded", malformed_lines=1)
        self.assertTrue(degraded.degraded_reason)
        with mock.patch.object(telemetry.os, "fstat", side_effect=OSError("read failed")):
            unreadable = self.read_telemetry()
        self.assert_telemetry(unreadable, exists=True, telemetry_quality="degraded")
        self.assertTrue(unreadable.degraded_reason)
        self.transcript.write_bytes(
            b"bad json\n[]\n" + json.dumps(planner(1234)).encode() + b'\n{"type":"PLANNER'
        )
        self.assert_telemetry(self.read_telemetry(), exists=True, active_tokens=1234, malformed_lines=3)
        self.transcript.unlink()
        self.assert_telemetry(self.read_telemetry(), exists=False, telemetry_quality="missing",
                              active_tokens=0, malformed_lines=0)
        self.assertEqual(self.assessment().band, "ok")

    def test_errored_read_result_id_wins_over_step_index_and_arrival_order(self):
        self.write_transcript(
            planner(200, calls=[
                dict(tool_call("read_file", Path="/project/first.py"), id="first"),
                dict(tool_call("read_file", Path="/project/second.py"), toolCallId="second"),
            ]),
            tool_result("ERROR", index=2, tool_call_id="second"),
            tool_result("OK"),
        )
        result = self.read_telemetry()
        self.assertEqual(result.read_file_count, 1)
        self.assertEqual(result.telemetry_quality, "ok")
        # Supply different activity for each call so an index-first result is distinguishable.
        self.write_transcript(
            planner(200, calls=[
                dict(tool_call("run_command", CommandLine="ssh host"), call_id="remote"),
                dict(tool_call("read_file", Path="/project/read.py"), tool_call_id="read"),
            ]),
            tool_result("ERROR", index=2, id="read"),
        )
        result = self.read_telemetry()
        self.assertEqual((result.remote_cmd_count, result.read_file_count), (1, 0))

    def test_cursor_reuses_committed_history_and_rechecks_prefix_and_boundary(self):
        self.write_transcript(
            planner(100, model="old-model"),
            tool_result("OK", output="x" * 20000),
            planner(200, index=3, calls=[tool_call("read_file", Path="/project/a")]),
            planner(300, index=4, calls=[tool_call("read_file", Path="/project/b")]),
        )
        cursor = {}
        original = self.read_telemetry(cursor=cursor)
        self.assertEqual(original.read_file_count, 2)
        self.assertEqual(original.last_turn_delta_tokens, 100)
        self.assertGreater(cursor["offset"], 8192)
        self.assertTrue(self.transcript.read_bytes()[cursor["offset"] - 1:cursor["offset"]].endswith(b"\n"))
        with self.transcript.open("a") as stream:
            stream.write(json.dumps(tool_result("ERROR", index=5)) + "\n")
        with mock.patch.object(telemetry, "_parse_transcript_row",
                               wraps=telemetry._parse_transcript_row) as decode:
            continued = self.read_telemetry(cursor=cursor)
        self.assertEqual(decode.call_count, 2)
        self.assertEqual(continued, self.read_telemetry())
        self.assertEqual(continued.read_file_count, 1)

        inode = self.transcript.stat().st_ino
        text = self.transcript.read_text()
        self.transcript.write_text(text.replace("old-model", "new-model"))
        self.assertEqual(self.transcript.stat().st_ino, inode)
        result = self.read_telemetry(cursor=cursor)
        self.assertIn("new-model", result.recent_models)
        self.assertNotIn("old-model", result.recent_models)
        self.transcript.write_text(self.transcript.read_text().replace('"inputTokens": 200', '"inputTokens": 250'))
        result = self.read_telemetry(cursor=cursor)
        self.assertEqual(result.last_turn_delta_tokens, 50)

        saved_cursor = cursor.copy()
        prefix = self.transcript.read_bytes()[:cursor["offset"]]
        for replacement in (b"", b'{"type":"PLANNER_RESPONSE"'):
            with self.subTest(replacement=replacement):
                self.transcript.write_bytes(prefix + replacement)
                restored = self.read_telemetry(cursor=saved_cursor.copy())
                self.assertEqual(restored, self.read_telemetry())
                self.assertEqual(restored.active_tokens, 250)
        self.write_transcript(planner(600))
        self.assertEqual(self.read_telemetry(cursor=cursor).active_tokens, 600)

    def test_cursor_rebuilds_after_same_length_interior_edit(self):
        self.write_transcript(
            planner(100),
            tool_result("OK", output="x" * 40000),
            planner(200, index=3, model="old-model"),
            tool_result("OK", output="y" * 40000),
            planner(300, index=5),
        )
        cursor = {}
        original = self.read_telemetry(cursor=cursor)
        self.assertIn("old-model", original.recent_models)
        stat = self.transcript.stat()
        edit_offset = self.transcript.read_bytes().index(b"old-model")
        self.assertGreater(cursor["offset"], 65536)
        self.assertLess(4096, edit_offset)
        self.assertLess(edit_offset, cursor["offset"] - 4096)
        with self.transcript.open("r+b") as stream:
            stream.seek(edit_offset)
            stream.write(b"n")
        edited = self.transcript.stat()
        self.assertEqual((edited.st_ino, edited.st_size), (stat.st_ino, stat.st_size))
        rebuilt = self.read_telemetry(cursor=cursor)
        self.assertEqual(rebuilt, self.read_telemetry())
        self.assertIn("nld-model", rebuilt.recent_models)

    def test_partial_line_and_corrupt_cursor_do_not_change_conversation_state(self):
        self.save_state(is_root=True)
        self.write_transcript(planner(100), planner(200, index=2))
        partial_start = self.transcript.stat().st_size
        with self.transcript.open("a") as stream:
            stream.write(json.dumps(planner(300, index=3))[:-1])
        result = telemetry.read_conversation_telemetry(self.transcript, self.cid, environ=self.environ)
        self.assertEqual(result.telemetry_quality, "degraded")
        path = self.state_path().with_suffix(".json.cursor")
        self.assertLess(self.read_json(path)["offset"], partial_start)
        with self.transcript.open("a") as stream:
            stream.write("}\n")
        result = telemetry.read_conversation_telemetry(self.transcript, self.cid, environ=self.environ)
        self.assertEqual((result.telemetry_quality, result.active_tokens), ("ok", 300))
        path.write_text("{")
        self.assertEqual(telemetry.read_conversation_telemetry(
            self.transcript, self.cid, environ=self.environ,
        ), result)
        self.assertEqual(self.state(), {"is_root": True})

    def test_context_limits_and_threshold_boundaries(self):
        for model, limit, soft, hard, emergency in (
            ("gemini-4-hydrogen-high", 512000, 290000, 370000, 409600),
            (MODEL, 256000, 115200, 166400, 204800),
            ("claude-sonnet-4-6", 160000, 72000, 104000, 128000),
            ("gemini-3-1-pro-high", 128000, 57600, 83200, 102400),
            ("gpt-oss-120b", 80000, 36000, 52000, 64000),
            ("unrecognized-model", 160000, 72000, 104000, 128000),
        ):
            for tokens, band in ((soft - 1, "ok"), (soft, "soft"), (hard - 1, "soft"),
                                 (hard, "hard"), (emergency - 1, "hard"), (emergency, "emergency")):
                with self.subTest(model=model, tokens=tokens):
                    self.write_transcript(planner(tokens, model=model))
                    value = self.assessment()
                    self.assert_telemetry(value, context_limit=limit, soft_threshold=soft, hard_threshold=hard,
                                          emergency_threshold=emergency, band=band)

    def test_mixed_models_use_the_lower_context_limit_including_unknown_models(self):
        large = "gemini-4-hydrogen-high"
        for candidates, limit in (((large, MODEL), 256000), ((MODEL, large), 256000),
                                  (("", large, "unknown-new-model"), 160000)):
            with self.subTest(candidates=candidates):
                self.assertEqual(telemetry.resolve_model_context_limit(candidates, self.config), limit)
                if limit == 256000:
                    self.write_transcript(planner(120000, model=candidates[0]),
                                          planner(125000, model=candidates[1], index=2))
                    self.assert_telemetry(self.assessment(), recent_models=candidates, active_model=candidates[-1],
                                          context_limit=limit, band="soft")

    def test_checkpoint_resets_active_usage_and_tracks_new_planner(self):
        first = planner(170000, cache=1000, output=800)
        self.write_transcript(first, checkpoint(2))
        self.assert_telemetry(self.read_telemetry(), checkpoint_epoch=1, active_tokens=0, output_tokens=0,
                              recent_models=(), last_planner_step_index=None)
        self.assertFalse(self.assessment().checkpoint_fatigue)
        last = planner(23000, index=4, cache=3000, output=410, model="gpt-oss-120b")
        self.write_transcript(first, checkpoint(2), checkpoint(3), last)
        self.assert_telemetry(self.read_telemetry(), active_tokens=26000, input_tokens=23000,
                              cache_read_tokens=3000, output_tokens=410, checkpoint_count=2, checkpoint_epoch=2,
                              last_step_index=4, last_planner_step_index=4, recent_models=("gpt-oss-120b",))
        self.assertTrue(self.assessment().checkpoint_fatigue)

    def test_subagent_bootstrap_outside_tail_persists_across_compaction(self):
        work = planner(100, calls=[tool_call("run_command", command="ssh host"),
                                   tool_call("read_file", Path="/workspace/item")])
        rows = (" ", subagent_bootstrap(), {"type": "USER_INPUT", "content": "x" * 262144}, work)
        for epoch, work_count, suffix in ((0, 1, ()), (2, 0, (checkpoint(2), checkpoint(3), planner(100, index=4)))):
            with self.subTest(epoch=epoch):
                self.write_transcript(*rows, *suffix)
                value = self.read_telemetry()
                self.assertIs(value.is_subagent, True)
                self.assert_telemetry(value, checkpoint_epoch=epoch, remote_cmd_count=work_count,
                                      remote_turn_streak=work_count, read_file_count=work_count)

    def test_only_first_nonblank_row_can_mark_subagent(self):
        bootstrap = subagent_bootstrap()
        cases = (
            ({"type": "USER_INPUT", "step_index": 0}, dict(bootstrap, step_index=1)),
            (planner(100, index=0), bootstrap),
            ("bad json", bootstrap),
            (dict(bootstrap, content="[Message] timestamp=2026-01-01T00:00:00Z"),),
            (dict(bootstrap, step_index=1),),
            (dict(bootstrap, step_index=False),),
            (dict(bootstrap, source="USER"),),
        )
        for rows in cases:
            with self.subTest(rows=rows):
                self.write_transcript(*rows)
                self.assertIs(self.read_telemetry().is_subagent, False)

    def test_tool_activity_decodes_quoted_args_and_resets_on_checkpoint(self):
        commands = (
            "ssh host", "scp host:file .", "rsync file host:", "sbatch job.sh", "squeue",
            "kubectl exec workload -- date", "docker exec service date",
        )
        remote_turns = []
        for index, command in enumerate(commands):
            call = (tool_call("run_command", CommandLine=json.dumps(command)) if index % 2 == 0
                    else tool_call("run_command", command=command))
            remote_turns.append(planner(100, calls=[call]))
        remote_turns.extend((
            planner(100, calls=[tool_call("manage_task", Action=json.dumps(" STATUS "))]),
            planner(100, calls=[]), planner(100, calls=[None, "malformed"]), planner(100),
        ))

        excluded_commands = [
            tool_call("run_command", CommandLine=json.dumps(f'./{script} "ssh host"'))
            for script in ("run_codex.sh", "run_codex_parallel.sh", "handoff.sh")
        ]
        non_remote = planner(100, calls=[
            *excluded_commands,
            tool_call("manage_task", action="list"),
            tool_call("read_file", Path=json.dumps("/workspace/source.txt")),
            tool_call("read_file", path="/workspace/other.txt"),
            tool_call("read_file", AbsolutePath=json.dumps("/workspace/handoff/packet.md")),
            tool_call("read_file", Path=r"C:\workspace\handoff"),
            tool_call("read_file", Path="/tmp/codex-orchestrator/work/log"),
            tool_call("read_file", Path="/private/tmp/codex-orchestrator/work/log"),
            tool_call("invoke_subagent", TypeName=json.dumps(" Remote-Runner ")),
            tool_call("invoke_subagent", type_name="RESEARCH"),
            tool_call("invoke_subagent", typeName="remote-runner"),
        ])
        non_remote["toolCalls"] = non_remote.pop("tool_calls")
        for suffix, expected in (
            ((), dict(remote_cmd_count=7, remote_turn_streak=0)),
            ((non_remote,), dict(remote_cmd_count=7, remote_turn_streak=0, read_file_count=2,
                                 invoked_subagents=("remote-runner", "research"))),
            ((non_remote, remote_turns[0], checkpoint(2)),
             dict(remote_cmd_count=0, remote_turn_streak=0, read_file_count=0, invoked_subagents=())),
        ):
            with self.subTest(expected=expected):
                self.write_transcript(*remote_turns, *suffix)
                self.assert_telemetry(self.read_telemetry(), **expected)

    def test_remote_activity_uses_shell_command_position(self):
        for expected, commands in (
            (0, (
                "FOO=1 timeout 30 rsync -avz a b",
                "rsync --exclude host: a b", "rsync --chown user:group a b",
                "rsync -avf host: a b", "rsync -e rsh a b",
                "cat ~/.ssh/config", "rg ssh README.md",
                "kubectl get pods -l app=exec", "docker ps --filter name=exec",
                'bash /path/run_codex.sh implement --prompt "ssh host && scp file host:"',
                'zsh -x /path/run_codex_parallel.sh "ssh host"',
                'sh /path/handoff.sh create --packet "ssh"',
                'echo "cd /tmp && ssh host"',
                'echo "python3 pai_ctl.py status"',
                'python3 -c "print(1)" pai_ctl.py',
                "co status dispatch",
                "kubectl --namespace exec get pods",
                "docker --host exec ps", "docker -- exec ctr",
                'rg ssh "unterminated',
            )),
            (1, (
                "ossutil ls oss://bucket", "hz_dlc status job",
                "dlc get job", "srun hostname",
                "scancel 123",
                "python3 -B /tools/pai_ctl.py status job",
                "python3.9 /tools/pai_dlc_adapter.py",
                "timeout 10 /tools/remote_dispatch.sh ps",
                "/bin/bash /tools/remote_dispatch.sh overview",
                "codex-orch dispatch status --run example",
                "co dispatch ps",
                "rsync -avze 'ssh -p 2222' a b",
                "rsync --rsh=/usr/bin/ssh a b",
                "rsync a rsync://host/module", "rsync a user@host:/target",
                "kubectl -n training exec worker -- date",
                "kubectl --namespace=training --context prod exec -it pod -- bash",
                "docker -H tcp://host:2375 exec -it ctr bash",
                "cd /tmp && /usr/bin/ssh host date",
                "if command true; then time ! nohup ssh host; fi",
                "pwd\nenv -i -u LANG -C /tmp -S ignored FOO=1 sudo -u user BAR=2 scp a host:",
                "timeout --kill-after 1 -s TERM 30 nice -n 5 stdbuf -o L squeue",
                "nice -5 sbatch job.sh",
                "kubectl --request-timeout=10s --as exec exec pod -- date",
                'bash /path/run_codex.sh --prompt "ssh host"; ssh host',
                'cd /tmp && ssh host "unterminated',
            )),
        ):
            for command in commands:
                with self.subTest(command=command):
                    self.write_transcript(planner(100, calls=[tool_call("run_command", CommandLine=command)]))
                    activity = self.read_telemetry()
                    self.assertEqual((activity.remote_cmd_count, activity.remote_turn_streak),
                                     (expected, expected))

    def test_chain_mode_tags_accept_supported_modes_only(self):
        for mode in ("auto", "propose", "off", "foo"):
            with self.subTest(mode=mode):
                expected = {"chain_id": "chain-1", "hop_index": 2}
                if mode in ("auto", "propose"):
                    expected["chain_handoff_mode"] = mode
                self.assertEqual(telemetry.chain_position_from_tags([
                    "chain:chain-1", "hop:2", f"handoff-mode:{mode}",
                ]), expected)

    def test_noise_profile_validation_and_legacy_defaults(self):
        config_file = self.root / "profiles.json"
        profiles = load_profiles()
        context = profiles["context_handoff"]
        noise = context.pop("noise_nudge")
        self.assertEqual(noise, DEFAULT_CONTEXT_HANDOFF["noise_nudge"])
        self.assertEqual(noise, {
            "enabled": True, "remote_cmd_threshold": 4, "remote_streak_threshold": 3,
            "read_file_threshold": 8, "read_file_rearm_delta": 8,
            "read_file_min_tokens": 45000, "read_file_min_ratio": 0.12, "read_spike_tokens": 25000,
        })
        config_file.write_text(json.dumps(profiles), encoding="utf-8")
        legacy = load_profiles(config_file)
        self.assertEqual(resolve_context_handoff_config(legacy, environ={})["noise_nudge"], noise)
        invalid_values = {
            "enabled": 1, "remote_cmd_threshold": 0, "remote_streak_threshold": True,
            "read_file_threshold": -1, "read_file_min_tokens": "45000",
            "read_file_rearm_delta": 0, "read_file_min_ratio": 1.01, "read_spike_tokens": True,
        }
        invalid_overrides = [None, []]
        invalid_overrides.extend({**noise, key: value} for key, value in invalid_values.items())
        for override in invalid_overrides:
            with self.subTest(override=override):
                context["noise_nudge"] = override
                config_file.write_text(json.dumps(profiles), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "context_handoff.noise_nudge"):
                    load_profiles(config_file)
        context["noise_nudge"] = {"enabled": False}
        config_file.write_text(json.dumps(profiles), encoding="utf-8")
        config = resolve_context_handoff_config(load_profiles(config_file), environ={})
        self.assertEqual(config["noise_nudge"], {**noise, "enabled": False})

    def test_noise_environment_overrides(self):
        for value, enabled in (
            ("on", True), ("off", False), ("1", True), ("0", False), ("true", True),
            ("false", False), (" YeS ", True), (" nO ", False),
        ):
            with self.subTest(value=value):
                config = resolve_context_handoff_config(
                    {"context_handoff": {"noise_nudge": {"enabled": not enabled}}},
                    environ={"CODEX_NOISE_NUDGE": value},
                )
                self.assertIs(config["noise_nudge"]["enabled"], enabled)
        config = resolve_context_handoff_config(environ={"CODEX_NOISE_NUDGE": "invalid"})
        self.assertIs(config["noise_nudge"]["enabled"], True)

    def test_handoff_environment_overrides_and_mode_normalization(self):
        for raw_mode, mode, explicit in (
            ("", "propose", False), ("invalid", "propose", False), (" AuTo ", "auto", True),
            ("propose", "propose", True), ("off", "off", True), (" PrOpOsE ", "propose", True), (" OfF ", "off", True),
        ):
            with self.subTest(raw_mode=raw_mode):
                config = resolve_context_handoff_config(environ={
                    "CODEX_HANDOFF_MODE": raw_mode, "CODEX_HANDOFF_SOFT_TOKENS": "900",
                    "CODEX_HANDOFF_HARD_TOKENS": "1000", "CODEX_HANDOFF_MAX_HOPS": "3",
                    "CODEX_HANDOFF_ARCHIVE_OLD": " YeS ",
                })
                self.assertEqual(config["mode"], mode)
                self.assertIs(config["mode_explicit"], explicit)
                self.assertEqual(config["max_hops"], 3)
                self.assertTrue(config["archive_old"])
                self.write_transcript(planner(1000, model="gemini-4-hydrogen-high"))
                assessed = telemetry.evaluate_context_band(self.read_telemetry(), config)
                self.assert_telemetry(assessed, soft_threshold=900, hard_threshold=1000, band="hard")

    def test_large_window_threshold_and_ratio_overrides(self):
        self.write_transcript(planner(120000, model="gemini-4-hydrogen-high"))
        transcript = self.read_telemetry()
        for limit, expected in ((499999, (224999, 324999)), (500000, (285000, 365000))):
            with self.subTest(limit=limit):
                config = {**self.config, "context_limit_rules": [{"pattern": ".*", "limit": limit}]}
                assessment = telemetry.evaluate_context_band(transcript, config)
                self.assertEqual((assessment.soft_threshold, assessment.hard_threshold), expected)
        config = resolve_context_handoff_config(environ={
            "CODEX_HANDOFF_SOFT_RATIO": "0.4", "CODEX_HANDOFF_HARD_RATIO": "0.6",
        })
        assessment = telemetry.evaluate_context_band(transcript, config)
        self.assert_telemetry(assessment, soft_threshold=204800, hard_threshold=307200)

    def test_redaction_and_child_environment(self):
        for secret in (f"x-antigravity-csrf-token: {MOCK_CSRF}", f'ANTIGRAVITY_CSRF_TOKEN="{MOCK_CSRF}"'):
            with self.subTest(prefix=secret.split(MOCK_CSRF)[0]):
                self.assertEqual(redact_secrets(f"prefix {secret}\nsuffix"), "prefix [REDACTED]\nsuffix")
        keys = ("CONDA_PREFIX CONDA_DEFAULT_ENV CONDA_EXE VIRTUAL_ENV CUDA_VISIBLE_DEVICES "
                "PPU_VISIBLE_DEVICES OMP_NUM_THREADS OPENBLAS_NUM_THREADS MKL_NUM_THREADS HF_HOME TORCH_HOME").split()
        ml_env = {key: str(index) for index, key in enumerate(keys)}
        baseline = {"PATH": "/bin", "ANTIGRAVITY_CSRF_TOKEN": MOCK_CSRF}
        for inputs, expected, inherit_all in (
            ({**baseline, "HF_TOKEN": "private", "SSH_AUTH_SOCK": "private", **ml_env},
             {"PATH": "/bin", **ml_env}, False),
            *(({**baseline, "ANTIGRAVITY_LS_ADDRESS": "example.invalid"}, {"PATH": "/bin"}, inherit)
              for inherit in (True, False)),
        ):
            with self.subTest(keys=list(inputs), inherit_all=inherit_all):
                self.assertEqual(build_child_env(inputs, inherit_all=inherit_all), expected)

    def test_brain_paths_allowed_for_all_hosts(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "ANTIGRAVITY_APP_DATA_DIR": str(self.app)}):
            for directory in (str(self.app), "~/.gemini/antigravity-cli", "~/.gemini/antigravity-ide"):
                with self.subTest(directory=directory):
                    self.assertTrue(is_safe_temp_or_config_path(directory + "/brain/example/handoff/packet.md"))
                    self.assertFalse(is_safe_temp_or_config_path(directory + "/brain-other/packet.md"))
