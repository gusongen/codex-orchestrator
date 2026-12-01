"""Exercise live publication, registry maintenance, and read-only access."""

import errno
import json
import os
import stat
import subprocess
import sys
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if __package__:
    from ._support import CodexGitTestCase, CodexTestCase, _test_env
else:
    from _support import CodexGitTestCase, CodexTestCase, _test_env

from codex_orch import live_state, single_runner


class RegistryFixture:
    @property
    def registry(self):
        return Path(self.env["CODEX_ORCH_PLUGIN_DATA"]) / "live_runs" / "v1"

    def index_paths(self):
        return sorted(self.registry.glob("*.json"))

    def run_bundle(self):
        index_path, = self.index_paths()
        return live_state.resolve_run_for_read(self.registry, index_path.stem, scope="all")

    def write_record(self, index, live):
        Path(index["attempt_dir"], "live.json").write_text(json.dumps(live), encoding="utf-8")


class LiveStateTests(RegistryFixture, CodexTestCase):
    def test_extract_run_title_prefers_a_heading_in_the_first_twenty_nonempty_lines(self):
        spec = self.temp / "fallback.md"
        run = SimpleNamespace(options=SimpleNamespace(spec=spec, prompt="Ignored prompt"))
        cases = (
            ("Introduction\n\n# Heading ###\nBody", "Heading"),
            ("---\ntitle: Metadata\n# Hidden heading\n---\nIntroduction\n## Actual heading", "Actual heading"),
            ("\nPlain first line\nPlain second line", "Plain first line"),
            ("\n\n".join(["Plain first line"] * 20 + ["# Too late"]), "Plain first line"),
            ("\n\t", "fallback"),
            ("---\ntitle: Metadata\n---\n", "fallback"),
        )
        for contents, expected in cases:
            with self.subTest(expected=expected):
                spec.write_text(contents, encoding="utf-8")
                self.assertEqual(live_state.extract_run_title(run), expected)
        spec.unlink()
        self.assertEqual(live_state.extract_run_title(run), "fallback")
        spec.write_bytes(b"\xff")
        self.assertEqual(live_state.extract_run_title(run), "fallback")

    def test_extract_run_title_sanitizes_prompt_and_limits_unicode_characters(self):
        options = SimpleNamespace(spec="", prompt="", mode="review")
        run = SimpleNamespace(options=options)
        self.assertIsNone(live_state.extract_run_title(run))
        options.prompt = "\n> # * First\tline ###\nSecond line"
        self.assertEqual(live_state.extract_run_title(run), "First line")
        options.prompt = '# curl -u "user:prompt-canary" OPENAI_API_KEY=key-canary'
        self.assertEqual(live_state.extract_run_title(run), "curl -u [REDACTED] OPENAI_API_KEY=[REDACTED]")
        options.prompt = "--token prompt-canary"
        self.assertNotIn("canary", live_state.extract_run_title(run))
        options.prompt = "汉" * 97
        self.assertEqual(live_state.extract_run_title(run), "汉" * 95 + "…")
        options.prompt = "# ###"
        self.assertIsNone(live_state.extract_run_title(run))

    def test_public_run_title_supports_legacy_and_defensively_redacts_custom_records(self):
        directory = self.temp / "attempt"
        directory.mkdir(mode=0o700)
        self.start_tracker(directory, prompt="# curl --user user:write-canary")
        index, record = self.run_bundle()
        self.assertEqual(record.pop("title"), "curl --user [REDACTED]")
        self.write_record(index, record)
        page = live_state.list_runs(self.registry, scope="all")
        self.assertIsNone(page["runs"][0]["title"])
        record["title"] = "# curl -u service:read-canary " + "汉" * 96
        self.write_record(index, record)
        title = live_state.list_runs(self.registry, scope="all")["runs"][0]["title"]
        self.assertTrue(title.startswith("curl -u [REDACTED] "))
        self.assertNotIn("canary", title)
        self.assertEqual(len(title), 96)
        self.assertTrue(title.endswith("…"))

    def test_custom_output_has_private_index_and_terminal_record(self):
        self.out = self.temp / "custom output"
        self.env["ANTIGRAVITY_CONVERSATION_ID"] = "conversation"
        self._consult("--invocation-id", "invocation", "--max-cmds", "5", "--timeout", "17")
        index, live = self.run_bundle()
        attempt = self.out / "attempts" / "attempt-001"
        summary = self._read_json(attempt / "summary.json")
        info = attempt.stat()
        self.assertRegex(index["run_id"], live_state.RUN_ID_RE)
        self.assert_fields(index, v=1, attempt_dir=str(attempt), attempt_dev=str(info.st_dev),
                           attempt_ino=str(info.st_ino))
        self.assert_fields(live, phase="done", codex=None, attempt_num=1, workspace_dir=str(self.corpus),
                           execution_dir=str(self.corpus), max_cmds=5, timeout_s=17, provenance=summary["provenance"])
        self.assertEqual(live["result"], {"status": "ok", "exit_code": 0})
        self.assertEqual(live["context"], {"conversation_id": "conversation", "invocation_id": "invocation",
                                           "group_id": None, "task_key": None})
        for timestamp in (index["registered_at"], *(live[key] for key in
                          ("started_at", "phase_started_at", "updated_at", "finished_at"))):
            self.assertRegex(timestamp, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        for path in (self.registry, self.registry.parent, self.registry.parent.parent, attempt):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        for path in (*self.index_paths(), attempt / "live.json"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_child_identity_is_present_while_real_child_runs(self):
        self._stub_action('''\
            import json, os, sys, time
            from pathlib import Path
            path = Path(sys.argv[sys.argv.index("-o") + 1]).parent / "live.json"
            deadline = time.monotonic() + 3
            while True:
                live = json.loads(path.read_text())
                assert live["phase"] == "running"
                if live["codex"] or time.monotonic() >= deadline:
                    break
                time.sleep(.01)
            assert live["codex"]["pid"] == os.getpid()
            assert "start_token" in live["codex"]
        ''')
        self._consult()
        self.assertIsNone(self.run_bundle()[1]["codex"])

    def test_publication_failures_warn_once_and_preserve_quota_result(self):
        self.env.update(TEST_CODEX_EXIT="75", TEST_CODEX_STDERR="rate_limit_exceeded")
        with mock.patch.object(live_state, "_atomic_json", autospec=True,
                               side_effect=PermissionError("private path")):
            result = self._consult_in_process(exit_code=75)
        self.assertEqual(result.stderr.count("unable to publish live attempt metadata"), 1)
        self.assertNotIn("private path", result.stderr)
        self.assert_fields(self._read_json(self.out / "summary.json"), status="paused_quota", exit_code=75)
        self.assertFalse(self.registry.exists())
        self.env["CODEX_ORCH_PLUGIN_DATA"] = str(self.temp / "invalid-directory")
        Path(self.env["CODEX_ORCH_PLUGIN_DATA"]).touch()
        result = self._consult_in_process(exit_code=75)
        self.assertEqual(result.stderr.count("unable to publish live attempt metadata"), 1)
        live = self._read_json(self.out / "attempts" / "attempt-002" / "live.json")
        self.assertEqual(live["result"], {"status": "paused_quota", "exit_code": 75})

    def start_tracker(self, directory, *, prompt=""):
        options = SimpleNamespace(mode="consult", max_cmds=10, timeout=60, stall_timeout=30,
                                  live_workspace_dir=None, invocation_id=None, live_group_id=None,
                                  live_task_key=None, prompt=prompt)
        run = SimpleNamespace(options=options, target=self.temp, model="gpt-6.2-sol", effort="high")
        attempt = SimpleNamespace(directory=directory, number=1)
        with mock.patch.dict(os.environ, self.env, clear=True):
            tracker = live_state.LiveAttemptTracker.start(run, attempt, {})
        self.addCleanup(tracker.close)
        return tracker

    def test_live_publication_stays_in_open_directory_when_path_is_replaced(self):
        original = self.temp / "attempt"
        moved = self.temp / "moved-attempt"
        victim = self.temp / "victim"
        original.mkdir(mode=0o700)
        victim.mkdir(mode=0o700)
        tracker = self.start_tracker(original)
        fd = tracker._dir_fd
        self.assertEqual(os.fstat(fd).st_ino, original.stat().st_ino)
        original.rename(moved)
        original.symlink_to(victim, target_is_directory=True)
        tracker.transition("running")
        self.assertEqual(self._read_json(moved / "live.json")["phase"], "running")
        tracker.finish("ok", 0)
        self.assertEqual(list(victim.iterdir()), [])
        live = moved / "live.json"
        self.assertEqual(list(moved.iterdir()), [live])
        self.assertEqual(self._read_json(live)["phase"], "done")
        self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
        self.assertIsNone(tracker._dir_fd)
        with self.assertRaises(OSError) as raised:
            os.fstat(fd)
        self.assertEqual(raised.exception.errno, errno.EBADF)
        tracker.finish("error", 1)
        self.assertEqual(self._read_json(live)["result"], {"status": "ok", "exit_code": 0})

    def test_live_publication_rejects_an_initial_symlink_and_warns_once(self):
        original = self.temp / "attempt"
        victim = self.temp / "victim"
        victim.mkdir(mode=0o700)
        original.symlink_to(victim, target_is_directory=True)
        stderr = StringIO()
        with mock.patch.object(sys, "stderr", stderr):
            tracker = self.start_tracker(original)
            tracker.transition("running")
            tracker.finish("ok", 0)
        self.assertEqual(stderr.getvalue().count("unable to publish live attempt metadata"), 1)
        self.assertEqual(list(victim.iterdir()), [])
        self.assertFalse(self.registry.exists())
        self.assertIsNone(tracker._dir_fd)

    def test_live_publication_allows_symlinked_parent_like_macos_tmp(self):
        real_parent, parent_link = self.temp / "real-parent", self.temp / "parent-link"
        attempt = real_parent / "attempt"
        real_parent.mkdir(mode=0o700); attempt.mkdir(mode=0o700)
        parent_link.symlink_to(real_parent, target_is_directory=True)
        self.start_tracker(parent_link / "attempt").finish("ok", 0)
        index, live = self.run_bundle()
        self.assertEqual((index["attempt_dir"], live["phase"]), (str(attempt), "done"))

    def test_atomic_json_rejects_paths_and_cleans_up_after_failed_replace(self):
        fd = live_state.open_dir_nofollow(self.temp)
        self.addCleanup(os.close, fd)
        for filename in ("", ".", "..", "sub/file.json", "bad\0name"):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                live_state._atomic_json(fd, filename, {})
        before = list(self.temp.iterdir())
        with mock.patch.object(os, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            live_state._atomic_json(fd, "live.json", {})
        self.assertCountEqual(self.temp.iterdir(), before)

    def test_unexpected_exception_publishes_terminal_error(self):
        with mock.patch.object(single_runner, "summarize", side_effect=OSError("publish failed")):
            self._consult_in_process(exit_code=1)
        _, live = self.run_bundle()
        self.assert_fields(live, phase="done", result={"status": "error", "exit_code": 1})
        self.assertFalse((self.out / "summary.json").exists())

    def test_liveness_distinguishes_child_owner_reuse_and_lookup_failures(self):
        pid = os.getpid()
        owner = {"pid": pid, "start_token": "owner"}
        codex = {"pid": pid + 1, "start_token": "child"}
        record = {"phase": "running", "owner": owner, "codex": codex}
        with mock.patch.object(live_state.process_identity, "read_process_start", return_value="child") as lookup:
            cache = {}
            self.assertEqual(live_state.evaluate_liveness(record, cache=cache), "alive")
            self.assertEqual(live_state.evaluate_liveness(record, cache=cache), "alive")
            lookup.assert_called_once_with(pid + 1, timeout_s=0.1)
            self.assertEqual(live_state.evaluate_liveness(dict(record, phase="validating")), "interrupted")
            lookup.assert_called_with(pid, timeout_s=0.1)
        for error, expected in ((ProcessLookupError(errno.ESRCH, "gone"), "interrupted"),
                                (PermissionError(errno.EPERM, "denied"), "unknown"),
                                (subprocess.TimeoutExpired("ps", .1), "unknown")):
            with self.subTest(error=error), mock.patch.object(
                live_state.process_identity, "read_process_start", side_effect=error,
            ):
                self.assertEqual(live_state.evaluate_liveness(record), expected)
        with mock.patch.object(live_state.process_identity, "read_process_start", return_value=None), \
                mock.patch.object(os, "kill", side_effect=ProcessLookupError(errno.ESRCH, "gone")) as signal:
            self.assertEqual(live_state.evaluate_liveness(record), "interrupted")
            signal.assert_called_once_with(pid + 1, 0)
        self.assertEqual(live_state.evaluate_liveness(dict(record, codex={"pid": pid, "start_token": ""})), "unknown")

    def test_interrupted_recovery_checks_attempt_and_invocation_without_writing(self):
        self._consult_in_process("--invocation-id", "expected")
        index, live = self.run_bundle()
        attempt = Path(index["attempt_dir"])
        live.update(phase="running", finished_at=None, result=None,
                    codex={"pid": os.getpid(), "start_token": "previous-start"})
        self.write_record(index, live)
        summary = self._read_json(attempt / "summary.json")
        for attempt_num, invocation, recovered in ((2, "expected", False), (1, "old", False), (1, "expected", True)):
            with self.subTest(attempt_num=attempt_num, invocation=invocation):
                (attempt / "summary.json").write_text(json.dumps(dict(
                    summary, attempt_num=attempt_num, invocation_id=invocation,
                )), encoding="utf-8")
                with mock.patch.object(live_state.process_identity, "read_process_start", return_value="current-start"):
                    _, resolved = self.run_bundle()
                    public, = live_state.list_runs(self.registry, scope="all")["runs"]
                self.assertEqual(resolved.get("recovered", False), recovered)
                self.assertEqual(public["phase"], "done" if recovered else "running")
                self.assertEqual(public["liveness"], "interrupted")
                self.assertEqual(public["result"], {"status": "ok", "exit_code": 0} if recovered else None)
        self.assertEqual(self._read_json(attempt / "live.json"), live)

    def test_scope_and_cursor_expose_scoped_workspace_names_and_event_metadata(self):
        base = self.temp / "workspace folder"
        nested = base / "nested"
        nested.mkdir(parents=True)
        self.env["ANTIGRAVITY_CONVERSATION_ID"] = "conversation"
        self._consult_in_process("--live-workspace-dir", nested, "--live-group-id", "group", "--live-task-key", "task")
        self._consult_in_process("--live-workspace-dir", nested, "--live-group-id", "group", "--live-task-key", "task")
        indexes = self.index_paths()
        before = {path: path.stat().st_mtime_ns for path in self.registry.iterdir()}
        uri = base.as_uri()
        for conversation, uris, count in (
            ("conversation", [uri], 2), ("different", [uri], 2), ("", [uri], 2),
            ("conversation", [self.temp.joinpath("other").as_uri()], 2),
            ("different", [self.temp.joinpath("other").as_uri()], 0),
            ("", [self.temp.joinpath("other").as_uri()], 0),
            ("conversation", [], 2), (None, [uri], 2), (None, [], 0), (None, [nested.joinpath("subdir").as_uri()], 0),
            (None, [base.with_name(base.name + "x").as_uri()], 0), (None, ["file://remote" + base.as_posix()], 0),
            (None, ["file://localhost" + uri[7:]], 2),
        ):
            with self.subTest(conversation=conversation, uris=uris):
                self.assertEqual(len(live_state.list_runs(self.registry, conversation_id=conversation,
                                                          workspace_uris=uris)["runs"]), count)
        first = live_state.list_runs(self.registry, scope="all", workspace_uris=[uri], limit=1)
        second = live_state.list_runs(self.registry, scope="all", workspace_uris=[uri], limit=1,
                                      cursor=first["next_cursor"])
        self.assertIsNone(second["next_cursor"])
        public = first["runs"] + second["runs"]
        self.assertEqual({entry["run_id"] for entry in public}, {path.stem for path in indexes})
        self.assertGreaterEqual(public[0]["started_at"], public[1]["started_at"])
        for entry in public:
            self.assert_fields(entry, workspace_name="nested", workspace_rel="nested",
                               group_id="group", task_key="task", has_events=True)
            self.assertGreater(entry["events_size"], 0)
            self.assertIsInstance(entry["events_mtime"], float)
            self.assertTrue({"owner", "codex", "context", "attempt_dir", "execution_dir"}.isdisjoint(entry))
            self.assertNotIn(str(self.out), json.dumps(entry))
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.registry.iterdir()}, before)
        with self.assertRaises(live_state.RunNotFoundError):
            live_state.resolve_run_for_read(self.registry, indexes[0].stem)
        with self.assertRaises(live_state.RunInvalidIdError):
            live_state.resolve_run_for_read(self.registry, "../live.json", scope="all")

    def test_reader_rejects_symlinks_fifos_replaced_directories_and_foreign_owners(self):
        self._consult_in_process()
        index, _ = self.run_bundle()
        attempt = Path(index["attempt_dir"])
        live = attempt / "live.json"
        saved = attempt / "saved.json"
        live.rename(saved)
        live.symlink_to(saved)
        with self.assertRaises(live_state.RunNotFoundError):
            self.run_bundle()
        live.unlink()
        os.mkfifo(live, 0o600)
        with self.assertRaises(live_state.RunNotFoundError):
            self.run_bundle()
        live.unlink()
        saved.rename(live)
        registry_alias = self.temp / "registry-alias"
        registry_alias.symlink_to(self.registry)
        with self.assertRaises(live_state.RunNotFoundError):
            live_state.resolve_run_for_read(registry_alias, index["run_id"], scope="all")
        index_file, = self.index_paths()
        saved_index = index_file.with_suffix(".backup")
        index_file.rename(saved_index)
        index_file.symlink_to(saved_index)
        with self.assertRaises(live_state.RunNotFoundError):
            self.run_bundle()
        index_file.unlink()
        os.mkfifo(index_file, 0o600)
        with self.assertRaises(live_state.RunNotFoundError):
            self.run_bundle()
        index_file.unlink()
        saved_index.rename(index_file)
        with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1), self.assertRaises(PermissionError):
            live_state.open_attempt_file(index, "live.json")
        with self.assertRaises(ValueError):
            live_state.open_attempt_file(index, "../summary.json")
        attempt.chmod(0o750)
        with self.assertRaises(PermissionError):
            live_state.open_attempt_file(index, "live.json")
        attempt.chmod(0o700)
        previous = attempt.with_name("old-attempt")
        attempt.rename(previous)
        attempt.mkdir(mode=0o700)
        with self.assertRaises(PermissionError):
            live_state.open_attempt_file(index, "live.json")
        attempt.rmdir()
        attempt.symlink_to(previous)
        with self.assertRaises(OSError):
            live_state.open_attempt_file(index, "live.json")

    def test_gc_retains_recent_terminal_and_active_entries_and_only_unlinks_index_files(self):
        self._consult_in_process()
        index, live = self.run_bundle()
        now = time.time()
        attempt = Path(index["attempt_dir"])
        live["finished_at"] = live_state.utc_timestamp(now - 8 * 86400)
        self.write_record(index, live)
        stale_temp = self.registry / ".old.json.dead.tmp"
        stale_temp.touch()
        os.utime(stale_temp, (now - 8 * 86400,) * 2)
        fresh_temp = self.registry / ".fresh.json.live.tmp"
        fresh_temp.touch()
        other = self.registry / "other.json"
        other.touch()
        # Use independent registered records for the pruning order and liveness cases.
        for n in range(259):
            run_id = f"{n:032x}"
            directory = self.temp / f"fixture-{n}"
            directory.mkdir(mode=0o700)
            info = directory.stat()
            row = dict(index, run_id=run_id, attempt_dir=str(directory),
                       attempt_dev=str(info.st_dev), attempt_ino=str(info.st_ino))
            record = dict(live, run_id=run_id, finished_at=live_state.utc_timestamp(now - n))
            if n in (257, 258):
                record.update(phase="running", finished_at=None, updated_at=live_state.utc_timestamp(now - 8 * 86400),
                              owner={"pid": os.getpid(), "start_token": "active" if n == 257 else "stale"})
            self.write_record(row, record)
            (self.registry / f"{run_id}.json").write_text(json.dumps(row), encoding="utf-8")
        with mock.patch.object(live_state.process_identity, "read_process_start", return_value="active"):
            live_state.gc_index(self.registry, now=now)
        ids = {path.stem for path in self.index_paths() if path != other}
        self.assertEqual(ids, {f"{n:032x}" for n in (*range(256), 257)})
        self.assertFalse(stale_temp.exists())
        self.assertTrue(fresh_temp.exists())
        self.assertTrue(other.exists())
        self.assertTrue((attempt / "live.json").is_file())
        self.assertTrue((attempt / "summary.json").is_file())
        self.assertTrue((self.temp / "fixture-258" / "live.json").is_file())

    def test_registry_admission_cap_still_allows_local_publication(self):
        self.registry.mkdir(parents=True, mode=0o700)
        for n in range(1024):
            (self.registry / f"{n:032x}.json").write_text("{}", encoding="utf-8")
        result = self._consult_in_process()
        self.assertNotIn("unable to publish live attempt metadata", result.stderr)
        self.assertEqual(len(self.index_paths()), 1024)
        local = self._read_json(self.out / "attempts" / "attempt-001" / "live.json")
        self.assert_fields(local, phase="done", result={"status": "ok", "exit_code": 0})
        self.assertFalse((self.registry / f"{local['run_id']}.json").exists())

    def test_inherited_host_environment_cannot_redirect_test_publication(self):
        sentinel = self.temp / "host" / "codex-orchestrator"
        sentinel.mkdir(parents=True)
        inherited = {
            "PLUGIN_DATA": str(sentinel), "ANTIGRAVITY_APP_DATA_DIR": str(sentinel.parent),
            "ANTIGRAVITY_CONVERSATION_ID": "host-conversation",
            "ANTIGRAVITY_EXECUTABLE_DATA_DIR": str(sentinel.parent), "ANTIGRAVITY_PROJECT_ID": "host-project",
            "CODEX_ORCH_PLUGIN_DATA": str(sentinel),
        }
        root = self.temp / "test-env"
        root.mkdir()
        with mock.patch.dict(os.environ, inherited):
            isolated = _test_env(root)
        self.assertTrue((set(inherited) - {"CODEX_ORCH_PLUGIN_DATA"}).isdisjoint(isolated))
        self.assertEqual(isolated["CODEX_ORCH_PLUGIN_DATA"], str(root / "plugin-data"))
        self.env.update(isolated, PATH=self.env["PATH"])
        self._consult()
        self.assertEqual(list(sentinel.iterdir()), [])
        self.assertIsNone(self.run_bundle()[1]["context"]["conversation_id"])


