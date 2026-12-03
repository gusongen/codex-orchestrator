"""Offline backend, submission recovery, and result delivery tests."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

try:
    from ._remote_support import InProcessBatchAdapter, SchedulerTestBase
    from .test_remote_transport import SimulatedDispatchTestBase
except ImportError:
    from _remote_support import InProcessBatchAdapter, SchedulerTestBase
    from test_remote_transport import SimulatedDispatchTestBase

from codex_orch.remote import backends
from codex_orch.remote.backends import BatchCliBackend, ExecutionBackend, SshHostBackend, backend_for_host
from codex_orch.remote.models import (
    ConfigError, HostConfig, RelayInput, TaskSpec, ValidationError, load_cluster_config, render_task_command,
    resolve_ssh_endpoint,
)
from codex_orch.remote.scheduler import (
    has_active_tasks, is_terminal, mark_dispatch_started, mark_relay_failed, mark_task_relaying,
    needs_cross_host_relay, plan_dispatches, task_counts,
)
from codex_orch.remote.ssh_transport import RelayError, SshTransport


class BatchBackendTests(SimulatedDispatchTestBase):
    FIELDS = {
        "preflight": "rendered_cmd",
        "probe": "active_attempts marker_checks",
        "submit": ("task_id task_name run_id out_dir attempt_dir gpus rendered_cmd task_env "
                   "done_markers allow_shell_errors"),
        "lookup": "task_id attempt attempt_dir submission_key",
        "cancel": "job_id",
        "pull": "remote_out_dir local_dest_dir excludes max_mb",
        "sync": "local_dir remote_dir excludes",
        "mirror": "remote_out_dir remote_mirror_dir excludes",
        "relay_pull": "remote_src_path local_cache_path max_bytes",
        "relay_push": "local_cache_path remote_dst_path stage_dst_path",
        "triage": "job_id max_events max_lines",
    }
    FIELDS["server_dry_run"] = FIELDS["submit"]

    def setUp(self):
        super().setUp()
        self.adapter = InProcessBatchAdapter(self.root, self.FIELDS, self.batch_response)
        self.install_patch(self.adapter.patch())

    def batch_response(self, action, request, controls):
        reply, code = {"ok": True}, 0
        if action == "preflight" and controls.get("offline"):
            reply = {"ok": False, "error": "storage unavailable"}
        elif action == "probe":
            attempts = {}
            for attempt in request["active_attempts"]:
                task = attempt["task_id"]
                assert attempt["external_job_id"] == "job/" + task and attempt["pgid"] is None
                assert isinstance(attempt["done_markers"], list)
                state = controls.get(task, "pending")
                attempts[task] = dict(job_state=state, attempt=attempt["attempt"],
                                      log_tail="iteration 1\n" if state == "running" else "")
            reply.update(disk_free_gb=500, attempts=attempts, existing_done_tasks=[])
        elif action == "submit":
            reply["job_id"] = "job/" + request["task_id"]
        elif action == "server_dry_run":
            reply["accepted"] = True
        elif action == "triage":
            code = controls.get("triage_exit", 0)
            reply["events"] = ["Scheduled"]
        elif action == "lookup":
            code = controls.get("lookup_exit", 0)
            if "lookup_found" in controls:
                reply["found"] = controls["lookup_found"]
                if reply["found"] is True:
                    reply["job_id"] = "job/" + request["task_id"]
        elif action == "pull":
            dest = Path(request["local_dest_dir"])
            assert dest.is_dir()
            (dest / "metric.txt").write_text(controls.get("artifact", "original"))
        elif action == "relay_pull":
            Path(request["local_cache_path"]).write_text("batch artifact")
        elif action == "relay_push":
            (self.root / "staged.txt").write_text(Path(request["local_cache_path"]).read_text())
        return code, reply

    def batch_host(self, **options):
        self.adapter.controls.clear()
        self.adapter.requests.clear()
        return self.adapter.host_config(**options)

    def test_adopt_submit_dependency_triage_and_batch_gateway_persistence(self):
        self.adapter.CONFIG = {**self.adapter.CONFIG, "gateway_ssh_port": 2022}
        self.install_patch(patch.dict(os.environ, {"CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "0"}))
        host = self.batch_host()
        self.config([self.task("unused")], {"batch": host})
        queue_args = ("--queue", "training", "--workspace", self.root, "--cluster", self.cluster)
        with patch.object(self.controller, "_spawn", return_value=os.getpid()) as spawn:
            adopted = json.loads(self.cli("adopt", "--host", "batch", "--job-id", "job/main", "--name", "main",
                                          "--nodes", 4, "--gpus", 16, *queue_args))
            self.assertEqual((adopted["state"], adopted["external_job_id"]), ("running", "job/main"))
            self.run_dir = Path(adopted["run_dir"])
            command_file = self.root / "run.sh"
            command_file.write_text("printf '%s' {dep.main.out_dir}\n")
            downstream = json.loads(self.cli(
                "submit", "--host", "batch", "--cmd-file", command_file, "--name", "after", "--depends-on", "main",
                "--gpus", 0, *queue_args,
            ))
            self.assertEqual(downstream["state"], "pending")
            spawn.assert_called_once()
        self.assertEqual(self.adapter.calls("submit"), [])
        triage = json.loads(self.cli("triage", "--run-dir", self.run_dir, "--task", "main", "--max-events", 4,
                                     "--max-lines", 9, "--format", "json"))
        self.assertEqual(triage["adapter"]["events"], ["Scheduled"])
        self.assertEqual((self.adapter.calls("triage")[0]["max_events"], self.adapter.calls("triage")[0]["max_lines"]),
                         (4, 9))
        self.adapter.controls.update(main="running", triage_exit=2)
        self.tick()
        fallback = json.loads(self.cli("triage", "--queue", "training", "--task", "main", "--format", "json"))
        self.assertEqual(fallback["log_tail"], "iteration 1\n")
        self.assertEqual(fallback["attempt"]["external_job_id"], "job/main")
        self.assertEqual(self.adapter.calls("probe")[-1]["all_managed_job_ids"], ["job/main"])
        self.adapter.controls["main"] = "succeeded"
        self.assertEqual(self.tick()["dispatched"][0]["external_job_id"], "job/after")
        self.assertEqual(self.adapter.calls("submit")[0]["workspace_dir"], str(self.root.resolve()))
        receipt = json.loads(self.cli("host-set", *self.run_args, "--host", "batch", "--ssh-target", "worker@gateway",
                                      "--persist", "--cluster", self.cluster))
        self.assertEqual(receipt["ssh_port"], 2022)
        for path in (self.cluster, self.run_dir / "cluster.json"):
            updated = json.loads(path.read_text())["hosts"]["batch"]["backend_config"]["config"]
            self.assertEqual(updated["gateway_ssh_target"], "worker@gateway")
            self.assertEqual(updated["gateway_ssh_port"], 2022)
            self.assertEqual(updated["opaque"], self.adapter.CONFIG["opaque"])

    def test_submit_server_dry_run_is_single_shot(self):
        self.config([self.task("unused")], {"batch": self.batch_host()})
        result = json.loads(self.cli(
            "submit", "--host", "batch", "--cmd", "echo {num_gpus}", "--cluster", self.cluster,
            "--run-dir", self.run_dir, "--server-dry-run", "--nodes", 4, "--gpus", 16, "--from-job", "old",
            "--priority", 7, "--max-minutes", 10, "--image", "trainer", "--env", "X=a=b", "--with-all-mounts",
        ))
        self.assertTrue(result["accepted"])
        self.assertFalse(self.run_dir.exists())
        self.assertEqual([item["action"] for item in self.adapter.requests], ["server_dry_run"])
        request = self.adapter.requests[0]
        self.assertEqual((request["rendered_cmd"], request["nodes"], request["gpus"], request["priority"],
                          request["timeout_s"]), ("echo 16", 4, 16, 7, 600))
        self.assertEqual(request["explicit_fields"], ["nodes", "gpus", "priority", "timeout_s"])
        self.assertEqual(request["backend_overrides"], {"from_job": "old", "max_minutes": 10, "image": "trainer",
                                                       "envs": {"X": "a=b"}, "with_all_mounts": True})

    def test_batch_physical_capacity_preserves_virtual_slots(self):
        self.install_patch(patch.dict(os.environ, {"CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "0"}))
        host = self.batch_host()
        host["backend_config"].update(max_concurrent_jobs=4, max_pods_per_job=2)
        original = self.adapter.respond

        def response(action, request, controls):
            code, reply = original(action, request, controls)
            if action == "probe":
                reply["cluster_capacity"] = {
                    "total_gpus": 688, "free_pods": 2, "total_pods": 43, "pod_gpu": 16,
                    "node_gpu_histogram": {"16": 2, "8": 1}, "active_managed_jobs": 1,
                }
            return code, reply

        self.adapter.respond = response
        self.start_run([self.task("train", nodes=2, gpus=16)], {"batch": host})
        self.adapter.controls["train"] = "running"
        receipt = self.tick(30)
        batch = receipt["host_gpu_summary"]["batch"]
        self.assertEqual(len(batch["gpus"]), 4)
        self.assertEqual((batch["total_gpus"], batch["free_gpus"], batch["leased_gpus"],
                          batch["external_busy_gpus"]), (688, 40, 32, 616))
        self.assertEqual((batch["free_pods"], batch["total_pods"], batch["pod_gpu"]), (2, 43, 16))
        self.assertEqual(batch["last_attempt_at"], batch["probed_at"])
        overview, = self.controller.overview(cluster=str(self.cluster))["hosts"]
        self.assertEqual((overview["total_gpus"], overview["free_gpus"], overview["leased_gpus"],
                          overview["external_busy_gpus"]), (688, 40, 32, 616))

    def test_cluster_inherits_agents_path_and_validates_probe_mode(self):
        agents_file = self.root / "workspace" / "instructions" / "AGENTS.md"
        agents_file.parent.mkdir(parents=True)
        agents_file.write_text("a: ssh operator@compute -p 2200\n")
        workspace = agents_file.parents[1]
        hosts = {
            "a": self.host(ssh_target="auto", monitor_probe="manual"),
            "batch": self.batch_host(monitor_probe="off"),
            "override": self.host("override", agents_md_path="/override/AGENTS.md"),
        }
        path = "instructions/AGENTS.md"
        record = {"version": "1", "hosts": hosts, "agents_md_path": path}
        self.cluster.write_text(json.dumps(record))
        cluster = load_cluster_config(self.cluster)
        a, batch, override = cluster.hosts.values()
        self.assertEqual([a.agents_md_path, batch.agents_md_path, override.agents_md_path],
                         [path, path, "/override/AGENTS.md"])
        self.assertEqual([a.monitor_probe, batch.monitor_probe, override.monitor_probe], ["manual", "off", "auto"])
        endpoint = resolve_ssh_endpoint(a, workspace)
        self.assertEqual((endpoint.ssh_target, endpoint.ssh_port), ("operator@compute", 2200))
        with patch.object(backends.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, b'{"ok":true}', b"")) as adapter:
            BatchCliBackend(batch, workspace_dir=workspace).probe([])
            config = json.loads(adapter.call_args.kwargs["input"])["config"]
            self.assertEqual(config["agents_file"], str(agents_file.resolve()))
            batch.backend_config["config"]["agents_file"] = "/explicit/AGENTS.md"
            BatchCliBackend(batch, workspace_dir=workspace).probe([])
            config = json.loads(adapter.call_args.kwargs["input"])["config"]
            self.assertEqual(config["agents_file"], "/explicit/AGENTS.md")
        with self.assertRaisesRegex(ValidationError, "monitor_probe"):
            HostConfig("invalid", "operator@compute", "/work", monitor_probe="never")
        for path in ("", "bad\0path", 42):
            self.cluster.write_text(json.dumps(dict(record, agents_md_path=path)))
            with self.assertRaises(ValidationError):
                load_cluster_config(self.cluster)

    def test_batch_launch_merges_overrides_and_parses_reported_capacity(self):
        self.adapter.CONFIG = {**self.adapter.CONFIG, "envs": {"HOST": "available", "COMMON": "host"}}
        host = self.batch_host(gpu_ids=[0, 1])
        host["backend_config"]["max_pods_per_job"] = 4
        original = self.adapter.respond

        def response(action, request, controls):
            code, reply = original(action, request, controls)
            if action == "probe":
                reply.update(cluster_capacity={"free_pods": 4}, gpus=[{"index": 0, "utilization_pct": None}])
            return code, reply

        self.adapter.respond = response
        self.start_run(
            [self.task("distributed", nodes=4, backend_overrides={"envs": {"TASK": "active", "COMMON": "task"}})],
            {"batch": host}, tick=False, defaults={"priority": 6, "gpus": 16,
                "backend_overrides": {"image": "train", "envs": {"DEFAULT": "set", "COMMON": "default"}}},
        )
        receipt = self.tick()
        self.assertEqual(receipt["host_gpu_summary"]["batch"]["cluster_capacity"], {"free_pods": 4})
        self.assertIsNone(receipt["host_gpu_summary"]["batch"]["gpus"][0]["utilization_pct"])
        request = self.adapter.calls("submit")[0]
        self.assertEqual((request["nodes"], request["gpus"], request["priority"]), (4, 16, 6))
        self.assertEqual(request["explicit_fields"], ["nodes", "gpus", "priority"])
        self.assertEqual(request["config"]["envs"],
                         {"HOST": "available", "DEFAULT": "set", "TASK": "active", "COMMON": "task"})
        self.assertEqual(request["config"]["image"], "train")
        self.assertEqual(request["max_concurrent_jobs"], 2)

    def test_batch_probe_forwards_sibling_external_job_ids(self):
        self.config([self.task("one")], {"batch": self.batch_host()})
        with patch.object(self.controller, "_spawn", return_value=os.getpid()):
            self.controller.adopt(host_id="batch", job_id="job/one", name="one",
                                  run_dir=self.run_dir, cluster=str(self.cluster))
        with patch.object(self, "run_dir", self.root / "other"):
            self.initialize()
            self.tick()
        request = self.adapter.calls("probe")[-1]
        self.assertEqual(request["active_attempts"], [])
        self.assertEqual(request["all_managed_job_ids"], ["job/one"])

    def test_batch_backend_without_adapter_fails_preflight_cleanly(self):
        self.config([self.task("job")], {"batch": {
            "work_root": "/batch", "backend": "batch_cli", "backend_config": {"queue": "training"},
        }})
        host = load_cluster_config(self.cluster).hosts["batch"]
        backend = backend_for_host(host, self.transport)
        self.assertIsInstance(backend, BatchCliBackend)
        self.assertIsInstance(backend, ExecutionBackend)
        self.assertEqual(backend.preflight("").exit_code, 6)
        self.assertFalse(backend.probe([]).ok)
        with self.assertRaises(ValidationError):
            BatchCliBackend(HostConfig("a", "worker@a", "/work"))
        self.assertTrue(self.controller.validate(self.cluster, self.manifest)["ok"])
        for live in (False, True):
            plan = self.controller.plan(self.cluster, self.manifest, live_probe=live)
            self.assertEqual(plan["eligible_hosts"], {"job": ["batch"]})
        result = self.controller.start_detached(self.run_dir, self.cluster, self.manifest)
        self.assertEqual(result["exit_code"], 6)
        self.assertIn("batch_cli host requires backend_config.adapter_argv", result["error"])
        self.assertEqual(self.status()["hosts"]["batch"]["state"], "preflight_failed")
        self.clock.advance(600)
        self.tick()
        self.assertEqual(self.status()["hosts"]["batch"]["preflight_failures"], 1)
        self.assertEqual(self.transport.calls, [])
        self.config([self.task("job")], {"a": {"work_root": "/work"}})
        self.assertEqual(json.loads(self.cli("validate", "--cluster", self.cluster, "--manifest",
                                             self.manifest, expected=2))["exit_code"], 2)

    def test_batch_lifecycle_and_receipts(self):
        self.config([self.task("job", stall_timeout_s=5, done_markers=["done"], pull_to_local=True)],
                    {"batch": self.batch_host(mirror_root="/mirror", vars={"project": "/source"})},
                    sync={"local_dir": str(self.root), "remote_var": "project"})
        self.assertTrue(json.loads(self.cli("validate", *self.config_args))["ok"])
        plan = json.loads(self.cli("plan", *self.config_args, "--live-probe"))
        self.assertEqual([gpu["index"] for gpu in plan["host_gpu_summary"]["batch"]["gpus"]], [0, 1])
        with patch.object(self.controller, "_spawn", return_value=987654):
            started = self.controller.start_detached(self.run_dir, self.cluster, self.manifest, sync=True)
        self.assertEqual(started["dispatched"][0]["external_job_id"], "job/job")
        self.assertEqual(self.adapter.calls("sync")[0]["remote_dir"], "/source")
        self.assertEqual(self.adapter.calls("preflight")[0]["rendered_cmd"], "")
        self.assertTrue(any(call["marker_checks"] for call in self.adapter.calls("probe")))
        self.assertEqual(next(event for event in self.events() if event["kind"] == "task_started")
                         ["details"]["external_job_id"], "job/job")
        for _ in range(2):
            self.tick(30)
            job = self.status()["tasks"]["job"]
            self.assertEqual((job["state"], job["attempts"][-1]["job_state"]), ("running", "queued"))
        self.adapter.controls = dict(job="running")
        self.tick(30)
        self.assertEqual(self.controller.logs(self.run_dir, "job")["log_tail"], "iteration 1\n")
        self.adapter.controls = dict(job="succeeded")
        self.tick(1)
        self.assertTrue(self.status()["terminal"])
        self.assertEqual(self.adapter.calls("mirror")[0]["remote_mirror_dir"], "/mirror/offline/job")
        receipt = self.controller.receipt(self.run_dir, "job", artifacts=["metric.txt"])
        self.assertEqual((receipt["version"], receipt["attempt"]), (2, 1))
        artifact, = receipt["artifacts"]
        self.assertEqual(artifact["relative_path"], "metric.txt")
        self.assertEqual(Path(artifact["path"]).read_text(), "original")
        self.adapter.controls["artifact"] = "updated"
        self.assertTrue(self.controller.pull(self.run_dir, task_id="job")["ok"])
        self.assertEqual((self.run_dir / "results/job/metric.txt").read_text(), "updated")
        self.assertEqual(Path(artifact["path"]).read_text(), "original")
        current, legacy = [json.loads((self.run_dir / name).read_text())
                           for name in ("state.v4.4.json", "state.json")]
        attempt = current["tasks"]["job"]["attempts"][0]
        self.assertEqual((attempt["external_job_id"], attempt["job_state"]), ("job/job", "succeeded"))
        stripped = {"external_job_id", "job_state", "last_log_line", "last_log_change_at",
                    "submission_key", "cancel_requested_at", "last_kill_at", "kill_attempts"}
        self.assertEqual(set(attempt) - set(legacy["tasks"]["job"]["attempts"][0]), stripped)
        self.assertEqual(set(current["hosts"]["batch"]) - set(legacy["hosts"]["batch"]),
                         {"mount_error", "next_preflight_at", "preflight_failures", "preflight_error",
                          "cluster_capacity", "sibling_gpu_ids"})

    def test_batch_recovers_persisted_submission_before_probing(self):
        self.start_run([self.task("job")], {"batch": self.batch_host()}, tick=False)
        original = BatchCliBackend.launch

        def crash_after_submit(backend, **kwargs):
            with (self.run_dir / "state.lock").open("r+b") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            summary = self.status()
            self.assertEqual(summary["tasks"]["job"]["state"], "submitting")
            self.assertEqual(summary["host_gpu_summary"]["batch"]["leased_gpu_ids"], [0])
            self.assertTrue(original(backend, **kwargs)[0])
            raise SystemExit

        with patch.object(BatchCliBackend, "launch", new=crash_after_submit), self.assertRaises(SystemExit):
            self.tick()
        self.assertEqual(self.adapter.calls("submit")[0]["submission_key"], "offline:job:a1")
        self.assertEqual(self.adapter.calls("submit")[0]["attempt"], 1)
        self.adapter.controls = dict(lookup_found=True, job="succeeded")
        self.assertTrue(self.tick()["terminal"])
        self.assertEqual(self.adapter.calls("lookup")[0]["submission_key"], "offline:job:a1")
        self.assertEqual(self.adapter.calls("probe")[-1]["active_attempts"][0]["external_job_id"], "job/job")
        attempts = self.status()["tasks"]["job"]["attempts"]
        self.assertEqual([(row["attempt"], row["state"]) for row in attempts], [(1, "completed")])
        self.assertEqual(len(self.adapter.calls("submit")), 1)

    def test_batch_submission_lookup_unsupported_missing_and_host_lost(self):
        cases = [
            ({}, 0, "launch_interrupted_unverified"),
            ({"lookup_exit": 2}, 0, "launch_interrupted_unverified"),
            ({"lookup_found": 1}, 0, "launch_interrupted_unverified"),
            ({"lookup_found": False}, 0, "launch_interrupted_not_found"),
            ({"lookup_exit": 17}, 601, "host_lost"),
        ]
        for index, (controls, elapsed, reason) in enumerate(cases):
            with self.subtest_run(f"lookup-{index}", controls=controls):
                policy = {"max_infra_retries": 0 if controls.get("lookup_found") is False else 2,
                          "retry_on_host_lost": False}
                self.start_run([self.task("job", retry_policy=policy)], {"batch": self.batch_host()}, tick=False)
                self.adapter.controls = dict(**controls)
                with patch.object(BatchCliBackend, "launch", side_effect=SystemExit), \
                        self.assertRaises(SystemExit):
                    self.tick()
                if elapsed:
                    self.assertEqual(self.tick(1)["task_counts"], {"submitting": 1})
                self.assertTrue(self.tick(elapsed)["terminal"])
                failure = next(event for event in self.events() if event["kind"] == "task_failed")
                self.assertEqual(failure["details"]["reason"], reason)
                self.assertEqual("task_submit_reconcile_unsupported" in self.event_kinds(),
                                 reason == "launch_interrupted_unverified")

    def test_batch_mirror_and_relay_use_excludes_and_requested_timeouts(self):
        host_data = self.batch_host()
        self.config([self.task("job")], {"batch": host_data})
        backend = backend_for_host(load_cluster_config(self.cluster).hosts["batch"], None)
        cache = self.root / "cache"
        self.assertTrue(backend.mirror(remote_out_dir="/out", remote_mirror_dir="/mirror",
                                       excludes=("*.tmp",)).ok)
        self.assertTrue(backend.relay_pull("/source", cache, 256, timeout_s=75).ok)
        self.assertTrue(backend.relay_push(cache, "/dest").ok)
        self.assertTrue(backend.stage_local_input("/source", "/inputs/data"))
        self.assertEqual(self.adapter.calls("mirror")[0]["excludes"], ["*.tmp"])
        self.assertEqual(self.adapter.calls("relay_pull")[0]["timeout_s"], 75)
        self.assertEqual(self.adapter.calls("relay_push")[0]["timeout_s"], 300.0)
        self.assertEqual(self.adapter.calls("relay_push")[-1]["remote_dst_path"], "/inputs/data")

    def test_batch_cancel_and_stop_use_external_job_id(self):
        started = self.start_run([self.task("one"), self.task("two")], {"batch": self.batch_host()})
        self.assertEqual(len(started["dispatched"]), 2)
        self.assertTrue(self.controller.cancel(self.run_dir, task_id="one")["ok"])
        stopped = self.controller.stop(self.run_dir, kill_remote=True)
        self.assertTrue(stopped["ok"])
        self.assertEqual(stopped["cancelled_tasks"], ["two"])
        self.assertEqual([call["job_id"] for call in self.adapter.calls("cancel")], ["job/one", "job/two"])
        self.assertEqual(self.transport.calls, [])

    def test_batch_and_ssh_dag_relay_in_both_directions_after_auto_resume(self):
        self.start_run([self.task("source", allowed_hosts=["a"])],
                       {"a": self.host(count=1), "batch": self.batch_host()})
        self.tick(2)
        self.assertTrue(self.status()["terminal"])
        additional = self.write_tasks_file([
            self.task("batch_job", allowed_hosts=["batch"], depends_on=["source"], relay_inputs=[
                {"from_task": "source", "rel_path": "data.txt", "target_rel_path": "input.txt"},
            ]),
            self.task("final", allowed_hosts=["a"], depends_on=["batch_job"], relay_inputs=[
                {"from_task": "batch_job", "rel_path": "data.txt", "target_rel_path": "input.txt"},
            ]),
        ])

        def download(host, source, cache, max_bytes):
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text("SSH artifact")

        def upload(host, target, cache):
            self.assertEqual(cache.read_text(), "batch artifact")

        with patch.object(self.controller, "_spawn", return_value=os.getpid()) as spawn:
            self.assertTrue(self.controller.add_tasks(self.run_dir, additional, auto_resume=True)["controller_alive"])
            spawn.assert_called_once()
        (self.run_dir / "controller.pid").unlink()
        with patch.object(self.transport, "download_relay_file", side_effect=download, create=True) as downloader, \
                patch.object(self.transport, "upload_relay_file", side_effect=upload, create=True) as uploader, \
                patch.object(self.transport, "stage_local_input", return_value=True, create=True) as stage:
            self.assertEqual(self.tick()["dispatched"][0]["task_id"], "batch_job")
            downloader.assert_called_once()
            self.assertEqual((self.root / "staged.txt").read_text(), "SSH artifact")
            self.assertTrue(self.adapter.calls("relay_push")[0]["stage_dst_path"].endswith("/input.txt"))
            self.adapter.controls = dict(batch_job="succeeded")
            self.assertEqual(self.tick(2)["dispatched"][0]["task_id"], "final")
            uploader.assert_called_once()
            stage.assert_called_once()
            self.assertTrue(self.adapter.calls("relay_pull")[0]["remote_src_path"].endswith("/data.txt"))
            self.tick(2)
        self.assertTrue(self.status()["terminal"])

    def test_preflight_and_sync_backoff(self):
        for stage in ("batch", "sync", "skip_preflight"):
            with self.subtest_run(stage, stage=stage):
                if stage == "batch":
                    self.config([self.task("job")], {"batch": self.batch_host()})
                    self.adapter.controls = {"offline": True}
                    host_id = "batch"
                    delays = (60, 180)
                    calls = lambda: len(self.adapter.calls("preflight"))
                    recover = self.adapter.controls.clear
                else:
                    hosts = {"a": self.host(vars={"src": "/remote/source"})}
                    if stage == "skip_preflight":
                        hosts["b"] = self.host("b", vars={"src": "/remote/source"})
                    self.config([self.task("job")], hosts, preflight={"cmd": "true"},
                                sync={"local_dir": ".", "remote_var": "src", "excludes": ["*.pt"]})
                    host_id = "a" if stage == "sync" else "b"
                    self.transport.sync_failures.add(host_id)
                    delays = (60, 180, 600)
                    calls = lambda: sum(call[0] == "sync" for call in self.transport.calls)
                    recover = self.transport.sync_failures.clear
                initialized = self.initialize(sync=stage != "batch", skip_preflight=stage == "skip_preflight")
                if stage == "skip_preflight":
                    self.assertTrue(initialized["hosts"]["a"]["preflight_ok"])
                    self.assertEqual(initialized["hosts"]["b"]["state"], "preflight_failed")
                    self.assertEqual([call[0] for call in self.transport.calls], ["sync", "sync"])
                    sync = self.transport.calls[0][2]
                    self.assertEqual((sync["local_dir"], sync["excludes"]), (self.root, ("*.pt",)))
                    continue
                for failures, delay in enumerate(delays, 1):
                    host = self.status()["hosts"][host_id]
                    self.assertEqual((host["state"], host["preflight_failures"]), ("preflight_failed", failures))
                    self.assertEqual(host["next_preflight_at"], self.clock() + delay)
                    self.tick(delay - 1)
                    self.assertEqual(calls(), failures)
                    if failures == len(delays):
                        recover()
                    result = self.tick(1)
                host = self.status()["hosts"][host_id]
                self.assertEqual((host["state"], host["preflight_ok"], host["preflight_failures"],
                                  host["next_preflight_at"]), ("ready", True, 0, None))
                if stage == "batch":
                    self.assertEqual(result["dispatched"][0]["external_job_id"], "job/job")
                else:
                    self.assertEqual([call[0] for call in self.transport.calls].count("preflight"), 1)
                self.assertIn("host_preflight_recovered", self.event_kinds())

    def test_batch_adapter_errors_redaction_and_argv_expansion(self):
        config = self.adapter.host_config()
        adapter = Path(self.adapter.argv[2])
        adapter.write_text("""import json, os, sys
