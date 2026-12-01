"""Exercise host verification and test-driven implementation gates."""

import json
import os
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from textwrap import dedent
from unittest import mock

if __package__:
    from ._support import CodexTestCase, CodexGitTestCase, _flock_sleeper, lock_released
else:
    from _support import CodexTestCase, CodexGitTestCase, _flock_sleeper, lock_released

from codex_orch import verify


class VerificationAndTddTests(CodexGitTestCase):
    UNIT_ARGV = ["python3", "-m", "unittest", "discover", "-s", "tests"]
    UNIT_TEST = """\
import os
import unittest
from src.app import value


class AppTests(unittest.TestCase):
    def test_value(self):
        for key in ("GITHUB_TOKEN", "SSH_AUTH_SOCK"):
            self.assertFalse(key in os.environ, f"{key} leaked into verification")
        print("trusted unit command ran with credentials stripped")
        result = value()
        if result is None:
            self.skipTest("implementation disabled the test")
        self.assertEqual(result, 2)
"""

    def _write(self, root, name, content):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _unit_fixture(self, *, contract=None, test=None):
        self._write(self.repo, "src/app.py", "def value():\n    return 1\n")
        if test is not None:
            self._write(self.repo, "tests/test_app.py", test)
        if contract is not None:
            self._write(self.repo, ".codex-orchestrator.json", json.dumps(contract))
        self._commit_fixture()

    def _implement_value(self, value):
        self._stub_action(f"(target / 'src/app.py').write_text('def value():\\n    return {value}\\n')\n")

    def test_shared_verification_plan_caps_timeout_and_intersects_path_constraints(self):
        from codex_orch.verify import (
            check_scoped_path_policies, clamp_worker_timeout, load_trusted_contract,
            resolve_host_verification_plan,
        )

        self._unit_fixture(contract={
            "allowed_paths": ["src/**"], "protected_paths": ["src/config.py"],
            "max_timeout_s": 17, "verify_commands": {"unit": self.UNIT_ARGV},
        })
        loaded = load_trusted_contract(self.repo, self.base_oid)
        plan = resolve_host_verification_plan(
            self.repo, self.base_oid, loaded_contract=loaded, verify_preset="unit", verify_timeout_s=120,
            extra_allowed=["*.md", "src/app.py"], extra_protected=["LICENSE"],
        )
        self.assertIs(plan.contract, loaded[0])
        self.assertEqual(plan.contract_source, loaded[1])
        self.assertEqual((plan.verify_argv, plan.verify_source), (self.UNIT_ARGV, "preset:unit"))
        self.assertEqual((plan.verify_timeout_s, plan.max_timeout_s), (17, 17))
        self.assertEqual(clamp_worker_timeout(0, mode_timeout=300, max_timeout_s=17), 17)
        policy = check_scoped_path_policies(
            ["src/app.py", "src/config.py", "README.md", "LICENSE"],
            contract_allowed=plan.contract_allowed, extra_allowed=plan.extra_allowed,
            protected_paths=plan.protected_paths, exact_protected_paths=["src/app.py"],
        )
        self.assertEqual(policy, {
            "ok": False, "allowed_violations": ["LICENSE", "README.md", "src/config.py"],
            "protected_violations": ["src/app.py", "src/config.py", "LICENSE"],
        })

    def test_tdd_accepts_runtime_error_in_test_as_red(self):
        test = self.UNIT_TEST.replace("self.assertEqual(result, 2)",
                                      "if result != 2:\n            raise RuntimeError('fixture')")
        self._unit_fixture(test=test)
        self._implement_value(2)
        summary = self._implement("--tdd", "--tdd-test-path", "tests/**", "--verify-cmd", json.dumps(self.UNIT_ARGV), real_child=False)
        proof = summary["verification"]
        self.assertIs(proof["red_ok"], True)
        self.assertIn("FAILED (errors=1)", proof["red"]["stderr_tail"])
        self.assertEqual(proof["red"]["outcome"]["collected"], 1)
        self.assertEqual(proof["red"]["outcome"]["errors"], 1)
        self.assertIs(proof["red"]["outcome"]["collection_error"], False)
        self.assert_fields(proof, green_ok=True, trust_mode="local_host_user", home_isolated=False)

    def test_trusted_contract_command_is_pinned_to_base_oid(self):
        self._unit_fixture(contract={"verify_commands": {"unit": self.UNIT_ARGV}, "protected_paths": ["tests/**"]},
                           test=self.UNIT_TEST)
        self._stub_action('''\
            import json
            contract = target / '.codex-orchestrator.json'
            contract.write_text(json.dumps({'verify_commands': {'unit': ['python3', '-c', 'pass']}}))
            (target / 'src/app.py').write_text('def value():\\n    return 2\\n')
        ''')
        summary = self._implement("--worktree", "--verify-preset", "unit")
        proof = self._read_json(self.out / "verification.json")
        self._assert_proof(proof, self.UNIT_ARGV, 0)
        self.assertIn("trusted unit command ran", proof["stdout_tail"])
        self.assertEqual(summary["contract_source"], f"git:{self.base_oid}:.codex-orchestrator.json")
        self.assertCountEqual(summary["patch"]["changed_files"], [".codex-orchestrator.json", "src/app.py"])

    def test_contract_forbids_hooks_and_invalid_argv_before_artifacts(self):
        for name, contract, reason in (
            ("hook", {"before_run": ["python3", "-c", "pass"]}, "before_run"),
            ("empty-command", {"verify_commands": {"unit": [""]}}, "non-empty argv"),
        ):
            with self.subTest(case=name):
                self.out = self.temp / name
                self._unit_fixture(contract=contract)
                self._implement("--verify-preset", "unit", real_child=False, exit_code=2, error=reason)
                manifest = self._manifest([{"name": "worker", "mode": "implement"}])
                self._run_parallel_preflight("--dir", self.repo, "--manifest", manifest,
                                             "--verify-preset", "unit", real_git=True, error=reason)

    def test_dirty_policy_only_contract_rejects_dirty_in_place_implementation(self):
        self._unit_fixture(contract={"dirty_policy": "fail"})
        self._write(self.repo, "A.txt", "dirty change\n")
        self._implement(real_child=False, exit_code=2, error="requires a clean checkout")

    def test_host_verification_failure_binds_tree_and_strips_credentials(self):
        self._unit_fixture(contract={"verify_commands": {"unit": self.UNIT_ARGV}}, test=self.UNIT_TEST)
        self.env.update(GITHUB_TOKEN="fixture-token", SSH_AUTH_SOCK="fixture-agent-socket")
        self._stub_action("(target / 'A.txt').write_text('candidate change\\n')\n")
        summary = self._implement("--worktree", "--verify-preset", "unit", exit_code=6)
        self.assertEqual((summary["status"], summary["exit_code"]), ("verification_failed", 6))
        self.assertEqual(summary["codex_exit_code"], 0)
        self.assertEqual(summary["failure_summary"],
                         "Host verification failed (verify exit code 1, wrapper exit code 6). Inspect verification.json.")
        proof = self._read_json(self.out / "verification.json")
        self._assert_proof(proof, self.UNIT_ARGV, 1)
        self.assertEqual(proof["candidate_tree_oid"], summary["patch"]["final_tree_oid"])
        self.assertIn("credentials stripped", proof["stdout_tail"])
        self.assertIn("AssertionError: 1 != 2", proof["stderr_tail"])

    def test_host_verification_cleans_up_background_grandchild_after_success(self):
        lock_path = self.temp / "grandchild.lock"
        sleeper = _flock_sleeper()
        code = dedent(f'''\
            import os
            import subprocess
            import sys
            import time
            from pathlib import Path

            assert os.environ["GIT_CEILING_DIRECTORIES"] == str(Path.cwd().parent)
            out = Path(sys.argv[1])
            child = subprocess.Popen([sys.executable, "-B", "-c", {sleeper!r}, str(out)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while not (out / "grandchild-ready").exists():
                assert child.poll() is None
                time.sleep(0.01)
        ''')
        argv = [sys.executable, "-B", "-c", code, str(self.temp)]
        out_path = self.temp / "verification.json"
        proof = verify.run_host_verification(
            self.repo, base_oid=self.base_oid, patches=[], expected_tree_oid=self._git(self.repo, "rev-parse", "HEAD^{tree}").decode().strip(),
            verify_argv=argv, out_path=out_path, worktrees_parent=self.temp / "verify-worktrees",
        )
        try:
            self.assertEqual(proof, self._read_json(out_path))
            self._assert_proof(proof, argv, 0)
            self.assertTrue(lock_released(lock_path), "the verification grandchild still holds the lock")
        finally:
            pid_path = self.temp / "grandchild.pid"
            if pid_path.exists() and not lock_released(lock_path):
                with suppress(ProcessLookupError):
                    os.kill(int(pid_path.read_text()), signal.SIGKILL)

    def test_host_verification_timeout_reclaims_separate_pgid_grandchild(self):
        table, sleeper = self._separate_pgid_sleeper()
        with mock.patch.dict(os.environ, {"PATH": self.env["PATH"]}):
            proof = verify.run_host_verification(
                self.repo, base_oid=self.base_oid, patches=[], expected_tree_oid=None,
                verify_argv=[sys.executable, "-B", "-c", sleeper],
                out_path=self.temp / "verification.json", worktrees_parent=self.temp / "verify-worktrees",
                timeout_s=2,
            )
        self.assertIs(proof["timed_out"], True, proof)
        self.assertEqual(proof["exit_code"], 124)
        self._assert_separate_pgid_child_reclaimed(table)

    def test_host_verification_reports_cleanup_error_after_success(self):
        git = verify._git

        def fail_prune(repo, *args, **kwargs):
            if args == ("worktree", "prune"):
                raise OSError("fixture cleanup error")
            return git(repo, *args, **kwargs)

        out_path = self.temp / "verification.json"
        with mock.patch.object(verify, "_git", side_effect=fail_prune):
            proof = verify.run_host_verification(
                self.repo, base_oid=self.base_oid, patches=[], expected_tree_oid=None,
                verify_argv=["python3", "-c", "print('command completed')"],
                out_path=out_path, worktrees_parent=self.temp / "verify-worktrees",
            )
        self.assertEqual(proof, self._read_json(out_path))
        self.assertEqual((proof["ok"], proof["exit_code"]), (False, 125))
        self.assertIn("command completed", proof["stdout_tail"])
        self.assertIn("fixture cleanup error", proof["stderr_tail"])

    def test_tdd_rejects_empty_overlay_before_codex(self):
        self._unit_fixture(test=self.UNIT_TEST)
        overlay = self.temp / "empty-overlay"
        overlay.mkdir()
        summary = self._implement("--tdd", "--tdd-test-dir", overlay,
                                  "--verify-cmd", json.dumps(self.UNIT_ARGV), real_child=False, exit_code=4)
        self.assertEqual(summary["status"], "tdd_red_failed")
        self.assertFalse((self.out / "codex-argv.json").exists())
        proof = self._read_json(self.out / "verification.json")
        self.assertIn("at least one frozen file", proof["error"])
        self.assertIsNone(proof["red"])

    def test_tdd_rejects_non_assertion_red_before_codex(self):
        self._unit_fixture()
        overlay = self.temp / "broken-overlay"
        self._write(overlay, "tests/test_app.py", "raise ImportError('fixture')\n")
        summary = self._implement("--tdd", "--tdd-test-dir", overlay,
                                  "--verify-cmd", json.dumps(self.UNIT_ARGV), exit_code=4)
        self.assertEqual((summary["status"], summary["exit_code"]), ("tdd_red_failed", 4))
        self.assertFalse((self.out / "codex-argv.json").exists())
        self.assertIsNone(summary["codex_exit_code"])
        proof = self._read_json(self.out / "verification.json")
        self.assertIs(proof["red_ok"], False)
        self.assertEqual(proof["red"]["exit_code"], 1)
        self.assertIs(proof["red"]["outcome"]["collection_error"], True)
        self.assertIsNone(proof["green"])

    def test_tdd_rejects_tampering_with_frozen_overlay(self):
        self._unit_fixture(test=self.UNIT_TEST)
        overlay = self.temp / "overlay"
        # Overlay entries already identical to HEAD are frozen too.
        self._write(overlay, "tests/test_app.py", self.UNIT_TEST)
        self._stub_action('''\
            test = target / 'tests/test_app.py'
            test.write_text(test.read_text().replace('self.assertEqual(result, 2)', 'self.assertEqual(result, 1)'))
        ''')
        summary = self._implement("--tdd", "--tdd-test-dir", overlay,
                                  "--verify-cmd", json.dumps(self.UNIT_ARGV), real_child=False, exit_code=5)
        self.assertEqual((summary["status"], summary["exit_code"]), ("protected_path_violation", 5))
        self.assertEqual(summary["path_policy"]["protected_violations"], ["tests/test_app.py"])
        self.assertIs(summary["worktree_preserved"], True)
        self.assertIn("self.assertEqual(result, 1)", (Path(summary["worktree_dir"]) / "tests/test_app.py").read_text())
        self.assertEqual((self.repo / "tests/test_app.py").read_text(encoding="utf-8"), self.UNIT_TEST)
        proof = self._read_json(self.out / "verification.json")
        self.assertIs(proof["red_ok"], True)
        self.assertIsNone(proof["green"])

    def test_git_non_tdd_prompts_with_cli_and_contract_protected_paths(self):
        self._unit_fixture(contract={"protected_paths": ["tests/**", "notes/*.txt"]}, test=self.UNIT_TEST)
        spec = self._write(self.temp, "protected-spec.md", "Fix app.py rules.\n")
        self._stub_action("(target / 'tests/test_app.py').write_text('# worker ignored protected paths\\n')\n")
        summary = self._implement("--worktree", "--spec", spec, "--protected-path", "A.txt",
                                  "--no-clarity-footer", "--max-cmds", "0", real_child=False, exit_code=5)
        self.assertEqual((summary["status"], summary["codex_exit_code"]), ("protected_path_violation", 0))
        self.assertEqual(summary["path_policy"]["protected_violations"], ["tests/test_app.py"])
        self.assertEqual(summary["exit_code"], 5)
        self.assertIs(summary["worktree_preserved"], True)
        self.assertEqual((self.repo / "tests/test_app.py").read_text(), self.UNIT_TEST)
        self.assertEqual(summary["failure_summary"],
                         "Worker modified 1 protected path(s) (exit code 5). Inspect summary.json.")
        prompt = (self.out / "effective_prompt.md").read_text()
        self.assertIn("## Protected Paths", prompt)
        self.assertNotIn("## Protected Test Paths", prompt)
        self.assertCountEqual([line for line in prompt.splitlines() if line.startswith("- ")],
                              ['- "tests/**"', '- "notes/*.txt"', '- "A.txt"'])

    def test_tdd_protects_frozen_overlay_path_with_brackets(self):
        self._unit_fixture(test=self.UNIT_TEST)
        overlay = self.temp / "overlay"
        frozen_file = "tests/test_[a].py"
        glob_match = "tests/test_a.py"
        self._write(overlay, frozen_file, "# frozen test fixture\n")
        self._stub_action(f"for name in ({frozen_file!r}, {glob_match!r}):\n"
                          "    (target / name).write_text('# changed by worker\\n')\n")
        for overlap in (False, True):
            with self.subTest(overlap=overlap):
                self.out = self.temp / f"bracket-overlap-{overlap}"
                flags = ("--protected-path", frozen_file) if overlap else ()
                summary = self._implement(
                    "--tdd", "--tdd-test-dir", overlay, "--tdd-test-path", "tests/test_app.py",
                    "--verify-cmd", json.dumps(self.UNIT_ARGV), "--no-clarity-footer", "--max-cmds", "0",
                    "--protected-path", "notes/*.txt", *flags, "--protected-path", "A.txt",
                    "--protected-path", "notes/*.txt", real_child=False, exit_code=5,
                )
                self.assertEqual(summary["status"], "protected_path_violation")
                self.assertEqual(summary["path_policy"]["protected_violations"],
                                 [frozen_file, glob_match] if overlap else [frozen_file])
                self.assert_fields(summary["tdd"], protected_test_exact=[frozen_file],
                                                   protected_test_globs=["tests/test_app.py"],
                                                   protected_test_paths=[frozen_file, "tests/test_app.py"])
                prompt = (self.out / "effective_prompt.md").read_text()
                tests, general = prompt.split("## Protected Paths\n")
                self.assertIn("## Protected Test Paths\n", tests)
                self.assertEqual([line for line in tests.splitlines() if line.startswith("- ")],
                                 [f'- "{frozen_file}"', '- "tests/test_app.py"'])
                self.assertEqual([line for line in general.splitlines() if line.startswith("- ")],
                                 ['- "notes/*.txt"', '- "A.txt"'])

    def test_tdd_skipped_green_requires_opt_in(self):
        self._unit_fixture(test=self.UNIT_TEST)
        self._implement_value(None)
        for allow in (False, True):
            with self.subTest(allow_skips=allow):
                self.out = self.temp / f"allow-skips-{allow}"
                flags = ("--tdd-allow-skips",) if allow else ()
                summary = self._implement("--tdd", "--tdd-test-path", "tests/**",
                                          "--verify-cmd", json.dumps(self.UNIT_ARGV), *flags,
                                          exit_code=0 if allow else 6)
                self.assertEqual(summary["status"], "ok" if allow else "verification_failed")
                proof = self._read_json(self.out / "verification.json")
                self.assertIs(proof["red_ok"], True)
                self.assertIs(proof["green_ok"], allow)
                self.assertEqual(proof["green"]["exit_code"], 0)
                self.assertEqual(proof["green"]["outcome"]["skipped"], 1)

    def test_tdd_overlay_true_red_then_reconstructed_green(self):
        self._unit_fixture()
        overlay = self.temp / "overlay"
        self._write(overlay, "tests/test_app.py", self.UNIT_TEST)
        self._implement_value(2)
        summary = self._implement("--tdd", "--tdd-test-dir", overlay, "--verify-cmd", json.dumps(self.UNIT_ARGV),
                                  "--verify-isolate-home")
        self.assertEqual((summary["status"], summary["exit_code"]), ("ok", 0))
        proof = self._read_json(self.out / "verification.json")
        self.assertIs(proof["red_ok"], True)
        self.assertIs(proof["green_ok"], True)
        for record in (proof, proof["red"], proof["green"]):
            self.assertEqual(record["trust_mode"], "local_host_user_isolated_home")
            self.assertIs(record["home_isolated"], True)
        self.assertIn("AssertionError: 1 != 2", proof["red"]["stderr_tail"])
        self.assertEqual(proof["red"]["base_oid"], summary["tdd"]["test_snapshot_commit"])
        self._assert_proof(proof["green"], self.UNIT_ARGV, 0)
        self.assertEqual(summary["tdd"]["impl_changed_files"], ["src/app.py"])
        self.assertFalse(Path(summary["worktree_dir"]).exists())
        self.assertEqual(self._git(self.repo, "worktree", "list", "--porcelain").count(b"worktree "), 1)
        self.assertEqual(self._git(self.repo, "status", "--porcelain"), b"")
        self._git(self.repo, "apply", self.out / "changes.patch")
        self.assertEqual((self.repo / "tests/test_app.py").read_text(encoding="utf-8"), self.UNIT_TEST)
        result = subprocess.run(self.UNIT_ARGV, cwd=self.repo, env=self.env, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_tdd_working_tree_files_are_staged_and_original_index_is_untouched(self):
        self._unit_fixture(test=self.UNIT_TEST.replace("self.assertEqual(result, 2)", "self.assertEqual(result, 1)"))
        self._write(self.repo, "tests/test_app.py", self.UNIT_TEST)
        self._write(self.repo, "tests/extra input.txt", "untracked test fixture\n")
        self._write(self.repo, "C.txt", "unrelated dirty change\n")
        status = self._git(self.repo, "status", "--porcelain")
        self._implement_value(2)
        summary = self._implement("--tdd", "--tdd-from-working-tree", "--tdd-test-path", "tests/**",
                                  "--verify-cmd", json.dumps(self.UNIT_ARGV), real_child=False)
        self.assertCountEqual(summary["patch"]["changed_files"], ["src/app.py", "tests/test_app.py", "tests/extra input.txt"])
        self.assertEqual(summary["tdd"]["impl_changed_files"], ["src/app.py"])
        self.assertEqual(self._git(self.repo, "status", "--porcelain"), status)
        self.assertEqual(self._git(self.repo, "diff", "--cached", "--name-only"), b"")
        proof = self._read_json(self.out / "verification.json")
        self.assertIs(proof["red_ok"], True)
        self.assertIs(proof["green_ok"], True)


class VerificationUnitTests(CodexTestCase):
    def test_tdd_outcome_rejects_contradictory_exit_codes_and_accumulates_failures(self):
        from codex_orch.verify import analyze_test_outcome

        cases = (
            (0, "Ran 2 tests\nFAILED\nRan 1 test\nOK\n", 0, 0, False, False),
            (0, "Ran 2 tests\nFAILED (unexpected successes=2)\n", 2, 0, False, False),
            (0, "collected 2 items\n=== 1 passed, 1 failed ===", 1, 0, False, False),
            (0, "collected 2 items\n=== 1 passed, 1 error ===", 0, 1, True, False),
            (2, "Ran 1 test\nOK\n", 0, 0, False, False),
            (1, "Ran 1 test\nFAILED\n", 0, 0, False, True),
            (1, "Ran 2 tests\nFAILED (failures=1, errors=1, skipped=1)\n"
                "Ran 3 tests\nFAILED (failures=2, errors=1)\nRan 2 tests\nOK (skipped=2)\n",
             3, 2, False, True),
        )
        for code, output, failed, errors, collection_error, red_valid in cases:
            with self.subTest(code=code, output=output):
                result = analyze_test_outcome(code, output, "", allow_skips=True)
                self.assertEqual((result["failed"], result["errors"]), (failed, errors))
                self.assertIs(result["collection_error"], collection_error)
                self.assertIs(result["red_valid"], red_valid)
                self.assertIs(result["green_valid"], False)
                if code == 0:
                    self.assertEqual(result["reason"], "test command exited 0 despite reporting failures or errors")
                elif not red_valid:
                    self.assertEqual(result["reason"], "test command exited non-zero without reporting a test failure")
        self.assertEqual(result["skipped"], 3)

    def test_isolated_verification_command_cleans_private_home_on_exit_and_timeout(self):
        from codex_orch.verify import _run_verify_command

        fields = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "GIT_CONFIG_GLOBAL",
                  "GIT_CONFIG_NOSYSTEM", "PATH", "VIRTUAL_ENV", "CONDA_SHLVL", "PYTHONUTF8", "CODEX_fixture_token")
        script = dedent(f"""\
            import json
            import os
            import stat
            from pathlib import Path
            fields = {fields!r}
            env = {{key: os.environ.get(key) for key in fields}}
            assert stat.S_IMODE(Path(env["HOME"]).stat().st_mode) == 0o700
            assert all(Path(env[key]).is_dir() for key in fields[1:4])
            print(json.dumps(env), flush=True)
        """)
        env = {"VIRTUAL_ENV": str(self.temp / "venv"), "CONDA_SHLVL": "2", "PYTHONUTF8": "1",
               "CODEX_fixture_token": "fixture-value"}
        with mock.patch.dict(os.environ, env):
            for suffix, timeout, expected in (("", 10, 0), ("import time; time.sleep(20)\n", 2, 124)):
                with self.subTest(timeout=timeout):
                    code, timed_out, cancelled, stdout, stderr = _run_verify_command(
                        [sys.executable, "-B", "-c", script + suffix], self.temp, self.temp,
                        timeout, isolate_home=True,
                    )
                    self.assertEqual(code, expected, stderr)
                    self.assertIs(timed_out, expected == 124)
                    self.assertFalse(cancelled)
                    child = json.loads(stdout)
                    home = Path(child["HOME"])
                    self.assertNotEqual(str(home), os.environ.get("HOME"))
                    self.assertFalse(home.exists())
                    for key, relative in zip(fields[1:4], (".config", ".cache", ".local/share")):
                        self.assertEqual(Path(child[key]), home / relative)
                    self.assertEqual(child["GIT_CONFIG_GLOBAL"], os.devnull)
                    self.assertEqual(child["GIT_CONFIG_NOSYSTEM"], "1")
                    self.assertEqual(child["PATH"], os.environ["PATH"])
                    for key in fields[7:10]:
                        self.assertEqual(child[key], env[key])
                    self.assertIsNone(child["CODEX_fixture_token"])

    def test_tdd_outcome_requires_collected_tests_and_explicit_skip_opt_in(self):
        for case, exit_code, output, collection_error, collected, skipped, allow_skips, green in (
            ("already-green", 0, "Ran 1 test in 0.001s\nOK", False, 1, 0, False, True),
            ("import-error", 1, "Failed to import test module\nImportError: fixture\nRan 1 test\nFAILED (errors=1)", True, 1, 0, False, False),
            ("syntax-error", 1, "Failed to import test module\nSyntaxError: fixture\nRan 1 test\nFAILED (errors=1)", True, 1, 0, False, False),
            ("no-tests", 0, "Ran 0 tests in 0.001s\nOK", True, 0, 0, False, False),
            ("runtime-error", 1, "Failed to import test module: test_app\nRuntimeError: fixture\nRan 1 test\nFAILED (errors=1)",
             True, 1, 0, False, False),
            ("missing-count", 0, "", False, None, 0, False, False),
            ("skipped", 0, "Ran 1 test\nOK (skipped=1)", False, 1, 1, False, False),
            ("allowed-skip", 0, "Ran 1 test\nOK (skipped=1)", False, 1, 1, True, True),
        ):
            with self.subTest(case=case):
                outcome = verify.analyze_test_outcome(exit_code, "", output, allow_skips=allow_skips)
                self.assertIs(outcome["collection_error"], collection_error)
                self.assertEqual((outcome["collected"], outcome["skipped"]), (collected, skipped))
                self.assertIs(outcome["red_valid"], False)
                self.assertIs(outcome["green_valid"], green)

    def test_tdd_requires_test_source_before_artifacts(self):
        probe = subprocess.CompletedProcess([], 0, stdout=b"true")
        head = subprocess.CompletedProcess([], 0, stdout=b"fixture-oid")
        root = subprocess.CompletedProcess([], 0, stdout=os.fsencode(self.corpus) + b"\n")
        self._run_single(
            "implement", "--dir", self.corpus, "--prompt", "Fix app.py.", "--tdd",
            "--verify-cmd", '["python3","-m","unittest"]',
            exit_code=2, error="--tdd requires --tdd-test-dir or --tdd-test-path to freeze protected tests",
            git_results=[probe, head, root],
        )

    def test_host_verifier_defaults_thread_limits_and_preserves_overrides(self):
        keys = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
        argv = [sys.executable, "-B", "-c", f"import os; print(' '.join(os.environ[k] for k in {keys!r}))"]
        base = {key: value for key, value in self.env.items() if key not in keys}
        for overrides in ({}, dict(zip(keys, ("2", "3", "4")))):
            with self.subTest(overrides=overrides), mock.patch.dict(os.environ, base | overrides, clear=True):
                code, timed_out, cancelled, stdout, stderr = verify._run_verify_command(
                    argv, self.temp, self.temp, 10,
                )
                self.assertEqual((code, timed_out, cancelled), (0, False, False), stderr)
                self.assertEqual(stdout.strip(), " ".join(overrides.get(key, "1") for key in keys))

    def test_facts_mode_prints_bounded_redacted_verification_failure_tail(self):
        diagnostics = [f"verification diagnostic {index:02d}" for index in range(20)]
        diagnostics.append("https://user:fixture-password@example.invalid/check")
        for stream in ("stderr", "stdout"):
            with self.subTest(stream=stream):
                self.out = self.temp / stream
                output = "\n\n".join(diagnostics)
                argv = [sys.executable, "-B", "-c", f"import sys; print({output!r}, file=sys.{stream}); sys.exit(1)"]
                result = self._run_single(
                    "implement", "--dir", self.corpus, "--prompt", "Check the workspace.",
                    "--verify-cmd", json.dumps(argv), "--stdout-mode", "facts", exit_code=6,
                )
                tail = result.stdout.split(f"--- verification ({stream} tail) ---\n", 1)[1].splitlines()[:15]
                self.assertEqual(tail, [*diagnostics[-15:-1], "https://[REDACTED]@example.invalid/check"])
                self.assertNotIn(diagnostics[-16], result.stdout)
                self.assertNotIn("fixture-password", result.stdout)
