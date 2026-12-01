"""Offline controller, run lifecycle, and operator CLI tests."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

try:
    from ._remote_support import SHIM, use_real_fsync, use_real_process_start
    from .test_remote_transport import SimulatedDispatchTestBase
except ImportError:
    from _remote_support import SHIM, use_real_fsync, use_real_process_start
    from test_remote_transport import SimulatedDispatchTestBase

from codex_orch.remote import controller as controller_module
from codex_orch.remote.controller import resolve_cluster_path
from codex_orch.remote.models import ValidationError, load_cluster_config


class ControllerDispatchTests(SimulatedDispatchTestBase):
    def test_controller_resumes_legacy_state_files_in_order(self):
        self.start_run([self.task("job", 20, allowed_hosts=["a"])])
        current = self.run_dir / "state.v4.4.json"
        previous = self.run_dir / "state.v4.2.json"
        intermediate = self.run_dir / "state.v4.1.json"
        data = json.loads(current.read_text())
        for field in ("submission_key", "cancel_requested_at", "last_kill_at", "kill_attempts"):
            data["tasks"]["job"]["attempts"][0].pop(field)
        data["tasks"]["job"]["attempts"][0]["last_log_line"] = "v4.2 log"
        previous.write_text(json.dumps(data))
        for host in data["hosts"].values():
            host.pop("preflight_error")
        for attempt in data["tasks"]["job"]["attempts"]:
            attempt.pop("external_job_id")
            attempt.pop("job_state")
            attempt["last_log_line"] = "v4.1 log"
        intermediate.write_text(json.dumps(data))
        for path, line in ((current, ""), (previous, "v4.2 log"), (intermediate, "v4.1 log")):
            with self.subTest(state=path.name):
                self.tick()
                self.assertEqual(self.status()["tasks"]["job"]["attempts"][0]["last_log_line"], line)
                current.unlink()
                path.unlink(missing_ok=True)
        self.tick(20)
        self.assertTrue(self.status()["terminal"])
        self.assertTrue(current.is_file())

    def test_logs_persist_and_cli_is_local(self):
        self.start_run([self.task("job", 20)], {"a": self.host(count=1)})
        content = "first\n  " + "x" * 130 + "  \n\n"

        def probe(transport, host, active):
            snapshot = transport.probe(host, active)
            snapshot.attempts["job"].log_tail = content
            return snapshot

        self.controller.probe_fn = probe
        self.tick(3)
        path = self.run_dir / "logs" / "job.tail.log"
        self.assertEqual(path.read_text(), content)
        self.assert_mode(path, 0o600)
        calls = list(self.transport.calls)
        self.assertEqual(self.controller.logs(self.run_dir, "job", lines=2)["log_tail"],
                         "  " + "x" * 130 + "  \n\n")
        self.assertEqual(self.cli("logs", *self.run_args, "--task", "job"), content)
        data = json.loads(self.cli("logs", *self.run_args, "--task", "job", "--lines", 1,
                                    "--format", "json"))
        self.assertEqual(data["log_tail"], "\n")
        self.assertEqual(self.transport.calls, calls)
        self.assertEqual(self.status()["tasks"]["job"]["attempts"][-1]["last_log_line"], "x" * 120)
        table = self.cli("status", *self.run_args, "--format", "table")
        for field in ("ELAPSED", "LAST_LOG", "x" * 120):
            self.assertIn(field, table)

    def test_wait_change_terminal_timeout_and_controller_stopped(self):
        self.start_run([self.task("short"), self.task("long", 10)], {"a": self.host(count=2)})
        pidfile = self.run_dir / "controller.pid"
        pidfile.write_text(f"{os.getpid()}\n")
        self.controller.sleeper = self.tick
        result = self.controller.wait(self.run_dir, poll_interval_s=1)
        self.assertEqual((result["reason"], result["elapsed_s"], result["changed_tasks"]),
                         ("change", 1, ["short"]))
        self.assertEqual([event["kind"] for event in result["new_events"]], ["task_completed"])
        self.assertEqual(result["task_counts"], {"completed": 1, "running": 1})
        self.controller.sleeper = self.clock.advance
        result = self.controller.wait(self.run_dir, until="terminal", timeout_s=2, poll_interval_s=10)
        self.assertEqual((result["reason"], result["elapsed_s"], result["exit_code"]), ("timeout", 2, 124))
        self.assertEqual(json.loads(self.cli("wait", *self.run_args, "--until", "terminal",
                                             "--timeout", 0, expected=124))["reason"], "timeout")

        def stop_controller(seconds):
            self.clock.advance(seconds)
            pidfile.unlink()

        self.controller.sleeper = stop_controller
        result = self.controller.wait(self.run_dir, until="terminal", poll_interval_s=1)
        self.assertEqual((result["reason"], result["controller_alive"], result["exit_code"]),
                         ("controller_stopped", False, 1))
        pidfile.write_text(f"{os.getpid()}\n")
        self.controller.sleeper = self.tick
        result = self.controller.wait(self.run_dir, until="terminal", poll_interval_s=2)
        self.assertEqual((result["reason"], result["elapsed_s"], result["changed_tasks"]),
                         ("terminal", 6, ["long"]))
        self.assertEqual(self.controller.wait(self.run_dir, until="terminal")["elapsed_s"], 0)

    def test_host_set_reconfigures_running_inventory_and_resets_backoff(self):
        self.config([self.task("job")], {"a": self.host()}, preflight={"cmd": "true"})
        self.transport.preflight_failures.add("a")
        self.initialize()
        old_host = load_cluster_config(self.cluster).hosts["a"]
        with patch.object(self.transport, "close_host", create=True) as close:
            updated = self.controller.host_set(self.run_dir, "a", ssh_target="worker@new", ssh_port=2200)
            close.assert_called_once_with(old_host)
        self.assertEqual((updated["ssh_target"], updated["ssh_port"]), ("worker@new", 2200))
        self.assertEqual(self.status()["hosts"]["a"]["next_preflight_at"], self.clock())
        self.assertEqual(load_cluster_config(self.cluster).hosts["a"], old_host)
        self.transport.preflight_failures.clear()
        with patch.object(self.transport, "run_preflight", wraps=self.transport.run_preflight) as preflight:
            self.assertEqual(self.tick()["dispatched"][0]["task_id"], "job")
            host = preflight.call_args.args[0]
            self.assertEqual((host.ssh_target, host.ssh_port), ("worker@new", 2200))
        result = json.loads(self.cli("host-set", *self.run_args, "--host", "a",
                                      "--ssh-target", "worker@newer"))
        self.assertEqual(result["ssh_port"], 2200)
        self.assertTrue((self.run_dir / "cluster.json").exists())
        self.assertEqual(self.event_kinds().count("host_updated"), 2)

    def test_add_tasks_auto_resume_reuses_controller_settings(self):
        for poll_interval, caffeinate in ((20.0, False), (2.5, True)):
            with self.subtest_run(f"restart-{poll_interval}", poll_interval=poll_interval, caffeinate=caffeinate):
                self.config([self.task("job")], {"a": self.host()})
                if caffeinate:
                    with patch.object(self.controller, "_spawn", return_value=os.getpid()):
                        self.controller.start_detached(self.run_dir, self.cluster, self.manifest,
                                                       poll_interval_s=poll_interval, caffeinate=caffeinate)
                    self.assertEqual(json.loads((self.run_dir / "controller.json").read_text()),
                                     {"poll_interval_s": poll_interval, "caffeinate": caffeinate})
                    (self.run_dir / "controller.pid").unlink()
                else:
                    self.initialize()
                    result = self.controller.add_tasks(self.run_dir, self.write_tasks_file([self.task("one")]))
                    self.assertIn("start --resume", result["hint"])
                stop_flag = self.run_dir / "stop.flag"
                stop_flag.write_text("stop")

                def restart(*args):
                    self.assertFalse(stop_flag.exists())
                    return os.getpid()

                tasks = self.write_tasks_file([self.task("two")])
                with patch.object(self.controller, "_spawn", side_effect=restart) as spawn:
                    result = json.loads(self.cli("add-tasks", *self.run_args, "--tasks", tasks, "--auto-resume"))
                spawn.assert_called_once_with(self.run_dir, poll_interval, caffeinate)
                self.assertTrue(result["controller_alive"])
                self.assertEqual(result["added_tasks"], ["two"])
                self.assertFalse(stop_flag.exists())

    def test_stop_cancels_only_confirmed_kills_and_blocks_dependents(self):
        self.start_run([self.task("job", 100), self.task("child", depends_on=["job"])])
        with patch.object(self.transport, "kill_pgid", return_value=self.transport.result(False)):
            failed = self.controller.stop(self.run_dir, kill_remote=True)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["failed_kills"], ["job"])
        self.assertEqual(failed["tasks"]["job"]["state"], "running")
        stopped = self.controller.stop(self.run_dir, kill_remote=True)
        self.assertTrue(stopped["ok"])
        self.assertTrue(stopped["terminal"])
        self.assertEqual(stopped["cancelled_tasks"], ["job"])
        self.assertEqual(stopped["tasks"]["child"]["state"], "blocked_dep")
        attempt = stopped["tasks"]["job"]["attempts"][0]
        self.assertEqual((attempt["state"], attempt["cancel_reason"], attempt["finished_at"]),
                         ("cancelled", "stop_kill_remote", self.clock()))
        event = next(row for row in self.events() if row["kind"] == "task_cancelled")
        self.assertEqual(event["details"], {"attempt": 1, "reason": "stop_kill_remote"})

    def test_table_sections_and_mutation_receipts(self):
        self.config([self.task("job", 100, allowed_hosts=["a"])])
        config = (*self.config_args, "--format", "table")
        run = self.run_args
        plan = self.cli("plan", *config, "--live-probe")
        for text in ("\nHOSTS / GPUS\n", "\nEXECUTION_ORDER\n", "MEM_MB", "EXT_BUSY"):
            self.assertIn(text, plan)
        with patch.object(self.controller, "_spawn", return_value=os.getpid()):
            start = self.cli("start", *config, *run)
        fields, tables = start.split("\nHOSTS\n", 1)
        hosts, dispatched = tables.split("\nDISPATCHED\n", 1)
        self.assertIn("controller_pid", fields)
        self.assertNotIn("host_gpu_summary", fields)
        self.assertNotIn("dispatched", fields)
        self.assertEqual(hosts.splitlines()[0].split(), ["HOST", "STATE", "FREE", "LEASED", "DISK_GB", "DRAINING_FOR"])
        self.assertEqual([row.split() for row in dispatched.splitlines()],
                         [["TASK_ID", "HOST", "GPUS", "ATTEMPT", "JOB_HANDLE"], ["job", "a", "0", "1", "2001"]])

        payload = self.write_tasks_file([self.task("added", depends_on=["job"])])
        table = self.cli("add-tasks", *run, "--tasks", payload, "--format", "table")
        fields = table.split("\nHOSTS\n", 1)[0]
        self.assertIn('["added"]', fields)
        self.assertNotIn("host_gpu_summary", fields)
        self.assertNotIn('"attempt_dir"', table)
        self.assertEqual(table.split("\nTASKS\n", 1)[1].splitlines()[1].split()[:2], ["added", "pending"])

        for action in (("status",), ("cordon", "--host", "b")):
            table = self.cli(*action, *run, "--format", "table")
            for text in ("task_counts", "\nHOSTS\n", "\nTASKS\n", "DRAINING_FOR", "ATTEMPTS"):
                self.assertIn(text, table)
            self.assertNotIn('"attempt_dir"', table)
        receipt = json.loads(self.cli("uncordon", *run, "--host", "b"))
        self.assertEqual((receipt["ok"], receipt["action"], receipt["host_id"]), (True, "uncordon", "b"))
        self.assertIn("hosts", receipt)
        cancelled = json.loads(self.cli("cancel", *run, "--task", "job"))
        self.assertEqual((cancelled["action"], cancelled["cancelled_tasks"]), ("cancel", ["job"]))
        table = self.cli("requeue", *run, "--task", "job", "--format", "table")
        self.assertIn("requeued_tasks", table)
        self.assertIn("\nTASKS\n", table)

    def test_add_tasks_live_and_invalid_payloads_leave_run_files_unchanged(self):
        self.start_run([self.task("completed"), self.task("cancelled", 100), self.task("live", 100)])
        self.tick(2)
        self.controller.cancel(self.run_dir, task_id="cancelled")
        payload = self.write_tasks_file([self.task("new-ready", depends_on=["completed"])])
        receipt = self.controller.add_tasks(self.run_dir, payload)
        self.assertEqual((receipt["action"], receipt["added_tasks"]), ("add_tasks", ["new-ready"]))
        self.assertEqual(receipt["tasks"]["new-ready"]["state"], "ready")
        self.assertEqual(receipt["tasks"]["live"]["state"], "running")
        self.write_tasks_file({"tasks": [self.task("new-blocked", depends_on=["cancelled"]),
                                         self.task("new-pending", depends_on=["live"])]})
        receipt = json.loads(self.cli("add-tasks", *self.run_args, "--tasks", payload))
        self.assertEqual(receipt["added_tasks"], ["new-blocked", "new-pending"])
        self.assertEqual(receipt["tasks"]["new-blocked"]["state"], "blocked_dep")
        self.assertEqual(receipt["tasks"]["new-pending"]["state"], "pending")
        self.assert_mode(self.run_dir / "manifest.snapshot.json", 0o600)
        before = {path: path.read_bytes() for path in self.run_dir.rglob("*") if path.is_file()}
        self.write_tasks_file([self.task("live")])
        self.assertFalse(json.loads(self.cli("add-tasks", *self.run_args,
                                            "--tasks", payload, expected=2))["ok"])
        self.assertEqual({path: path.read_bytes() for path in self.run_dir.rglob("*") if path.is_file()}, before)
        self.assertIn("new-ready", [row["task_id"] for row in self.tick()["dispatched"]])

    def test_watchdog_retains_gpu_lease_after_cancel_escalation_until_process_exits(self):
        tasks = [self.task("job", 500, timeout_s=2, retry_policy={"max_retries": 1, "backoff_s": 30}),
                 self.task("next")]
        started, = self.start_run(tasks, {"a": self.host(count=1, gpu_cooldown_s=90)})["dispatched"]
        with patch.object(self.transport, "kill_pgid", side_effect=[
            self.transport.result(False), self.transport.result(), self.transport.result(), self.transport.result(),
        ]) as kill:
            killed = self.tick(3)["preempted"]
            self.assertEqual(killed, [])
            self.assertEqual(kill.call_args.args[1], started["pgid"])
            attempt = self.status()["tasks"]["job"]["attempts"][0]
            self.assertEqual((attempt["state"], attempt["last_kill_at"], attempt["kill_attempts"]),
                             ("cancelling", 0.0, 1))
            self.tick(1)
            observed = [row for call in self.transport.calls if call[0] == "probe" for row in call[2]]
            self.assertEqual(observed[-1]["gpu_ids"], started["gpu_ids"])
            self.tick(2)
            self.assertEqual(kill.call_count, 2)
            self.tick(18)
            self.tick(20)
            self.assertEqual(self.tick(20)["dispatched"], [])
            self.assertEqual(kill.call_count, 4)
            status = self.status()
            self.assertEqual(status["tasks"]["job"]["state"], "running")
            self.assertEqual(status["hosts"]["a"]["gpu_cooldown_until"], {"0": self.clock() + 90})
            self.assertEqual(status["tasks"]["job"]["attempts"][0]["last_kill_at"], self.clock())
            # A still-live process holds the lease even after the cooldown expires.
            self.assertEqual(self.tick(91)["dispatched"], [])
            self.assertEqual(kill.call_count, 4)
        status = self.status()
        job = status["tasks"]["job"]
        self.assertEqual(status["task_counts"], {"running": 1, "ready": 1})
        self.assertEqual(status["host_gpu_summary"]["a"]["leased_gpu_ids"], [0])
        self.assertEqual(job["retries_used"], 0)
        self.assertEqual(len(job["attempts"]), 1)
        self.assertEqual((job["attempts"][0]["state"], job["attempts"][0]["kill_attempts"]), ("cancelling", 5))
        events = self.events()
        self.assertEqual(sum(event["kind"] == "task_timeout" for event in events), 1)
        self.assertEqual([event["details"]["kill_attempts"] for event in events
                          if event["kind"] == "task_cancel_retry"], [2, 3, 4])
        self.assertEqual([event["details"] for event in events if event["kind"] == "task_cancel_escalated"],
                         [{"attempt": 1, "kill_attempts": 4, "reason": "timeout", "lease_retained": True}])

        self.transport.attempts[("job", 1)]["killed"] = True
        self.assertEqual([row["task_id"] for row in self.tick(1)["dispatched"]], ["next"])
        job = self.status()["tasks"]["job"]
        self.assertEqual((job["state"], job["retries_used"], job["attempts"][0]["state"]), ("ready", 1, "failed"))

    def test_missing_remote_handle_fails_all_kill_paths_closed(self):
        self.start_run([self.task("job", 100, timeout_s=2)], {"a": self.host(count=1)})
        path = self.run_dir / "state.v4.4.json"
        data = json.loads(path.read_text())
        data["tasks"]["job"]["attempts"][0]["pgid"] = None
        path.write_text(json.dumps(data))
        with patch.object(self.transport, "kill_pgid") as kill:
            for action, options in (("cancel", {"task_id": "job"}), ("cordon", {"host_id": "a", "preempt": True}),
                                    ("stop", {"kill_remote": True})):
                with self.subTest(action=action):
                    if action == "stop":
                        self.assertEqual(self.tick(3)["preempted"], [])
                    result = getattr(self.controller, action)(self.run_dir, **options)
                    self.assertEqual((result["ok"], result["failed_kills"]), (False, ["job"]))
            kill.assert_not_called()
        self.assertEqual(self.status()["tasks"]["job"]["state"], "running")
        self.assertEqual([event["details"]["error"] for event in self.events()
                          if event["kind"] == "remote_kill_failed"],
                         ["Missing remote job handle (pgid/external_job_id)"] * 4)

    def test_dispatch_registry_prunes_caps_and_isolates_plugin_data(self):
        registry = Path(os.environ["PLUGIN_DATA"]) / "dispatch_runs.json"
        self.install_patch(patch.dict(os.environ, {"CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "0"}))
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conversation-42"}):
            self.start_run([self.task("job")], tick=False)
        run_key = str(self.run_dir.resolve())
        owner = {"workspace_dir": str(Path.cwd().resolve()), "conversation_id": "conversation-42"}
        entries = json.loads(registry.read_text())["runs"]
        self.assert_mode(registry, 0o600)
        old = self.root / "old"
        old.mkdir()
        registry.write_text(json.dumps({"runs": {
            **entries,
            "old": {"run_dir": str(old), "terminal": True, "updated_at": 1},
            "missing": {"run_dir": str(self.root / "missing"), "updated_at": 1},
        }}))
        self.controller.cordon(self.run_dir, host_id="b")
        entries = json.loads(registry.read_text())["runs"]
        self.assertEqual(list(entries), [run_key])
        self.assertEqual(entries[run_key]["task_counts"], {"ready": 1})
        self.assertEqual({key: entries[run_key][key] for key in owner}, owner)
        isolated = self.root / "isolated" / "codex-orchestrator"
        with patch.dict(os.environ, {"PLUGIN_DATA": str(isolated), "CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "1"}):
            self.tick()
        self.assertFalse(isolated.exists())
        self.assertEqual(json.loads(registry.read_text())["runs"], entries)

        now = time.time()
        for index in range(70):
            directory = self.root / f"run-{index}"
            directory.mkdir()
            entries[str(directory)] = {"run_dir": str(directory), "updated_at": now - index,
                                       "terminal": index < 35}
        registry.write_text(json.dumps({"runs": entries}))
        (self.run_dir / "controller.meta.json").unlink()
        self.tick()
        entries = json.loads(registry.read_text())["runs"]
        self.assertEqual(sum(not entry["terminal"] for entry in entries.values()), 36)
        self.assertEqual(sum(entry["terminal"] for entry in entries.values()), 32)
        self.assertNotIn(str(self.root / "run-34"), entries)
        self.assertEqual({key: entries[run_key][key] for key in owner}, owner)

    @use_real_fsync
    def test_add_tasks_prepares_all_files_and_heals_split_commit(self):
        self.start_run([self.task("parent")])
        self.tick(2)
        new_tasks = self.write_tasks_file([self.task("child", depends_on=["parent"])])
        filenames = ("manifest.json", "manifest.snapshot.json", "state.v4.4.json", "state.json", "events.jsonl")
        paths = [self.run_dir / name for name in filenames]
        before = [path.read_bytes() for path in paths]
        fsync, replace_file = os.fsync, os.replace
        writes = []

        def fail_fourth_fsync(fd):
            writes.append(fd)
            if len(writes) == 4:
                raise OSError("disk full")
            fsync(fd)

        with patch.object(controller_module.os, "fsync", side_effect=fail_fourth_fsync), \
                self.assertRaisesRegex(OSError, "disk full"):
            self.controller.add_tasks(self.run_dir, new_tasks)
        self.assertEqual([path.read_bytes() for path in paths], before)
        event_inode = paths[-1].stat().st_ino

        def interrupt_state_commit(src, dst):
            if dst == paths[2]:
                raise OSError("interrupted commit")
            replace_file(src, dst)

        with patch.object(controller_module.os, "replace", side_effect=interrupt_state_commit), \
                self.assertRaisesRegex(OSError, "interrupted commit"):
            self.controller.add_tasks(self.run_dir, new_tasks)
        self.assertNotEqual(paths[0].read_bytes(), before[0])
        self.assertEqual(paths[2].read_bytes(), before[2])
        self.assertEqual([row["task_id"] for row in self.tick()["dispatched"]], ["child"])
        self.assertEqual(paths[-1].stat().st_ino, event_inode)
        self.assertEqual(self.status()["tasks"]["child"]["state"], "running")

    def test_terminal_controller_rechecks_work_added_while_pulls_drain(self):
        self.start_run([self.task("parent")], {"a": self.host(count=1)})
        self.clock.advance(2)
        new_tasks = self.write_tasks_file([self.task("child", depends_on=["parent"])])
        run_tick = self.controller.run_tick
        futures = []

        def add_while_draining():
            metadata = json.loads((self.run_dir / "controller.meta.json").read_text())
            self.assertEqual(metadata["pid"], os.getpid())
            self.assertTrue(metadata["lock_backed"])
            lock = self.run_dir / "controller.lock"
            self.assert_mode(lock, 0o600)
            with lock.open("r+b") as handle, self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.controller.add_tasks(self.run_dir, new_tasks, auto_resume=True)

        def tick_and_enqueue(*args, **kwargs):
            receipt = run_tick(*args, **kwargs)
            if receipt["terminal"] and not futures:
                futures.append(kwargs["pull_executor"].submit(add_while_draining))
            return receipt

        with patch.object(self.controller, "run_tick", side_effect=tick_and_enqueue), \
                patch.object(self.controller, "_spawn") as spawn:
            self.assertEqual(self.controller.run_loop(self.run_dir, poll_interval_s=2, max_ticks=5), 0)
            spawn.assert_not_called()
        self.assertTrue(futures[0].result()["controller_alive"])
        self.assertEqual(self.status()["tasks"]["child"]["state"], "completed")
        self.assertFalse((self.run_dir / "controller.pid").exists())
        with (self.run_dir / "controller.lock").open("r+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @use_real_process_start
    def test_stop_unlinks_reused_pid_and_unheld_controller_lease(self):
        self.start_run([self.task("job")], tick=False)
        pid = os.getpid()
        metadata = self.run_dir / "controller.meta.json"
        pidfile = self.run_dir / "controller.pid"
        for lock_backed in (False, True):
            with self.subTest(lock_backed=lock_backed):
                if lock_backed:
                    (self.run_dir / "controller.lock").touch()
                metadata.write_text(json.dumps({"pid": pid, "process_start": "old-start",
                                                "lock_backed": lock_backed}))
                pidfile.write_text(f"{pid}\n")
                with patch.object(controller_module, "_alive", return_value=True), \
                        patch.object(controller_module, "_process_start", return_value="new-start"), \
                        patch.object(controller_module.os, "kill") as kill:
                    self.assertTrue(self.controller.stop(self.run_dir)["ok"])
                    kill.assert_not_called()
                self.assertFalse(pidfile.exists())

    @use_real_process_start
    def test_controller_process_start_uses_ps_and_preserves_unknown_representation(self):
        self.start_run([self.task("job")], tick=False)
        pid = os.getpid()
        start = "Mon Nov 23 19:43:28 2026"
        command = ["ps", "-o", "lstart=", "-p", str(pid)]
        with patch("codex_orch.process_identity.sys.platform", "darwin"), \
                patch("codex_orch.process_identity.subprocess.run") as ps:
            ps.return_value = subprocess.CompletedProcess(command, 0, f"  {start}\n")
            controller_module._write_controller_owner(self.run_dir, pid, lock_backed=False)
            ps.assert_called_once_with(command, capture_output=True, text=True, timeout=2.0, check=False)
            self.assertTrue(controller_module._controller_alive(self.run_dir, pid))
            ps.return_value = subprocess.CompletedProcess(command, 0, "Tue Nov 24 19:43:28 2026\n")
            self.assertFalse(controller_module._controller_alive(self.run_dir, pid))
            ps.return_value = subprocess.CompletedProcess(command, 0, "   \n")
            self.assertEqual(controller_module._process_start(pid), "")
            ps.side_effect = subprocess.TimeoutExpired(command, 2.0)
            self.assertFalse(controller_module._controller_alive(self.run_dir, pid))
            controller_module._write_controller_owner(self.run_dir, pid, lock_backed=False)
            self.assertEqual(controller_module._controller_metadata(self.run_dir)["process_start"], "")
            self.assertTrue(controller_module._controller_alive(self.run_dir, pid))

    def test_cli_local_plan_validate_status_and_path_precedence(self):
        self.config([self.task("fast"), self.task("long", 9),
                     self.task("root"), self.task("child", depends_on=["root"])])
        with patch.dict(os.environ, {"CODEX_ORCH_CLUSTER_CONFIG": str(self.cluster)}):
            self.assertEqual(resolve_cluster_path(None), self.cluster)
            self.assertEqual(resolve_cluster_path(str(self.manifest)), self.manifest)
            with self.assertRaises(ValidationError):
                resolve_cluster_path(str(self.root))
            self.assertTrue(json.loads(self.cli("validate", "--manifest", self.manifest))["ok"])
        with patch.dict(os.environ, {"CODEX_ORCH_CLUSTER_CONFIG": ""}), patch.object(Path, "home", return_value=self.root):
            with self.assertRaises(ValidationError):
                resolve_cluster_path(None)
            default = self.root / ".config" / "codex-orchestrator" / "clusters.json"
            default.parent.mkdir(parents=True)
            default.write_text(self.cluster.read_text())
            del os.environ["CODEX_ORCH_CLUSTER_CONFIG"]
            self.assertEqual(resolve_cluster_path(None), default)
        plan = json.loads(self.cli("plan", *self.config_args))
        self.assertEqual(plan["execution_order"][:2], ["root", "long"])
        self.assertEqual(plan["eligible_hosts"]["child"], ["a", "b"])
        self.assertEqual(self.transport.calls, [])
        live = self.controller.plan(self.cluster, self.manifest, live_probe=True)
        self.assertEqual(len(live["host_gpu_summary"]["a"]["gpus"]), 8)
        self.assertEqual(live["host_gpu_summary"]["b"]["disk_free_gb"], 100)
        self.initialize()
        self.cluster.unlink()
        self.manifest.unlink()
        self.assertEqual(json.loads(self.cli("status", *self.run_args))["run_id"], "offline")
        self.assertIn("task_counts", self.cli("--format", "table", "status", *self.run_args))
        self.assert_mode(self.run_dir, 0o700)
        for name in ("state.lock", "state.json", "summary.json", "events.jsonl",
                     "cluster.snapshot.json", "manifest.snapshot.json"):
            self.assert_mode(self.run_dir / name, 0o600)

    def test_shell_shim_smoke(self):
        def shim(*args, expected=0):
            result = subprocess.run([str(SHIM), *map(str, args)], capture_output=True, text=True, timeout=4)
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            return result.stdout

        self.assert_mode(SHIM, 0o755)
        self.config([self.task("job", depends_on=["missing"])])
        config = self.config_args
        self.assertEqual(json.loads(shim("validate", *config, expected=2))["exit_code"], 2)
        self.start_run([self.task("job")], tick=False)
        self.assertEqual(json.loads(shim("plan", *config))["execution_order"], ["job"])
        self.assertIn("task_counts", shim("status", "--run-dir", self.run_dir, "--format", "table"))

    def test_heterogeneous_work_stealing_beats_static_split(self):
        durations = [5] * 8 + [3] * 8 + [2] * 4 + [1] * 4
        tasks = [self.task(f"task-{i:02}", duration) for i, duration in enumerate(durations)]
        start = self.clock()
        first = self.start_run(tasks)["dispatched"]
        self.assertEqual([entry["task_id"] for entry in first[:8]], [t["id"] for t in tasks[:8]])
        self.assertEqual([entry["host_id"] for entry in first], ["a"] * 8 + ["b"] * 8)
        self.assertEqual(self.tick(4)["dispatched"], [])
        stolen = self.tick(1)["dispatched"]
        self.assertEqual([row["host_id"] for row in stolen], ["a"] * 8)
        self.assertTrue(all(row["ends"] > self.clock() for row in
                            list(self.transport.attempts.values())[8:16]))
        self.assertTrue(self.tick(2)["terminal"])

        # Each host gets twelve static jobs in manifest order and fills its eight slots greedily.
        def static_end(group, ticks_per_unit):
            slots = [0] * 8
            for duration in group:
                first_free = slots.index(min(slots))
                slots[first_free] += ticks_per_unit * duration
            return max(slots)

        by_host = {host: sum(row["host"] == host for row in self.transport.attempts.values())
                   for host in ("a", "b")}
        self.assertEqual(by_host, {"a": 16, "b": 8})
        self.assertEqual(self.clock() - start, 7)
        static_makespan = max(static_end(durations[:12], 1), static_end(durations[12:], 2))
        self.assertEqual(static_makespan, 8)

    def test_dag_failure_isolation_and_dependency_affinity(self):
        self.transport.failures["fail", 1] = "nonfinite"
        self.start_run([
                       self.task("fail", retry_policy={"max_retries": 2, "non_retryable_log_patterns": ["non-finite"]}),
            self.task("blocked", depends_on=["fail"]),
            self.task("independent", allowed_hosts=["b"]),
            self.task("child", depends_on=["independent"], host_affinity="prefer_dep_host",
                      cmd="echo {dep.independent.out_dir}"),
            self.task("aggregate", depends_on=["blocked", "child"], allow_partial_deps=True),
        ])
        for advance in (1, 1, 2, 2):
            self.tick(advance)
        summary = self.status()["tasks"]
        self.assertEqual({key: task["state"] for key, task in summary.items()},
                         {"fail": "failed", "blocked": "blocked_dep", "independent": "completed",
                          "child": "completed", "aggregate": "completed"})
        self.assertEqual(len(summary["fail"]["attempts"]), 1)
        self.assertEqual(summary["child"]["completed_host"], "b")
        self.assertIn("/outputs/independent", next(c[-1] for c in self.transport.calls if c[:2] == ("launch", "child")))

    def test_infrastructure_failure_retries_on_other_host(self):
        for failure in ("ecc", "vanished"):
            with self.subtest_run(failure, failure=failure):
                self.transport.failures["task", 1] = failure
                first = self.start_run([self.task("task", retry_policy={"backoff_s": 0})])
                self.assertEqual(first["dispatched"][0]["host_id"], "a")
                self.assertEqual(self.tick(1)["dispatched"][0]["host_id"], "b")
                runtime = self.status()["tasks"]["task"]
                self.assertEqual(runtime["attempts"][0]["failure_kind"], "infra_error")
                self.assertGreater(runtime["failed_infra_hosts"]["a"], self.clock())
                self.assertTrue(self.tick(2)["terminal"])

    def test_skip_gpu_and_cross_container_vram(self):
        self.transport.external = {("a", 3): (8700, [88]), ("a", 5): (8700, [99])}
        first = self.start_run([self.task(f"task-{i}", 100) for i in range(8)], {"a": self.host()})
        self.assertEqual([a["gpu_ids"][0] for a in first["dispatched"]], [0, 1, 2, 4, 6, 7])
        self.transport.external = {("a", 3): (8700, []), ("a", 0): (18000, [])}
        second = self.tick(1)
        self.assertEqual([a["gpu_ids"] for a in second["dispatched"]], [[5]])
        self.assertFalse(second["preempted"])
        self.assertEqual(second["task_counts"], {"ready": 1, "running": 7})

    def test_external_preempt_gpu_and_yield_host(self):
        for policy in ("preempt_gpu", "yield_host"):
            with self.subtest_run(policy, policy=policy):
                self.start_run([self.task("one", 100), self.task("two", 100)], {
                    "a": self.host(count=2, external_gpu_policy=policy, external_grace_ticks=2,
                                   yield_preempt_running=True),
                    "b": self.host("b", count=2),
                })
                self.transport.external["a", 0] = 8700, [999]
                self.assertEqual(self.tick(1)["preempted"], [])
                receipt = self.tick(1)
                expected = {"one"} if policy == "preempt_gpu" else {"one", "two"}
                self.assertEqual({a["task_id"] for a in receipt["preempted"]}, expected)
                self.assertEqual({a["task_id"] for a in receipt["dispatched"]}, expected)
                self.assertTrue(all(a["host_id"] == "b" for a in receipt["dispatched"]))
                self.assertEqual(self.status()["hosts"]["a"]["cordoned"], policy == "yield_host")
                self.transport.external.clear()
                self.tick(1)
                self.assertFalse(self.status()["hosts"]["a"]["cordoned"])

    def test_unreachable_backoff_reconnect_and_existing_marker(self):
        self.transport.existing.add("existing")
        self.start_run([self.task("existing", done_markers=["result"]), self.task("running", 200),
                       self.task("finishes", 40)], {"a": self.host(count=3)})
        self.tick(1)
        self.assertEqual(self.status()["tasks"]["existing"]["state"], "completed")
        self.transport.unreachable.add("a")
        for _ in range(3):
            self.tick(1)
        host = self.status()["hosts"]["a"]
        self.assertEqual(host["state"], "unreachable")
        self.assertEqual(host["next_probe_at"], self.clock() + 30)
        calls = len(self.transport.calls)
        self.tick(29)
        self.assertEqual(len(self.transport.calls), calls)
        self.tick(1)
        self.assertEqual(self.status()["hosts"]["a"]["next_probe_at"], self.clock() + 60)
        self.transport.unreachable.clear()
        self.tick(60)
        self.assertEqual(self.status()["tasks"]["running"]["state"], "running")
        self.assertEqual(self.status()["tasks"]["finishes"]["state"], "completed")
        self.assertEqual(len(self.transport.attempts), 3)
        self.assertTrue(self.tick(200)["terminal"])

    def test_disk_full_guard(self):
        self.transport.disk["a"] = 9
        first = self.start_run([self.task("task")], {"a": self.host(min_disk_free_gb=10)})
        self.assertEqual(first["dispatched"], [])
        self.assertEqual(self.status()["hosts"]["a"]["state"], "disk_full")
        self.transport.disk["a"] = 10
        self.assertEqual(len(self.tick(1)["dispatched"]), 1)

    def test_gpu_cooldown_after_ecc_expires_at_deadline(self):
        self.transport.failures["bad", 1] = "ecc"
        first = self.start_run([self.task("bad"), self.task("waiting")], {"a": self.host(count=1, gpu_cooldown_s=10)})
        self.assertEqual(first["dispatched"][0]["task_id"], "bad")
        self.assertEqual(self.tick(1)["dispatched"], [])
        self.assertEqual(self.status()["hosts"]["a"]["gpu_cooldown_until"], {"0": self.clock() + 10})
        self.assertIn("gpu_cooldown_started", self.event_kinds())
        self.assertEqual(self.tick(9)["dispatched"], [])
        self.assertEqual(self.tick(1)["dispatched"][0]["gpu_ids"], [0])

    def test_failed_yield_kill_keeps_lease_and_retries(self):
        self.start_run([self.task("parent", 30, retry_policy={"max_preempt_retries": 0}),
                       self.task("child", depends_on=["parent"])],
                    {"a": self.host(count=1, external_gpu_policy="yield_host",
                                    external_grace_ticks=2, yield_preempt_running=True),
                     "b": self.host("b", count=1)})
        self.transport.external["a", 0] = 8700, [50]
        self.tick(1)
        with patch.object(self.transport, "kill_pgid", return_value=self.transport.result(False)):
            result = self.tick(1)
        self.assertEqual(result["task_counts"], {"pending": 1, "running": 1})
        self.assertEqual(result["dispatched"], [])
        self.assertTrue(self.status()["hosts"]["a"]["cordoned"])
        self.assertTrue(self.tick(1)["terminal"])
        self.assertEqual(self.status()["task_counts"], {"blocked_dep": 1, "failed": 1})

    def test_concurrent_ticks_probe_in_parallel_and_launch_once(self):
        self.start_run([self.task("task", 10)], tick=False)
        original = self.transport.probe
        parallel = threading.Barrier(2)

        def probe(host, attempts):
            with (self.run_dir / "state.lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                parallel.wait(timeout=3)
            return original(host, attempts)

        with patch.object(self.transport, "probe", side_effect=probe):
            with ThreadPoolExecutor(max_workers=2) as pool:
                ticks = [pool.submit(self.controller.run_tick, self.run_dir) for _ in range(2)]
                dispatches = [future.result(timeout=8)["dispatched"] for future in ticks]
        self.assertEqual(sorted(map(len, dispatches)), [0, 1])
        self.assertEqual(self.status()["task_counts"], {"running": 1})

    def test_operator_cordon_cancel_requeue_and_stop(self):
        self.config([self.task("job", 100), self.task("child", depends_on=["job"]),
                     self.task("bad", retry_policy={"max_retries": 2, "non_retryable_log_patterns": ["non-finite"]}),
                     self.task("blocked", depends_on=["bad"]), self.task("stop-job", 100)])
        self.transport.failures["bad", 1] = "nonfinite"
        self.initialize()
        assignments = {a["task_id"]: a for a in self.tick()["dispatched"]}
        self.tick(1)
        job = assignments["job"]
        summary = self.controller.cordon(self.run_dir, host_id=job["host_id"], gpu=job["gpu_ids"][0],
                                         preempt=True, reason="Bearer abcdef123456")
        self.assertEqual(summary["tasks"]["job"]["state"], "ready")
        self.assertEqual(summary["tasks"]["stop-job"]["state"], "running")
        self.assertEqual(summary["tasks"]["job"]["attempts"][0]["failure_kind"], "preempted_external")
        self.assertEqual(summary["hosts"]["a"]["cordoned_gpus"], job["gpu_ids"])
        self.assertEqual(self.controller.uncordon(self.run_dir, host_id="a", gpu=job["gpu_ids"][0])
                         ["hosts"]["a"]["cordoned_gpus"], [])
        self.tick()
        self.assertEqual(self.controller.cancel(self.run_dir, task_id="job")["tasks"]["child"]["state"],
                         "blocked_dep")
        self.cli("requeue", *self.run_args, "--failed")
        self.assertEqual(self.status()["tasks"]["bad"]["state"], "ready")
        self.assertEqual(self.status()["tasks"]["blocked"]["state"], "pending")
        receipt = self.controller.stop(self.run_dir, kill_remote=True)
        self.assertTrue(receipt["ok"])
        self.assertTrue((self.run_dir / "stop.flag").is_file())
        self.assertEqual(len([call for call in self.transport.calls if call[0] == "kill"]), 3)
        events = (self.run_dir / "events.jsonl").read_text()
        self.assertNotIn("abcdef123456", events)
        self.assertIn("[REDACTED]", events)

    def test_start_exit_six_for_preflight_and_probe_failures(self):
        for mode in ("preflight", "unreachable"):
            with self.subtest_run(mode, mode=mode):
                self.config([self.task("job")], preflight={"cmd": "echo {work_root}", "timeout_s": 12})
                failed = self.transport.preflight_failures if mode == "preflight" else self.transport.unreachable
                failed.update(("a", "b"))
                result = json.loads(self.cli("start", *self.config_args, *self.run_args, expected=6))
                self.assertFalse(result["ok"])
                self.assertFalse((self.run_dir / "controller.pid").exists())
                self.assertEqual(self.status()["task_counts"], {"ready": 1})

    def test_detached_start_first_tick_and_resume(self):
        self.config([self.task("job", 5)])
        with patch.object(controller_module.subprocess, "Popen") as popen:
            popen.return_value.pid = os.getpid()
            receipt = self.controller.start_detached(self.run_dir, self.cluster, self.manifest)
            self.assertEqual(receipt["dispatched"][0]["task_id"], "job")
            invocation = popen.call_args
            self.assertIn("-I", invocation.args[0])
            self.assertIn("-B", invocation.args[0])
            self.assertTrue(invocation.kwargs["start_new_session"])
            self.assertEqual(invocation.kwargs["stdin"], subprocess.DEVNULL)
            with self.assertRaises(ValidationError):
                self.controller.start_detached(self.run_dir, None, None, resume=True)
        (self.run_dir / "controller.pid").unlink()
        self.controller.stop(self.run_dir)
        self.clock.advance(5)
        receipt = self.controller.start_detached(self.run_dir, None, None, resume=True)
        self.assertIsNone(receipt["controller_pid"])
        self.assertEqual(receipt["task_counts"], {"completed": 1})
        self.assertFalse((self.run_dir / "stop.flag").exists())

    def test_foreground_signal_and_cleanup(self):
        self.start_run([self.task("job", 20)], tick=False)
        before = signal.getsignal(signal.SIGTERM)
        durations = []

        def interrupt(seconds):
            durations.append(seconds)
            os.kill(os.getpid(), signal.SIGTERM)

        self.controller.sleeper = interrupt
        self.assertEqual(self.controller.run_loop(self.run_dir), 128 + signal.SIGTERM)
        self.assertEqual(durations, [0.5])
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        self.assertFalse((self.run_dir / "controller.pid").exists())
        self.assertFalse(self.status()["controller_alive"])
        self.assertIn(("close", ["a"]), self.transport.calls)
        self.assertIn(("close", ["b"]), self.transport.calls)
        self.clock.advance(20)
        self.assertEqual(self.controller.run_loop(self.run_dir, max_ticks=1), 0)
        self.assertTrue(self.status()["terminal"])


if __name__ == "__main__":
    unittest.main()
