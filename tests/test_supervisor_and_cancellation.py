"""Exercise supervisor process cleanup and parallel cancellation."""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import ExitStack, redirect_stderr, suppress
from io import StringIO
from textwrap import dedent
from unittest import mock

if __package__:
    from ._support import SCRIPTS, TempDirTestCase, CodexTestCase, _flock_sleeper, lock_released, _test_env
else:
    from _support import SCRIPTS, TempDirTestCase, CodexTestCase, _flock_sleeper, lock_released, _test_env

from codex_orch import parallel_runner, supervisor


class SupervisorCleanupTests(CodexTestCase):
    def _mock_process_table_clock(self):
        self.process = mock.Mock(getpid=lambda: 10, getpgrp=lambda: 10)
        elapsed = 0.0

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(supervisor, "os", self.process))
        stack.enter_context(mock.patch.object(supervisor, "time", mock.Mock(monotonic=lambda: elapsed, sleep=sleep)))

    def assert_signals(self, *, groups, pids=()):
        for sender, expected in ((self.process.killpg, groups), (self.process.kill, pids)):
            self.assertCountEqual([call.args for call in sender.call_args_list if call.args[1]], expected)

    def test_group_cleanup_signals_each_group_once_and_rechecks_start_identity(self):
        self._mock_process_table_clock()
        initial = {101: (100, 100, "a"), 102: (101, 102, "b"), 103: (102, 102, "c"),
                   104: (100, 10, "d"), 105: (100, 105, "e")}
        final = {**initial, 104: (1, 10, "reused"), 105: (1, 105, "reused"), 103: (1, 106, "c")}
        with mock.patch.object(supervisor, "_read_process_table", side_effect=[initial, final]):
            supervisor._terminate_group(100, 0, signal.SIGTERM)
        self.assert_signals(groups=[(100, signal.SIGTERM), (102, signal.SIGTERM), (105, signal.SIGTERM),
                                    (100, signal.SIGKILL), (102, signal.SIGKILL), (106, signal.SIGKILL)],
                            pids=[(104, signal.SIGTERM)])

    def test_group_cleanup_only_signals_new_targets_during_grace(self):
        self._mock_process_table_clock()
        initial = {101: (100, 101, "a"), 102: (100, 10, "b")}
        refreshed = {**initial, 103: (100, 100, "c"), 104: (101, 101, "d"),
                     105: (103, 105, "e"), 106: (102, 10, "f")}
        with mock.patch.object(supervisor, "_read_process_table", side_effect=[initial, refreshed, refreshed]):
            supervisor._terminate_group(100, 0.3, signal.SIGTERM)
        self.assert_signals(groups=[(100, signal.SIGTERM), (101, signal.SIGTERM), (105, signal.SIGTERM),
                                    (100, signal.SIGKILL), (101, signal.SIGKILL), (105, signal.SIGKILL)],
                            pids=[(102, signal.SIGTERM), (106, signal.SIGTERM),
                                  (102, signal.SIGKILL), (106, signal.SIGKILL)])

    def test_group_cleanup_falls_back_to_root_when_process_table_fails(self):
        self._mock_process_table_clock()
        snapshot = subprocess.CompletedProcess([], 0, stdout=" 101 100 101 S Mon Nov 23 19:43:28 2026\n")
        for failure in (subprocess.CompletedProcess([], 1), PermissionError()):
            for first in (snapshot, failure):
                with self.subTest(failure=type(failure).__name__, tracked=first is snapshot):
                    self.process.reset_mock()
                    self.process.environ = {"LC_ALL": "different"}
                    with mock.patch.object(subprocess, "run", side_effect=[first, failure]) as run:
                        supervisor._terminate_group(100, 0, signal.SIGTERM)
                    groups = [(100, signal.SIGTERM), (100, signal.SIGKILL)]
                    if first is snapshot:
                        groups.append((101, signal.SIGTERM))
                    self.assert_signals(groups=groups)
                    self.assertEqual(run.call_count, 2)
                    run.assert_called_with(["ps", "-Ao", "pid=,ppid=,pgid=,stat=,lstart="],
                                           env={"LC_ALL": "C"}, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, text=True, timeout=2.0, check=False)

    def test_group_cleanup_uses_verified_prior_samples_after_root_exits(self):
        self._mock_process_table_clock()
        prior = {101: (101, "a"), 102: (102, "b"), 103: (103, "c")}
        table = {101: (1, 105, "a"), 102: (1, 102, "reused")}
        self.process.killpg.side_effect = [ProcessLookupError(), None]
        self.process.kill.side_effect = ProcessLookupError
        with mock.patch.object(supervisor, "_read_process_table", return_value=table) as read:
            supervisor._terminate_group(100, 0, signal.SIGTERM, lambda: 0, prior_descendants=prior)
        self.assert_signals(groups=[(105, signal.SIGTERM)])
        read.assert_called_once()

    def _supervised_consult(self, *options, exit_code=0):
        terminate, run_supervised = supervisor._terminate_group, supervisor.run_supervised

        def short_grace(pid, _grace, signum, *args, **kwargs):
            return terminate(pid, 0.3, signum, *args, **kwargs)

        with mock.patch.object(supervisor, "_terminate_group", side_effect=short_grace):
            self._consult_in_process(*options, exit_code=exit_code, supervise=run_supervised)

    def test_run_codex_wall_timeout_kills_child_and_grandchild(self):
        self._stub_with_background_grandchild(wait_for_signal=True, ignore_term=True)
        self._supervised_consult("--timeout", 2, exit_code=124)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["status"], summary["exit_code"]), ("timeout", 124))
        self.assertEqual(summary["codex_exit_code"], -signal.SIGKILL)
        self.assertIs(summary["timed_out"], True)
        self.assertIs(summary["stall_timed_out"], False)
        self.assertTrue((self.out / "grandchild-ready").is_file())
        self._assert_grandchild_stopped()

    def _stub_with_background_grandchild(self, *, wait_for_signal, ignore_term=False):
        code = _flock_sleeper(ignore_term=ignore_term)
        self._stub_action(f'''\
            import json
            import os
            import signal
            import subprocess
            import sys
            import time

            child = subprocess.Popen(
                [sys.executable, '-B', '-c', {code!r}, str(artifacts)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            def stop(*_):
                child.wait(timeout=2)
                sys.exit(0)

            signal.signal(signal.SIGTERM, signal.SIG_IGN if {ignore_term!r} else stop)
            signal.signal(signal.SIGINT, stop)
            while not (artifacts / 'grandchild-ready').exists():
                assert child.poll() is None
                time.sleep(0.01)
            (artifacts / 'processes.json').write_text(json.dumps([os.getppid(), os.getpid()]))
            (artifacts / 'child-ready').touch()
            print('grandchild ready', flush=True)
            if {wait_for_signal!r}:
                time.sleep(15)
        ''')

    def _assert_grandchild_stopped(self):
        self.assertTrue(lock_released(self.out / "grandchild.lock"))

    def test_run_codex_forwards_signals_and_reports_cancellation_after_clean_exit(self):
        self._stub_with_background_grandchild(wait_for_signal=True)
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum.name):
                self.out = self.temp / signum.name
                command = self._wrapper_command(
                    "run_codex.sh", "consult", "--dir", self.corpus, "--prompt", "Inspect the corpus.",
                )
                ready = self.out / "child-ready"
                with subprocess.Popen(
                    command, cwd=self.temp, env=self.env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ) as wrapper:
                    try:
                        deadline = time.monotonic() + 10
                        while not ready.exists() and wrapper.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue(ready.exists(), "Codex fixture never signaled readiness")
                        supervisor_pid, codex_pid = self._read_json(self.out / "processes.json")
                        wrapper.send_signal(signum)
                        self.assertEqual(wrapper.wait(timeout=10), 128 + signum)
                        for pid in (supervisor_pid, codex_pid):
                            with self.assertRaises(ProcessLookupError):
                                os.kill(pid, 0)
                        self._assert_grandchild_stopped()
                        summary = self._read_json(self.out / "summary.json")
                        self.assertEqual(
                            (summary["status"], summary["exit_code"]), ("cancelled", 128 + signum),
                        )
                        for evidence in (summary, self._read_json(self.out / "supervisor_meta.json")):
                            self.assert_fields(evidence, codex_exit_code=0, cancelled=True, signal=signum)
                    except Exception:
                        if wrapper.poll() is None:
                            wrapper.kill()
                        if ready.exists():
                            supervisor_pid, codex_pid = self._read_json(self.out / "processes.json")
                            with suppress(ProcessLookupError):
                                os.killpg(codex_pid, signal.SIGKILL)
                            with suppress(ProcessLookupError):
                                os.kill(supervisor_pid, signal.SIGTERM)
                        raise

    def test_supervisor_cli_returns_signal_exit_after_clean_child_exit(self):
        metadata = {
            "cancelled": True, "signal": signal.SIGTERM, "codex_exit_code": 0,
            "timed_out": False, "stall_timed_out": False,
        }
        meta_path = self.temp / "meta.json"
        argv = [
            "supervisor", "--events", "unused", "--stderr", "unused",
            "--meta-out", str(meta_path), "--", "unused",
        ]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(supervisor, "run_supervised", return_value=metadata):
            self.assertEqual(supervisor._main(), 128 + signal.SIGTERM)
        self.assertEqual(self._read_json(meta_path), metadata)

    def test_supervisor_stops_background_grandchild_after_clean_child_exit(self):
        self._stub_with_background_grandchild(wait_for_signal=False)
        self._supervised_consult()
        self._assert_grandchild_stopped()
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["status"], summary["codex_exit_code"]), ("ok", 0))
        self.assertIs(summary["cancelled"], False)
        self.assertIsNone(summary["signal"])

    def test_supervisor_prunes_exited_child_and_drains_readers(self):
        root = self.temp
        child_pid, sampled, exited = [root / name for name in ("child", "sampled", "exited")]
        command = [
            sys.executable, "-B", "-c", dedent("""\
                import os
                import subprocess
                import sys
                import time
                from pathlib import Path

                child = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(5)"])
                Path(sys.argv[1]).write_text(f"{os.getpid()} {child.pid}")
                while not Path(sys.argv[2]).exists():
                    time.sleep(0.02)
                child.terminate()
                child.wait()
                Path(sys.argv[3]).touch()
                print("final output", flush=True)
            """), str(child_pid), str(sampled), str(exited),
        ]
        def process_table():
            if not child_pid.is_file() or exited.exists():
                return {}
            parent, child = map(int, child_pid.read_text().split())
            sampled.touch()
            return {child: (parent, parent, "child start")}

        with mock.patch.object(supervisor, "_read_process_table", side_effect=process_table), \
             mock.patch.object(supervisor, "_terminate_group", wraps=supervisor._terminate_group) as cleanup:
            metadata = supervisor.run_supervised(
                command, prompt_path=None, events_path=root / "events", stderr_path=root / "stderr",
                timeout_s=5, stall_timeout_s=0,
            )
        self.assertTrue(sampled.is_file())
        self.assertTrue(exited.is_file())
        cleanup.assert_not_called()
        self.assertEqual(metadata["codex_exit_code"], 0)
        self.assertEqual((root / "events").read_text(), "final output\n")

    def test_supervisor_cleans_sampled_separate_group_after_clean_root_exit(self):
        table, sleeper = self._separate_pgid_sleeper(root_exits=True)
        self._stub_action(sleeper)
        self._supervised_consult()
        self.assertIn("detached child stopped", (self.out / "events.jsonl").read_text(encoding="utf-8"))
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["status"], summary["codex_exit_code"]), ("ok", 0))
        table.unlink()

    def test_run_codex_stall_timeout_stops_silent_child(self):
        self._stub_action("import time\ntime.sleep(10)\n")
        self._supervised_consult("--stall-timeout", 1, exit_code=125)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["status"], "stall_timeout")
        self.assertEqual(summary["exit_code"], 125)
        self.assertEqual(summary["codex_exit_code"], -signal.SIGTERM)
        self.assertIs(summary["stall_timed_out"], True)

    def test_run_codex_stall_timeout_reclaims_separate_pgid_grandchild(self):
        table, sleeper = self._separate_pgid_sleeper()
        self._stub_action(sleeper)
        self._supervised_consult("--stall-timeout", 2, exit_code=125)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["status"], summary["exit_code"]), ("stall_timeout", 125))
        self._assert_separate_pgid_child_reclaimed(table)

    def test_run_codex_streaming_activity_resets_stall_timeout(self):
        # Start emitting immediately and outlive the idle budget with a wide margin between beats.
        command = ["/bin/sh", "-c", 'for i in 0 1 2 3 4 5 6 7; do printf "%s\\n" "$i"; sleep 0.3; done']
        events = self.temp / "events"
        metadata = supervisor.run_supervised(
            command, prompt_path=None, events_path=events, stderr_path=self.temp / "stderr",
            timeout_s=10, stall_timeout_s=2,
        )
        self.assertEqual(metadata["codex_exit_code"], 0)
        self.assertIs(metadata["stall_timed_out"], False)
        self.assertGreater(metadata["duration_s"], metadata["stall_timeout_s"])
        self.assertEqual(events.read_text().splitlines(), list(map(str, range(8))))

    def test_parallel_supervisor_registers_before_launch_and_hides_child_registry(self):
        registry, events, marker = [self.temp / name for name in ("registry.jsonl", "events.jsonl", "child-executed")]
        cmd = [sys.executable, "-B", "-c", dedent("""\
            import json
            import os
            import sys
            from pathlib import Path

            Path(sys.argv[2]).touch()
            assert "CODEX_ORCH_PROCESS_REGISTRY" not in os.environ
            entry, = map(json.loads, Path(sys.argv[1]).read_text().splitlines())
            assert (entry["pid"], entry["pgid"]) == (os.getpid(), os.getpgrp())
            print(os.getpid())
        """), str(registry), str(marker)]
        for path in (self.temp, registry):
            with self.subTest(registration_fails=path == self.temp), \
                 mock.patch.dict(os.environ, {supervisor.PROCESS_REGISTRY_ENV: str(path)}), \
                 redirect_stderr(StringIO()) as stderr:
                result = supervisor.run_supervised(
                    cmd, prompt_path=None, events_path=events, stderr_path=self.temp / "stderr.log",
                    timeout_s=5, inherit_env=True,
                )
                if path == self.temp:
                    self.assert_fields(result, failure_category="launch_error", codex_exit_code=1)
                    self.assertIn("unable to register supervised process", stderr.getvalue())
                    self.assertFalse(marker.exists())
                else:
                    self.assertEqual(result["codex_exit_code"], 0)
                    entry, = map(json.loads, registry.read_text().splitlines())
                    self.assertEqual(entry["pid"], int(events.read_text()))
                    self.assertEqual(entry["pgid"], entry["pid"])
                    self.assertTrue(entry["start"] or entry["darwin_start"])


class ParallelCancellationTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.out, self.target = self.temp / "out", self.temp / "target"
        self.target.mkdir()
        self.spec = self.temp / "spec.md"
        self.spec.write_text("Inspect the target.\n")
        self.wrapper = self.temp / "wrapper"
        self.env = _test_env(self.temp)
        child_code = _flock_sleeper(ignore_term=True)
        register = dedent('''\
            import os, subprocess, sys
            sys.path.insert(0, sys.argv[1])
            from codex_orch import supervisor
            child = subprocess.Popen([sys.executable, "-B", "-c", sys.argv[2], sys.argv[3]], start_new_session=True)
            assert supervisor._register_child(os.environ[supervisor.PROCESS_REGISTRY_ENV], child.pid, child.pid)
        ''')
        self.wrapper.write_text(dedent(f'''\
            #!/usr/bin/env python3
            import fcntl
            import json
            import os
            import signal
            import subprocess
            import sys
            from pathlib import Path

            out = Path(sys.argv[sys.argv.index("--out-dir") + 1])
            if out.name == "queued":
                (out.parent / "queued-started").touch()
                sys.exit(1)

            def stop(*_):
                sys.exit(0)
            mode = os.environ["TEST_PARALLEL_WRAPPER"]
            signal.signal(signal.SIGTERM, signal.SIG_IGN if mode == "stubborn" else stop)
            with (out / "wrapper.lock").open("wb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                (out / "wrapper.pid").write_text(str(os.getpid()))
                invocation_id = sys.argv[sys.argv.index("--invocation-id") + 1]
                (out / "summary.json").write_text(json.dumps({{
                    "status": "ok", "exit_code": 0, "invocation_id": invocation_id,
                }}))
                if mode == "finish":
                    sys.exit(0)
                if mode in ("nested", "registered"):
                    code = {child_code!r}
                    if mode == "registered":
                        subprocess.run([sys.executable, "-B", "-c", {register!r},
                                        os.environ["TEST_ORCHESTRATOR_SCRIPTS"], code, str(out)],
                                       check=True)
                    else:
                        subprocess.Popen([sys.executable, "-B", "-c", code, str(out)], start_new_session=True)
                (out / "wrapper-ready").touch()
                while True:
                    signal.pause()
        '''))
        self.wrapper.chmod(0o700)

    def _arguments(self, names=("active",), max_parallel=1, targets=None):
        manifest = self.temp / "manifest.json"
        manifest.write_text(json.dumps([
            {"name": name, "spec": str(self.spec), "dir": str(target)}
            for name, target in zip(names, targets or [self.target] * len(names))
        ]))
        return ["--dir", str(self.target), "--manifest", str(manifest),
                "--out-dir", str(self.out), "--max-parallel", str(max_parallel)]

    def _await_ready(self, proc, worker, name):
        deadline = time.monotonic() + 10
        while not (worker / f"{name}-ready").exists():
            self.assertIsNone(proc.poll(), "Coordinator exited before the worker was ready.")
            self.assertLess(time.monotonic(), deadline, f"{name} did not become ready.")
            time.sleep(0.01)
        return int((worker / f"{name}.pid").read_text())

    def _is_stopped(self, worker, name):
        return lock_released(worker / f"{name}.lock")

    def _reclaim_fixture(self, proc, processes):
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)
        for worker, name in processes:
            pid_file = worker / f"{name}.pid"
            if pid_file.exists() and not self._is_stopped(worker, name):
                with suppress(ProcessLookupError):
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)

    def _cancel(self, signum, *, mode="cooperative", queued=False, verification=False):
        active = ["active", "also-active"] if verification else ["active"]
        args = self._arguments(active + (["queued"] if queued else []), max_parallel=len(active))
        if verification:
            self._init_git_repo(self.target)
            subprocess.run(["git", "-C", str(self.target), "commit", "-qm", "Base", "--allow-empty"],
                           env=self.env, check=True, capture_output=True)
            args += ["--worktree", "--verify-cmd", json.dumps(["true"])]
        entry = dedent('''\
            import os, select, sys
            sys.path.insert(0, sys.argv.pop(1))
            from codex_orch import parallel_runner

            def unexpected(*args, **kwargs):
                raise AssertionError("Interrupted work reached merge or host verification.")

            parallel_runner.check_merges = parallel_runner.run_verifications = unexpected
            if os.environ["TEST_PARALLEL_WRAPPER"] == "registered":
                # The launcher exits before the first process-table sample.
                parallel_runner.ParallelCancellation.watch = lambda self: select.select([self._read_fd], [], [], 0.05)
            sys.exit(parallel_runner.main())
        ''')
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", entry, str(SCRIPTS), str(self.wrapper), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**self.env, "CODEX_ORCH_PARALLEL_CANCEL_GRACE_S": "0.15", "TEST_PARALLEL_WRAPPER": mode,
                 "TEST_ORCHESTRATOR_SCRIPTS": str(SCRIPTS)},
        )
        processes = [(self.out / name, "wrapper") for name in active]
        if mode in ("nested", "registered"):
            processes.append((self.out / "active", "grandchild"))
        try:
            pids = [self._await_ready(proc, worker, name) for worker, name in processes]
            if mode in ("nested", "registered"):
                wrapper_pid, grandchild_pid = pids
                self.assertEqual(os.getpgid(grandchild_pid), grandchild_pid)
                self.assertNotEqual(os.getpgid(wrapper_pid), os.getpgid(grandchild_pid))
            os.kill(proc.pid, signum)
            stdout, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 128 + signum, stderr)
            self.assertIn("status: cancelled", stdout)
            self.assertIn("merge_ok: null", stdout)
            for (worker, name), pid in zip(processes, pids):
                self.assertTrue(self._is_stopped(worker, name), f"{name} {pid} survived cancellation.")
                if name == "wrapper":
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
        finally:
            self._reclaim_fixture(proc, processes)
        summary = self._read_json(self.out / "parallel-summary.json")
        self.assertEqual((summary["status"], summary["signal"]), ("cancelled", signum))
        self.assertIsNone(summary["merge_ok"])
        self.assertEqual(summary["merge_check"], [])
        for task in summary["tasks"][:len(active)]:
            self.assertEqual((task["status"], task["exit_code"], task["started"]),
                             ("cancelled", 128 + signum, True))
        return summary

    def test_parallel_parent_only_sigterm_skips_merge_and_verification(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                self.out = self.temp / signum.name
                summary = self._cancel(signum, verification=signum == signal.SIGTERM)
                self.assertNotIn("verification", summary)
                self.assertNotIn("verification_ok", summary)
                self.assertFalse((self.out / "verification.json").exists())

    def test_parallel_escalates_to_grandchild_in_separate_session(self):
        self._cancel(signal.SIGTERM, mode="nested")

    def test_parallel_cancels_registered_grandchild_after_launcher_exits(self):
        summary = self._cancel(signal.SIGTERM, mode="registered")
        self.assertNotIn("cleanup_incomplete", summary)

    def test_parallel_descendant_reused_during_identity_lookup_is_never_signalled(self):
        wrapper, pid, replacement_pgid = 900001, 900002, 900003
        proc = mock.Mock(pid=wrapper, returncode=None)
        table = {wrapper: (os.getpid(), wrapper, "wrapper"), pid: (wrapper, pid, "original")}
        replacement = (1, replacement_pgid, "replacement")
        observations = []

        def read_start(pid, **_):
            observations.append("start")
            return "replacement start"

        def read_single(pid, **_):
            observations.append("native")
            return replacement

        def killpg(pgid, signum):
            if (pgid, signum) == (wrapper, signal.SIGTERM):
                proc.returncode = 0

        with ExitStack() as stack, mock.patch.object(parallel_runner, "_read_single_process", side_effect=read_single), \
                mock.patch.object(parallel_runner.process_identity, "read_process_start", side_effect=read_start), \
                mock.patch.object(os, "killpg", side_effect=killpg) as groups, mock.patch.object(os, "kill") as pids:
            cancellation = parallel_runner.ParallelCancellation(stack)
            cancellation._active.add(proc)
            cancellation._read_process_table = mock.Mock(return_value=table)
            cancellation.terminate()
        self.assertEqual(observations, ["start", "native"])
        self.assertEqual(groups.call_args_list, [mock.call(wrapper, signal.SIGTERM)])
        pids.assert_not_called()

    def test_parallel_registered_group_survives_leader_exit_and_signals_reparented_member(self):
        pgid, member = 900001, 900002
        registry = self.temp / "registry.jsonl"
        registry.write_text(json.dumps({"pid": pgid, "pgid": pgid, "start": "101"}) + "\n")
        table = {pgid: (os.getpid(), pgid, "101")}

        def killpg(group, signum):
            self.assertEqual(group, pgid)
            if not table:
                raise ProcessLookupError
            if signum == signal.SIGKILL:
                table.clear()

        with ExitStack() as stack, mock.patch.object(parallel_runner.sys, "platform", "linux"), \
                mock.patch.object(parallel_runner, "_read_single_process", side_effect=lambda pid, **_: table.get(pid)), \
                mock.patch.object(parallel_runner.process_identity, "read_process_start", return_value="102"), \
                mock.patch.object(os, "killpg", side_effect=killpg) as groups:
            cancellation = parallel_runner.ParallelCancellation(stack)
            cancellation._grace = 0
            cancellation._registries[str(registry)] = 0
            cancellation._read_process_table = mock.Mock(side_effect=lambda **_: table.copy())
            cancellation._refresh_descendants(time.monotonic() + 1)
            del table[pgid]
            table[member] = (1, pgid, "102")
            cancellation.terminate()
        self.assertIn(mock.call(pgid, signal.SIGTERM), groups.call_args_list)
        self.assertIn(mock.call(pgid, signal.SIGKILL), groups.call_args_list)
        self.assertEqual(cancellation.uncleaned_descendants, [])

    def test_parallel_registered_group_with_no_verifiable_members_reports_incomplete_cleanup(self):
        pgid = 900001
        registry = self.temp / "registry.jsonl"
        registry.write_text(json.dumps({"pid": pgid, "pgid": pgid, "start": "101"}) + "\n")

        for table in ({}, None):
            with self.subTest(table=table), ExitStack() as stack, redirect_stderr(StringIO()), \
                    mock.patch.object(parallel_runner, "_read_single_process", return_value=None), \
                    mock.patch.object(os, "getpgid", side_effect=ProcessLookupError), \
                    mock.patch.object(os, "killpg") as groups:
                cancellation = parallel_runner.ParallelCancellation(stack)
                cancellation._grace = 0
                cancellation._escalation = 0.05
                cancellation._registries[str(registry)] = 0
                cancellation._read_process_table = mock.Mock(return_value=table)
                cancellation.terminate()
                self.assertEqual(cancellation.uncleaned_descendants, [pgid])
                self.assertTrue(groups.call_args_list)
                self.assertEqual(set(call.args for call in groups.call_args_list), {(pgid, 0)})

    def test_parallel_escalates_to_sigkill_when_refresh_passes_cleanup_deadline(self):
        wrapper = 900001
        proc = mock.Mock(pid=wrapper, returncode=None)
        now = 100.0

        def refresh(*args, **kwargs):
            nonlocal now
            now = 105.0
            return {}

        def killpg(pgid, signum):
            if (pgid, signum) == (wrapper, signal.SIGKILL):
                proc.poll.side_effect = reap

        def reap():
            proc.returncode = -signal.SIGKILL
            return proc.returncode

        with ExitStack() as stack, mock.patch.object(time, "monotonic", side_effect=lambda: now), \
                mock.patch.object(os, "killpg", side_effect=killpg) as groups:
            cancellation = parallel_runner.ParallelCancellation(stack)
            cancellation._grace = cancellation._escalation = 1
            cancellation._active.add(proc)
            cancellation._refresh_descendants = mock.Mock(side_effect=refresh)
            cancellation.terminate()
        self.assertEqual(groups.call_args_list, [mock.call(wrapper, signal.SIGTERM), mock.call(wrapper, signal.SIGKILL)])
        proc.poll.assert_called_once_with()
        self.assertEqual(cancellation.uncleaned_descendants, [])

    def test_parallel_descendant_uses_darwin_native_start_during_table_outage(self):
        pid, pgid = 900001, 900002
        native_row = (1, pgid, (123, 456))

        def killpg(group, signum):
            nonlocal native_row
            self.assertEqual(group, pgid)
            if signum == signal.SIGKILL:
                native_row = None

        with ExitStack() as stack, mock.patch.object(parallel_runner.sys, "platform", "darwin"), \
                mock.patch.object(parallel_runner, "_read_darwin_process_info", side_effect=lambda _: native_row), \
                mock.patch.object(parallel_runner.process_identity, "read_process_start") as read_start, \
                mock.patch.object(os, "getpgid", side_effect=ProcessLookupError), \
                mock.patch.object(os, "killpg", side_effect=killpg) as groups:
            cancellation = parallel_runner.ParallelCancellation(stack)
            cancellation._grace = 0
            cancellation._descendants[pid] = parallel_runner._ProcessIdentity(None, None, "123.000456")
            cancellation._read_process_table = mock.Mock(return_value=None)
            cancellation.terminate()
        self.assertIn(mock.call(pgid, signal.SIGKILL), groups.call_args_list)
        self.assertEqual(cancellation.uncleaned_descendants, [])
        read_start.assert_not_called()

    def test_parallel_queued_wrapper_never_starts(self):
        summary = self._cancel(signal.SIGTERM, mode="stubborn", queued=True)
        self.assertFalse((self.out / "queued-started").exists())
        queued = summary["tasks"][1]
        self.assertEqual((queued["task"], queued["status"], queued["started"], queued["exit_code"]),
                         ("queued", "cancelled", False, 128 + signal.SIGTERM))

    def test_parallel_wrapper_exits_during_registration_and_reused_group_is_never_signalled(self):
        real_popen = subprocess.Popen
        procs = []

        def exit_before_registering(cmd, **kwargs):
            if cmd[0] != str(self.wrapper):
                return real_popen(cmd, **kwargs)
            proc = real_popen([sys.executable, "-B", "-c", "pass"], **kwargs)
            procs.append(proc)
            self.assertEqual(proc.wait(timeout=5), 0)
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGINT)
            return proc

        options = parallel_runner.usage().parse_args(self._arguments())
        tasks, _ = parallel_runner.prepare_tasks(options, self.out, False)
        signals = (signal.SIGTERM, signal.SIGINT)
        previous = [signal.getsignal(signum) for signum in signals]
        def replacement_table(**_):
            pid = procs[0].pid
            return {pid: (1, pid, "replacement start"), pid + 1: (pid, pid, "replacement child start")}

        with ExitStack() as stack, mock.patch.object(subprocess, "Popen", side_effect=exit_before_registering), \
                mock.patch.object(os, "killpg") as killpg:
            cancellation = parallel_runner.ParallelCancellation(stack)
            cancellation._read_process_table = replacement_table
            result = parallel_runner.run_one(tasks[0], str(self.wrapper), options, None, cancellation)
            cancellation.terminate()
            self.assertEqual(os.read(cancellation._read_fd, 2), b"\0")
        self.assertEqual([signal.getsignal(signum) for signum in signals], previous)
        self.assertEqual([proc.returncode for proc in procs], [0])
        killpg.assert_not_called()
        self.assertEqual((result["status"], result["signal"], result["exit_code"]),
                         ("cancelled", signal.SIGTERM, 128 + signal.SIGTERM))

    def test_parallel_cancellation_interrupts_host_verification_and_skips_next_command(self):
        second_target = self.temp / "second-target"
        second_target.mkdir()
        second_marker = self.temp / "second-started"
        verify_script = _flock_sleeper(
            name="verify", ignore_term=True,
            before_ready='print("x" * (1024 * 1024), flush=True); print("verification started", flush=True)',
        )
        commands = [
            [sys.executable, "-B", "-c", verify_script, str(self.temp)],
            [sys.executable, "-B", "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()", str(second_marker)],
        ]
        for repo, cmd in zip((self.target, second_target), commands):
            (repo / ".codex-orchestrator.json").write_text(json.dumps({"verify_commands": {"test": cmd}}))
            self._init_git_repo(repo)
            for git_args in (("add", ".codex-orchestrator.json"), ("commit", "-qm", "Base")):
                subprocess.run(["git", "-C", str(repo), *git_args], env=self.env, check=True, capture_output=True)
        args = self._arguments(("first", "second"), targets=(self.target, second_target))
        entry = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                 "from codex_orch import parallel_runner; sys.exit(parallel_runner.main())")
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", entry, str(SCRIPTS), str(self.wrapper),
             *args, "--worktree", "--verify-preset", "test"],
            env={**self.env, "TEST_PARALLEL_WRAPPER": "finish"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self._await_ready(proc, self.temp, "verify")
            proc.send_signal(signal.SIGTERM)
            _, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 128 + signal.SIGTERM, stderr)
            self.assertTrue(self._is_stopped(self.temp, "verify"))
            self.assertFalse(second_marker.exists())
        finally:
            self._reclaim_fixture(proc, [(self.temp, "verify")])
        summary = self._read_json(self.out / "parallel-summary.json")
        self.assertEqual((summary["status"], summary["signal"]), ("cancelled", signal.SIGTERM))
        self.assertNotIn("verification_ok", summary)
        self.assertNotIn("verification", summary)
        record = self._read_json(self.out / "verification-1.json")
        self.assertIs(record["cancelled"], True)
        self.assertIs(record["ok"], False)
        self.assertIn("verification started", record["stdout_tail"])
        self.assertFalse((self.out / "verification-2.json").exists())

    def test_parallel_cleanup_bounds_process_table_failure_and_uses_verified_fallback(self):
        parser = parallel_runner.usage()
        options = parser.parse_args(self._arguments())
        wrapper_pid, descendant_pid = 900001, 900002
        initial_table = {
            wrapper_pid: (os.getpid(), wrapper_pid, "wrapper start"),
            descendant_pid: (wrapper_pid, descendant_pid, "descendant table start"),
        }
        for fallback in ("descendant process start", None):
            with self.subTest(fallback=fallback):
                alive = True
                discovered = False
                stderr = StringIO()
                signals = []

                def read_start(pid, **_):
                    self.assertEqual(pid, descendant_pid)
                    return fallback if discovered else "descendant process start"

                def killpg(pgid, signum):
                    nonlocal alive
                    self.assertEqual(pgid, descendant_pid)
                    signals.append(signum)
                    if signum == signal.SIGKILL:
                        alive = False

                def getpgid(pid):
                    self.assertEqual(pid, descendant_pid)
                    if not alive:
                        raise ProcessLookupError
                    return descendant_pid

                def run_workers(tasks, _run_codex, _options, _table, cancellation):
                    nonlocal discovered
                    proc = mock.Mock(pid=wrapper_pid, returncode=None)
                    cancellation._active.add(proc)
                    cancellation._refresh_descendants(time.monotonic() + 1)
                    self.assertIn(descendant_pid, cancellation._descendants)
                    discovered = True
                    proc.returncode = 0
                    cancellation._active.remove(proc)
                    cancellation._receive_signal(signal.SIGTERM, None)
                    return [parallel_runner.cancelled_task(task, signal.SIGTERM) for task in tasks]

                with ExitStack() as stack, redirect_stderr(stderr):
                    stack.enter_context(mock.patch.dict(os.environ, {
                        "CODEX_ORCH_PARALLEL_CANCEL_GRACE_S": "0",
                        "CODEX_ORCH_PARALLEL_CANCEL_ESCALATION_S": "0.15",
                    }))
                    cancellation = parallel_runner.ParallelCancellation(stack)
                    cancellation._read_process_table = mock.Mock(
                        side_effect=lambda **_: None if discovered else initial_table,
                    )
                    stack.enter_context(mock.patch.object(parallel_runner, "_read_single_process",
                                                          side_effect=lambda pid, **_: (None if discovered else
                                                                                       initial_table.get(pid))))
                    stack.enter_context(mock.patch.object(parallel_runner, "run_workers", side_effect=run_workers))
                    stack.enter_context(mock.patch.object(parallel_runner.process_identity, "read_process_start",
                                                          side_effect=read_start))
                    stack.enter_context(mock.patch.object(os, "getpgid", side_effect=getpgid))
                    stack.enter_context(mock.patch.object(os, "killpg", side_effect=killpg))
                    kill = stack.enter_context(mock.patch.object(os, "kill"))
                    stack.enter_context(mock.patch.object(parallel_runner, "print_summary"))
                    started = time.monotonic()
                    exit_code = parallel_runner.run_parallel(str(self.wrapper), options, parser, cancellation)
                    self.assertLess(time.monotonic() - started, 1.0)
                    self.assertEqual(exit_code, 128 + signal.SIGTERM)
                    kill.assert_not_called()
                summary = self._read_json(self.out / "parallel-summary.json")
                self.assertEqual(summary["status"], "cancelled")
                if fallback is not None:
                    self.assertIn(signal.SIGKILL, signals)
                    self.assertNotIn("cleanup_incomplete", summary)
                else:
                    self.assertEqual(signals, [])
                    self.assertIs(summary["cleanup_incomplete"], True)
                    self.assertEqual(summary["uncleaned_descendants"], [descendant_pid])
                    self.assertIn(str(descendant_pid), stderr.getvalue())