class LiveGitStateTests(RegistryFixture, CodexGitTestCase):
    def test_lifecycle_writes_done_only_after_both_summaries(self):
        (self.repo / "app.py").write_text("value = 1\n", encoding="utf-8")
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_app.py").write_text(
            "import unittest\nimport app\nclass TestApp(unittest.TestCase):\n"
            "    def test_value(self):\n        self.assertEqual(app.value, 2)\n", encoding="utf-8",
        )
        self._commit_fixture()
        self._stub_action("(target / 'app.py').write_text('value = 2\\n')\n")
        writes = []
        write = live_state._atomic_json

        def observe(directory_fd, filename, record):
            if filename == "live.json":
                writes.append((record["phase"], record["revision"]))
                if record["phase"] == "done":
                    self.assertEqual(self._read_json(self.out / "summary.json")["status"], "ok")
                    fd = os.open("summary.json", os.O_RDONLY, dir_fd=directory_fd)
                    with os.fdopen(fd, encoding="utf-8") as stream:
                        self.assertEqual(json.load(stream)["status"], "ok")
            write(directory_fd, filename, record)

        verify = json.dumps([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"])
        with mock.patch.object(live_state, "_atomic_json", side_effect=observe):
            self._implement("--tdd", "--tdd-test-path", "tests/**", "--structured", "--verify-cmd", verify,
                            real_child=False)
        self.assertEqual(writes, [(phase, n) for n, phase in enumerate(
            ("preparing", "tdd_red", "running", "validating", "verifying", "done"), 1,
        )])

    def test_parallel_group_uses_original_workspace_before_worktree_translation(self):
        self._run_batch([{"name": "first"}, {"name": "second"}], "--mode", "implement")
        records = [live_state.resolve_run_for_read(self.registry, path.stem, scope="all")[1]
                   for path in self.index_paths()]
        self.assertEqual(len(records), 2, {
            path.parent.name: path.read_text()[-500:] for path in self.out.glob("*/wrapper.stderr.log")
        })
        group, = {entry["context"]["group_id"] for entry in records}
        self.assertRegex(group, live_state.RUN_ID_RE)
        self.assertEqual({entry["context"]["task_key"] for entry in records}, {"first", "second"})
        for entry in records:
            self.assertEqual(entry["workspace_dir"], str(self.repo))
            self.assertEqual(Path(entry["execution_dir"]).parent, self.out / "_worktrees")
            self.assertEqual(entry["phase"], "done")
