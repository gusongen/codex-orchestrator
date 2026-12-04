"""Exercise the real single-run launcher and its artifact boundary."""

import json
import os
import pwd
import shlex
import shutil
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if __package__:
    from ._support import ROOT, PROFILES, REFERENCES, SCRIPTS, CodexTestCase, CodexGitTestCase, run_cli
else:
    from _support import ROOT, PROFILES, REFERENCES, SCRIPTS, CodexTestCase, CodexGitTestCase, run_cli

from codex_orch import analytics, live_state, single_runner


class TransportTests(CodexTestCase):
    def setUp(self):
        super().setUp()
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                    "NO_PROXY", "no_proxy", "CODEX_ORCH_TRANSPORT", "CODEX_HOME"):
            self.env.pop(key, None)

    def assert_transport(self, provider):
        argv = self._read_json(self.out / "codex-argv.json")
        configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
        provider_configs = [config for config in configs if config.startswith(
            ('model_provider="openai_http"', "model_providers.openai_http.")
        )]
        self.assertEqual(provider_configs, [
            'model_provider="openai_http"',
            'model_providers.openai_http.name="OpenAI HTTPS"',
            'model_providers.openai_http.wire_api="responses"',
            "model_providers.openai_http.requires_openai_auth=true",
            "model_providers.openai_http.supports_websockets=false",
        ] if provider else [])
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["model_provider"], provider)
        historical = self._read_json(Path(summary["attempt_dir"]) / "summary.json")
        self.assertEqual(historical["model_provider"], provider)
        return configs

    def test_auto_transport_uses_effective_loopback_proxy(self):
        for environment, enabled in (
            ({"HTTPS_PROXY": "http://127.0.0.1:50947"}, True),
            ({"HTTPS_PROXY": "http://localhost:8080"}, True),
            ({"HTTPS_PROXY": "http://[::1]:50947"}, True),
            ({"https_proxy": "127.0.0.1:50947"}, True),
            ({"HTTP_PROXY": "[::1]:50947"}, True),
            ({"http_proxy": "localhost:8080", "CODEX_ORCH_TRANSPORT": "  "}, True),
            ({"ALL_PROXY": "http://localhost:8080", "NO_PROXY": "chatgpt.com"}, True),
            ({"all_proxy": "http://localhost:8080", "no_proxy": ".openai.com"}, True),
            ({}, False),
            ({"HTTPS_PROXY": "http://proxy.corp.example:8080", "HTTP_PROXY": "localhost:8080"}, False),
            ({"HTTPS_PROXY": "http://127.0.0.1:50947", "NO_PROXY": "*"}, False),
            ({"HTTPS_PROXY": "http://127.0.0.1:50947", "NO_PROXY": "chatgpt.com,api.openai.com"}, False),
            ({"HTTPS_PROXY": "http://127.0.0.1:50947", "no_proxy": ".CHATGPT.com,.openai.com"}, False),
        ):
            with self.subTest(environment=environment), mock.patch.dict(self.env, environment):
                user_config = 'mcp_servers.example.command="fixture"'
                self._consult_in_process("-c", user_config)
                configs = self.assert_transport("openai_http" if enabled else None)
                self.assertEqual(configs[-1], user_config)

    def test_transport_policy_forces_https_or_leaves_default(self):
        with mock.patch.dict(self.env, {"CODEX_ORCH_TRANSPORT": "  HtTpS  "}):
            self._consult_in_process()
        self.assert_transport("openai_http")

        for policy in ("default", "websocket", "websockets", "off"):
            with self.subTest(policy=policy), mock.patch.dict(self.env, {
                "CODEX_ORCH_TRANSPORT": policy, "HTTPS_PROXY": "http://127.0.0.1:50947",
            }):
                self._consult_in_process()
                self.assert_transport(None)

    def test_explicit_cli_and_user_config_providers_take_precedence(self):
        self.env.update(CODEX_ORCH_TRANSPORT="https", CODEX_HOME=str(self.temp / "codex-home"))
        config = Path(self.env["CODEX_HOME"]) / "config.toml"
        config.parent.mkdir()
        config.write_text('model_provider = "custom"\n', encoding="utf-8")
        for args in (
            ("-c", 'model_provider="custom"'), ("-c", ' "model_provider" = "custom" '),
            ("--profile", "example"), ("--use-user-config",), ("--with-mcp",),
        ):
            with self.subTest(args=args):
                self._consult_in_process(*args)
                self.assert_transport(None)
        self._consult_in_process()
        self.assert_transport("openai_http")

        for config_content in (
            'notes = """\nmodel_provider = "in a string"\n"""\n[profiles.example]\nmodel_provider = "nested"\n',
            '# model_provider = "commented"\n[model_providers.custom]\nname = "Custom"\n',
        ):
            config.write_text(config_content, encoding="utf-8")
            with self.subTest(config=config_content):
                self._consult_in_process("--use-user-config", "-c", 'profiles.example.model_provider="custom"')
                self.assert_transport("openai_http")

    def test_user_config_detection_without_tomllib(self):
        self.env["CODEX_ORCH_TRANSPORT"] = "https"
        config = Path(self.env["HOME"]) / ".codex" / "config.toml"
        config.parent.mkdir(exist_ok=True)
        prefix = 'array = [\n    [1, 2]\n]\nnotes = """\n[not_a_table]\nmodel_provider = "inside a string"\n"""\n'
        with mock.patch.object(single_runner, "tomllib", None):
            for suffix, provider in (
                ('[profiles.example]\nmodel_provider = "nested"\n', "openai_http"),
                ('"model_provider" = "custom"\n', None),
            ):
                with self.subTest(suffix=suffix):
                    config.write_text(prefix + suffix, encoding="utf-8")
                    self._consult_in_process("--use-user-config")
                    self.assert_transport(provider)

    def test_resume_preserves_provider_from_prior_summary(self):
        self.out.mkdir()
        for fields, resume_selector, policy, overrides, expected in (
            ({"model_provider": "openai_http"}, ("--id", "test-thread"), {"CODEX_ORCH_TRANSPORT": "off"}, (),
             "openai_http"),
            ({"model_provider": "openai_http"}, ("--last",), {}, (), "openai_http"),
            ({"model_provider": "openai_http"}, ("--id", "test-thread"), {}, ("--profile", "example"), None),
            ({"model_provider": "openai_http"}, ("--id", "test-thread"), {},
             ("-c", 'model_provider="custom"'), None),
            ({}, ("--id", "test-thread"), {"HTTPS_PROXY": "http://127.0.0.1:50947"}, (), None),
            ({"model_provider": "openai"}, ("--id", "test-thread"),
             {"HTTPS_PROXY": "http://127.0.0.1:50947"}, (), None),
        ):
            with self.subTest(fields=fields, selector=resume_selector, policy=policy, overrides=overrides):
                (self.out / "summary.json").write_text(json.dumps({
                    "thread_id": "test-thread", "dir": str(self.corpus), "status": "ok", **fields,
                }), encoding="utf-8")
                with mock.patch.dict(self.env, policy):
                    self._run_single("resume", *resume_selector, "--dir", self.corpus, "--prompt", "Continue.",
                                     *overrides)
                self.assert_transport(expected)

    def test_resume_looks_up_external_id_in_rollout_metadata(self):
        self.env.update(CODEX_ORCH_TRANSPORT="https", CODEX_HOME=str(self.temp / "codex-home"))
        sessions = Path(self.env["CODEX_HOME"]) / "sessions" / "2026" / "12" / "04"
        sessions.mkdir(parents=True)
        for thread_id, provider in (
            ("external-https", "openai_http"), ("external-default", "openai"),
            ("external-corrupt", None), ("external-missing", None),
        ):
            with self.subTest(thread_id=thread_id):
                if thread_id != "external-missing":
                    rollout = sessions / f"rollout-2026-12-04T12-00-00-{thread_id}.jsonl"
                    first_line = json.dumps({"type": "session_meta", "payload": {"model_provider": provider}})
                    rollout.write_bytes((first_line if provider else "invalid JSON").encode("utf-8") + b"\n\xff\n")
                self._run_single("resume", "--id", thread_id, "--dir", self.corpus, "--prompt", "Continue.")
                self.assert_transport("openai_http" if provider == "openai_http" else None)

    def test_resume_last_with_no_prior_summary_keeps_default(self):
        self.env["CODEX_ORCH_TRANSPORT"] = "https"
        self._run_single("resume", "--last", "--dir", self.corpus, "--prompt", "Continue.")
        self.assert_transport(None)