from pathlib import Path

root, action = Path(sys.argv[1]), sys.argv[2]
request = json.load(sys.stdin)
assert request["action"] == action and request["protocol_version"] == "1"
assert request["config"] == {"opaque": ["配置", {"setting": False}]}
assert os.environ["MOCK_ADAPTER_ENV"] == "enabled"
mode = (root / "adapter-mode").read_text()
if mode == "malformed":
    print("Bearer secret12345")
elif mode == "nonzero":
    print("Bearer secret12345", file=sys.stderr)
    sys.exit(17)
elif mode == "error":
    print(json.dumps({"ok": False, "error": "Bearer secret12345"}))
elif action == "relay_pull":
    print(json.dumps({"ok": False, "unsupported": True}))
else:
    print(json.dumps({"ok": True}))
""")
        mode_file = self.root / "adapter-mode"
        mode_file.write_text("smoke")
        argv = config["backend_config"]["adapter_argv"]
        argv[2] = "~/mock adapter.py"
        argv[3] = "~/"
        self.config([self.task("job")], {"batch": config})
        backend = backend_for_host(load_cluster_config(self.cluster).hosts["batch"], None)
        with patch.object(backends, "subprocess", subprocess), patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertTrue(backend.preflight("").ok)
            for mode, exit_code, message in (
                ("malformed", 6, "invalid JSON"), ("nonzero", 17, "[REDACTED]"),
                ("error", 6, "[REDACTED]"),
            ):
                with self.subTest(mode=mode):
                    mode_file.write_text(mode)
                    result = backend.preflight("")
                    self.assertFalse(result.ok)
                    self.assertEqual(result.exit_code, exit_code)
                    self.assertIn(message, result.error)
                    self.assertNotIn("secret12345", result.error + result.stderr + result.stdout)
            mode_file.write_text("smoke")
            result = backend.relay_pull("/source", self.root / "cache", 100)
            self.assertFalse(result.ok)
            self.assertTrue(result.unsupported)

    def test_batch_backend_config_validation(self):
        for key, value in (
            ("adapter_argv", []), ("adapter_argv", [""]), ("adapter_argv", "adapter"),
            ("timeout_s", True), ("timeout_s", float("inf")), ("timeout_s", 0),
            ("max_concurrent_jobs", 1.5), ("max_concurrent_jobs", False),
            ("config", []), ("env", {"NAME": 3}),
        ):
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ValidationError, key):
                HostConfig("batch", work_root="/batch", backend="batch_cli", backend_config={key: value})

    def test_preflight_immediate_retry_on_uncordon_and_resume(self):
        for operation in ("uncordon", "resume"):
            with self.subtest_run(operation, operation=operation):
                self.transport.preflight_failures.add("a")
                self.start_run([self.task("job")], {"a": self.host()}, tick=False, preflight={"cmd": "true"})
                self.transport.preflight_failures.clear()
                if operation == "uncordon":
                    self.controller.cordon(self.run_dir, host_id="a")
                    result = self.controller.uncordon(self.run_dir, host_id="a")
                else:
                    with patch.object(self.controller, "_spawn", return_value=os.getpid()):
                        result = self.controller.start_detached(self.run_dir, None, None, resume=True)
                self.assertTrue(result["ok"])
                self.assertEqual(self.status()["hosts"]["a"]["state"], "ready")
                self.assertIn("host_preflight_recovered", self.event_kinds())


class SshBackendTests(SimulatedDispatchTestBase):
    def test_ssh_backend_delegates_protocol_operations(self):
        host = HostConfig("a", "worker@a", "/work")
        transport, probe = Mock(spec=SshTransport), Mock()
        backend = backend_for_host(host, transport, probe_fn=probe)
        self.assertIsInstance(backend, SshHostBackend)
        self.assertIsInstance(backend, ExecutionBackend)
        self.assertEqual(backend.kind, "ssh_host")
        self.assertIs(backend.preflight("true"), transport.run_preflight.return_value)
        transport.run_preflight.assert_called_once_with(host, "true", timeout_s=120.0)
        self.assertIs(backend.probe([], marker_checks=[]), probe.return_value)
        probe.assert_called_once_with(transport, host, [], marker_checks=[])
        for action, method, args, kwargs in (
            (backend.sync, transport.sync_directory_tar, (), {"local_dir": self.root, "remote_dir": "/src"}),
            (backend.launch, transport.launch_detached, (), {"task": "job"}),
            (backend.kill, transport.kill_pgid, (42,), {}),
            (backend.pull, transport.pull_outputs_tar, (), {"remote_out_dir": "/out", "local_dest_dir": self.root}),
            (backend.close, transport.close_host, (), {}),
        ):
            with self.subTest(operation=action.__name__):
                action(*args, **kwargs)
                method.assert_called_once_with(host, *args, **kwargs)

    def test_relay_staging_and_failure_policy(self):
        cases = (
            ("a", None, None), ("b", None, None),
            ("b", "relay_exceeds_max_bytes", False), ("b", "relay_source_unreachable", True),
        )
        for target, reason, retryable in cases:
            with self.subtest_run(f"relay-{target}-{reason}", target=target, reason=reason):
                relay_input = {"from_task": "parent", "rel_path": "model/data",
                               "target_rel_path": "model", "max_bytes": 123}
                self.start_run([
                               self.task("parent", allowed_hosts=["a"]),
                    self.task("child", allowed_hosts=[target], depends_on=["parent"],
                              cmd="cat {dep.parent.out_dir}/model/data {inputs_dir}/model",
                              retry_policy={"backoff_s": 1}, relay_inputs=[relay_input]),
                    self.task("grandchild", depends_on=["child"]),
                ], hosts={"a": self.host(work_root="/source"), "b": self.host("b", work_root="/target")})
                cross_host = target == "b"

                def relay(src, src_path, dst, dst_path, *, local_cache_path, max_bytes):
                    with (self.run_dir / "state.lock").open("rb") as handle:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(self.status()["tasks"]["child"]["state"], "relaying")
                    self.assertEqual((src.id, dst.id, max_bytes), ("a", "b", 123))
                    self.assertEqual(src_path, "/source/offline/outputs/parent/model/data")
                    self.assertEqual(dst_path, "/target/offline/relay_cache/parent/model/data")
                    self.assertEqual(local_cache_path, self.run_dir / "relay_cache/parent/model/data")
                    if reason:
                        raise RelayError("Relay failed.", reason=reason, retryable=retryable)
                    return {"ok": True}

                self.transport.calls.clear()
                with patch.object(self.transport, "relay_file", create=True, side_effect=relay) as transfer, \
                        patch.object(self.transport, "stage_local_input", create=True, return_value=True) as stage:
                    dispatched = self.tick(2)["dispatched"]
                    self.assertEqual(transfer.call_count, int(cross_host))
                    tasks = self.status()["tasks"]
                    if reason:
                        self.assertEqual(dispatched, [])
                        stage.assert_not_called()
                        self.assertEqual(tasks["child"]["attempts"][0]["failure_kind"], "infra_error")
                        self.assertEqual(tasks["child"]["state"], "ready" if retryable else "failed")
                        self.assertEqual(tasks["grandchild"]["state"], "pending" if retryable else "blocked_dep")
                        if retryable:
                            transfer.side_effect = None
                            transfer.return_value = {"ok": True}
                            self.assertEqual(self.tick(121)["dispatched"][0]["attempt"], 2)
                        continue

                self.assertEqual([row["task_id"] for row in dispatched], ["child"])
                parent = "/target/offline/relay_cache/parent" if cross_host else "/source/offline/outputs/parent"
                inputs = f"{'/target' if cross_host else '/source'}/offline/inputs/child/model"
                self.assertEqual(stage.call_args.args[1:], (f"{parent}/model/data", inputs))
                command, = [call[-1] for call in self.transport.calls if call[0] == "launch"]
                self.assertIn(f"{parent}/model/data {inputs}", command)
                self.assertEqual(tasks["child"]["state"], "running")
                relay_events = ["relay_started", "relay_completed"] if cross_host else []
                child_events = [row["kind"] for row in self.events() if row["task_id"] == "child"]
                self.assertEqual(child_events, ["task_ready", *relay_events, "task_submitting", "task_started"])


class RelayLifecycleTests(SchedulerTestBase):
    def test_relay_validation_placeholders_and_lifecycle(self):
        for invalid in (True, 0, -1, 1.0, "1"):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigError):
                RelayInput("source", "artifact", max_bytes=invalid)
        relay = RelayInput("source", "artifact", max_bytes=1)
        task = TaskSpec("job", "{inputs_dir}/artifact {dep.source.out_dir}", gpus=0,
                        depends_on=("source",), relay_inputs=(relay,),
                        retry_policy={"max_infra_retries": 1, "backoff_s": 5})
        hosts = [self.host(accelerator="cpu"), self.host("b", accelerator="cpu")]
        self.assertEqual(render_task_command(
            task, hosts[0], run_id="offline", out_dir="/out", attempt_dir="/attempt",
            gpu_ids=[], dep_out_dirs={"source": "/source"}, inputs_dir="/inputs",
        ), "/inputs/artifact /source")
        cluster, manifest, specs, state = self.runtime(hosts, [
            TaskSpec("source", "true", gpus=0), task,
            TaskSpec("child", "true", gpus=0, depends_on=("job",)),
        ])
        self.assertEqual(needs_cross_host_relay(state, task, "b"), [])
        state.tasks["source"].state = "completed"
        state.tasks["source"].completed_host = "a"
        self.assertEqual(needs_cross_host_relay(state, task, "a"), [])
        self.assertEqual(needs_cross_host_relay(state, task, "b"), [relay])
        assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 0)
        self.assertEqual(mark_task_relaying(state, assignments[0], 0)[0].kind, "relay_started")
        self.assertTrue(has_active_tasks(state))
        self.assertFalse(is_terminal(state))
        self.assertEqual(task_counts(state), {"completed": 1, "pending": 1, "relaying": 1})
        self.assertEqual(plan_dispatches(state, cluster, specs, state.run_id, 1)[0], [])
        events = mark_relay_failed(state, manifest, assignments[0], "relay_unreachable", 1, retryable=True)
        self.assertEqual(events[0].kind, "task_requeued")
        self.assertEqual(events[0].details["failure_kind"], "infra_error")
        self.assertEqual(state.tasks["job"].infra_retries_used, 1)
        self.assertEqual(state.tasks["job"].next_eligible_at, 6)
        self.assertEqual(plan_dispatches(state, cluster, specs, state.run_id, 5)[0], [])
        assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 6)
        self.assertEqual(assignments[0].attempt, 2)
        mark_task_relaying(state, assignments[0], 6)
        events = mark_relay_failed(state, manifest, assignments[0], "relay_exceeds_max_bytes", 7, retryable=False)
        self.assertEqual([event.kind for event in events], ["task_failed", "task_blocked_dep"])
        self.assertEqual(events[0].details["reason"], "relay_exceeds_max_bytes")
        self.assertTrue(is_terminal(state))
        self.assertFalse(has_active_tasks(state))

        cluster, _, specs, state = self.runtime(hosts, [TaskSpec("job", "true", gpus=0)])
        assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 0)
        mark_task_relaying(state, assignments[0], 0)
        mark_dispatch_started(state, assignments[0], 1, pgid=20)
        self.assertEqual(state.tasks["job"].state, "running")
        self.assertEqual(state.tasks["job"].active_attempt.pgid, 20)


class ResultDeliveryTests(SimulatedDispatchTestBase):
    def test_transfer_manifest_and_receipt_bytes_survive_later_pulls(self):
        self.start_run([self.task("job")], {"a": self.host()})
        self.tick(1)
        receipt = self.controller.receipt(self.run_dir, "job")
        self.assertEqual(receipt, {
            "version": 2, "dispatch_id": "offline", "run_dir": str(self.run_dir.resolve()),
            "remote_task": "job", "attempt": 1, "completed_host": "a",
            "remote_out_dir": "/remote/work/offline/outputs/job", "done_markers": [],
            "completion": "observed_attempt", "artifacts": [],
        })
        self.assertEqual(json.loads(self.cli("receipt", *self.run_args, "--task", "job")), receipt)
        self.assertEqual(self.controller.receipt(self.run_dir, "job", artifacts=["a.txt"])["exit_code"], 2)
        dest = self.run_dir / "results" / "job"
        content = b"first"

        def pull(host, *, local_dest_dir, **kwargs):
            (local_dest_dir / "z.txt").write_bytes(b"other")
            (local_dest_dir / "a.txt").write_bytes(content)
            (local_dest_dir / "linked").symlink_to(local_dest_dir / "a.txt")
            return self.transport.result()

        with patch.object(self.transport, "pull_outputs_tar", side_effect=pull):
            record, = self.controller.pull(self.run_dir, task_id="job")["pulled"]
            sha = record["manifest_sha256"]
            manifest_path = self.run_dir / "transfer-manifests" / f"{sha}.json"
            raw = manifest_path.read_bytes()
            manifest = json.loads(raw)
            self.assertEqual(raw, (json.dumps(manifest, sort_keys=True, allow_nan=False) + "\n").encode())
            self.assertEqual(hashlib.sha256(raw).hexdigest(), sha)
            self.assertEqual([item["relative_path"] for item in manifest["members"]], ["a.txt", "z.txt"])
            self.assertEqual(record, {"task_id": "job", "ok": True, "attempt": 1, "errors": {},
                                      "manifest_sha256": sha, "local_dest": str(dest.resolve())})
            pinned = json.loads(self.cli("receipt", *self.run_args, "--task", "job",
                                          "--artifact", "./a.txt", "--artifact", "a.txt"))
            immutable = Path(pinned["artifacts"][0]["path"])
            self.assertEqual(pinned, {**receipt, "manifest_sha256": sha, "artifacts": [
                {"relative_path": "a.txt", "size_bytes": 5, "sha256": hashlib.sha256(content).hexdigest(),
                 "path": str(self.run_dir.resolve() / "transfers" / manifest["generation"] / "files" / "a.txt")},
            ]})
            immutable.write_bytes(b"alter")
            self.assertEqual(self.controller.receipt(self.run_dir, "job", artifacts=["a.txt"])["exit_code"], 2)
            immutable.write_bytes(content)
            (dest / "a.txt").write_bytes(b"alter")
            for artifact in ("a.txt", "linked", "../a.txt", "/a.txt"):
                self.assertEqual(self.controller.receipt(self.run_dir, "job", artifacts=[artifact])["exit_code"], 2)
            content = b"second"
            next_record, = self.controller.pull(self.run_dir, task_id="job")["pulled"]
            self.assertNotEqual(next_record["manifest_sha256"], sha)
            self.assertEqual((dest / "a.txt").read_bytes(), content)
            self.assertEqual(immutable.read_bytes(), b"first")
            self.assertEqual(manifest_path.read_bytes(), raw)
            next_manifest = self.run_dir / "transfer-manifests" / f"{next_record['manifest_sha256']}.json"
            next_manifest.write_bytes(next_manifest.read_bytes() + b" ")
            self.assertEqual(self.controller.receipt(self.run_dir, "job", artifacts=["a.txt"])["exit_code"], 2)

    def test_pull_rejects_symlink_destination_and_cleans_failed_generation(self):
        self.start_run([self.task("job")], {"a": self.host()})
        self.tick(1)

        def pull(host, *, local_dest_dir, **kwargs):
            (local_dest_dir / "output").write_text("archive")
            return self.transport.result()

        destination = self.root / "destination"
        destination.mkdir()
        protected = self.root / "protected"
        protected.write_text("protected")
        (destination / "output").symlink_to(protected)
        with patch.object(self.transport, "pull_outputs_tar", side_effect=pull):
            for dest in (destination, self.run_dir / "transfers", self.run_dir / "summary.json"):
                with self.subTest(dest=dest):
                    record, = self.controller.pull(self.run_dir, task_id="job", dest=dest)["pulled"]
                    self.assertFalse(record["ok"])
                    self.assertIsNone(record["manifest_sha256"])
                    self.assertIsNone(record["local_dest"])
        self.assertEqual(list((self.run_dir / "transfers").iterdir()), [])
        self.assertEqual(protected.read_text(), "protected")

    def test_marker_precheck_completes_without_launch_and_pulls_attempt_zero(self):
        for previous_failure in (False, True):
            with self.subtest_run(str(previous_failure), previous_failure=previous_failure):
                tasks = [self.task("existing", done_markers=["done"], retry_policy={"backoff_s": 0})]
                if not previous_failure:
                    tasks.extend([self.task("ineligible", done_markers=["done"], allowed_hosts=["a"]),
                                  self.task("child", depends_on=["existing"])])
                self.start_run(tasks, {"a": self.host(count=1)} if previous_failure else None, tick=False)
                marker_host = "a" if previous_failure else "b"
                if previous_failure:
                    self.transport.failures["existing", 1] = "ecc"
                    self.tick()
                requests = self.install_marker_probe({marker_host: {"existing"}})
                if previous_failure:
                    self.assertEqual(self.tick(1)["dispatched"], [])
                    self.assertEqual(self.status()["tasks"]["existing"]["attempts"][-1]["state"], "failed")
                dispatched = {row["task_id"] for row in self.tick()["dispatched"]}
                self.assertEqual(dispatched, set() if previous_failure else {"ineligible", "child"})
                self.assertEqual(requests[marker_host], [{
                    "task_id": "existing", "out_dir": "/remote/work/offline/outputs/existing", "done_markers": ["done"],
                }])
                task = self.status()["tasks"]["existing"]
                self.assertEqual((task["state"], task["completed_host"]), ("completed", marker_host))
                self.assertEqual([attempt["state"] for attempt in task["attempts"]], ["failed"] if previous_failure else [])
                receipt = self.controller.receipt(self.run_dir, "existing")
                self.assertEqual((receipt["attempt"], receipt["completion"]), (0, "observed_marker"))
                pulled = self.controller.pull(self.run_dir, task_id="existing")
                self.assertTrue(pulled["ok"])
                record, = pulled["pulled"]
                self.assertEqual(record, {
                    "task_id": "existing", "attempt": 0, "ok": True, "errors": {},
                    "manifest_sha256": record["manifest_sha256"],
                    "local_dest": str((self.run_dir / "results" / "existing").resolve()),
                })
                self.assertRegex(record["manifest_sha256"], r"^[a-f0-9]{64}$")
                self.assertEqual(self.transport.calls[-1][:2], ("pull", marker_host))

    def test_cross_host_marker_precheck_cascades_before_relay_or_launch(self):
        self.config([
            self.task("upstream", allowed_hosts=["b"], done_markers=["done"]),
            self.task("downstream", allowed_hosts=["a"], depends_on=["upstream"], done_markers=["done"],
                      relay_inputs=[{"from_task": "upstream", "rel_path": "artifact", "target_rel_path": "artifact"}]),
            self.task("final", allowed_hosts=["b"], depends_on=["downstream"], done_markers=["done"]),
        ])
        for upstream_exists in (True, False):
            with self.subtest_run(str(upstream_exists), upstream_exists=upstream_exists):
                self.initialize()
                requests = self.install_marker_probe({
                    "a": {"downstream"}, "b": {"upstream", "final"} if upstream_exists else {"final"},
                })
                with patch.object(self.transport, "relay_file", create=True) as relay, \
                        patch.object(self.transport, "launch_detached", wraps=self.transport.launch_detached) as launch:
                    receipt = self.tick()
                relay.assert_not_called()
                self.assertEqual({host: [check["task_id"] for check in checks] for host, checks in requests.items()},
                                 {"a": ["downstream"], "b": ["upstream", "final"]})
                tasks = self.status()["tasks"]
                events = self.events()
                completions = [event for event in events if event["kind"] == "task_completed"]
                if upstream_exists:
                    launch.assert_not_called()
                    self.assertTrue(receipt["terminal"])
                    self.assertEqual(receipt["dispatched"], [])
                    expected = [("upstream", "b"), ("downstream", "a"), ("final", "b")]
                    self.assertEqual([(event["task_id"], event["host_id"]) for event in completions], expected)
                    for event in completions:
                        self.assertEqual(event["details"], {"attempt": 0, "skipped_existing": True, "prechecked": True})
                    for task_id, host_id in expected:
                        task = tasks[task_id]
                        self.assertEqual((task["state"], task["completed_host"], task["attempts"]),
                                         ("completed", host_id, []))
                else:
                    launch.assert_called_once()
                    self.assertFalse(receipt["terminal"])
                    self.assertEqual([row["task_id"] for row in receipt["dispatched"]], ["upstream"])
                    self.assertEqual(completions, [])
                    for task_id in ("downstream", "final"):
                        self.assertEqual((tasks[task_id]["state"], tasks[task_id]["attempts"]), ("pending", []))

    def test_dispatch_before_mirror_and_pull_with_exclusions(self):
        self.start_run([self.task("first", pull_to_local=True), self.task("second", depends_on=["first"])],
                       {"a": self.host(count=1, mirror_root="/remote/mirror")})
        self.transport.calls.clear()
        receipt = self.tick(1)
        self.assertEqual([call[0] for call in self.transport.calls], ["probe", "launch", "mirror", "pull"])
        mirror, pull = self.transport.calls[-2:]
        self.assertEqual(mirror[2]["mirror_dir"], "/remote/mirror/offline/first")
        self.assertIn("*.pt", mirror[2]["excludes"])
        self.assertIn("*.pt", pull[2]["excludes"])
        stage = pull[2]["local_dest_dir"]
        self.assertEqual(stage.name, "files")
        self.assertEqual(stage.parent.parent, (self.run_dir / "transfers").resolve())
        self.assertEqual(receipt["pulled"][0]["local_dest"], str((self.run_dir / "results" / "first").resolve()))
        self.assertTrue(receipt["pulled"][0]["ok"])
        self.assertTrue(self.status()["pulled_tasks"]["first"]["ok"])
        destination = self.root / "explicit-output"
        self.assertTrue(self.controller.pull(self.run_dir, task_id="first", dest=destination)["ok"])
        self.assertNotEqual(self.transport.calls[-1][2]["local_dest_dir"], stage)
        self.assertEqual(self.status()["pulled_tasks"]["first"]["local_dest"], str(destination.resolve()))

    def test_async_pull_does_not_block_next_tick_or_hold_state_lock(self):
        self.start_run([self.task("first", pull_to_local=True), self.task("next", 5, depends_on=["first"])],
                       {"a": self.host(count=1)})
        original = self.transport.pull_outputs_tar
        entered, release = threading.Event(), threading.Event()

        def delayed_pull(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("Test did not release the simulated transfer.")
            return original(*args, **kwargs)

        with patch.object(self.transport, "pull_outputs_tar", side_effect=delayed_pull):
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    first = self.tick(1, sync_pulls=False, pull_executor=pool)
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(first["dispatched"][0]["task_id"], "next")
                    self.assertTrue(self.tick(5, sync_pulls=False, pull_executor=pool)["terminal"])
                    self.assertEqual(self.status()["pulled_tasks"], {})
                finally:
                    release.set()
        self.assertTrue(self.status()["pulled_tasks"]["first"]["ok"])


if __name__ == "__main__":
    unittest.main()
