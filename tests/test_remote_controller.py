"""Offline controller, run lifecycle, and operator CLI tests."""

from __future__ import annotations

import fcntl
import io
import json
import os
import signal
import subprocess
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from dataclasses import make_dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from ._remote_support import SHIM, use_real_fsync, use_real_process_start
    from .test_remote_transport import SimulatedDispatchTestBase
except ImportError:
    from _remote_support import SHIM, use_real_fsync, use_real_process_start
    from test_remote_transport import SimulatedDispatchTestBase

from codex_orch import gpu_inventory
from codex_orch.remote import controller as controller_module
from codex_orch.remote.controller import resolve_cluster_path
from codex_orch.remote.gpu_probe import probe_host
from codex_orch.remote.models import HostConfig, HostProbeSnapshot, ValidationError, load_cluster_config, resolve_ssh_endpoint
from codex_orch.remote.ssh_transport import SshResult


class ControllerDispatchTests(SimulatedDispatchTestBase):
    def test_plan_excludes_off_limits_hosts_and_validates_explicit_pins(self):
        hosts = {"a": self.host(count=1, off_limits=True), "b": self.host("b", count=1)}
        self.config([self.task("work", allowed_hosts=["a", "b"])], hosts)
        args = ("plan", "--cluster", self.cluster, "--manifest", self.manifest, "--live-probe")
        plan = json.loads(self.cli(*args))
        self.assertEqual(plan["eligible_hosts"], {"work": ["b"]})
        self.assertEqual(set(plan["host_gpu_summary"]), {"b"})
        allowed = json.loads(self.cli(*args, "--allow-off-limits"))
        self.assertEqual(allowed["eligible_hosts"], {"work": ["a", "b"]})
        self.assertEqual(set(allowed["host_gpu_summary"]), {"a", "b"})
        self.config([self.task("work", allowed_hosts=["a"])], hosts)
        self.assertIn("pins only off-limits hosts", json.loads(self.cli(*args, expected=2))["error"])
        self.assertEqual(json.loads(self.cli(*args, "--allow-off-limits"))["eligible_hosts"], {"work": ["a"]})
        overview = json.loads(self.cli("overview", "--cluster", self.cluster))["hosts"]
        reserved = next(row for row in overview if row["host_id"] == "a")
        self.assertEqual(reserved["state"], "off_limits")
        self.assertIsNone(reserved["last_attempt_at"])
        with patch.object(self.controller, "_spawn", return_value=987654):
            result = json.loads(self.cli("start", "--cluster", self.cluster, "--manifest", self.manifest,
                                         "--run-dir", self.run_dir, "--allow-off-limits"))
        self.assertEqual([entry["host_id"] for entry in result["dispatched"]], ["a"])

    def test_inventory_skips_off_limits_and_classifies_ssh_failures(self):
        failures = {
            "timeout": ("ssh_timeout", "ssh: connect to host hidden.invalid: Operation timed out"),
            "auth": ("ssh_auth_or_hostkey", "Permission denied (publickey) for worker@hidden.invalid"),
            "hostkey": ("ssh_auth_or_hostkey", "Host key verification failed for hidden.invalid"),
            "unreachable": ("ssh_unreachable", "ssh: connect to host hidden.invalid: No route to host"),
            "command": ("command_failed", "/srv/worker/tools: command not found"),
            "unknown": (None, "unexpected error from hidden.invalid; token=private-value"),
        }
        self.config([self.task("unused")], {
            host_id: self.host(host_id, off_limits=True) for host_id in failures
        })

        def run_remote(host, *_args, **_kwargs):
            _, message = failures[host.id]
            return SshResult(False, 127 if host.id == "command" else 255, "", message, 0)

        with patch("codex_orch.remote.ssh_transport.SshTransport") as transport:
            transport.return_value.run_remote.side_effect = run_remote
            for reason in ("auto", "manual"):
                receipt = gpu_inventory.probe_cluster_once(self.root, host_ids=list(failures), reason=reason,
                                                            cluster_path=self.cluster)
                self.assertEqual(receipt["probed_hosts"], 0)
            transport.assert_not_called()
            before = gpu_inventory.build_inventory(self.root, cluster_path=self.cluster)
            self.assertEqual({row["state"] for row in before["hosts"]}, {"off_limits"})
            receipt = gpu_inventory.probe_cluster_once(self.root, cluster_path=self.cluster, allow_off_limits=True)
            self.assertEqual(receipt["probed_hosts"], len(failures))

        rows = gpu_inventory.build_inventory(self.root, cluster_path=self.cluster)["hosts"]
        for row in rows:
            reason, _ = failures[row["host_id"]]
            self.assertTrue(row["off_limits"])
            self.assertEqual(row["error_reason"], reason)
            self.assertEqual(row["error"], f"GPU probe failed ({reason})" if reason else "GPU probe failed")
        cache = (self.root / gpu_inventory.CACHE_FILENAME).read_text()
        for private in ("hidden.invalid", "/srv/worker", "private-value"):
            self.assertNotIn(private, cache)

    def test_global_run_lookup_and_ps(self):
        workspace = self.root / "project"
        workspace.mkdir()
        self.install_patch(patch.dict(os.environ, {"CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "0"}))
        self.config([self.task("train", gpus=2)])
        self.initialize(workspace=workspace)
        state = controller_module._load_state(self.run_dir)
        state.queue_name = "training"
        controller_module._write_state(self.run_dir, state)
        self.tick()
        state = controller_module._load_state(self.run_dir)
        state.tasks["train"].active_attempt.last_log_line = "token=private-value " + "x" * 240
        controller_module._write_state(self.run_dir, state)
        self.controller._summary(self.run_dir, load_cluster_config(self.cluster), state)

        registry = Path(os.environ["PLUGIN_DATA"]) / "dispatch_runs.json"
        data = json.loads(registry.read_text())
        entry = data["runs"][str(self.run_dir.resolve())]
        self.assertEqual(entry["workspace_root"], str(workspace.resolve()))
        self.assertEqual(entry["queue_name"], "training")
        for name, terminal, age in (("offline-old", True, 90000), ("other-recent", True, 30)):
            path = self.root / name
            path.mkdir()
            (path / "state.v4.4.json").write_text("{}")
            data["runs"][str(path)] = {
                "run_dir": str(path), "run_id": name, "terminal": terminal,
                "updated_at": self.controller.clock() - age,
            }
        registry.write_text(json.dumps(data))
        controller_module._write_controller_owner(self.run_dir, os.getpid(), lock_backed=False)
        rows = json.loads(self.cli("ps"))["runs"]
        self.assertEqual([row["run_id"] for row in rows], ["offline", "other-recent"])
        self.assertTrue(rows[0]["controller_alive"])
        task, = rows[0]["active_tasks"]
        self.assertEqual((task["id"], task["nodes"], task["gpus"]), ("train", 1, 2))
        self.assertEqual(len(task["last_log_line"]), 200)
        self.assertNotIn("private-value", task["last_log_line"])
        self.assertEqual(len(json.loads(self.cli("ps", "--all"))["runs"]), 3)
        self.assertIn("ACTIVE TASKS", self.cli("ps", "--format", "table"))
        for selectors in (("--run", "off"), ("--run", "offline"), ("--queue", "training")):
            self.assertEqual(json.loads(self.cli("status", *selectors))["run_id"], "offline")
        self.assertEqual(json.loads(self.cli("--run", "off", "status"))["run_id"], "offline")
        data["runs"][str(self.root / "other-recent")]["terminal"] = False
        registry.write_text(json.dumps(data))
        self.assertIn("ambiguous", self.cli("status", "--run", "o", expected=2))
        self.assertIn("No initialized registered run", self.cli("status", "--run", "missing", expected=2))
        metadata = controller_module._controller_metadata(self.run_dir)
        controller_module._write_json(self.run_dir / "controller.meta.json", dict(metadata, process_start="stale"))
        self.assertFalse(json.loads(self.cli("ps"))["runs"][0]["controller_alive"])
        (self.run_dir / "summary.json").unlink()
        self.assertEqual(json.loads(self.cli("ps"))["runs"][0]["active_tasks"][0]["gpus"], 2)

    def test_queue_lookup_uses_deterministic_path_without_registry(self):
        run_dir = controller_module._queue_directory(controller_module._canonical_workspace(), "daily")
        self.config([self.task("train")])
        self.controller.initialize_run(run_dir, self.cluster, self.manifest)
        self.assertEqual(json.loads(self.cli("status", "--queue", "daily"))["run_dir"], str(run_dir))

    def test_ps_run_selectors_direct_users_to_status(self):
        for selector, value in (("--run-dir", str(self.run_dir)), ("--run", "offline"), ("--queue", "daily")):
            with self.subTest(selector=selector), redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(controller_module.main(["ps", selector, value]), 2)
                self.assertIn("ps lists registered runs", stderr.getvalue())
                self.assertIn(f"codex-orch dispatch status {selector} ", stderr.getvalue())

        for selector, value in (("--run", self.run_dir), ("--run", "offline"), ("--queue", "daily")):
            with self.subTest(selector=selector, value=value):
                result = json.loads(self.cli(selector, value, "ps", expected=2))
                self.assertEqual(result["exit_code"], 2)
                self.assertIn("codex-orch dispatch status --run <id-or-prefix>", result["error"])
                self.assertIn("codex-orch dispatch status --run-dir <dir>", result["error"])
                self.assertIn(f"codex-orch dispatch status {selector} ", result["error"])

    def test_summary_uses_manifest_workspace_and_keeps_latest_failures(self):
        workspace = self.manifest.parent / "source"
        workspace.mkdir()
        self.config([self.task(f"task-{index}") for index in range(6)],
                    sync={"mode": "auto", "local_dir": "source", "remote_var": "project_dir"})
        summary = self.initialize()
        self.assertEqual(summary["workspace_root"], str(workspace.resolve()))
        self.tick()
        state = controller_module._load_state(self.run_dir)
        for finished, runtime in enumerate(state.tasks.values()):
            attempt = runtime.active_attempt
            attempt.finished_at = finished
            attempt.failure_kind = "exit_nonzero"
            attempt.last_log_line = "password=private-failure"
            runtime.state = "failed"
        self.controller._summary(self.run_dir, load_cluster_config(self.cluster), state)
        saved = json.loads((self.run_dir / "summary.json").read_text())
        self.assertEqual(saved["active_tasks"], [])
        self.assertEqual([row["id"] for row in saved["recent_failures"]],
                         [f"task-{index}" for index in range(5, 0, -1)])
        self.assertEqual(saved["recent_failures"][0]["failure_reason"], "exit_nonzero")
        self.assertNotIn("private-failure", json.dumps(saved))

    def test_inventory_merges_probe_and_attempts_independently_and_deduplicates_pools(self):
        hosts = {
            host: {"backend": "batch_cli", "accelerator": "ppu", "work_root": "/batch",
                   "backend_config": {"config": {"profile": "shared"}}}
            for host in ("batch", "alias", "down")
        }
        hosts["down"]["backend_config"]["config"]["profile"] = "other"
        self.cluster.write_text(json.dumps({"version": "1", "hosts": hosts}))
        capacity = {"backend": "batch_cli", "reachable": True, "state": "ready",
                    "total_gpus": 688, "free_gpus": 40, "probed_at": 200, "last_attempt_at": 200}
        (self.root / gpu_inventory.CACHE_FILENAME).write_text(json.dumps({
            "hosts": {host: capacity for host in hosts},
        }))
        registry = {}
        for name, alive, observations in (
            ("active", True, {
                "batch": dict(capacity, total_gpus=640, probed_at=100, last_attempt_at=100),
                "down": dict(capacity, total_gpus=1, probed_at=100, last_attempt_at=220,
                             reachable=False, state="unreachable", error="password=private"),
            }),
            ("stale", False, {
                "batch": dict(capacity, total_gpus=1, probed_at=250, last_attempt_at=250),
                "stale-extra": capacity,
            }),
        ):
            run = self.root / name
            run.mkdir()
            registry[name] = {"run_dir": str(run)}
            (run / "summary.json").write_text(json.dumps({
                "controller_alive": alive, "host_gpu_summary": observations,
                "active_tasks": [
                    {"id": host, "state": state, "host": host, "nodes": 2, "gpus": 16, "external_job_id": job}
                    for host, job, state in (("batch", "one", "running"), ("alias", "one", "submitting"),
                                             ("batch", "two", "queued"))
                ],
            }))
        (self.root / "dispatch_runs.json").write_text(json.dumps({"runs": registry}))

        inventory = gpu_inventory.build_inventory(self.root, cluster_path=self.cluster)
        rows = {row["host_id"]: row for row in inventory["hosts"]}
        self.assertEqual(set(rows), {"batch", "alias", "down"})
        self.assertEqual((rows["batch"]["source"], rows["batch"]["total_gpus"], rows["batch"]["leased_gpus"],
                          rows["batch"]["active_managed_jobs"]), ("probe_cache", 688, 32, 1))
        self.assertEqual((rows["down"]["probed_at"], rows["down"]["last_attempt_at"], rows["down"]["total_gpus"],
                          rows["down"]["reachable"]), (200, 220, 688, False))
        totals = inventory["summary"]
        self.assertEqual(totals["totals_by_accelerator"]["ppu"],
                         {"total_gpus": 688, "free_gpus": 40, "leased_gpus": 32, "covered_hosts": 1})
        self.assertEqual((totals["total_gpus"], totals["free_gpus"], totals["leased_gpus"]), (688, 40, 32))

    def test_inventory_preserves_redacted_node_details_without_double_counting_child_quota(self):
        hosts = {
            name: {"backend": "batch_cli", "accelerator": "ppu", "work_root": "/batch",
                   "backend_config": {"config": {"resource_id": name,
                                                 "monitor_summary_exclude": name == "child"}}}
            for name in ("parent", "child")
        }
        self.cluster.write_text(json.dumps({"version": "1", "hosts": hosts}))
        capacity = {"backend": "batch_cli", "reachable": True, "state": "ready",
                    "total_gpus": 16, "free_gpus": 8, "probed_at": 200, "nodes_known": True,
                    "quota_name": "example-quota", "gpu_type": "example-ppu", "node_details": [
                        {"name": "node-example password=private-node-canary", "state": "Ready",
                         "gpu_type": "example-ppu", "total": 16, "allocated": 8, "free": 8}]}
        (self.root / gpu_inventory.CACHE_FILENAME).write_text(json.dumps({
            "hosts": {name: capacity for name in hosts},
        }))
        inventory = gpu_inventory.build_inventory(self.root, cluster_path=self.cluster)
        self.assertEqual(inventory["summary"]["total_gpus"], 16)
        self.assertEqual(inventory["summary"]["free_gpus"], 8)
        child = next(row for row in inventory["hosts"] if row["host_id"] == "child")
        self.assertTrue(child["summary_excluded"])
        self.assertTrue(child["nodes_known"])
        self.assertEqual(child["node_details"][0]["allocated"], 8)
        self.assertNotIn("private-node-canary", json.dumps(inventory))

    def test_inventory_worker_filters_targets_and_preserves_capacity_on_failure(self):
        self.cluster.write_text(json.dumps({"version": "1", "agents_md_path": "config/AGENTS.md", "hosts": {
            mode: self.host(mode, monitor_probe=mode) for mode in ("auto", "manual", "off")
        }}))
        cache_path = self.root / gpu_inventory.CACHE_FILENAME
        lock_path = self.root / gpu_inventory.PROBE_LOCK_FILENAME
        checked = []

        def backend(_controller, _run, host, *, workspace):
            self.assertEqual(workspace, self.root.resolve() / "config")
            self.assertEqual(host.agents_md_path, str(workspace / "AGENTS.md"))
            checked.append(host.id)
            snapshot = (HostProbeSnapshot(host.id, True, gpus=[{"index": 0}]) if len(checked) == 1 else
                        HostProbeSnapshot(host.id, False, error="token=hidden"))
            return SimpleNamespace(probe=lambda *args, **kwargs: snapshot)

        options = dict(cluster_path=self.cluster, reason="auto", clock=lambda: 100)
        with patch.object(controller_module.RemoteController, "_backend", backend), \
                patch("codex_orch.remote.ssh_transport.SshTransport") as transport:
            with lock_path.open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(gpu_inventory.probe_cluster_once(self.root, **options)["skipped"], "in_flight")
            first = gpu_inventory.probe_cluster_once(self.root, **options)
            self.assertEqual(first["probed_hosts"], 1)
            self.assertEqual(gpu_inventory.probe_cluster_once(
                self.root, **dict(options, clock=lambda: 120))["probed_hosts"], 0)
            second = gpu_inventory.probe_cluster_once(self.root, **dict(options, clock=lambda: 160))
            self.assertEqual(second["probed_hosts"], 1)
        self.assertEqual(transport.call_args.kwargs, {
            "socket_dir": Path(f"/tmp/co-mon-ssh-{os.geteuid()}"), "control_persist": "no",
        })
        self.assertEqual(checked, ["auto", "auto"])
        cached, = json.loads(cache_path.read_text())["hosts"].values()
        self.assertEqual((cached["probed_at"], cached["last_attempt_at"], cached["total_gpus"],
                          cached["reachable"]), (100, 160, 1, False))
        self.assertEqual(cached["error"], "[REDACTED]")
        self.assertEqual(cache_path.stat().st_mode & 0o777, 0o600)

    def test_inventory_respects_batch_adapter_timeout_without_changing_ssh_timeout(self):
        batch = self.host("batch")
        for key in ("ssh_target", "ssh_port"):
            batch.pop(key, None)
        batch.update(backend="batch_cli", backend_config={"adapter_argv": ["fake"], "timeout_s": 80})
        self.cluster.write_text(json.dumps({"version": "1", "hosts": {
            "batch": batch, "ssh": self.host("ssh"),
        }}))
        observed = {}

        def backend(_controller, _run, host, *, workspace):
            def probe(_attempts, **options):
                observed[host.id] = options["timeout_s"]
                return HostProbeSnapshot(host.id, True, gpus=[])
            return SimpleNamespace(probe=probe)

        with patch.object(controller_module.RemoteController, "_backend", backend), \
                patch("codex_orch.remote.ssh_transport.SshTransport"):
            receipt = gpu_inventory.probe_cluster_once(self.root, cluster_path=self.cluster, timeout_s=10)
        self.assertEqual(receipt["probed_hosts"], 2)
        self.assertEqual(observed, {"batch": 80, "ssh": 10})

    def test_overview_probes_inventory_in_parallel_and_merges_leases(self):
        workspace = self.root / "project"
        workspace.mkdir()
        (workspace / "AGENTS.md").write_text("a: ssh alice@compute -p 2200\n")
        self.install_patch(patch.dict(os.environ, {"CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "0"}))
        self.start_run([self.task("train", gpus=1)], {"a": self.host(count=2)})
        leases = Path(os.environ["PLUGIN_DATA"]) / "dispatch_leases.json"
        record = {
            "controller_pid": os.getpid(), "controller_start": controller_module._process_start(os.getpid()),
            "gpu_ids": [0], "managed_pgids": [200], "external_job_ids": [],
        }
        leases.write_text(json.dumps({"hosts": {
            "a": {str(self.run_dir): record, "stale": dict(record, gpu_ids=[1], controller_start="old")},
            "batch": {str(self.run_dir): dict(record, gpu_ids=[], external_job_ids=["job-1"])},
        }}))
        inventory = self.root / "overview.json"
        batch = self.host("batch")
        for key in ("ssh_target", "ssh_port"):
            batch.pop(key, None)
        batch.update(backend="batch_cli", backend_config={"adapter_argv": ["fake"]})
        inventory.write_text(json.dumps({"version": "1", "hosts": {
            "a": self.host(ssh_target="auto"),
            "batch": batch,
            "down": self.host("down"),
        }}))
        rendezvous = threading.Barrier(3)
        requests = {}

        def backend(host, *_args, **_kwargs):
            def probe(active, **kwargs):
                requests[host.id] = (active, kwargs)
                rendezvous.wait(timeout=3)
                if host.id == "down":
                    raise OSError("host unavailable")
                return HostProbeSnapshot(
                    host.id, True, disk_free_gb=50,
                    gpus=[{"index": 0}, {"index": 1}], cluster_capacity={"free_pods": 4},
                )
            if host.id == "a":
                self.assertEqual((host.ssh_target, host.ssh_port), ("alice@compute", 2200))
            return SimpleNamespace(probe=probe)

        with patch.object(controller_module, "backend_for_host", side_effect=backend):
            result = json.loads(self.cli("overview", "--cluster", inventory, "--workspace", workspace))
        a, batch, down = result["hosts"]
        self.assertEqual((a["free_gpus"], a["leased_gpus"], a["active_managed_jobs"]), (1, 1, 1))
        self.assertEqual((batch["free_pods"], batch["active_managed_jobs"]), (4, 1))
        self.assertEqual(requests["batch"][1]["all_managed_job_ids"], ["job-1"])
        self.assertEqual(requests["a"][1]["timeout_s"], 10)
        self.assertFalse(down["reachable"])
        self.assertEqual(down["error"], "host unavailable")
        self.assertEqual(result["runs"][0]["active_tasks"][0]["id"], "train")

    def test_agents_md_endpoint_resolution_and_retry(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        agents = self.root / "AGENTS.md"
        agents.write_text("Fallback: ssh worker@fallback\n* preferred： SSH -p 2022 worker@first # description\n")
        host = HostConfig("a", "auto", "/work", agents_md_label=["Preferred", "Fallback"])
        resolved = resolve_ssh_endpoint(host, workspace)
        self.assertEqual((resolved.ssh_target, resolved.ssh_port, resolved.raw_ssh_target),
                         ("worker@first", 2022, "auto"))
        with self.assertRaisesRegex(ValidationError, r"cannot resolve.*AGENTS\.md"):
            resolve_ssh_endpoint(HostConfig("missing", "auto", "/work"), workspace)
        self.config([self.task("work", allowed_hosts=["a"])],
                    {"a": self.host(ssh_target="auto", agents_md_label=["Preferred", "Fallback"])},
                    preflight={"cmd": "true"})
        self.transport.preflight_failures.add("a")
        with patch.dict(os.environ, {"CODEX_ORCH_AGENTS_MD": str(agents)}):
            self.assertTrue(self.controller.validate(self.cluster, self.manifest)["ok"])
            self.assertEqual(self.controller.plan(self.cluster, self.manifest)["eligible_hosts"], {"work": ["a"]})
            initialized = self.initialize()
            self.assertEqual(initialized["hosts"]["a"]["state"], "preflight_failed")
            self.transport.preflight_failures.clear()
            agents.write_text("Fallback: ssh worker@new\n")
            self.tick(60)
            inventory = load_cluster_config(self.run_dir / "cluster.json")
            self.assertEqual((inventory.hosts["a"].ssh_target, inventory.hosts["a"].ssh_port), ("worker@new", 22))
            agents.write_text("Preferred: ssh worker@resume -p2209\n")
            with patch.object(self.controller, "_spawn", return_value=987654):
                self.assertTrue(self.controller.start_detached(self.run_dir, None, None, resume=True)["ok"])
            inventory = load_cluster_config(self.run_dir / "cluster.json")
            self.assertEqual((inventory.hosts["a"].ssh_target, inventory.hosts["a"].ssh_port),
                             ("worker@resume", 2209))
            agents.write_text("Unrelated: ssh worker@other\n")
            with self.assertRaisesRegex(ValidationError, "Preferred"):
                self.controller.validate(self.cluster, self.manifest)

    def test_host_key_diagnostics_reach_plan_overview_ticks_and_preparation(self):
        host_id, target, port = "hangzhou-8ppu", "worker@rebuilt.example.invalid", 2209
        agents = self.root / "AGENTS.md"
        agents.write_text(f"DSW: ssh {target} -p {port}\n")
        raw = "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\nHost key verification failed.\n"
        failed = SshResult(False, 255, "", raw, 0, error=raw.strip())

        def assert_diagnostic(message):
            self.assertTrue(message.startswith(raw), message)
            for phrase in (host_id, f"ssh_target={target}", f"ssh_port={port}", "host key fingerprint",
                           "trusted channel", "known_hosts"):
                self.assertIn(phrase, message)

        hosts = {host_id: self.host(host_id, ssh_target="auto", agents_md_label=["DSW"],
                                   vars={"repo_dir": "/shared/eval"})}
        self.config([self.task("eval")], hosts, preflight={"cmd": "true"},
                    sync={"mode": "auto", "remote_var": "repo_dir", "local_dir": str(self.root)})
        with patch.dict(os.environ, {"CODEX_ORCH_AGENTS_MD": str(agents)}):
            with self.subtest_run("probe", stage="probe"):
                self.controller.probe_fn = probe_host
                with patch.object(self.transport, "run_remote", return_value=failed, create=True):
                    plan = json.loads(self.cli("plan", *self.config_args, "--live-probe"))
                    assert_diagnostic(plan["host_gpu_summary"][host_id]["error"])
                    overview = json.loads(self.cli("overview", "--cluster", self.cluster))
                    assert_diagnostic(overview["hosts"][0]["error"])
                    self.initialize()
                    assert_diagnostic(self.tick()["host_gpu_summary"][host_id]["error"])
            for method in ("sync_directory_tar", "run_preflight"):
                with self.subtest_run(method, stage=method):
                    with patch.object(self.transport, method, return_value=failed) as operation:
                        started = json.loads(self.cli("start", *self.config_args, *self.run_args, "--sync", expected=6))
                    operation.assert_called_once()
                    row = started["host_gpu_summary"][host_id]
                    self.assertEqual(row["state"], "preflight_failed")
                    assert_diagnostic(row["error"])

    def test_selective_sync_preflight_and_shared_storage(self):
        hosts = {
            "a": self.host(vars={"project": "/repo"}, shared_storage_group="shared"),
            "b": self.host("b", vars={"project": "/repo"}, shared_storage_group="shared"),
            "unrelated": self.host("unrelated"),
        }
        self.transport.preflight_failures.add("unrelated")
        self.config([self.task("job", allowed_hosts=["a", "b"])], hosts,
                    preflight={"cmd": "test -d {project}"},
                    sync={"mode": "auto", "remote_var": "project", "local_dir": str(self.root)})
        self.initialize(sync=True)
        self.assertEqual([(kind, host) for kind, host, *_ in self.transport.calls],
                         [("sync", "a"), ("preflight", "a"), ("preflight", "b")])
        with self.subtest_run("no-sync-source"):
            self.config([self.task("job", allowed_hosts=["a"])], hosts, sync={"mode": "auto"})
            self.initialize(sync=True)
            self.assertEqual(self.transport.calls, [])

    def test_sibling_ssh_leases_prevent_false_yield_and_are_pruned(self):
        host = self.host(count=1, external_gpu_policy="yield_gpu", external_grace_ticks=1)
        first = self.run_dir
        self.start_run([self.task("owner", 500)], {"a": host}, run_id="first", tick=False)
        controller_module._write_controller_owner(first, os.getpid(), lock_backed=False)
        attempt = self.tick()["dispatched"][0]
        pgid = attempt["pgid"]
        observed = []

        def probe(transport, config, active, *, managed_pgids=(), sibling_gpu_pgids=None):
            snapshot = transport.probe(config, active)
            gpu = snapshot.gpus[0]
            gpu.memory_used_mb = 4096
            gpu.utilization_pct = 99
            if pgid not in managed_pgids:
                gpu.external_pids = [pgid]
            observed.append((managed_pgids, sibling_gpu_pgids))
            return snapshot

        self.controller.probe_fn = probe
        self.run_dir = self.root / "sibling"
        self.start_run([self.task("waiting")], {"a": host}, run_id="second", tick=False)
        result = self.tick()
        self.assertEqual(observed, [([pgid], {0: [pgid]})])
        self.assertEqual(result["dispatched"], [])
        runtime = self.status()["hosts"]["a"]
        self.assertEqual((runtime["external_gpu_ticks"], runtime["sibling_gpu_ids"]), ({"0": 0}, [0]))
        self.assertFalse(any("yield" in event["kind"] for event in self.events()))
        path = Path(os.environ["PLUGIN_DATA"]) / "dispatch_leases.json"
        registry = json.loads(path.read_text())
        lease = registry["hosts"]["a"][str(first.resolve())]
        self.assertEqual((lease["managed_pgids"], lease["gpu_ids"], lease["controller_pid"]),
                         ([pgid], [0], os.getpid()))
        lease["controller_start"] = "reused-pid"
        path.write_text(json.dumps(registry))
        self.tick()
        self.assertEqual(json.loads(path.read_text())["hosts"], {})

    def test_foreground_tick_keeps_other_task_leases_during_result_pull(self):
        self.start_run([self.task("short", 1, pull_to_local=True), self.task("long", 20)],
                       {"a": self.host(count=2)})
        path = Path(os.environ["PLUGIN_DATA"]) / "dispatch_leases.json"

        def pull(run_dir, _run_id, _action):
            cluster, _, state = controller_module._load_run(run_dir)
            self.controller._summary(run_dir, cluster, state)
            entry = json.loads(path.read_text())["hosts"]["a"][str(run_dir.resolve())]
            self.assertEqual(entry["managed_pgids"], [state.tasks["long"].active_attempt.pgid])
            return {"ok": True}

        with patch.object(self.controller, "_pull_action", side_effect=pull) as transfer:
            self.tick(1)
            transfer.assert_called_once()
        self.assertEqual(json.loads(path.read_text())["hosts"], {})

    def test_submit_isolated_and_idle_queue_accepts_late_tasks(self):
        self.config([self.task("unused")], {"a": self.host(count=1)})
        with patch.object(self.controller, "_spawn", return_value=987654):
            submitted = json.loads(self.cli(
                "submit", "--cluster", self.cluster, "--host", "a", "--cmd", "true",
                "--name", "first", "--keep-alive-s", 3,
            ))
        self.run_dir = Path(submitted["run_dir"])
        self.assertEqual(self.run_dir.parent.name, "runs")
        self.assertRegex(self.run_dir.name, r"^\d{8}-\d{6}-first-[a-f0-9]{4}$")
        self.tick()
        self.tick(1)
        idle_start = self.clock()
        appended = []

        def sleep(duration):
            self.clock.advance(duration)
            if not appended:
                appended.append(self.controller.submit(host_id="a", cmd="true", name="late", run_dir=self.run_dir))

        self.controller.sleeper = sleep
        with patch.object(self.controller, "_spawn") as spawn:
            self.assertEqual(self.controller.run_loop(self.run_dir, poll_interval_s=1), 0)
            spawn.assert_not_called()
        self.assertEqual(self.status()["task_counts"], {"completed": 2})
        self.assertGreaterEqual(self.clock() - idle_start, 4)
        self.assertFalse(self.status()["controller_alive"])
        triage = json.loads(self.cli("triage", "--run", submitted["run_id"], "--task", "late", "--format", "json"))
        self.assertEqual((triage["state"], triage["attempt"]["exit_code"]), ("completed", 0))

    def test_phase_two_snapshots_round_trip_with_strict_v40_records(self):
        self.config([self.task("job", backend_overrides={"envs": {"A": "b"}}, nodes=1)],
                    {"a": self.host(agents_md_label="local", shared_storage_group="cluster")},
                    defaults={"nodes": 1, "backend_overrides": {"image": "train"}}, sync={"mode": "auto"})
        self.initialize()
        self.tick()
        records = {
            "Host": "ssh_target work_root ssh_port ssh_options max_ssh_concurrency accelerator gpu_ids "
                    "external_gpu_policy external_grace_ticks yield_preempt_running min_free_mem_mb "
                    "external_mem_threshold_mb max_gpu_util_pct min_disk_free_gb tags speed_weight mirror_root "
                    "env setup_cmd vars max_concurrent_cpu_tasks ppu_probe_cmd",
            "Task": "id cmd priority est_duration_s gpus requires_tags allowed_hosts excluded_hosts depends_on "
                    "allow_partial_deps host_affinity relay_inputs done_markers pull_to_local pull_excludes "
                    "pull_max_mb retry_policy timeout_s stall_timeout_s env",
            "State": "run_id cluster_path manifest_path created_at tasks hosts host_lost_timeout_s",
            "HostState": "state preflight_ok cordoned cordon_reason draining_for cordoned_gpus gpu_cooldown_until "
                         "external_gpu_ticks external_host_ticks recent_affinity_keys consecutive_probe_failures "
                         "last_ok_at first_probe_failure_at next_probe_at disk_full gpus draining_since",
            "Attempt": "attempt host_id gpu_ids out_dir attempt_dir started_at pgid state finished_at exit_code "
                       "failure_kind last_activity_at last_log_size last_log_mtime cancel_reason",
        }
        strict = {name: make_dataclass(name, fields.split()) for name, fields in records.items()}
        cluster = json.loads((self.run_dir / "cluster.snapshot.json").read_text())
        manifest = json.loads((self.run_dir / "manifest.snapshot.json").read_text())
        state = strict["State"](**json.loads((self.run_dir / "state.json").read_text()))
        self.assertEqual(strict["Host"](**cluster["hosts"]["a"]).ssh_target, "worker@a.example.invalid")
        self.assertEqual(strict["Task"](**manifest["tasks"][0]).id, "job")
        self.assertNotIn("sync", manifest)
        self.assertNotIn("defaults", {key: value for key, value in manifest.items() if value})
        self.assertEqual(strict["HostState"](**state.hosts["a"]).state, "ready")
        self.assertIsNotNone(strict["Attempt"](**state.tasks["job"]["attempts"][0]).pgid)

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
        self.assertFalse((isolated / "dispatch_runs.json").exists())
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

    def _short_eval_matrix(self, *, duration=1):
        hosts = {
            "hangzhou": self.host("hangzhou", count=2, accelerator="ppu", tags=["online-serving"]),
        }
        eligible = ["hangzhou-8ppu", "hangzhou-8ppu-b"]
        defaults = {"gpus": 1, "requires_tags": ["8ppu", "dsw"], "allowed_hosts": eligible}
        variables = {"python": "/env/bin/python", "repo_dir": "/shared/eval"}
        for host_id in eligible:
            hosts[host_id] = self.host(host_id, accelerator="ppu", tags=defaults["requires_tags"], vars=variables)
        tasks = [self.task(f"eval-{index:02}", duration) for index in range(16)]
        self.config(tasks, hosts, defaults=defaults, preflight={
            "cmd": "{python} -B -c 'import torch' && test -d {repo_dir}", "timeout_s": 30,
        })
        return eligible

    def _fail_short_eval_preflight(self, *host_ids):
        run_preflight = self.transport.run_preflight

        def preflight(host, command, *, timeout_s):
            result = run_preflight(host, command, timeout_s=timeout_s)
            if not result.ok:
                stderr = "ModuleNotFoundError: No module named 'torch'"
                return SshResult(False, 1, "", stderr, 0, error=stderr)
            return result

        self.transport.preflight_failures.update(host_ids)
        self.install_patch(patch.object(self.transport, "run_preflight", side_effect=preflight))

    def test_short_eval_matrix_isolates_serving_host_and_drains_on_healthy_host(self):
        healthy, failed = self._short_eval_matrix()
        self._fail_short_eval_preflight(failed)
        with (
            patch.object(self.controller, "_prepare_host", wraps=self.controller._prepare_host) as prepare,
            patch.object(self.controller, "_spawn", return_value=987654),
        ):
            plan = json.loads(self.cli("plan", *self.config_args, "--live-probe"))
            self.assertEqual(set(plan["host_gpu_summary"]), {healthy, failed})
            self.assertEqual(list(plan["eligible_hosts"].values()), [[healthy, failed]] * 16)
            started = json.loads(self.cli("start", *self.config_args, *self.run_args))
            self.assertEqual([row["host_id"] for row in started["dispatched"]], [healthy] * 8)
            self.assertEqual(started["host_gpu_summary"][failed]["state"], "preflight_failed")
            self.assertIn("ModuleNotFoundError", started["host_gpu_summary"][failed]["error"])
            self.assertEqual([row["host_id"] for row in self.tick(2)["dispatched"]], [healthy] * 8)
            done = self.tick(2)
            self.assertTrue(done["terminal"])
            self.assertEqual(done["task_counts"], {"completed": 16})
        self.assertEqual([call.args[1].id for call in prepare.call_args_list], [healthy, failed])
        for kind, host_index, expected in (
            ("probe", 1, {healthy, failed}), ("preflight", 1, {healthy, failed}), ("launch", 2, {healthy}),
        ):
            self.assertEqual({call[host_index] for call in self.transport.calls if call[0] == kind}, expected)

    def test_short_eval_matrix_recovered_host_takes_pending_work(self):
        healthy, recovering = self._short_eval_matrix(duration=90)
        self._fail_short_eval_preflight(recovering)
        with patch.object(self.controller, "_spawn", return_value=987654):
            started = json.loads(self.cli("start", *self.config_args, *self.run_args))
        self.assertEqual([row["host_id"] for row in started["dispatched"]], [healthy] * 8)
        self.assertEqual(started["host_gpu_summary"][recovering]["state"], "preflight_failed")
        self.transport.preflight_failures.remove(recovering)
        self.assertEqual(self.tick(59)["dispatched"], [])
        retried = self.tick(1)
        self.assertEqual(retried["host_gpu_summary"][recovering]["state"], "ready")
        self.assertEqual([row["host_id"] for row in retried["dispatched"]], [recovering] * 8)
        self.assertEqual(self.tick(180)["task_counts"], {"completed": 16})

    def test_short_eval_matrix_fails_closed_when_all_eligible_hosts_fail_preflight(self):
        eligible = self._short_eval_matrix()
        self._fail_short_eval_preflight(*eligible)
        with patch.object(self.controller, "_spawn") as spawn:
            started = json.loads(self.cli("start", *self.config_args, *self.run_args, expected=6))
        self.assertEqual(started["exit_code"], 6)
        self.assertIs(started["ok"], False)
        self.assertIsNone(started["controller_pid"])
        spawn.assert_not_called()
        self.assertEqual(started["dispatched"], [])
        self.assertEqual([(kind, host) for kind, host, *_ in self.transport.calls],
                         [("preflight", host) for host in eligible])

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
            receipt = self.controller.start_detached(self.run_dir, self.cluster, self.manifest, workspace=Path.cwd())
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