class SingleRunnerTests(CodexTestCase):
    def test_durable_terminal_receipts_survive_temporary_run_cleanup(self):
        temporary_runs = self.temp / "temporary-runs"
        self.out = temporary_runs / "output"
        self._stub_action("""
            attempt = artifacts / "attempts" / "attempt-001"
            (attempt / "verification.json").write_text('{"passed":true}')
        """)
        self._consult_in_process()
        attempt = self.out / "attempts/attempt-001"
        durable = Path(self.env["CODEX_ORCH_PLUGIN_DATA"]) / "runs/output/attempts/attempt-001"
        for name in ("summary.json", "verification.json"):
            self.assertEqual((durable / name).read_bytes(), (attempt / name).read_bytes())
            self.assertFalse((durable / name).is_symlink())
        self.assertEqual({path.name for path in durable.iterdir()}, {"summary.json", "verification.json"})

        def report():
            result = run_cli(analytics.main, ["--format", "json"])
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(analytics, "RUNS_DIR", temporary_runs):
            before = report()
            self.assertEqual(before["total_attempts"], 1)
            shutil.rmtree(temporary_runs)
            self.assertEqual(report(), before)
            self._consult_in_process()
            self.assertEqual(report()["total_attempts"], 2)

    def test_durable_retention_removes_oldest_completed_runs_without_following_symlinks(self):
        runs = Path(self.env["CODEX_ORCH_PLUGIN_DATA"]) / "runs"
        outside = self.temp / "outside"
        outside.mkdir()
        sentinel = outside / "keep"
        sentinel.write_text("untouched")

        def receipt(name, age):
            run = runs / name
            attempt = run / "attempts/attempt-001"
            attempt.mkdir(parents=True, mode=0o700)
            (attempt / "summary.json").write_text("{}")
            (run / "symlink").symlink_to(outside, target_is_directory=True)
            stamp = time.time() - age
            os.utime(run, (stamp, stamp))
            return run

        expired = receipt("expired", 15 * 86400)
        oldest = receipt("oldest", 3000)
        newer = receipt("newer", 2000)
        incomplete = runs / "incomplete"
        incomplete.mkdir()
        (runs / "external").symlink_to(outside, target_is_directory=True)
        self._consult_in_process()
        self.assertFalse(expired.exists())
        self.assertTrue(oldest.exists())
        with single_runner._receipt_directory(runs) as fd:
            total, _ = single_runner._durable_usage(fd)
            with mock.patch.object(single_runner, "DURABLE_RUNS_MAX_BYTES", total - 1):
                single_runner._prune_durable_runs(fd)
        self.assertFalse(oldest.exists())
        self.assertTrue(newer.is_dir())
        self.assertTrue(incomplete.is_dir())
        self.assertTrue((runs / "external").is_symlink())
        self.assertEqual(sentinel.read_text(), "untouched")

    def test_durable_receipts_skip_unusable_metadata_and_fail_open(self):
        plugin_data = Path(self.env["CODEX_ORCH_PLUGIN_DATA"])
        outside = self.temp / "outside"
        outside.mkdir()
        plugin_data.symlink_to(outside, target_is_directory=True)
        self._consult_in_process()
        self.assertTrue((self.out / "summary.json").is_file())
        self.assertEqual(list(outside.iterdir()), [])
        plugin_data.unlink()

        attempt = single_runner.Attempt(1, self.out / "attempts/attempt-001")
        run = SimpleNamespace(out=self.out)
        with mock.patch.dict(os.environ, self.env, clear=True):
            summary = attempt.file("summary.json")
            original = summary.read_bytes()
            with summary.open("wb") as stream:
                stream.truncate(single_runner.MAX_DURABLE_SUMMARY_BYTES + 1)
            single_runner._mirror_terminal_receipt(run, attempt)
            self.assertFalse(plugin_data.exists())
            summary.write_bytes(original)

            candidate = outside / "verification.json"
            candidate.write_text("{}")
            verification = attempt.file("verification.json")
            verification.symlink_to(candidate)
            durable = plugin_data / "runs/output/attempts/attempt-001"
            durable.mkdir(parents=True)
            (durable / "verification.json").write_text("interrupted publication")
            single_runner._mirror_terminal_receipt(run, attempt)
            self.assertEqual((durable / "summary.json").read_bytes(), original)
            self.assertFalse((durable / "verification.json").exists())
            (durable / "summary.json").unlink()
            verification.unlink()
            with verification.open("wb") as stream:
                stream.truncate(single_runner.MAX_DURABLE_VERIFICATION_BYTES + 1)
            single_runner._mirror_terminal_receipt(run, attempt)
            self.assertEqual((durable / "summary.json").read_bytes(), original)
            self.assertFalse((durable / "verification.json").exists())

    def test_wrapper_provenance_uses_only_arguments_and_supplied_allowlists(self):
        run = SimpleNamespace(model="routed", effort="medium",
                              options=SimpleNamespace(config=["model=custom-model", "model_reasoning_effort=high"],
                                                      profile="example"))
        with mock.patch("pathlib.Path.home", side_effect=AssertionError("Unexpected home lookup")), \
                mock.patch("builtins.open", side_effect=AssertionError("Unexpected file read")), \
                mock.patch("io.open", side_effect=AssertionError("Unexpected file read")), \
                mock.patch("os.open", side_effect=AssertionError("Unexpected file read")):
            actual = live_state.extract_wrapper_provenance(
                run, {"models": {"custom-model": {}}, "valid_efforts": ["medium"]},
            )
        self.assertEqual(actual, {
            "scope": "wrapper_arguments", "model": {"source": "user_config_override", "value": "custom-model"},
            "reasoning_effort": {"source": "user_config_override", "value": None},
        })

    def test_wrapper_provenance_applies_allowlists_after_toml_decoding(self):
        run = SimpleNamespace(model="inherit", effort="inherit",
                              options=SimpleNamespace(profile=None, config=[]))
        profiles = {"models": {"gpt-6.2-sol": {}}, "valid_efforts": ["high"]}
        for scalar, expected in (
            (r'"h\u0069gh"', "high"), (r'"h\U00000069gh"', "high"),
            ('"high" # per-run choice', "high"), ("'high' # literal", "high"),
            (r"'h\u0069gh'", None), ("high # bare comment", "high"),
            ('"""\nhi\\\n  gh""" # multiline', "high"), ('"high" extra', None),
            (r'"bad\q"', None), (r'"\uD800"', None), (r'"high\t"', None),
            ('"custom-effort"', None),
        ):
            with self.subTest(scalar=scalar):
                run.options.config = ['model="gpt-6.2-sol" # comment', f"model_reasoning_effort={scalar}"]
                actual = live_state.extract_wrapper_provenance(run, profiles)
                self.assertEqual(actual["model"], {"source": "user_config_override", "value": "gpt-6.2-sol"})
                self.assertEqual(actual["reasoning_effort"], {"source": "user_config_override", "value": expected})

    def test_parse_config_scalar_decodes_toml_strings_and_rejects_extra_tokens(self):
        for scalar, expected in (
            (r'"\"\\\b\t\n\f\r\u0069\U0001F642#inside" # outside', '"\\\b\t\n\f\ri🙂#inside'),
            (r"'line\n#inside' # outside", r"line\n#inside"),
            ('"""\r\nfirst \\ \t\r\n \r\n second\t""" # outside', "first second\t"),
            ('"""a"""""', 'a""'),
            ("'''\nline\\n\nkeep # this\n''' # outside", "line\\n\nkeep # this\n"),
            ("  gpt-6.2-sol \t# outside", "gpt-6.2-sol"), ("provider/model:alias", "provider/model:alias"),
            ('"raw\tallowed"', "raw\tallowed"),
            ('"raw\nnewline"', None), ("'raw\x7fcontrol'", None), ('"""raw\x00control"""', None),
            (r'"\U00110000"', None), (r'"\uDFFF"', None), (r'"\u00x9"', None),
            (r'"\u006"', None), (r'"bad\/"', None), ('"""unterminated', None),
            ("'high' extra", None), ('"high" # comment\nextra', None), ("high extra", None),
            ("[high]", None), ("{val=high}", None), ("high,low", None), (r"bad\bare", None),
        ):
            with self.subTest(scalar=scalar):
                self.assertEqual(live_state._parse_config_scalar(scalar), expected)

    def test_reasoning_summary_defaults_are_adjacent_to_effort_for_known_models(self):
        for args, expected_model in (((), "gpt-6.2-astra"), (("--model", "gpt-6.2-sol"), "gpt-6.2-sol")):
            with self.subTest(model=expected_model):
                self._consult_in_process(*args)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv[argv.index("-m") + 1], expected_model)
                configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
                effort = next(i for i, value in enumerate(configs) if value.startswith("model_reasoning_effort="))
                self.assertEqual(configs[effort + 1], 'model_reasoning_summary="detailed"')
                self.assertEqual(configs.count('model_reasoning_summary="detailed"'), 1)

    def test_reasoning_summary_respects_config_ownership_and_model_overrides(self):
        for args in (
            ("--model", "inherit"), ("--model", "custom-model"),
            ("--use-user-config",), ("--profile", "example"), ("--with-mcp",),
            ("-c", 'model_provider="custom"'), ("-c", 'model="other"'),
            ("-c", ' "model_provider" = "custom" # provider'),
            ("-c", "'model' = 'other' # model"),
        ):
            with self.subTest(args=args):
                self._consult_in_process(*args)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertNotIn('model_reasoning_summary="detailed"', argv)
                if args[0] == "-c":
                    self.assertIn(args[1], argv)

        for override in (
            'model_reasoning_summary="none"', " 'model_reasoning_summary' = 'concise' # literal key",
            ' "model_reasoning_summary" = "auto" # quoted key', 'model_reasoning_summary="detailed"',
            r'"model_reasoning_\u0073ummary" = "none"',
        ):
            with self.subTest(override=override):
                self._consult_in_process("-c", override)
                argv = self._read_json(self.out / "codex-argv.json")
                configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
                self.assertEqual(configs[-1], override)
                self.assertEqual(configs[:-1].count('model_reasoning_summary="detailed"'), 0)

        for decoy in ('profiles.example.model_reasoning_summary="none"',
                      'notes="model_provider=custom" # model_reasoning_summary=none'):
            with self.subTest(decoy=decoy):
                self._consult_in_process("-c", decoy)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv.count('model_reasoning_summary="detailed"'), 1)

    def test_reasoning_summary_custom_profile_can_disable_or_change_the_default(self):
        path = self.temp / "profiles.json"
        config = self._read_json(PROFILES)
        capability = config["models"]["gpt-6.2-astra"]
        for value in (None, "none", "auto", "concise"):
            with self.subTest(value=value):
                if value is None:
                    capability.pop("default_reasoning_summary")
                else:
                    capability["default_reasoning_summary"] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                self._consult_in_process("--profiles-file", path)
                argv = self._read_json(self.out / "codex-argv.json")
                summaries = [entry for entry in argv if entry.startswith("model_reasoning_summary=")]
                self.assertEqual(summaries, [f'model_reasoning_summary="{value}"'] if value in ("auto", "concise") else [])

    def test_reasoning_summary_resume_requires_a_prior_or_explicit_model(self):
        for index, (prior_fields, args, expected) in enumerate((
            ({"model": "gpt-6.2-sol"}, (), True),
            (None, ("--model", "gpt-6.2-astra"), True),
            (None, (), False),
            ({}, (), False),
            ({"model": "custom-model"}, (), False),
            ({"model": "gpt-6.2-astra"}, ("--fast",), False),
        )):
            with self.subTest(prior=prior_fields, args=args):
                thread_id = f"resume-thread-{index}"
                self.out = self.temp / thread_id
                if prior_fields is not None:
                    self.out.mkdir()
                    (self.out / "summary.json").write_text(json.dumps({
                        "thread_id": thread_id, "status": "ok", **prior_fields,
                    }), encoding="utf-8")
                self._run_single("resume", "--id", thread_id, "--dir", self.corpus, "--prompt", "Continue.", *args)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv.count('model_reasoning_summary="detailed"'), int(expected))

    def test_run_codex_read_only_structured_modes(self):
        image = self._image()
        for mode, schema_name, max_cmds in (
            ("research", "research", 18),
            ("critique", "critique", 16),
            ("analyze", "analysis", 18),
        ):
            with self.subTest(mode=mode):
                self.out = self.temp / mode
                schema = (REFERENCES / f"{schema_name}-output-schema.json").resolve()
                search = mode == "critique"
                extra_args = ["--web-search", "--image", image] if search else []
                self._run_single(
                    mode, "--dir", self.corpus, "--prompt", "Inspect the corpus.",
                    "--structured", *extra_args,
                )
                self._assert_exec_argv(
                    self.out, schema=schema, search=search, image=image.resolve() if search else None
                )
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv.count('model_reasoning_summary="detailed"'), 1)
                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, status="ok", mode=mode, thread_id="test-thread")
                self.assertEqual(summary["schema_file"], str(schema))
                self.assertEqual(summary["max_cmds"], max_cmds)
                self.assertIs(summary["structured_valid"], True)
                self.assertIs(summary["web_search"], search)
                self.assertEqual(summary["images"], [str(image.resolve())] if search else [])

    def test_uncached_input_in_worker_facts_and_resume(self):
        for cached, uncached in ((1_000_000, 250_000), (2_000_000, 0)):
            with self.subTest(cached=cached):
                self.out = self.temp / str(cached)
                self.env["TEST_CODEX_INPUT_TOKENS"] = "1250000"
                self.env["TEST_CODEX_CACHED_INPUT_TOKENS"] = str(cached)
                result = self._consult_in_process("--stdout-mode", "facts")
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["tokens"]["uncached_input"], uncached)
                self.assertIn(f"tokens: in=1250000 cached={cached} uncached={uncached} out=1 reason=0",
                              result.stdout)
                self._run_single("resume", "--id", "test-thread", "--dir", self.corpus,
                                  "--prompt", "Continue the inspection.")
                resumed = self._read_json(self.out / "summary.json")
                self.assertFalse(resumed["resume_bloat_warning"])
                self.assertEqual(resumed["prior_session"]["input_tokens"], 1_250_000)

    def test_resume_advises_at_cumulative_input_threshold_even_with_cache_hits(self):
        self.env["TEST_CODEX_CACHED_INPUT_TOKENS"] = "1500000"
        for tokens in (1_499_999, 1_500_000):
            with self.subTest(tokens=tokens):
                self.out = self.temp / str(tokens)
                self.env["TEST_CODEX_INPUT_TOKENS"] = str(tokens)
                self._consult_in_process()
                result = self._run_single("resume", "--id", "test-thread", "--dir", self.corpus, "--prompt", "Continue.")
                summary = self._read_json(self.out / "summary.json")
                if tokens == 1_500_000:
                    self.assertTrue(summary["resume_bloat_warning"])
                    self.assertIn("prior cumulative input tokens (1,500,000) >= 1,500,000", result.stderr)
                    self.assertIn("start a fresh implement from compact facts if progress stalls", result.stderr)
                else:
                    self.assertFalse(summary["resume_bloat_warning"])
                self.assertNotIn("prior uncached input tokens", result.stderr)

    def test_run_codex_offline_default_precedes_extra_config(self):
        self._run_single(
            "consult", "--dir", self.corpus, "--prompt", "Inspect the corpus.",
            "--use-user-config", "-c", 'web_search="live"', "-c", "features.apps=true",
        )
        self._assert_exec_argv(self.out)
        argv = self._read_json(self.out / "codex-argv.json")
        configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
        self.assertEqual(
            [value for value in configs if value.startswith("web_search=")],
            ['web_search="disabled"', 'web_search="live"'],
        )
        self.assertEqual(
            [value for value in configs if value.startswith("features.apps=")],
            ["features.apps=false", "features.apps=true"],
        )
        self.assertEqual(self._read_json(self.out / "summary.json")["review_target"], "")

    def test_run_codex_rejects_unreadable_explicit_config_and_rules(self):
        script = "run_codex.sh"
        options = {}
        if os.geteuid() == 0:
            # The unprivileged child needs its own accessible launcher and dependencies.
            script = self.temp / script
            shutil.copy2(SCRIPTS / script.name, script)
            shutil.copytree(SCRIPTS / "codex_orch", self.temp / "codex_orch")
            profiles = self.temp / PROFILES.name
            shutil.copy2(PROFILES, profiles)
            self.env["CODEX_ORCH_PROFILES_FILE"] = str(profiles)
            self.temp.chmod(0o755)
            options["user"] = pwd.getpwnam("nobody").pw_uid
        user_config = Path(self.env["HOME"]) / ".codex"
        user_config.mkdir()
        for flag, name in (("--use-user-config", "config.toml"), ("--use-rules", "rules")):
            with self.subTest(flag=flag):
                unreadable = user_config / name
                if name == "rules":
                    unreadable.mkdir()
                else:
                    unreadable.touch()
                unreadable.chmod(0)
                self.addCleanup(unreadable.chmod, 0o700)
                self._run_wrapper(
                    script, "consult", "--dir", self.corpus, "--prompt", "Inspect the corpus.",
                    flag, exit_code=2, error=f"{flag} requires read access", **options,
                )
                self.assertFalse((self.out / "summary.json").exists())

    def test_launcher_forwards_service_tier_and_reports_astra_downgrade(self):
        result = self._run_wrapper("run_codex.sh", "research", "--dir", self.corpus, "--prompt", "Inspect.",
                                   "--speed", "ultrafast")
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(tuple(summary[key] for key in ("model", "effort", "speed")),
                         ("gpt-6.2-astra", "xhigh", "fast"))
        self.assertIs(summary["fast"], True)
        self.assertIn('service_tier="fast"', self._read_json(self.out / "codex-argv.json"))
        self.assertIn("gpt-6.2-astra does not support ultrafast", result.stderr)

    def test_run_codex_isolates_child_environment_and_artifacts(self):
        forbidden = dict.fromkeys((
            "SSH_AUTH_SOCK", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "ANTIGRAVITY_CSRF_TOKEN",
        ), "fixture-secret")
        preserved = {
            "OPENAI_API_KEY": "fixture-openai-key",
            "OPENAI_BASE_URL": "https://example.invalid",
            "HTTP_PROXY": "http://127.0.0.1:50947",
            "HTTPS_PROXY": "http://127.0.0.1:50947",
            "NO_PROXY": "localhost",
            "SSL_CERT_FILE": str(self.temp / "fixture.pem"),
            "CODEX_TEST_FLAG": "codex-flag",
            "TEST_CODEX_PROBE": "test-flag",
            "PATH": self.env["PATH"],
            "HOME": self.env["HOME"],
        }
        self.env.update(forbidden, **preserved, TEST_CODEX_ENV_KEYS=" ".join(forbidden | preserved))
        self.out.mkdir(mode=0o755)
        self._consult()
        self.assertEqual(self._read_json(self.out / "codex-env.json"), preserved)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)

    def test_runners_import_only_trusted_plugin_modules(self):
        marker = self.temp / "untrusted-import"
        payload = f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise RuntimeError('shadow import')\n"
        shadow = self.temp / "codex_orch"
        shadow.mkdir()
        (shadow / "__init__.py").write_text(payload, encoding="utf-8")
        pythonpath = self.temp / "pythonpath"
        pythonpath.mkdir()
        (pythonpath / "uuid.py").write_text(payload, encoding="utf-8")
        self.env["PYTHONPATH"] = str(pythonpath)

        self._consult("--structured")
        self.assertIs(self._read_json(self.out / "summary.json")["structured_valid"], True)
        self.assertFalse(marker.exists())

        self.out = self.temp / "parallel"
        self._run_wrapper(
            "run_codex_parallel.sh", "--dir", self.corpus, "--structured",
            "--manifest", self._manifest([{"name": "isolated"}]),
        )
        self.assertIs(self._read_json(self.out / "isolated" / "summary.json")["structured_valid"], True)
        self.assertFalse(marker.exists())

    def test_run_codex_command_budget_and_malformed_event_telemetry(self):
        commands = [
            {"type": "item.completed", "item": {
                "type": "command_execution", "id": str(index), "exit_code": 0,
            }} for index in range(3)
        ]
        for changed in ([], ["a.py", "b.py"]):
            with self.subTest(modified_files=changed):
                self.out = self.temp / ("changed" if changed else "unchanged")
                events = [*commands, "{bad json", "[]"]
                if changed:
                    events.append({"type": "item.completed", "item": {
                        "type": "file_change", "changes": [{"path": path} for path in [*changed, changed[0]]],
                    }})
                self.env["TEST_CODEX_EVENTS"] = json.dumps(events)
                self._consult_in_process("--max-cmds", 2)
                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, commands=3, modified_files=changed, budget_exceeded=True,
                                            budget_utilization=1.5, malformed_event_lines=2)
                if changed:
                    self.assertIsInstance(summary["cmd_per_modified_file"], float)
                    self.assertEqual(summary["cmd_per_modified_file"], 1.5)
                else:
                    self.assertIsNone(summary["cmd_per_modified_file"])

    def test_attempt_history_preserves_prior_artifacts(self):
        attempts = self.out / "attempts"
        first, second = (attempts / f"attempt-{number:03}" for number in (1, 2))
        names = ("events.jsonl", "last_message.md", "summary.json")
        self.env.update(TEST_CODEX_LAST_MESSAGE="first response",
                        TEST_CODEX_EVENTS=json.dumps([{"type": "heartbeat", "index": 1}]))
        self._consult()
        self.assertEqual(self._read_json(self.out / "summary.json")["attempt_dir"], str(first))
        original = {name: ((first / name).read_bytes(), (first / name).stat().st_mtime_ns) for name in names}

        self.env.update(TEST_CODEX_LAST_MESSAGE="second response",
                        TEST_CODEX_EVENTS=json.dumps([{"type": "heartbeat", "index": 2}]))
        self._consult()
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["attempt_num"], summary["attempt_dir"]), (2, str(second)))
        argv = self._read_json(self.out / "codex-argv.json")
        self.assertEqual(Path(argv[argv.index("-o") + 1]), second / "last_message.md")
        for name, (content, timestamp) in original.items():
            self.assertEqual((first / name).read_bytes(), content)
            self.assertEqual((first / name).stat().st_mtime_ns, timestamp)
            self.assertNotEqual((second / name).read_bytes(), content)
        for key, name in (("events", "events.jsonl"), ("last_message", "last_message.md")):
            self.assertEqual(Path(summary["attempt_artifacts"][key]), second / name)
            self.assertEqual((self.out / name).read_bytes(), (second / name).read_bytes())
        self.assertEqual(sorted(path.name for path in attempts.glob("attempt-*")), [first.name, second.name])

    def test_resume_inherits_model_and_dirs_from_deep_and_external_summaries(self):
        runs = self.temp / "runs"
        writable = self.temp / "extra writable dir"
        writable.mkdir()
        for name, prior_dir, resume_dir in (
            ("deep", runs / "job" / "out with space" / "worker" / "round1", runs / "resume"),
            ("external", self.temp / "nested_job" / "round1", self.temp / "nested_job" / "round2"),
        ):
            with self.subTest(location=name):
                thread_id = f"test-thread-{name}"
                prior = prior_dir / "summary.json"
                prior.parent.mkdir(parents=True)
                data = {"thread_id": thread_id, "model": "gpt-6.2-sol", "add_dirs": [str(writable)]}
                prior.write_text(json.dumps(data), encoding="utf-8")
                os.utime(prior, (1, 1))
                nested = prior_dir / "attempts" / "attempt-001" / "summary.json"
                nested.parent.mkdir(parents=True)
                nested.write_text(json.dumps({**data, "model": "gpt-6.2-astra", "add_dirs": []}),
                                  encoding="utf-8")
                self.assertGreater(nested.stat().st_mtime, prior.stat().st_mtime)

                self.out = resume_dir
                args = ("resume", "--id", thread_id, "--dir", str(self.corpus), "--sandbox", "workspace-write",
                        "--speed", "ultrafast", "--prompt", "Continue.")
                result = (self._run_single(*args, runs_dir=runs) if name == "deep"
                          else self._run_wrapper("run_codex.sh", *args))
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual((summary["model"], summary["speed"], summary["add_dirs"]),
                                 ("gpt-6.2-sol", "ultrafast", [str(writable)]))
                self.assertEqual(summary["provenance"]["model"], {"source": "routed_flag", "value": "gpt-6.2-sol"})
                self.assertEqual(summary["prior_session"]["summary_json"], str(prior))
                self.assertNotIn("downgrading speed", result.stderr)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertIn(thread_id, argv)
                self.assertIn('service_tier="ultrafast"', argv)
                self.assertIn(f"sandbox_workspace_write.writable_roots={json.dumps([str(self.corpus), str(writable)])}",
                              argv)

    def test_resume_reusing_output_links_prior_immutable_summary(self):
        self.env.update(TEST_CODEX_EXIT="17", TEST_CODEX_INPUT_TOKENS="123")
        self._consult(exit_code=17)
        first = self.out / "attempts" / "attempt-001" / "summary.json"
        original = first.read_bytes()

        self.env.update(TEST_CODEX_EXIT="0", TEST_CODEX_INPUT_TOKENS="456")
        self._run_wrapper("run_codex.sh", "resume", "--id", "test-thread", "--dir", self.corpus,
                          "--prompt", "Continue.")
        latest = self._read_json(self.out / "summary.json")
        self.assertEqual((latest["attempt_num"], latest["status"], latest["tokens"]["input"]), (2, "ok", 456))
        self.assertEqual(latest["prior_session"], {
            "summary_json": str(first), "status": "error", "input_tokens": 123,
        })
        self.assertEqual(first.read_bytes(), original)
        prior = self._read_json(Path(latest["prior_session"]["summary_json"]))
        self.assertEqual((prior["attempt_num"], prior["status"], prior["tokens"]["input"]), (1, "error", 123))

    def test_non_git_implement_snapshots_and_verifies_workspace(self):
        (self.corpus / "keep.txt").write_text("before\n")
        (self.corpus / "remove.txt").write_text("remove\n")
        (self.corpus / "binary.dat").write_bytes(b"\0before")
        (self.corpus / ".codex-orchestrator.json").write_text("Untrusted and deliberately invalid.")
        self.out = self.corpus / "artifacts"
        self._stub_action(r"""
            (target / 'keep.txt').write_text('after\n')
            (target / 'remove.txt').unlink()
            (target / 'new.txt').write_text('new')
            (target / 'binary.dat').write_bytes(b'\0after')
            (target / 'ignored.npy').write_bytes(b'ignored')
        """)
        argv = [sys.executable, "-B", "-c",
                r"from pathlib import Path; assert Path('keep.txt').read_text() == 'after\n'"]
        self._run_wrapper(
            "run_codex.sh", "implement", "--dir", self.corpus, "--prompt", "Update these files.",
            "--allowed-path", "*.txt", "--allowed-path", "binary.dat",
            "--protected-path", ".codex-orchestrator.json", "--verify-cmd", json.dumps(argv),
            "--verify-timeout", "10", "--verify-isolate-home",
            "--no-clarity-footer", "--max-cmds", "0",
        )
        summary = self._read_json(self.out / "summary.json")
        prompt = (self.out / "effective_prompt.md").read_text()
        self.assertIn('## Protected Paths\n\nDo not change paths matching these patterns:\n- ".codex-orchestrator.json"\n', prompt)
        self.assertNotIn("## Protected Test Paths", prompt)
        diff = self._read_json(self.out / "non_git_diff.json")
        verification = self._read_json(self.out / "verification.json")
        self.assertEqual(verification["trust_mode"], "local_host_user_isolated_home")
        self.assertIs(verification["home_isolated"], True)
        self.assertIs(summary["worktree"], False)
        self.assertTrue(summary["path_policy"]["ok"])
        self.assert_fields(diff, added=["new.txt"], modified=["binary.dat", "keep.txt"], deleted=["remove.txt"],
                                 changed_files=["binary.dat", "keep.txt", "new.txt", "remove.txt"],
                                 text_diff_omitted=["binary.dat"])
        patch = (self.out / "changes.patch").read_text()
        self.assertIn("-before\n+after\n", patch)
        self.assertIn("--- /dev/null\n+++ b/new.txt", patch)
        self.assertIn("--- a/remove.txt\n+++ /dev/null", patch)
        self.assertNotIn("binary.dat", patch)
        self.assertIs(verification["non_git"], True)
        self.assertIs(verification["ok"], True)
        self.assertIsNone(verification["base_oid"])
        for key in ("candidate_tree_oid", "reconstructed_tree_oid"):
            self.assertEqual(verification[key], diff["snapshot_digest"])

    def test_non_git_policy_and_explicit_preset(self):
        contract = self.corpus / ".codex-orchestrator.json"
        contract.write_text(json.dumps({"verify_commands": {"unit": [sys.executable, "-B", "-c", "print('ran')"]}}))
        args = ("run_codex.sh", "implement", "--dir", self.corpus, "--prompt", "Implement.", "--verify-preset", "unit")
        for status, action, policy in (
            ("protected_path_violation", "(target / 'protected.txt').touch()", "--protected-path"),
            ("scope_violation", "(target / 'out-of-scope.txt').touch()", "--allowed-path"),
        ):
            with self.subTest(status=status):
                self.out = self.temp / status
                self._stub_action(action)
                self._run_wrapper(*args, "--contract", contract, policy, "protected.txt", exit_code=5)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["status"], status)
                self.assertEqual(summary["contract_source"], f"file:{contract}")
                proof = self._read_json(self.out / "verification.json")
                self.assertEqual(proof["exit_code"], 5)
                self.assertEqual(proof["stdout_tail"], "")

    def test_non_git_review_uses_read_only_inventory(self):
        (self.corpus / "notes.md").touch()
        args = ("run_codex.sh", "review", "--dir", self.corpus)
        self._run_wrapper(*args)
        summary = self._read_json(self.out / "summary.json")
        argv = self._read_json(self.out / "codex-argv.json")
        prompt = (self.out / "review_prompt.md").read_text()
        self.assertEqual((summary["review_engine"], summary["max_cmds"]), ("read-only-exec", 16))
        self.assertIn("--skip-git-repo-check", argv)
        self.assertIn("notes.md", prompt)
        self.assertNotIn("git diff", prompt)
        self.out = self.temp / "tree-review"
        self._run_wrapper(*args, "--tree")
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["review_target"], summary["review_engine"]), ("tree", "read-only-exec"))
        self.assertIn("notes.md", (self.out / "review_prompt.md").read_text())

    def test_resume_last_inherits_matching_non_ephemeral_session(self):
        extra = self.temp / "extra"
        extra.mkdir()
        session = {
            "thread_id": "last-stub-thread", "dir": str(self.corpus), "model": "gpt-6.2-astra",
            "effort": "max",
            "add_dirs": [str(extra)], "tokens": {"input": 1_000_000}, "status": "timeout",
        }
        now = time.time()
        for index, update in enumerate(({}, {"ephemeral": True}, {"dir": str(extra)}, {"thread_id": "unknown"})):
            path = self.temp / f"prior-{index}" / "summary.json"
            path.parent.mkdir()
            path.write_text(json.dumps({**session, **update}))
            os.utime(path, (now + index, now + index))
        result = self._run_wrapper("run_codex.sh", "resume", "--last", "--sandbox", "workspace-write",
                                   "--dir", self.corpus, "--prompt", "Continue.")
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["model"], session["model"])
        self.assertEqual((summary["effort"], summary["speed"]), (session["effort"], "fast"))
        self.assertEqual(summary["add_dirs"], [str(extra)])
        self.assertEqual(summary["resume_bloat_reasons"], [
            "prior uncached input tokens (1,000,000) >= 500,000", "prior session ended with status 'timeout'",
        ])
        self.assertIn("resuming thread last-stub-thread", result.stderr)
        argv = self._read_json(self.out / "codex-argv.json")
        self.assertIn(session["thread_id"], argv)
        self.assertEqual(argv[argv.index("-m") + 1], session["model"])
        self.assertIn('model_reasoning_effort="max"', argv)
        self.assertIn('service_tier="fast"', argv)


