"""Test profiles, runner preflight, summaries, and stdout policies in process."""

import errno
import json
import os
import stat
from pathlib import Path
from unittest import mock

if __package__:
    from ._support import ROOT, SKILLS, PROFILES, REFERENCES, SCRIPTS, CodexTestCase
else:
    from _support import ROOT, SKILLS, PROFILES, REFERENCES, SCRIPTS, CodexTestCase

from codex_orch import compact_stdout, profiles, single_runner


class ProfilesAndStdoutTests(CodexTestCase):
    def test_wrapper_argument_provenance_resolves_each_field_independently(self):
        routed = "routed_flag"
        config = "user_config_override"
        inherited = "profile_inherited"
        canary = "private-provenance-canary"
        for args, model, effort in (
            ((), (routed, "gpt-6.2-astra"), (routed, "high")),
            (("--profile", "example"), (inherited, None), (inherited, None)),
            (("--model", "inherit", "--effort", "inherit"), ("cli_inherited", None), ("cli_inherited", None)),
            (("--model", "gpt-6.2-astra", "-c", "model=unknown", "-c", " 'model' = 'gpt-6.2-sol' ",
              "-c", ' "model_reasoning_effort" = "medium" ', "-c", "model.nested=unknown"),
             (config, "gpt-6.2-sol"), (config, "medium")),
            (("--profile", "example", "-c", "model='gpt-6.2-sol'", "-c", f'model="{canary}"'),
             (config, None), (inherited, None)),
            (("-c", "model_reasoning_effort=high", "-c", 'model_reasoning_effort=["high"]'),
             (routed, "gpt-6.2-astra"), (config, None)),
        ):
            with self.subTest(args=args):
                result = self._consult_in_process(*args)
                receipt = (self.out / "summary.json").read_text(encoding="utf-8")
                summary = json.loads(receipt)
                self.assertEqual(summary["provenance"], {
                    "scope": "wrapper_arguments", "model": dict(zip(("source", "value"), model)),
                    "reasoning_effort": dict(zip(("source", "value"), effort)),
                })
                self.assertNotIn(canary, receipt + result.stdout + result.stderr)
                if "--model" in args and model[0] == config:
                    argv = self._read_json(self.out / "codex-argv.json")
                    self.assertEqual(argv[argv.index("-m") + 1], summary["model"])
                    self.assertLess(argv.index("-m"), argv.index("model=unknown"))

    def test_run_codex_routes_defaults_and_cli_speed_overrides(self):
        sol, astra = "gpt-6.2-sol", "gpt-6.2-astra"
        for name, args, model, effort, speed in (
            ("implement", ("implement",), sol, "high", "ultrafast"),
            ("sol-fast-preset", ("implement", "--fast"), sol, "medium", "ultrafast"),
            ("sol-explicit-default", ("implement", "--effort", "max", "--speed", "default"),
             sol, "max", "default"),
            ("sol-high-override", ("implement", "--effort", "high", "--speed", "fast"),
             sol, "high", "fast"),
            ("sol-fast-override", ("implement", "--effort", "max", "--speed", "fast"),
             sol, "max", "fast"),
            ("implement-explicit-astra", ("implement", "--model", astra), astra, "high", "fast"),
            ("consult", ("consult",), astra, "high", "fast"),
            ("review", ("review",), astra, "max", "fast"),
            ("critique", ("critique",), astra, "max", "fast"),
            ("research", ("research",), astra, "xhigh", "fast"),
            ("analyze", ("analyze",), astra, "xhigh", "fast"),
            ("astra-downgrade", ("research", "--speed", "ultrafast"), astra, "xhigh", "fast"),
            *((f"{mode}-{effort}", (mode, "--effort", effort), model, effort, speed)
              for mode, model, speed in (("implement", sol, "default"), ("research", astra, "fast"))
              for effort in ("xhigh", "ultra", "max")),
        ):
            with self.subTest(name=name):
                self.out = self.temp / name
                result = self._run_single(
                    *args, "--dir", self.corpus, "--prompt", "Inspect the corpus.",
                )
                argv = self._read_json(self.out / "codex-argv.json")
                tiers = [value for flag, value in zip(argv, argv[1:])
                         if flag == "-c" and value.startswith("service_tier=")]
                expected_tiers = [] if speed == "default" and "--speed" not in args else [f'service_tier="{speed}"']
                self.assertEqual(tiers, expected_tiers)

                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, model=model, effort=effort, speed=speed)
                self.assertIs(summary["fast"], speed in ("fast", "ultrafast"))
                if name == "astra-downgrade":
                    self.assertIn("gpt-6.2-astra does not support ultrafast", result.stderr)

    def test_bundled_profile_defaults_for_every_mode(self):
        config = profiles.load_profiles(PROFILES)
        sol, astra = "gpt-6.2-sol", "gpt-6.2-astra"
        for mode, prior, model, effort, speed, verbosity, stdout_mode, timeout, commands in (
            ("implement", None, sol, "high", "ultrafast", "low", "facts", 1200, 24),
            ("consult", None, astra, "high", "fast", "medium", "auto", 300, 12),
            ("review", None, astra, "max", "fast", "high", "compact", 1800, 16),
            ("critique", None, astra, "max", "fast", "high", "compact", 1800, 16),
            ("research", None, astra, "xhigh", "fast", "high", "compact", 1800, 18),
            ("analyze", None, astra, "xhigh", "fast", "high", "compact", 1800, 18),
            ("resume", None, astra, "high", "fast", "medium", "compact", 600, 16),
            ("resume", sol, sol, "high", "ultrafast", "medium", "compact", 600, 16),
            ("resume", astra, astra, "high", "fast", "medium", "compact", 600, 16),
        ):
            with self.subTest(mode=mode, prior=prior):
                self.assertEqual(profiles.resolve_execution_profile(config, mode=mode, prior_model=prior),
                                 (model, effort, speed, []))
                self.assertEqual(profiles.resolve_verbosity(config, mode=mode, model=model), (verbosity, []))
                self.assertEqual(profiles.default_stdout_mode(config, mode=mode), stdout_mode)
                self.assertEqual(profiles.default_timeout(config, mode=mode), timeout)
                self.assertEqual(profiles.default_max_cmds(config, mode=mode), commands)
        self.assertEqual(profiles.resolve_execution_profile(config, mode="implement", fast_mode=True),
                         (sol, "medium", "ultrafast", []))
        self.assertEqual(profiles.default_max_cmds(config, mode="review", review_engine="native-review"), 0)
        for model, prior_effort, overrides, expected in (
            (astra, "max", {}, (astra, "max", "fast", [])),
            (sol, "high", {}, (sol, "high", "ultrafast", [])),
            (sol, "max", {}, (sol, "max", "default", [])),
            (sol, "medium", {}, (sol, "medium", "ultrafast", [])),
            (sol, "max", {"effort": "high"}, (sol, "high", "ultrafast", [])),
            (astra, "max", {"model": astra}, (astra, "max", "fast", [])),
            (astra, "max", {"model": "gpt-5"}, ("gpt-5", "high", "fast", [])),
            (astra, "max", {"model": sol}, (sol, "high", "ultrafast", [])),
            (astra, "max", {"model": sol, "effort": "max"}, (sol, "max", "default", [])),
            (astra, "max", {"fast_mode": True}, (sol, "medium", "ultrafast", [])),
            (astra, "max", {"profile_name": "custom"}, ("inherit", "inherit", "inherit", [])),
            *((sol, prior_effort, {}, (sol, "high", "ultrafast", []))
              for prior_effort in (None, "", "inherit", "invalid")),
        ):
            with self.subTest(prior_model=model, prior_effort=prior_effort, overrides=overrides):
                self.assertEqual(profiles.resolve_execution_profile(
                    config, mode="resume", prior_model=model, prior_effort=prior_effort, **overrides,
                ), expected)

    def test_spec_and_profile_handoff_contract(self):
        config = profiles.load_profiles(PROFILES)
        self.assertEqual(profiles.DEFAULT_CONTEXT_HANDOFF, config["context_handoff"])
        for key, expected in (("soft_cap_tokens", 240000), ("hard_cap_tokens", 340000),
                              ("soft_ratio", 0.45), ("hard_ratio", 0.65),
                              ("large_window_min_tokens", 500000),
                              ("large_window_soft_ratio", 0.57), ("large_window_soft_cap_tokens", 290000),
                              ("large_window_hard_ratio", 0.73), ("large_window_hard_cap_tokens", 370000),
                              ("max_hops", 12)):
            self.assertEqual(config["context_handoff"][key], expected)
        spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
        for token in ("240K", "340K"):
            self.assertIn(token, spec)

    def test_routing_defaults_match_documentation_and_cli_help(self):
        for path in (ROOT / "SPEC.md", REFERENCES / "cli-reference.md"):
            with self.subTest(path=path.relative_to(ROOT)):
                content = path.read_text(encoding="utf-8")
                self.assertIn("| `research`, `analyze` | `gpt-6.2-astra` | `xhigh` | `fast` |", content)
                self.assertIn("| `resume` | Prior model, or `gpt-6.2-astra` | Prior effort, or high |", content)
                self.assertIn(
                    "`facts` for `implement`, `compact` for `review`, `critique`, `research`, "
                    "`analyze`, and `resume`, and `auto` for `consult` and the default",
                    content,
                )

        self.assertNotIn("others to auto", single_runner.USAGE)
        for default in ("implement defaults to facts", "review/critique/research/analyze/resume default to compact",
                        "consult and the default use auto"):
            self.assertIn(default, single_runner.USAGE)

        for skill in ("research", "analyze", "debate"):
            with self.subTest(skill=skill):
                content = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
                self.assertNotIn("Routine `consult` defaults to `gpt-6.2-sol`", content)

    def test_profile_rejects_malformed_optional_routing(self):
        path = self.temp / "profiles.json"
        for key, value in (
            ("effort_by_mode", []), ("effort_by_mode", {"typo": "high"}),
            ("effort_by_mode", {"review": "invalid"}),
            ("speed_by_mode", None), ("speed_by_mode", {"resume": "auto"}),
            ("speed_by_mode", {"default": "fast"}),
            ("timeout_by_mode", []), ("timeout_by_mode", {"typo": 0}),
            ("timeout_by_mode", {"default": -1}), ("timeout_by_mode", {"review": True}),
            ("timeout_by_mode", {"review": "600"}),
            ("max_speed", "auto"), ("max_speed", None),
        ):
            with self.subTest(key=key, value=value):
                config = self._read_json(PROFILES)
                section = "fallback_model_capabilities" if key == "max_speed" else "defaults"
                config[section][key] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, key):
                    profiles.load_profiles(path)

    def test_default_reasoning_summary_uses_exact_model_capabilities(self):
        path = self.temp / "profiles.json"
        config = self._read_json(PROFILES)
        model = "gpt-6.2-sol"
        for capability in config["models"].values():
            capability.pop("default_reasoning_summary")
        path.write_text(json.dumps(config), encoding="utf-8")
        loaded = profiles.load_profiles(path)
        self.assertIsNone(profiles.default_reasoning_summary(loaded, model=model))

        config["fallback_model_capabilities"]["default_reasoning_summary"] = "detailed"
        for value in ("none", "auto", "concise", "detailed"):
            with self.subTest(value=value):
                config["models"][model]["default_reasoning_summary"] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                loaded = profiles.load_profiles(path)
                self.assertEqual(profiles.default_reasoning_summary(loaded, model=model), value)
                self.assertIsNone(profiles.default_reasoning_summary(loaded, model="unknown-model"))

        for value in ("verbose", "", None, False, 1, [], {}):
            with self.subTest(invalid=value):
                config["models"][model]["default_reasoning_summary"] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, r"invalid profiles file .*default_reasoning_summary"):
                    profiles.load_profiles(path)

    def test_wall_timeout_defaults_and_legacy_profile(self):
        config = self._read_json(PROFILES)
        self.assertEqual(config["defaults"]["timeout_by_mode"], {
            "consult": 300, "implement": 1200, "review": 1800, "resume": 600,
            "research": 1800, "critique": 1800, "analyze": 1800, "default": 1200,
        })
        custom = self.temp / "custom-timeout-profiles.json"
        config["defaults"]["timeout_by_mode"].update(research=713, critique=719, analyze=727)
        custom.write_text(json.dumps(config), encoding="utf-8")
        for mode, timeout in (("research", 713), ("critique", 719), ("analyze", 727)):
            with self.subTest(mode=mode):
                self.out = self.temp / f"custom-{mode}"
                self._run_single(mode, "--dir", self.corpus, "--prompt", "Inspect this.",
                                  "--profiles-file", custom)
                self.assertEqual(self._read_json(self.out / "summary.json")["timeout_s"], timeout)
        for key in ("effort_by_mode", "speed_by_mode", "timeout_by_mode"):
            del config["defaults"][key]
        for capability in (*config["models"].values(), config["fallback_model_capabilities"]):
            del capability["max_speed"]
        config["version"] = "4.2.0"
        config["defaults"]["effort"] = "medium"
        legacy = self.temp / "legacy-profiles.json"
        legacy.write_text(json.dumps(config), encoding="utf-8")
        for name, flags, timeout, effort, speed in (
            ("default", (), 300, "high", "fast"),
            ("disabled", ("--timeout", "0"), 0, "high", "fast"),
            ("override", ("--timeout", "30"), 30, "high", "fast"),
            ("legacy", ("--profiles-file", legacy), 0, "medium", "fast"),
            ("legacy-max", ("--profiles-file", legacy, "--effort", "max"), 0, "max", "default"),
        ):
            with self.subTest(name=name):
                self.out = self.temp / name
                self._consult_in_process(*flags)
                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, effort=effort, speed=speed, timeout_s=timeout)

    def test_run_codex_verbosity_routing_and_override(self):
        config = self._read_json(PROFILES)
        config["models"]["gpt-6.2-sol"]["supports_verbosity"] = False
        unsupported = self.corpus / "unsupported.json"
        unsupported.write_text(json.dumps(config), encoding="utf-8")
        del config["valid_verbosities"], config["valid_stdout_modes"]
        del config["defaults"]["verbosity_by_mode"], config["defaults"]["stdout_mode_by_mode"]
        for capabilities in (*config["models"].values(), config["fallback_model_capabilities"]):
            del capabilities["supports_verbosity"]
        legacy = self.corpus / "legacy.json"
        legacy.write_text(json.dumps(config), encoding="utf-8")

        for name, mode, flags, expected, config_values in (
            ("implement", "implement", (), "low", ["low"]),
            ("consult", "consult", (), "medium", ["medium"]),
            ("research", "research", (), "high", ["high"]),
            ("override", "consult", ("--verbosity", "high"), "high", ["high"]),
            ("config", "consult", ("-c", 'model_verbosity="high"'), "medium", ["medium", "high"]),
            ("inherit", "implement", ("--verbosity", "inherit"), "inherit", []),
            ("profile", "consult", ("--profile", "example"), "inherit", []),
            ("profile-override", "consult", ("--profile", "example", "--verbosity", "low"), "low", ["low"]),
            ("unsupported", "implement", ("--profiles-file", unsupported), "inherit", []),
            ("legacy", "implement", ("--profiles-file", legacy), "inherit", []),
        ):
            with self.subTest(case=name):
                self.out = self.temp / name
                result = self._run_single(mode, "--dir", self.corpus,
                                           "--prompt", "Inspect the corpus.", *flags)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(
                    [value for flag, value in zip(argv, argv[1:])
                     if flag == "-c" and value.startswith("model_verbosity=")],
                    [f'model_verbosity="{value}"' for value in config_values],
                )
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["verbosity"], expected)
                self.assertIn(f"verbosity: {expected}\n", result.stdout)
                if name == "unsupported":
                    self.assertIn("does not support model verbosity", result.stderr)
                if name == "legacy":
                    self.assertEqual(summary["stdout_mode"], "auto")

    def test_run_codex_clarity_footer_and_no_concise_trigger(self):
        spec = self.corpus / "spec.md"
        spec.write_text("Inspect the corpus.\n", encoding="utf-8")
        for name, flags, budget, clarity, effective in (
            ("default", (), True, True, True),
            ("no-budget", ("--max-cmds", 0), False, True, True),
            ("no-clarity", ("--no-clarity-footer",), True, False, True),
            ("original", ("--max-cmds", 0, "--no-clarity-footer"), False, False, False),
        ):
            with self.subTest(case=name):
                self.out = self.temp / name
                self._run_single("consult", "--dir", self.corpus, "--spec", spec, *flags)
                summary = self._read_json(self.out / "summary.json")
                prompt = Path(summary["attempt_dir"]) / "effective_prompt.md"
                self.assertEqual(prompt.exists(), effective)
                body = (prompt if effective else spec).read_text(encoding="utf-8")
                self.assertEqual("## Execution Budget" in body, budget)
                self.assertEqual("## Output Clarity Contract" in body, clarity)
                self.assertNotIn("concise", body)
                self.assertIs(summary["clarity_footer"], clarity)
                if budget and clarity:
                    self.assertLess(body.index("## Execution Budget"), body.index("## Output Clarity Contract"))

    def test_run_codex_structured_validates_last_message(self):
        complete = {
            "verdict": "completed",
            "summary": "Stub response",
            "root_cause_or_design": [],
            "changes": [],
            "evidence": [],
            "verification": [{"command": "stub", "exit_code": 0, "key_output": "ok"}],
            "risks_and_decisions": [],
        }
        mismatch = "does not match the JSON Schema"
        for name, message, warning in (
            ("complete", json.dumps(complete), None),
            ("missing-fields", "{}", mismatch),
            ("invalid-verdict", json.dumps({**complete, "verdict": "ok"}), mismatch),
            ("nested-boolean", json.dumps({**complete, "verification": [
                {**complete["verification"][0], "exit_code": True},
            ]}), mismatch),
            ("extra-field", json.dumps({**complete, "extra": None}), mismatch),
            ("invalid-json", "{", "invalid JSON last message"),
        ):
            with self.subTest(name=name):
                self.out = self.temp / name
                self.env["TEST_CODEX_LAST_MESSAGE"] = message
                exit_code = 3 if warning else 0
                result = self._consult_in_process("--structured", exit_code=exit_code)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["status"], "schema_error" if warning else "ok")
                self.assertEqual(summary["exit_code"], exit_code)
                self.assertEqual(summary["codex_exit_code"], 0)
                self.assertIs(summary["structured_valid"], warning is None)
                if warning:
                    self.assertIn(warning, result.stderr)

    def test_ensure_private_dir_rejects_unsafe_directories(self):
        from codex_orch.env import ensure_private_dir

        directory = self.temp / "private"
        directory.mkdir(mode=0o700)
        directory.chmod(0o750)
        alias = self.temp / "symlink"
        for target in (directory, self.temp / "missing"):
            with self.subTest(symlink_target=target.name):
                alias.symlink_to(target, target_is_directory=True)
                with self.assertRaises(PermissionError):
                    ensure_private_dir(alias)
                alias.unlink()
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o750)

        with mock.patch.object(os, "geteuid", return_value=directory.stat().st_uid + 1):
            with self.assertRaises(PermissionError):
                ensure_private_dir(directory)
            with mock.patch.object(Path, "chmod", side_effect=PermissionError(errno.EPERM, "fixture")):
                with self.assertRaises(PermissionError):
                    ensure_private_dir(directory)

        with mock.patch.object(Path, "chmod", side_effect=OSError(errno.ENOTSUP, "fixture")):
            self.assertEqual(ensure_private_dir(directory), directory)
        directory.chmod(0o750)
        with mock.patch.object(Path, "chmod", side_effect=OSError(errno.ENOTSUP, "fixture")):
            with self.assertRaises(PermissionError):
                ensure_private_dir(directory)

    def test_run_codex_redacts_failure_telemetry_and_preserves_child_code(self):
        ghp = "ghp_fixtureToken1234"
        bearer = "Bearer fixtureBearer1234"
        sk = "sk-fixtureOpenAIToken1234"
        self.env.update(
            TEST_CODEX_EXIT="17",
            TEST_CODEX_STDERR=f"stderr fixture {sk}",
            TEST_CODEX_EVENTS=json.dumps([
                {"type": "item.completed", "item": {
                    "type": "command_execution", "command": f"git command {ghp}",
                    "aggregated_output": f"failure with {bearer} and {sk}", "exit_code": 7,
                }},
                {"type": "error", "message": f"event fixture {ghp} {bearer} {sk}"},
                {"type": "turn.failed", "error": {"message": f"turn fixture {sk}"}},
            ]),
        )
        result = self._consult_in_process(exit_code=17)
        summary_path = self.out / "summary.json"
        summary = self._read_json(summary_path)
        self.assertEqual((summary["status"], summary["exit_code"], summary["codex_exit_code"]), ("error", 17, 17))
        self.assertEqual(summary["partial_progress"]["failed_commands"], [{
            "command": "git command [REDACTED]",
            "output_tail": "failure with [REDACTED] and [REDACTED]",
            "exit_code": 7,
        }])
        self.assertIn("--- event_errors ---\nerror: event fixture [REDACTED] [REDACTED] [REDACTED]", result.stdout)
        self.assertIn("turn.failed: turn fixture [REDACTED]", result.stdout)
        self.assertIn("stderr fixture [REDACTED]", result.stdout)
        for secret in (ghp, bearer, sk):
            self.assertNotIn(secret, result.stdout + result.stderr + summary_path.read_text(encoding="utf-8"))

    def test_run_codex_classifies_quota_errors_from_either_stream(self):
        self._stub_action('''\
            with (artifacts / "run_count").open("a", encoding="utf-8") as log:
                print("attempt", file=log)
        ''')
        error = {"type": "error", "message": "usage_limit_reached"}
        failed = {"type": "turn.failed", "error": {"message": "HTTP 429"}}
        worker_output = [
            {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "rate_limit_exceeded"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "rate_limit_exceeded"}},
            "malformed stdout mentioning rate_limit_exceeded",
        ]
        for source, events, stderr, child_exit, status in (
            ("stderr", [], "rate_limit_exceeded", 1, "paused_quota"),
            ("error", [error], "", 75, "paused_quota"),
            ("turn-failed", [failed], "", 21, "paused_quota"),
            ("successful-output", worker_output, "", 0, "ok"),
            ("failed-output", worker_output, "", 22, "error"),
            ("successful-error-marker", [error], "rate_limit_exceeded", 0, "ok"),
        ):
            with self.subTest(source=source):
                self.out = self.temp / source
                self.env.update(TEST_CODEX_EXIT=str(child_exit), TEST_CODEX_STDERR=stderr,
                                TEST_CODEX_EVENTS=json.dumps(events))
                result = self._run_single(
                    "implement", "--dir", self.corpus, "--prompt", "Update the corpus.",
                    exit_code=child_exit,
                )
                self.assertEqual(self._read_json(self.out / "summary.json")["provenance"]["model"],
                                 {"source": "routed_flag", "value": "gpt-6.2-sol"})
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual((self.out / "run_count").read_text(encoding="utf-8"), "attempt\n")
                self.assertEqual(summary["status"], status)
                self.assertIs(summary["paused_quota"], status == "paused_quota")
                self.assert_fields(summary, codex_exit_code=child_exit, exit_code=child_exit, timed_out=False)
                if status == "paused_quota":
                    self.assertEqual(summary["failure_category"], "quota_exceeded")
                    line = f"Codex exited with code {child_exit} due to quota or rate limit."
                    self.assertTrue(summary["failure_summary"].startswith(line))
                    self.assertIn("failure_summary: " + summary["failure_summary"] + "\n", result.stdout)
                elif status == "ok":
                    self.assertNotIn("failure_category", summary)
                    self.assertNotIn("failure_summary", summary)
                    self.assertNotIn("failure_summary:", result.stdout)

    def test_resume_id_preserves_valid_effort_and_handles_legacy_summaries(self):
        sol, astra = "gpt-6.2-sol", "gpt-6.2-astra"
        for name, model, effort_field, flags, effort, speed in (
            ("astra-max", astra, {"effort": "max"}, (), "max", "fast"),
            ("override", astra, {"effort": "max"}, ("--effort", "high"), "high", "fast"),
            ("sol-max", sol, {"effort": "max"}, (), "max", "default"),
            ("missing", sol, {}, (), "high", "ultrafast"),
            ("empty", sol, {"effort": ""}, (), "high", "ultrafast"),
            ("inherit", sol, {"effort": "inherit"}, (), "high", "ultrafast"),
            ("invalid", sol, {"effort": "unknown"}, (), "high", "ultrafast"),
            ("non-string", sol, {"effort": 5}, (), "high", "ultrafast"),
            ("nul", sol, {"effort": "max\0"}, (), "high", "ultrafast"),
        ):
            with self.subTest(case=name):
                thread_id = f"prior-{name}"
                prior = self.temp / thread_id / "summary.json"
                prior.parent.mkdir()
                prior.write_text(json.dumps({
                    "thread_id": thread_id, "model": model, **effort_field,
                }), encoding="utf-8")
                self.out = self.temp / name
                self._run_single("resume", "--id", thread_id,
                                  "--dir", self.corpus, "--prompt", "Continue.", *flags)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual((summary["model"], summary["effort"], summary["speed"]),
                                 (model, effort, speed))
                self.assertEqual(summary["prior_session"], {
                    "summary_json": str(prior), "status": "", "input_tokens": 0,
                })
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv[argv.index("-m") + 1], model)
                settings = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
                self.assertIn(f'model_reasoning_effort="{effort}"', settings)
                tiers = [value for value in settings if value.startswith("service_tier=")]
                self.assertEqual(tiers, [] if speed == "default" else [f'service_tier="{speed}"'])

    def test_prior_session_rejects_excluded_and_symlinked_output_paths(self):
        external = self.temp / "external"
        actual = external / "actual"
        for directory in (actual, self.temp / "attempts" / "old", self.temp / "_worktrees" / "old"):
            directory.mkdir(parents=True)
            (directory / "summary.json").write_text(json.dumps({
                "thread_id": "test-thread", "model": "gpt-6.2-sol", "add_dirs": [str(self.corpus)],
            }), encoding="utf-8")
        symlink = self.temp / "alias-location" / "linked"
        symlink.parent.mkdir()
        symlink.symlink_to(actual, target_is_directory=True)
        symlink_parent = self.temp / "linked-parent"
        symlink_parent.symlink_to(external, target_is_directory=True)

        with mock.patch.object(single_runner, "RUNS_DIR", self.temp / "runs"):
            for directory in (self.temp / "attempts" / "old", self.temp / "_worktrees" / "old",
                              symlink, symlink_parent / "actual", symlink_parent / "sibling"):
                with self.subTest(directory=directory):
                    self.assertIsNone(single_runner.prior_session(
                        "test-thread", inherit_dirs=True, out_dir=directory,
                    ))

    def test_prior_session_validates_attempt_summary_path(self):
        summary = self.out / "summary.json"
        attempt_dir = self.out / "attempts" / "attempt-001"
        attempt_dir.mkdir(parents=True)
        immutable = attempt_dir / "summary.json"
        immutable.touch()
        outside = self.temp / "outside.json"
        outside.touch()
        symlink = attempt_dir / "symlink.json"
        symlink.symlink_to(immutable)

        with mock.patch.object(single_runner, "RUNS_DIR", self.temp / "runs"):
            for fields, expected in (
                ({"attempt_dir": str(attempt_dir)}, immutable),
                ({"attempt_artifacts": {"summary_json": str(symlink)}}, summary),
                ({"attempt_artifacts": {"summary_json": str(outside)}}, summary),
            ):
                with self.subTest(fields=fields):
                    summary.write_text(json.dumps({"thread_id": "test-thread", **fields}), encoding="utf-8")
                    prior = single_runner.prior_session("test-thread", inherit_dirs=False, out_dir=self.out)
                    self.assertEqual(prior.summary_path, str(expected))

    def test_resume_bloat_warning_is_advisory(self):
        for status, tokens, reasons in (
            ("ok", 1_000_000, ["prior uncached input tokens (1,000,000) >= 500,000"]),
            ("ok", 1_250_000, ["prior uncached input tokens (1,250,000) >= 500,000"]),
            ("stall_timeout", 0, ["prior session ended with status 'stall_timeout'"]),
            ("timeout", 0, ["prior session ended with status 'timeout'"]),
            ("timeout", 1_000_000, ["prior uncached input tokens (1,000,000) >= 500,000",
                                    "prior session ended with status 'timeout'"]),
            ("ok", 499_999, []),
            ("ok", 500_000, ["prior uncached input tokens (500,000) >= 500,000"]),
        ):
            with self.subTest(status=status, tokens=tokens):
                parent = self.temp / f"{status}-{tokens}"
                self.out = parent / "round2"
                prior = parent / "round1" / "summary.json"
                prior.parent.mkdir(parents=True)
                thread_id = f"test-thread-{status}-{tokens}"
                prior.write_text(json.dumps({
                    "thread_id": thread_id, "status": status, "tokens": {"input": tokens},
                }), encoding="utf-8")

                result = self._run_single("resume", "--id", thread_id, "--dir", self.corpus,
                                           "--prompt", "Continue.")
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["exit_code"], 0)
                self.assertIs(summary["resume_bloat_warning"], bool(reasons))
                self.assertEqual(summary["prior_session"], {
                    "summary_json": str(prior), "status": status, "input_tokens": tokens,
                })
                if reasons:
                    self.assertEqual(summary["resume_bloat_reasons"], reasons)
                    joined = ", ".join(reasons)
                    self.assertIn(f"warning: resuming thread {thread_id} despite {joined};", result.stderr)
                    self.assertIn(f"tip: resume bloat warning ({joined})", result.stdout)
                else:
                    self.assertNotIn("resume_bloat_reasons", summary)
                    self.assertNotIn("warning: resuming", result.stderr)
                    self.assertNotIn("tip: resume bloat warning", result.stdout)

    def test_run_codex_stdout_byte_threshold_and_modes(self):
        multibyte_key = "字段" * 720
        oversized_message = json.dumps({multibyte_key: "报告", "challenges": [{"severity": ["custom"]}]},
                                       ensure_ascii=False)
        schema = self.corpus / "preview-schema.json"
        schema.write_text(json.dumps({
            "type": "object", "required": [multibyte_key, "challenges"], "additionalProperties": False,
            "properties": {multibyte_key: {"type": "string"}, "challenges": {"type": "array"}},
        }), encoding="utf-8")
        self.assertLess(len(oversized_message), 4096)
        self.assertGreater(len(oversized_message.encode("utf-8")), 4096)
        for name, mode, message, flags, stdout_mode, truncated in (
            ("short", "consult", "Short raw response", (), "auto", False),
            ("at-limit", "consult", "a" * 4096, (), "auto", False),
            ("over-limit", "consult", "b" * 4097, (), "auto", True),
            ("custom-schema", "consult", oversized_message, ("--schema", schema), "auto", True),
            ("full", "consult", oversized_message, ("--schema", schema, "--stdout-mode", "full"), "full", False),
            ("compact", "consult", "Short raw response", ("--stdout-mode", "compact"), "compact", True),
            ("review-full", "review", "Short raw response", ("--stdout-mode", "full"), "full", False),
            ("implement-default", "implement", "Short raw response", (), "facts", True),
            *((mode, mode, "Short raw response", (), "compact", True)
              for mode in ("review", "critique", "research", "analyze")),
            ("resume", "resume", "Short raw response", ("--id", "stdout-test-thread"), "compact", True),
        ):
            with self.subTest(mode=name):
                self.out = self.temp / name
                self.env["TEST_CODEX_LAST_MESSAGE"] = message
                result = self._run_single(mode, "--dir", self.corpus, "--prompt", "Inspect.", *flags)
                summary_path = self.out / "summary.json"
                full_path = self.out / "last_message.md"
                summary = self._read_json(summary_path)
                self.assertEqual(summary["stdout_mode"], stdout_mode)
                self.assertIs(summary["stdout_truncated"], truncated)
                self.assertIs(summary["structured_valid"], True if "--schema" in flags else None)
                self.assertEqual(summary["last_message_bytes"], len(message.encode("utf-8")))
                self.assertEqual(full_path.read_text(encoding="utf-8"), message)
                header, separator, preview = result.stdout.partition("--- last_message ---\n")
                self.assertTrue(separator, header)
                if truncated:
                    self.assertLessEqual(len(preview.removesuffix("\n").encode("utf-8")), 2048)
                    self.assertIn(str(full_path), preview)
                    self.assertIn(str(summary_path), preview)
                    self.assertNotIn("\ufffd", preview)
                    if stdout_mode == "compact":
                        self.assertIn("[compact preview:", preview)
                    if name == "custom-schema":
                        self.assertIn('keys=["字段', preview)
                else:
                    self.assertEqual(preview, message + "\n")

    def test_run_codex_stdout_facts_mode_quarantines_prose_and_commentary(self):
        commentary = "S1-A mid-flight commentary."
        final_prose = "W23 final free-text report."
        diagnostic = "Worker stopped unexpectedly."
        stderr_lines = [f"stderr-{index:02d}" for index in range(20)]
        raw = {
            "verdict": "needs_revision", "summary": final_prose,
            "findings": [{"severity": "P1", "issue": final_prose}, {"severity": "P3"}],
            "challenges": [{"severity": "P0"}],
            "verification": [{"exit_code": 0, "key_output": final_prose}, {"exit_code": 2}],
            "consistency_checks": [{"status": status} for status in ("match", "mismatch", "unverified")],
            "evidence": {"example": final_prose},
            "unverified_areas": [final_prose],
        }
        agent_message = {"type": "item.completed", "item": {"type": "agent_message", "text": commentary}}
        failed_command = {"type": "item.completed", "item": {
            "type": "command_execution", "exit_code": 2, "command": "python3 -B check.py",
            "aggregated_output": commentary,
        }}
        for name, message, structural in (
            ("object", json.dumps(raw), True),
            ("non-json", final_prose, False),
            ("scalar-fields", json.dumps({"summary": final_prose, "verdict": final_prose}), True),
        ):
            with self.subTest(case=name):
                self.out = self.temp / name
                self.env.update(
                    TEST_CODEX_EXIT="17", TEST_CODEX_LAST_MESSAGE=message, TEST_CODEX_STDERR="\n".join(stderr_lines),
                    TEST_CODEX_EVENTS=json.dumps([
                        agent_message,
                        *([failed_command, {"type": "error", "message": diagnostic}] if name == "object" else []),
                    ]),
                )
                result = self._consult_in_process("--stdout-mode", "facts", exit_code=17)
                summary = self._read_json(self.out / "summary.json")
                self.assertIs(summary["stdout_truncated"], True)
                self.assertEqual(summary["partial_progress"]["last_agent_messages"], [commentary])
                self.assertEqual((self.out / "last_message.md").read_text(encoding="utf-8"), message)
                self.assertNotIn(commentary, result.stdout)
                self.assertNotIn(final_prose, result.stdout)
                self.assertNotIn("--- stderr (tail) ---", result.stdout)
                self.assertNotIn(stderr_lines[-1], result.stdout)
                self.assertNotIn("--- event_errors ---", result.stdout)
                self.assertNotIn(diagnostic, result.stdout)
                self.assertIn(f"[facts preview: {len(message.encode('utf-8'))} bytes", result.stdout)
                self.assertIn(str(self.out / "last_message.md"), result.stdout)
                self.assertIn(str(self.out / "summary.json"), result.stdout)
                self.assertEqual("format: non-json" in result.stdout, not structural)
                if name == "object":
                    for expected in (
                        "verdict: needs_revision", "findings=2 (P1=1, P3=1)", "challenges=1 (P0=1)",
                        "verification=2 (passed=1, failed=1)", "evidence=1", "unverified_areas=1",
                        "consistency_checks=3 (match=1, mismatch=1, unverified=1)",
                        'failed_commands: [{"exit_code": 2, "command": "python3 -B check.py"}]',
                    ):
                        self.assertIn(expected, result.stdout)
                else:
                    self.assertNotIn("--- partial_progress ---", result.stdout)
                if name == "scalar-fields":
                    self.assertIn('keys=["summary", "verdict"]', result.stdout)

        self.out = self.temp / "full-failure"
        result = self._consult_in_process("--stdout-mode", "full", exit_code=17)
        self.assertNotIn("--- partial_progress ---", result.stdout)
        self.assertNotIn("last_agent_messages:", result.stdout)

        self.out = self.temp / "facts-success"
        self.env.update(TEST_CODEX_EXIT="0", TEST_CODEX_EVENTS=json.dumps([{"type": "error", "message": diagnostic}]))
        result = self._consult_in_process("--stdout-mode", "facts")
        for text in ("--- event_errors ---", "--- stderr (tail) ---", diagnostic, stderr_lines[-1]):
            self.assertNotIn(text, result.stdout)

    def test_bounded_failure_summary_uses_only_trusted_metadata(self):
        secret = "sk-secret-1234567890abcdef"
        prose = "Child-controlled diagnostic should remain in its artifact."
        self.env.update(
            TEST_CODEX_EXIT="17",
            TEST_CODEX_LAST_MESSAGE=json.dumps({"summary": "界" * 3000}),
            TEST_CODEX_STDERR=(f"{secret} {prose}\n" * 25),
            TEST_CODEX_EVENTS=json.dumps([
                "{malformed", {"type": "unknown", "message": prose},
                {"type": "error", "message": f"{prose} {secret}"},
            ]),
        )
        for mode in ("facts", "compact"):
            with self.subTest(mode=mode):
                self.out = self.temp / mode
                result = self._consult_in_process("--stdout-mode", mode, exit_code=17)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["failure_category"], "nonzero_exit")
                self.assertEqual(summary["malformed_event_lines"], 1)
                line = summary["failure_summary"]
                self.assertEqual(line, "Codex exited with code 17. Inspect stderr.log and events.jsonl.")
                failure_line = f"failure_summary: {line}\n"
                self.assertIn(failure_line, result.stdout)
                for untrusted in (secret, prose):
                    self.assertNotIn(untrusted, line)
                    self.assertNotIn(untrusted, result.stdout)
                    self.assertIn(untrusted, (self.out / "stderr.log").read_text())
                    self.assertIn(untrusted, (self.out / "events.jsonl").read_text())
                preview = result.stdout.split("--- last_message ---\n", 1)[1].removesuffix("\n")
                self.assertLessEqual(len((failure_line + preview).encode("utf-8")), 2048)

    def test_non_git_executable_changes_affect_digest_and_patch(self):
        from codex_orch.non_git import diff_snapshots, snapshot

        for name, mode in (("make.sh", 0o644), ("remove.sh", 0o755), ("binary.dat", 0o644)):
            path = self.corpus / name
            path.write_bytes(b"\0binary" if name == "binary.dat" else b"echo fixture\n")
            path.chmod(mode)
        (self.corpus / "link").symlink_to("make.sh")
        before = snapshot(self.corpus, self.out)
        self.assertEqual(before["link"].mode, "120000")
        self.assertFalse(before["link"].executable)
        (self.corpus / "make.sh").chmod(0o755)
        after_chmod = snapshot(self.corpus, self.out)
        before_digest, _ = diff_snapshots(before, before)
        chmod_diff, chmod_patch = diff_snapshots(before, after_chmod)
        self.assertNotEqual(before_digest["snapshot_digest"], chmod_diff["snapshot_digest"])
        self.assertEqual(chmod_diff["modified"], ["make.sh"])
        self.assertEqual(chmod_patch, b"diff --git a/make.sh b/make.sh\nold mode 100644\nnew mode 100755\n")

        (self.corpus / "make.sh").chmod(0o644)
        (self.corpus / "remove.sh").unlink()
        new_file = self.corpus / "new.sh"
        new_file.write_text("echo fixture")
        new_file.chmod(0o755)
        (self.corpus / "binary.dat").chmod(0o755)
        diff, patch_bytes = diff_snapshots(after_chmod, snapshot(self.corpus, self.out))
        patch = patch_bytes.decode("utf-8")
        self.assertEqual(diff["mode_changed"], ["binary.dat", "make.sh"])
        self.assertEqual(diff["text_diff_omitted"], ["binary.dat"])
        self.assertIn("diff --git a/make.sh b/make.sh\nold mode 100755\nnew mode 100644\n", patch)
        self.assertIn("diff --git a/new.sh b/new.sh\nnew file mode 100755\n", patch)
        self.assertIn("diff --git a/remove.sh b/remove.sh\ndeleted file mode 100755\n", patch)
        self.assertNotIn("binary.dat", patch)

    def test_run_codex_stdout_facts_mode_classifies_non_object_json(self):
        for name, message, expected in (
            ("empty-array", "[]", "format: json-array, items=0"),
            ("nonempty-array", '["secret prose"]', "format: json-array, items=1"),
            ("null", "null", "format: json-null"),
            ("boolean", "true", "format: json-boolean"),
            ("integer", "42", "format: json-number"),
            ("float", "1.5", "format: json-number"),
            ("string", '"secret prose"', "format: json-string"),
            ("invalid", "{broken", "format: non-json"),
        ):
            with self.subTest(case=name):
                preview, truncated = compact_stdout.format_last_message_preview(message.encode(), mode="facts")
                self.assertTrue(truncated)
                self.assertEqual(preview.splitlines()[0], expected)
                self.assertNotIn("secret prose", preview)
                self.assertNotIn("{broken", preview)

    def test_single_preflight_errors_create_no_artifacts(self):
        consult = ("consult", "--dir", self.corpus, "--prompt", "Inspect.")
        profiles_file = self.temp / "invalid-profile.json"
        profiles_file.write_text("{broken")
        cases = [
            ((*consult, "--unknown-option"), "unknown option"),
            ((*consult, "--schema", "."), "schema file is missing or unreadable: ."),
            ((*consult, "--verbosity", "verbose"), "invalid --verbosity"),
            ((*consult, "--profiles-file", profiles_file), "invalid profiles file"),
            (("consult", "--mode=implement"), "conflicting modes"),
            (("--mode", "bad"), "unknown mode 'bad'"),
            (("research", "--dir", self.corpus, "--prompt", "Inspect.", "--add-dir", self.temp),
             "--add-dir requires implement or resume with --sandbox workspace-write"),
            (("review", "--dir", self.corpus, "--base", "main"), "require a Git repository"),
            (("implement", "--dir", self.corpus, "--prompt", "Implement.", "--verify-preset", "unit"),
             "requires an explicit --contract"),
        ]
        for target, flags in (
            (ROOT, ()), (SCRIPTS / "codex_orch", ()), (self.corpus, ("--add-dir", ROOT)),
            (ROOT, ("--worktree", "--add-dir", SCRIPTS / "codex_orch")),
        ):
            cases.append((("implement", "--dir", target, "--prompt", "Inspect.", *flags),
                          "overlaps the running orchestrator scripts"))
        for flag in (("--uncommitted",), ("--base", "main"), ("--commit", "HEAD"), ("--tree",)):
            cases.append(((*consult, *flag), "require review"))
            if flag != ("--tree",):
                for order in ((*flag, "--tree"), ("--tree", *flag)):
                    cases.append((("review", "--dir", self.corpus, *order), "mutually exclusive"))
        for args, error in cases:
            with self.subTest(args=args):
                self._run_single(*args, exit_code=2, error=error)
        schema = self.corpus / "unsupported.json"
        for keyword, value in (("oneOf", [{"type": "object"}]), ("minItems", 1), ("$ref", "#")):
            with self.subTest(keyword=keyword):
                schema.write_text(json.dumps({"type": "object", keyword: value}), encoding="utf-8")
                self._run_single(*consult, "--schema", schema, exit_code=2,
                                 error=f"unsupported JSON Schema keyword {keyword!r}")

    def test_parallel_preflight_errors_create_no_artifacts(self):
        unsupported = self.corpus / "unsupported.json"
        unsupported.write_text('{"oneOf": [{"type": "object"}]}')
        invalid_profile = self.temp / "invalid-profile.json"
        invalid_profile.write_text("{broken")
        schema = self._custom_schema()
        conflict = "task 'conflict': --structured and --schema are mutually exclusive"
        bad_keyword = "unsupported JSON Schema keyword 'oneOf'"
        for entries, flags, error in (
            ([{"name": "task"}], ("--schema", unsupported), bad_keyword),
            ([{"name": "task", "schema": unsupported.name}], (), bad_keyword),
            ([{"name": "task"}], ("--profiles-file", invalid_profile), "invalid profiles file"),
            ([{"name": "conflict", "schema": schema.name}], ("--structured",), conflict),
            ([{"name": "conflict", "schema": schema.name, "structured": True}], (), conflict),
            ([{"name": name, "mode": "implement"} for name in ("one", "two")],
             ("--max-parallel", "2"), "--allow-shared-non-git"),
        ):
            with self.subTest(entries=entries, flags=flags):
                self._run_parallel_preflight("--dir", self.corpus, "--manifest", self._manifest(entries),
                                             *flags, error=error)

    def test_mode_aliases(self):
        for index, mode in enumerate((("--mode", "implement"), ("--mode=implement",),
                                      ("implement", "--mode=implement"))):
            with self.subTest(mode=mode):
                self.out = self.temp / f"mode-{index}"
                self._run_single(*mode, "--dir", self.corpus, "--prompt", "Implement.")
                self.assertEqual(self._read_json(self.out / "summary.json")["mode"], "implement")
