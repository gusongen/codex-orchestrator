"""Exercise the offline analytics and doctor commands."""

import json
import os
import stat
import subprocess
from pathlib import Path
from unittest import mock

if __package__:
    from ._support import ROOT, PROFILES, TempDirTestCase, run_cli
else:
    from _support import ROOT, PROFILES, TempDirTestCase, run_cli

from codex_orch import analytics, doctor, profiles


GUARD = ROOT / "skills/codex-orchestrator/scripts/hook_delegate_guard.py"


class AnalyticsCliTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.runs = self.temp / "runs"
        self.runs.mkdir()

    def _write(self, directory, summary):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "summary.json").write_text(json.dumps(summary), encoding="utf-8")

    def _run(self, root=None, *, format="json", expected=0, smoke=False):
        argv = ["--runs-dir", str(root or self.runs), "--format", format]
        result = (subprocess.run([str(ROOT / "bin/codex-orch"), "analytics", *argv],
                                 capture_output=True, text=True, timeout=10)
                  if smoke else run_cli(analytics.main, argv))
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        if expected:
            self.assertIn("symlink", result.stderr)
            return result
        return json.loads(result.stdout) if format == "json" else result.stdout

    def test_prefers_canonical_attempts_and_deduplicates_aliases_across_directories(self):
        run = self.runs / "run"
        attempt = run / "attempts/attempt-001"
        self._write(attempt, {"status": "ok", "invocation_id": "canonical-id"})
        self._write(run / "attempts/attempt-002", {"status": "verifier_failed"})
        self._write(run, {"status": "ok", "invocation_id": "stale-id"})
        self._write(self.runs / "alias-by-id", {"status": "ok", "invocation_id": "canonical-id"})
        self._write(self.runs / "alias-by-path", {"status": "ok", "attempt_dir": str(attempt)})
        report = self._run()
        self.assertEqual(report["total_attempts"], 2)
        self.assertEqual(report["overall"]["completed"], 1)

    def test_default_scan_merges_receipts_and_explicit_scan_stays_isolated(self):
        plugin_data = self.temp / "plugin-data"
        receipt = plugin_data / "runs/run/attempts"
        temporary = self.runs / "run/attempts"
        original = {"status": "ok", "attempt_dir": str(temporary / "attempt-001"), "started_at": "first"}
        for root in (receipt, temporary):
            self._write(root / "attempt-001", original)
            self._write(root / "attempt-002", {**original, "started_at": "second"})
        self._write(receipt / "attempt-003", {"status": "failed", "invocation_id": "durable-only"})
        with mock.patch.dict(os.environ, {"CODEX_ORCH_PLUGIN_DATA": str(plugin_data)}), \
                mock.patch.object(analytics, "RUNS_DIR", self.runs):
            default = run_cli(analytics.main, ["--format", "json"])
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertEqual(json.loads(default.stdout)["total_attempts"], 3)
            self.assertEqual(self._run()["total_attempts"], 2)
            self.assertEqual(self._run(plugin_data / "runs")["total_attempts"], 3)
            receipt.parent.parent.rename(plugin_data / "elsewhere")
            (plugin_data / "runs").symlink_to(plugin_data / "elsewhere", target_is_directory=True)
            default = run_cli(analytics.main, ["--format", "json"])
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertEqual(json.loads(default.stdout)["total_attempts"], 2)

    def test_falls_back_to_legacy_or_unreadable_attempts(self):
        self._write(self.runs / "legacy", {"status": "ok"})
        run = self.runs / "partial"
        self._write(run, {"status": "ok"})
        self._write(run / "attempts/attempt-001", [])
        self._write(self.runs / "in-progress", {"status": "ok"})
        self._write(self.runs / "in-progress/attempts/attempt-001", {"status": "running"})
        (self.runs / "legacy/parallel-summary.json").write_text('{"status":"ok"}', encoding="utf-8")
        report = self._run()
        self.assertEqual(report["total_attempts"], 2)
        self.assertEqual(report["skipped_files"], 1)

    def test_skips_partial_oversized_and_nonterminal_summaries_and_counts_numeric_samples(self):
        self._write(self.runs / "partial", None)
        (self.runs / "partial/summary.json").write_text('{"status":', encoding="utf-8")
        self._write(self.runs / "oversized", {"status": "ok", "padding": "x" * (2 * 1024 * 1024)})
        self._write(self.runs / "starting", {"status": "starting"})
        self._write(self.runs / "no-fields", {"status": "ok", "model": ""})
        self._write(self.runs / "invalid-types", {"status": "ok", "duration_s": True,
                                                 "tokens": {"input": True, "cached": 0}})
        self._write(self.runs / "explicit", {"status": "ok", "duration_s": 1.222,
                                             "tokens": {"uncached_input": 5, "input": 100, "cached": 0}})
        self._write(self.runs / "computed", {"status": "ok", "duration_s": 2,
                                             "tokens": {"input": 2, "cached": 3}})
        report = self._run()
        self.assertEqual(report["total_attempts"], 4)
        self.assertEqual(report["skipped_files"], 2)
        self.assert_fields(report["overall"], duration_samples=2, avg_duration_s=1.611, uncached_input_samples=2,
                                              avg_uncached_input_tokens=2.5)
        group, = report["groups"]
        self.assertEqual((group["mode"], group["model"], group["effort"]), ("unknown",) * 3)

    def test_verification_tdd_and_completion_use_separate_denominators(self):
        resume = {"mode": "resume", "model": "m", "effort": "high"}
        self._write(self.runs / "unchecked", {"status": "ok", "mode": "implement"})
        self._write(self.runs / "verified", {**resume, "status": "ok", "verification": {"ok": True}})
        self._write(self.runs / "green", {**resume, "status": "ok", "verification": {"green": {"ok": True}}})
        self._write(self.runs / "failed", {**resume, "status": "failed", "verification": {"ok": False},
                                          "tdd": {"green_ok": True}})
        self._write(self.runs / "unknown-green", {**resume, "status": "ok", "tdd": {}})
        report = self._run()
        self.assertEqual(report["routing_basis"], "recorded_request")
        self.assertEqual([group["mode"] for group in report["groups"]], ["resume", "implement"])
        self.assertEqual(report["overall"]["completion_rate"], 4 / 5)
        for metrics in (report["overall"], report["groups"][0]):
            self.assert_fields(metrics, resumes=4, verified_attempts=3, verified_passed=2)
            self.assertEqual(metrics["verification_pass_rate"], 2 / 3)
            self.assertEqual(metrics["tdd_attempts"], 3)
            self.assertEqual(metrics["tdd_passed"], 1)
            self.assertEqual(metrics["tdd_pass_rate"], 1 / 3)
        table = self._run(format="table")
        self.assertIn("2/3 (66.7%)", table)
        self.assertIn("1/3 (33.3%)", table)

    def test_skips_symlink_files_directories_and_root(self):
        outside = self.temp / "outside"
        self._write(outside, {"status": "ok"})
        (self.runs / "outside-dir").symlink_to(outside, target_is_directory=True)
        (self.runs / "summary.json").symlink_to(outside / "summary.json")
        report = self._run()
        self.assertEqual(report["total_attempts"], 0)
        self.assertEqual(report["symlink_skips"], 2)
        self._run(self.runs / "outside-dir", expected=2)

    def test_does_not_follow_a_symlink_substituted_after_lstat(self):
        self._write(self.runs, {"status": "ok"})
        outside = self.temp / "outside"
        self._write(outside, {"status": "ok"})
        summary = self.runs / "summary.json"
        original_lstat = os.lstat

        def substitute(path, **kwargs):
            info = original_lstat(path, **kwargs)
            if path == "summary.json" and kwargs.get("dir_fd") is not None:
                summary.unlink()
                summary.symlink_to(outside / "summary.json")
            return info

        with mock.patch.object(os, "lstat", side_effect=substitute):
            report = analytics._report(self.runs)
        self.assertTrue(summary.is_symlink())
        self.assertEqual(report["total_attempts"], 0)

    def test_limits_depth_and_excludes_non_run_trees(self):
        self._write(self.runs.joinpath(*(["nested"] * 8)), {"status": "ok"})
        self._write(self.runs.joinpath(*(["nested"] * 9)), {"status": "ok"})
        for name in ("_worktrees", ".git", "__pycache__", "node_modules", "attempts/not-an-attempt"):
            self._write(self.runs / name, {"status": "ok"})
        self.assertEqual(self._run()["total_attempts"], 1)

    def test_empty_and_nonexistent_roots_in_both_formats(self):
        for root in (self.runs, self.runs / "absent"):
            with self.subTest(root=root):
                report = self._run(root)
                self.assert_fields(report, total_attempts=0, skipped_files=0, symlink_skips=0, groups=[])
                self.assertIsNone(report["overall"]["completion_rate"])
                self.assertIn("0/0 (-)", self._run(root, format="table"))
        self.assertEqual(list(self.runs.iterdir()), [])
        self.assertEqual(self._run(smoke=True), self._run())


class DoctorCliTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.data = self.temp / "plugin-data"
        self.codex = self.temp / "codex"
        self.codex.write_text(f"#!/bin/sh\ntouch '{self.temp / 'codex-was-executed'}'\n", encoding="utf-8")
        self.codex.chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.temp), "CODEX_ORCH_PLUGIN_DATA": str(self.data),
                    "CODEX_ORCH_PROFILES_FILE": str(self.temp / "unused-profiles.json")}

    def _run(self, *args, expected=0, root=ROOT, codex=None, smoke=False):
        argv = ["--json", "--codex-bin", str(codex or self.codex), *map(str, args)]
        if smoke:
            result = subprocess.run([str(ROOT / "bin/codex-orch"), "doctor", *argv],
                                    env=self.env, capture_output=True, text=True, timeout=10)
        else:
            with mock.patch.object(doctor, "PLUGIN_ROOT", root), mock.patch.dict(os.environ, self.env, clear=True):
                result = run_cli(doctor.main, argv)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertFalse((self.temp / "codex-was-executed").exists())
        if expected == 2:
            return result
        report = json.loads(result.stdout)
        self.assertIs(report["ok"], expected == 0)
        return report["checks"]

    def test_absent_plugin_data_stays_absent_and_cache_is_opt_in(self):
        self.env["CODEX_HOME"] = str(self.temp)
        (self.temp / "models_cache.json").write_text("invalid", encoding="utf-8")
        before = sorted(self.temp.iterdir())
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(doctor, "_disk_space_check", side_effect=AssertionError), \
                mock.patch.object(doctor.subprocess, "run", side_effect=AssertionError):
            result = run_cli(doctor.main, ["--json", "--codex-bin", str(self.codex)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(json.loads(result.stdout)), {"ok", "checks"})
        checks = self._run()
        self.assertEqual(set(checks), {"python", "executables", "profiles", "hooks", "plugin_data"})
        self.assertTrue(all(check["status"] == "ok" for check in checks.values()))
        self.assertEqual(checks["plugin_data"]["detail"], "absent (unused)")
        self.assertEqual(checks["hooks"]["commands"], 5)
        self.assertEqual(self._run(smoke=True), checks)
        self.assertEqual(sorted(self.temp.iterdir()), before)

    def test_operational_reports_advisories_without_touching_git_or_state(self):
        plugin = self.temp / "plugin"
        plugin.mkdir()
        hook = plugin / "hooks.json"
        hook.write_text('{"guard":{"Stop":[{"command":"python3 -B"}]}}')
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

        def git(*args):
            subprocess.run(["git", "-C", str(plugin), *args], env=self.env, capture_output=True, check=True)

        git("init", "-q")
        git("add", "hooks.json")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Initial commit")
        git("config", "filter.doctor-test.clean", "touch filter-ran && cat")
        git("config", "filter.doctor-test.required", "true")
        (plugin / ".git/info/attributes").write_text("hooks.json filter=doctor-test\n")
        hook.write_text(hook.read_text() + "\n")
        index = plugin / ".git/index"
        before = index.read_bytes(), index.stat().st_mtime_ns
        lock = index.with_name("index.lock")
        lock.write_text("existing lock")
        self.data.mkdir(mode=0o700)
        registry = self.data / "dispatch_runs.json"
        registry.write_text(json.dumps({"runs": {
            "missing": {"controller_pid": None, "terminal": False, "updated_at": 10},
            "dead": {"controller_pid": 123, "terminal": False, "updated_at": 20},
            "alive": {"controller_pid": 456, "terminal": False, "updated_at": 30},
            "denied": {"controller_pid": 789, "terminal": False, "updated_at": 40},
            "recent": {"controller_pid": None, "terminal": False, "updated_at": 401},
            "terminal": {"controller_pid": None, "terminal": True, "updated_at": 50},
        }}))
        clusters = Path(self.env["HOME"]) / ".config/codex-orchestrator/clusters.json"
        clusters.parent.mkdir(parents=True)
        clusters.write_text('{"hosts":{"a":{"off_limits":true,"monitor_probe":"off"},"b":{"monitor_probe":"auto"}}}')
        self.env.pop("CODEX_ORCH_CLUSTER_CONFIG", None)
        inputs = {path: path.read_bytes() for path in (hook, lock, registry, clusters)}

        def kill(pid, signal):
            self.assertEqual(signal, 0)
            if pid == 123:
                raise ProcessLookupError
            if pid == 789:
                raise PermissionError

        with mock.patch.object(doctor, "PLUGIN_ROOT", plugin), mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(doctor.time, "time", return_value=4000), \
                mock.patch.object(doctor.os, "kill", side_effect=kill), \
                mock.patch.object(doctor.shutil, "disk_usage", return_value=mock.Mock(total=100, free=14)) as disk:
            args = ["--operational", "--codex-bin", str(self.codex)]
            result = run_cli(doctor.main, [*args, "--json"])
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report["ok"])
            checks = report["operational"]
            self.assert_fields(checks["disk_space"], status="advisory", free_bytes=14, free_pct=14.0)
            disk.assert_called_once_with(self.data.parent)
            self.assert_fields(checks["plugin_git_status"], status="advisory", modified_count=1)
            self.assert_fields(checks["dispatch_registry"], status="advisory", stale_count=2,
                               stale_runs=["dead", "missing"])
            self.assert_fields(checks["cluster_config"], status="ok", total_hosts=2, off_limits_hosts=1,
                               monitor_probe_off_hosts=1)
            text = run_cli(doctor.main, args)
            self.assertEqual(text.returncode, 0, text.stderr)
            self.assertIn("Operational checks", text.stdout)
            for name in checks:
                self.assertIn(name, text.stdout)
            self.assertIn('"dead"', text.stdout)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)
        self.assertFalse((plugin / "filter-ran").exists())
        self.assertEqual({path: path.read_bytes() for path in inputs}, inputs)
        self.assertEqual(list(self.data.iterdir()), [registry])

    def test_invalid_arguments_exit_two(self):
        self.assertIn("unrecognized arguments", self._run("--unknown", expected=2).stderr)

    def test_malformed_profiles_and_missing_codex_exit_one(self):
        bad = self.temp / "bad.json"
        bad.write_text("{", encoding="utf-8")
        self.assertEqual(self._run("--profiles-file", bad, expected=1)["profiles"]["status"], "error")
        self.assertEqual(self._run(codex=self.temp / "nonexistent/codex", expected=1)["executables"]["status"],
                         "error")

    def test_missing_and_symlinked_hook_targets_exit_one(self):
        plugin = self.temp / "plugin"
        target = plugin / "skills/target.py"
        target.parent.mkdir(parents=True)
        hooks = {"guard": {"Stop": [{"command": "python3 -I -B ./skills/target.py"}]}}
        (plugin / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
        for symlinked in (False, True):
            with self.subTest(symlinked=symlinked):
                if symlinked:
                    target.symlink_to(GUARD)
                check = self._run(root=plugin, expected=1)["hooks"]
                self.assertEqual(check["status"], "error")
                self.assertIn("target.py", check["detail"])

    def test_unsafe_plugin_data_mode_and_symlink_are_left_alone(self):
        self.data.mkdir()
        self.data.chmod(0o755)
        check = self._run(expected=1)["plugin_data"]
        self.assertEqual(check["status"], "error")
        self.assertIn("0o755", check["detail"])
        self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o755)
        outside = self.temp / "outside"
        self.data.rename(outside)
        self.data.symlink_to(outside, target_is_directory=True)
        check = self._run(expected=1)["plugin_data"]
        self.assertEqual((check["status"], check["detail"]), ("error", "symlink"))
        self.assertTrue(self.data.is_symlink())
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o755)

    def test_opt_in_models_cache_fixtures_never_change_profile_resolution(self):
        original_profiles = PROFILES.read_bytes()
        config = profiles.load_profiles(PROFILES)
        def resolve():
            loaded = profiles.load_profiles(PROFILES)
            return [profiles.resolve_execution_profile(loaded, mode=mode) for mode in loaded["valid_modes"]]

        original_routes = resolve()
        slugs = sorted(config["models"])
        all_levels = config["valid_efforts"]
        matching = self.temp / "matching.json"
        matching.write_text(json.dumps({"models": [
            {"slug": slug, "supported_reasoning_levels": all_levels if i % 2 else
             [{"effort": level} for level in all_levels]} for i, slug in enumerate(slugs)
        ]}), encoding="utf-8")
        stale = self.temp / "stale.json"
        stale.write_text(json.dumps({"models": [{"slug": slugs[0], "supported_reasoning_levels": ["low"]}]}),
                         encoding="utf-8")
        malformed = self.temp / "malformed.json"
        malformed.write_text("{", encoding="utf-8")
        unfamiliar = self.temp / "unfamiliar.json"
        unfamiliar.write_text('{"list": []}', encoding="utf-8")
        link = self.temp / "symlink.json"
        link.symlink_to(matching)
        for path, status in ((matching, "ok"), (stale, "advisory"), (self.temp / "missing.json", "advisory"),
                             (malformed, "advisory"), (unfamiliar, "advisory"), (link, "advisory")):
            with self.subTest(path=path):
                check = self._run("--models-cache", path)["models_cache"]
                self.assertEqual(check["status"], status)
                self.assertEqual(PROFILES.read_bytes(), original_profiles)
                self.assertEqual(resolve(), original_routes)
                if path == matching:
                    self.assert_fields(check, matched_models=slugs, missing_models=[], missing_efforts=[])
                elif path == stale:
                    self.assertEqual(check["matched_models"], slugs[:1])
                    self.assertEqual(check["missing_models"], slugs[1:])
                    self.assertIn({"model": slugs[0], "effort": "high"}, check["missing_efforts"])