class SingleRunnerGitTests(CodexGitTestCase):
    def test_unborn_head_diagnostic_when_implement_requires_a_commit(self):
        repo = self.temp / "unborn"
        self._git(self.temp, "init", "-q", repo)
        for option in ("--worktree", "--allowed-path"):
            with self.subTest(option=option):
                args = [option] if option == "--worktree" else [option, "existing.txt"]
                self._run_single(
                    "implement", "--dir", repo, "--prompt", "Edit existing.txt.", *args,
                    real_git=True, exit_code=2,
                    error="Git repository has an unborn HEAD (no commits yet); create an initial commit "
                          "(e.g. git commit -m init) or run in a plain non-Git directory",
                )

    def test_in_place_implement_diff_uses_dirty_tree_as_baseline(self):
        nested = self.repo / "nested"
        nested.mkdir()
        lines = [f"original {number}\n" for number in range(1, 16)]
        file_a = self.repo / "A.txt"
        file_a.write_text("".join(lines))
        self._commit_fixture()
        lines[0] = "pre-existing staged edit\n"
        file_a.write_text("".join(lines))
        self._git(self.repo, "add", "A.txt")
        lines[0] = "pre-existing unstaged edit\n"
        file_a.write_text("".join(lines))
        (self.repo / "B.txt").write_text("untouched dirty file\n")
        index = self.repo / ".git" / "index"
        before = index.read_bytes()
        self._stub_action("""
            file_a = target.parent / "A.txt"
            file_a.write_text(file_a.read_text().replace("original 10\\n", "changed 10\\n"))
            (target.parent / "C.txt").write_text("new file\\n")
        """)

        self._run_wrapper("run_codex.sh", "implement", "--dir", nested, "--prompt", "Update A.txt and add C.txt.")

        summary = self._read_json(self.out / "summary.json")
        patch_meta = summary["patch"]
        self.assertEqual(patch_meta["basis"], "pre_run_tree")
        self.assertEqual(patch_meta["capture_status"], "complete")
        self.assertEqual(patch_meta["changed_files"], ["A.txt", "C.txt"])
        self.assertNotIn("custody_verified", patch_meta)
        self.assertEqual(index.read_bytes(), before)
        patch = (self.out / "changes.patch").read_text()
        self.assertIn("-original 10\n+changed 10\n", patch)
        self.assertIn("+++ b/C.txt\n", patch)
        self.assertIn("+new file\n", patch)
        self.assertNotIn("pre-existing", patch)
        self.assertNotIn("B.txt", patch)
        self.assertEqual(Path(summary["attempt_artifacts"]["patch_file"]).read_text(), patch)

    def test_only_writable_resume_observes_changes(self):
        args = ("resume", "--id", "test-thread", "--dir", self.repo, "--prompt", "Continue.")
        self._stub_action("(target / 'A.txt').write_text('resumed edit\\n')\n")
        self._run_wrapper("run_codex.sh", *args, "--sandbox", "workspace-write")
        first = self._read_json(self.out / "summary.json")
        self.assertEqual(first["patch"]["changed_files"], ["A.txt"])
        self.assertIn("+resumed edit\n", (self.out / "changes.patch").read_text())

        self._stub_action("(target / 'A.txt').write_text('read-only stub edit\\n')\n")
        self._run_wrapper("run_codex.sh", *args, "--sandbox", "read-only")
        self.assertNotIn("patch", self._read_json(self.out / "summary.json"))
        self.assertFalse((self.out / "changes.patch").exists())
        self.assertTrue(Path(first["patch"]["patch_file"]).is_file())

    def test_in_place_observation_supports_unborn_head_with_or_without_index(self):
        self._stub_action("(target / 'existing.txt').write_text('worker edit\\n')\n")
        for staged in (False, True):
            with self.subTest(staged=staged):
                repo = self.temp / f"unborn-{staged}"
                self._git(self.temp, "init", "-q", repo)
                (repo / "existing.txt").write_text("pre-run content\n")
                index = repo / ".git" / "index"
                if staged:
                    self._git(repo, "add", "existing.txt")
                before = index.read_bytes() if staged else None
                self._run_wrapper("run_codex.sh", "implement", "--dir", repo, "--prompt", "Edit existing.txt.")
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["patch"]["capture_status"], "complete")
                self.assertEqual(summary["patch"]["changed_files"], ["existing.txt"])
                self.assertIn("-pre-run content\n+worker edit\n", (self.out / "changes.patch").read_text())
                self.assertEqual(index.read_bytes() if index.exists() else None, before)

    def test_in_place_observation_excludes_tracked_and_untracked_output_files(self):
        self.out = self.repo / "runs[1]"
        self.out.mkdir()
        (self.out / "tracked.txt").write_text("original artifact\n")
        self._commit_fixture()
        (self.out / "tracked.txt").write_text("staged artifact\n")
        self._git(self.repo, "add", "runs[1]/tracked.txt")
        (self.out / "tracked.txt").write_text("unstaged artifact\n")
        self._stub_action("""
            (target / "runs[1]" / "tracked.txt").write_text("modified tracked artifact\\n")
            (target / "runs[1]" / "untracked.txt").write_text("new artifact\\n")
            sibling = target / "runs1"
            sibling.mkdir()
            (sibling / "source.txt").write_text("real source\\n")
        """)

        self._run_wrapper("run_codex.sh", "implement", "--dir", self.repo, "--prompt", "Add source.txt.")

        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["patch"]["changed_files"], ["runs1/source.txt"])
        patch = (self.out / "changes.patch").read_text()
        self.assertIn("+real source\n", patch)
        self.assertNotIn("runs[1]", patch)

    def test_in_place_observation_skips_oversized_patch_and_removes_previous_alias(self):
        args = ("implement", "--dir", self.repo, "--prompt", "Update files.")
        self._stub_action("(target / 'A.txt').write_text('first edit\\n')\n")
        self._run_wrapper("run_codex.sh", *args)
        first = self._read_json(self.out / "summary.json")
        self.assertTrue((self.out / "changes.patch").is_file())
        self._stub_action("(target / 'big.txt').write_text(('x' * 1023 + '\\n') * 9216)\n")

        self._run_wrapper("run_codex.sh", *args)

        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["status"], summary["exit_code"]), ("ok", 0))
        self.assertEqual(summary["patch"]["capture_status"], "skipped")
        self.assertEqual(summary["patch"]["reason"], "patch exceeded 8388608 byte limit")
        self.assertEqual(summary["patch"]["changed_files"], ["big.txt"])
        self.assertFalse((self.out / "changes.patch").exists())
        self.assertNotIn("patch_file", summary["attempt_artifacts"])
        self.assertEqual(list(Path(summary["attempt_dir"]).glob("*changes.patch*")), [])
        self.assertTrue(Path(first["patch"]["patch_file"]).is_file())

    def test_in_place_observation_preserves_nonzero_exit_and_writes_empty_patch_for_no_change(self):
        args = ("implement", "--dir", self.repo, "--prompt", "Update A.txt.")
        self.env["TEST_CODEX_EXIT"] = "17"
        self._stub_action("(target / 'A.txt').write_text('partial edit\\n')\n")
        self._run_wrapper("run_codex.sh", *args, exit_code=17)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["status"], summary["exit_code"]), ("error", 17))
        self.assertIs(summary["patch"]["partial"], True)
        self.assertIn("+partial edit\n", (self.out / "changes.patch").read_text())

        self.env["TEST_CODEX_EXIT"] = "0"
        self._run_wrapper("run_codex.sh", *args)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["patch"]["capture_status"], "complete")
        self.assertEqual(summary["patch"]["patch_bytes"], 0)
        self.assertEqual(summary["patch"]["changed_files"], [])
        self.assertNotIn("partial", summary["patch"])
        self.assertEqual((self.out / "changes.patch").read_bytes(), b"")

    def test_run_codex_allows_self_hosting_with_worktree_flag(self):
        # Run from a committed copy so the test creates worktrees only in its own Git repository.
        scripts = self.repo / SCRIPTS.relative_to(ROOT)
        shutil.copytree(SCRIPTS, scripts)
        shutil.copytree(PROFILES.parent, scripts.parent / "config")
        self._commit_fixture()
        launcher = scripts / "run_codex.sh"
        self._run_wrapper(
            launcher, "implement", "--dir", self.repo, "--prompt", "Inspect the target.", "--worktree",
        )
        argv = self._read_json(self.out / "codex-argv.json")
        summary = self._read_json(self.out / "summary.json")
        worker = argv[argv.index("-C") + 1]
        self.assertNotEqual(Path(worker).resolve(), self.repo)
        self.assertEqual(Path(worker), Path(summary["worktree_dir"]))
        self.assertNotIn("--worktree", argv)
        self.assertIs(summary["worktree"], True)
        self.assertIs(summary["worktree_preserved"], False)
        self.assertIs(summary["patch"]["custody_verified"], True)
        self.assertEqual(summary["patch"]["basis"], "base_oid")

    def test_run_codex_review_image_selects_read_only_exec(self):
        image = self._image()
        repo = self.repo
        self._run_wrapper("run_codex.sh", "review", "--dir", repo, "--image", image)
        self._assert_exec_argv(self.out, target=repo, image=image.resolve())
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["review_engine"], "read-only-exec")

    def test_run_codex_review_uses_dedicated_review_schema(self):
        repo = self.repo
        review_schema = REFERENCES / "review-output-schema.json"
        receipt = {
            "verdict": "needs_revision", "summary": "The preview exposes implementation prose.",
            "findings": [{
                "severity": "P1", "category": "Output contract", "location": "runner.py:12",
                "issue": "The preview prints the complete report.",
                "impact": "The caller receives internal shorthand.",
                "suggested_fix": "Print the collection count and the report path.",
            }],
            "verification": [{"command": "git diff --check", "exit_code": 0, "key_output": "The check passed."}],
            "unverified_areas": ["Live model output was unavailable."],
        }
        self.env["TEST_CODEX_LAST_MESSAGE"] = json.dumps(receipt)
        result = self._run_wrapper("run_codex.sh", "review", "--dir", repo, "--structured", "--stdout-mode", "compact")
        self._assert_exec_argv(self.out, target=repo, schema=review_schema.resolve())
        summary = self._read_json(self.out / "summary.json")
        self.assert_fields(summary, review_engine="read-only-exec", structured_valid=True, clarity_footer=True)
        self.assertIn("findings=1 (P1=1)", result.stdout)
        prompt = (Path(summary["attempt_dir"]) / "review_prompt.md").read_text(encoding="utf-8")
        self.assertIn("## Output Clarity Contract", prompt)

        self.out = self.temp / "invalid-review"
        self.env["TEST_CODEX_LAST_MESSAGE"] = json.dumps({**receipt, "findings": [
            {**receipt["findings"][0], "severity": "P4"},
        ]})
        self._run_wrapper("run_codex.sh", "review", "--dir", repo, "--structured", exit_code=3)

        self.out = self.temp / "native-review"
        del self.env["TEST_CODEX_LAST_MESSAGE"]
        self._run_wrapper("run_codex.sh", "review", "--dir", repo, "--uncommitted")
        argv = self._read_json(self.out / "codex-argv.json")
        self.assertIn("--uncommitted", argv)
        self.assertEqual(argv.count('model_reasoning_summary="detailed"'), 1)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["review_engine"], "native-review")
        self.assertIs(summary["clarity_footer"], False)
        self.assertFalse((Path(summary["attempt_dir"]) / "review_prompt.md").exists())

    def test_git_tree_review_includes_clean_tracked_and_untracked_files(self):
        nested = self.repo / "subdir"
        nested.mkdir()
        (self.repo / "untracked.txt").touch()
        (self.repo / "ignored").mkdir()
        self._git(self.repo, "config", "core.excludesFile", self.temp / "excludes")
        (self.temp / "excludes").write_text("ignored/\n")
        (self.repo / "ignored" / "secret.txt").touch()
        for number in range(85):
            (self.repo / f"z{number:02d}.txt").touch()

        self._run_wrapper("run_codex.sh", "review", "--dir", nested, "--tree")
        summary = self._read_json(self.out / "summary.json")
        argv = self._read_json(self.out / "codex-argv.json")
        prompt = (self.out / "review_prompt.md").read_text()
        self.assertEqual((summary["review_target"], summary["review_engine"]), ("tree", "read-only-exec"))
        self.assertEqual(argv[1], "exec")
        self.assertNotIn("--tree", argv)
        self.assertIn("Review the entire repository working tree in place.", prompt)
        self.assertIn("do not restrict the review to uncommitted diffs.", prompt)
        self.assertIn("Run repository-wide inspection from", prompt)
        snapshot = prompt.split("Compact Git snapshot\n\n")[1].split("\n## Instruction Precedence")[0]
        self.assertLessEqual(len(snapshot.splitlines()), 80)
        self.assertIn("    ?? untracked.txt\n", snapshot)
        self.assertIn("    A.txt\n", snapshot)
        self.assertNotIn("ignored/secret.txt", snapshot)

    def test_run_codex_implement_announces_host_verification_first(self):
        self._stub_action("(target / 'A.txt').write_text('verified change\\n', encoding='utf-8')\n")
        verify_argv = [
            "python3", "-B", "-c",
            "from pathlib import Path; assert Path('A.txt').read_text() == 'verified change\\n'",
        ]
        result = self._run_wrapper(
            "run_codex.sh", "implement", "--dir", self.repo, "--prompt", "Update A.txt.",
            "--worktree", "--structured", "--verify-cmd", json.dumps(verify_argv),
        )
        summary = self._read_json(self.out / "summary.json")
        self.assertIs(summary["worktree_preserved"], False)
        self.assertFalse(Path(summary["worktree_dir"]).exists())
        self.assertEqual(summary["stdout_mode"], "facts")
        self.assertIs(summary["structured_valid"], True)
        receipt = self._read_json(self.out / "last_message.md")
        self.assertEqual(receipt["summary"], "Stub response")
        host, preview = result.stdout.split("--- last_message ---\n", 1)
        self.assertIn('host_changed_files: 1 ["A.txt"]\n', host)
        self.assertRegex(host, r"(?m)^patch_file: .+\n")
        self.assertRegex(host, r"(?m)^patch_bytes: [1-9]\d*\n")
        self.assertIn("host_verification: ok=true exit_code=0 ", host)
        self.assertIn("[facts preview:", preview)
        self.assertNotIn(receipt["summary"], result.stdout)

        self.assertIs(summary["worktree"], True)
        self.assertEqual(self._git(self.repo, "worktree", "list", "--porcelain").count(b"worktree "), 1)
        self.assertEqual((self.repo / "A.txt").read_text(), "base A.txt\n")
        patch = summary["patch"]
        self.assertIs(patch["custody_verified"], True)
        self.assertEqual(patch["changed_files"], ["A.txt"])
        patch_file = Path(patch["patch_file"])
        self.assertEqual(patch_file.name, "changes.patch")
        self._git(self.repo, "apply", "--check", patch_file)

    def test_implement_keep_worktree_prints_shell_quoted_patch_hint(self):
        self.out = self.temp / "artifact path"
        self._stub_action("(target / 'A.txt').write_text('kept workspace\\n')\n")
        result = self._run_wrapper(
            "run_codex.sh", "implement", "--dir", self.repo, "--prompt", "Update A.txt.",
            "--worktree", "--keep-worktree",
        )
        summary = self._read_json(self.out / "summary.json")
        worker = Path(summary["worktree_dir"])
        self.addCleanup(self._remove_worker, worker)
        self.assertIs(summary["worktree_preserved"], True)
        self.assertTrue(worker.is_dir())
        self.assertIn(b"\ndetached\n", self._git(self.repo, "worktree", "list", "--porcelain"))
        self.assertIs(summary["patch"]["custody_verified"], True)
        self.assertIn(f"worktree_dir: {worker}", result.stdout)
        hint = next(line.removeprefix("Apply the patch with ") for line in result.stdout.splitlines()
                    if line.startswith("Apply the patch with "))
        self.assertEqual(shlex.split(hint), ["git", "-C", str(self.repo), "apply", summary["patch"]["patch_file"]])
