"""Offline configuration, probe, and scheduler tests."""

from __future__ import annotations

import base64
import errno
import json
import os
import shlex
import stat
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

try:
    from ._remote_support import RemoteProbeHarness, SchedulerTestBase, SKILL
    from .test_remote_transport import SimulatedDispatchTestBase
except ImportError:
    from _remote_support import RemoteProbeHarness, SchedulerTestBase, SKILL
    from test_remote_transport import SimulatedDispatchTestBase

from codex_orch.remote.gpu_probe import build_probe_request, parse_probe_response, probe_host
from codex_orch.remote.models import (
    AttemptProbeStatus, ClusterConfig, ConfigError, DispatchManifest, GpuSlotSnapshot,
    HostConfig, HostProbeSnapshot, HostRuntime, TaskAttempt, TaskSpec, ValidationError,
    host_matches_task_static, load_and_merge_additional_tasks, load_cluster_config, load_dispatch_manifest,
)
from codex_orch.remote.scheduler import (
    compute_free_gpus, has_active_tasks, mark_dispatch_launch_failed, mark_dispatch_started,
    mark_dispatch_submitting, mark_task_relaying, plan_dispatches, reconcile_host_probe,
)
from codex_orch.remote.ssh_transport import SshResult, SshTransport
from codex_orch.schema_check import matches_schema, preflight_schema


class ConfigAndSchemaTests(SimulatedDispatchTestBase):
    def test_off_limits_inventory_field_is_a_strict_boolean(self):
        self.config([self.task("unused")], {"a": self.host(off_limits=True)})
        self.assertIs(load_cluster_config(self.cluster).hosts["a"].off_limits, True)
        for value in (0, 1, None, "true"):
            with self.subTest(value=value):
                self.config([self.task("unused")], {"a": self.host(off_limits=value)})
                with self.assertRaises(ValidationError):
                    load_cluster_config(self.cluster)
                with self.assertRaisesRegex(ValidationError, "off_limits must be a boolean"):
                    HostConfig("a", **self.host(off_limits=value))

    def test_schema_and_inventory(self):
        reference = SKILL / "references"
        for name in ("cluster-inventory-schema.json", "dispatch-manifest-schema.json"):
            with self.subTest(name=name):
                schema, error = preflight_schema(reference / name)
                self.assertIsNone(error)
                self.assertIsInstance(schema, dict)
        example = reference / "cluster-inventory-example.json"
        schema, _ = preflight_schema(reference / "cluster-inventory-schema.json")
        self.assertTrue(matches_schema(json.loads(example.read_text()), schema))
        self.assertTrue(load_cluster_config(example).hosts)

    def test_validation_rejects_bad_inputs_before_creating_run(self):
        cases = {
            "cycle": ([self.task("x", depends_on=["y"]), self.task("y", depends_on=["x"])], {}),
            "unknown dependency": ([self.task("x", depends_on=["y"])], {}),
            "duplicate": ([self.task("x"), self.task("x")], {}),
            "placeholder": ([self.task("x", cmd="echo {absent}")], {}),
            "marker traversal": ([self.task("x", done_markers=["../marker"])], {}),
            "proxy command": ([self.task("x")], {"ssh_options": ["ProxyCommand=false"]}),
            "local command": ([self.task("x")], {"ssh_options": ["LocalCommand=false"]}),
            "relative root": ([self.task("x")], {"work_root": "relative"}),
        }
        for case, (tasks, options) in cases.items():
            with self.subTest(case=case):
                self.config(tasks, {"a": self.host(**options)})
                with self.assertRaises(ValidationError):
                    self.initialize()
                self.assertFalse(self.run_dir.exists())
        for args in (("validate", *self.config_args), ("start", *self.config_args, *self.run_args),
                     ("start", "--cluster", self.root / "missing", "--manifest", self.manifest, *self.run_args)):
            with self.subTest(args=args):
                self.assertEqual(json.loads(self.cli(*args, expected=2))["exit_code"], 2)
                self.assertFalse(self.run_dir.exists())

    def test_manifest_inherits_and_overrides_allow_shell_errors(self):
        manifest = DispatchManifest.from_dict({
            "defaults": {"allow_shell_errors": True},
            "tasks": [{"id": "inherited", "cmd": "true"},
                      {"id": "overridden", "cmd": "true", "allow_shell_errors": False}],
        })
        self.assertEqual([task.allow_shell_errors for task in manifest.tasks], [True, False])
        serialized = manifest.to_dict()
        self.assertEqual(DispatchManifest.from_dict(serialized), manifest)
        self.assertFalse(TaskSpec("default", "true").allow_shell_errors)

    def test_resilience_fields_inherit_and_validate_bounds(self):
        manifest = DispatchManifest.from_dict({
            "defaults": {"log_stall_grace_s": 8, "max_drain_wait_s": 5},
            "tasks": [{"id": "a", "cmd": "true"},
                      {"id": "b", "cmd": "true", "log_stall_grace_s": None, "max_drain_wait_s": 1}],
        })
        self.assertEqual([(t.log_stall_grace_s, t.max_drain_wait_s) for t in manifest.tasks], [(8, 5), (None, 1)])
        for key, value in (("yield_max_busy_gpus", 0), ("gpu_cooldown_s", -1), ("max_drain_wait_s", 0),
                           ("backend", "custom"), ("backend_config", [])):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                HostConfig("a", "worker@a", "/work", **{key: value})
        for key in ("log_stall_grace_s", "max_drain_wait_s"):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                TaskSpec("a", "true", **{key: 0})
        self.assertIsNone(HostRuntime.from_dict({"state": "preflight_failed"}).next_preflight_at)
        self.assertEqual(HostRuntime.from_dict({}).preflight_failures, 0)

    def test_additional_tasks_load_and_layer_manifest_defaults(self):
        cluster = ClusterConfig({"a": HostConfig("a", "worker@a", "/work", vars={"workspace": "/work"})})
        source = self.root / "manifest.json"
        source.write_text(json.dumps({
            "version": "1", "run_id": "offline", "tasks": [{"id": "base", "cmd": "true"}],
            "defaults": {"priority": 3, "env": {"BASE": "yes", "LAYER": "base"}},
            "sync": {"local_dir": "/source", "remote_var": "workspace"},
            "preflight": {"cmd": "true"},
        }))
        existing = load_dispatch_manifest(source)
        self.assertEqual(DispatchManifest.from_dict(existing.to_dict()), existing)
        extra = self.root / "additional.json"
        raw_task = {"id": "extra", "cmd": "{workspace} {dep.base.out_dir}", "depends_on": ["base"]}
        for payload, priority, env in (
            ([raw_task], 3, {"BASE": "yes", "LAYER": "base"}),
            ({"version": "1", "defaults": {"priority": 9, "env": {"LAYER": "batch", "BATCH": "yes"}},
              "tasks": [{**raw_task, "env": {"LAYER": "task"}}]}, 9,
             {"BASE": "yes", "LAYER": "task", "BATCH": "yes"}),
        ):
            with self.subTest(payload=payload):
                extra.write_text(json.dumps(payload))
                combined, added = load_and_merge_additional_tasks(existing, extra, cluster)
                self.assertEqual([task.id for task in combined.tasks], ["base", "extra"])
                self.assertIs(combined.tasks[0], existing.tasks[0])
                self.assertEqual((combined.run_id, combined.defaults, combined.sync, combined.preflight),
                                 (existing.run_id, existing.defaults, existing.sync, existing.preflight))
                self.assertEqual(added, [combined.tasks[1]])
                self.assertEqual((added[0].manifest_index, added[0].priority, added[0].env), (1, priority, env))

    def test_additional_tasks_reject_invalid_schema_ids_cycles_and_host_vars(self):
        cluster = ClusterConfig({"a": HostConfig("a", "worker@a", "/work")})
        existing = DispatchManifest((TaskSpec("base", "true"),))
        extra = self.root / "additional.json"
        new_task = {"id": "extra", "cmd": "true"}
        for payload, error in (
            ([], "JSON Schema"), (False, "manifest fragment"), ({}, "JSON Schema"),
            ({"tasks": [new_task], "defaults": {"unknown": 1}}, "JSON Schema"),
            ({"tasks": [new_task], "version": "2"}, "JSON Schema"),
            ([{**new_task, "extra_field": True}], "JSON Schema"),
            ([{**new_task, "id": "base"}], "Duplicate"),
            ([new_task, new_task], "Duplicate"),
            ([{**new_task, "depends_on": ["second"]},
              {**new_task, "id": "second", "depends_on": ["extra"]}], "cycle"),
            ([{**new_task, "cmd": "{missing}"}], "missing on hosts"),
        ):
            with self.subTest(payload=payload):
                extra.write_text(json.dumps(payload))
                with self.assertRaisesRegex(ConfigError, error):
                    load_and_merge_additional_tasks(existing, extra, cluster)
                self.assertEqual([task.id for task in existing.tasks], ["base"])


class RemoteProbeTests(SchedulerTestBase):
    def setUp(self):
        super().setUp()
        self.probe = self.install_patch(RemoteProbeHarness.isolated_namespace())

    def test_probe_request_and_remote_command_only_forward_allowlisted_host_env(self):
        runtime_env = {
            "PATH": "/usr/local/PPU_SDK/CUDA_SDK/bin:/usr/bin",
            "LD_LIBRARY_PATH": "/usr/local/PPU_SDK/CUDA_SDK/lib64:/usr/local/PPU_SDK/lib",
            "PPU_SDK": "/usr/local/PPU_SDK",
        }
        host = self.host(env={**runtime_env, "OPENAI_API_KEY": "secret-key", "HF_TOKEN": "secret-token"})
        request = build_probe_request(host, [])
        self.assertEqual(request["env"], runtime_env)
        transport = Mock(spec=SshTransport)
        transport.run_remote.return_value = SshResult(True, 0, "{}", "", 0.0)
        self.assertTrue(probe_host(transport, host, []).ok)
        args, kwargs = transport.run_remote.call_args
        self.assertEqual(args[0], host)
        self.assertEqual(kwargs, {"timeout_s": 25.0})
        sent_request = json.loads(base64.b64decode(shlex.split(args[1])[-1]))
        self.assertEqual(sent_request, request)
        for secret in ("OPENAI_API_KEY", "HF_TOKEN", "secret-key", "secret-token"):
            self.assertNotIn(secret, json.dumps(sent_request))

    def test_ppu_probe_resolves_nvidia_smi_from_host_env_and_accounts_for_managed_holders(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        smi = bin_dir / "nvidia-smi"
        smi.write_text(r"""#!/bin/sh
[ "$2" = "--format=csv,noheader,nounits" ] || exit 2
case "$1" in
    --query-gpu=index,uuid,memory.total,memory.used,utilization.gpu)
        printf '0, PPU-1, 32768, 4600, 37\n' ;;
    --query-compute-apps=gpu_uuid,pid,used_gpu_memory)
        printf 'PPU-1, 901, 3000\nPPU-1, 902, 1600\n' ;;
    *) exit 2 ;;
esac
""")
        smi.chmod(0o755)
        proc = RemoteProbeHarness.make_proc_fds(self.root, {21: ["/dev/alixpu_ppu0"]})
        host = self.host(accelerator="ppu", env={"PATH": str(bin_dir), "PPU_SDK": str(self.root)})
        attempt = {"task_id": "job", "attempt": 1, "pgid": 20, "attempt_dir": str(self.root),
                   "out_dir": str(self.root), "done_markers": [], "gpu_ids": [0]}
        request = build_probe_request(host, [attempt])
        namespace = self.probe
        holders = namespace["count_managed_gpu_holders"]
        namespace["count_managed_gpu_holders"] = lambda processes, pgids, index: holders(
            processes, pgids, index, proc,
        )
        namespace["parse_processes"] = lambda: {21: 20}
        with patch.dict(os.environ, {"PATH": str(self.root)}, clear=True):
            expected_env = dict(os.environ)
            raw = RemoteProbeHarness.run(request)
            self.assertEqual(dict(os.environ), expected_env)
            with patch.dict(namespace, {"parse_processes": Mock(side_effect=RuntimeError)}), \
                    self.assertRaises(RuntimeError):
                RemoteProbeHarness.run(request)
            self.assertEqual(dict(os.environ), expected_env)
        self.assertNotIn("probe_warning", json.loads(raw))
        snapshot = parse_probe_response(host, raw)
        self.assertTrue(snapshot.ok)
        self.assertEqual(snapshot.gpus, [
            GpuSlotSnapshot(0, memory_total_mb=32768, memory_used_mb=4600, utilization_pct=37,
                            external_pids=[902], external_busy=True),
        ])

    def test_ppu_probe_falls_back_and_honors_custom_command(self):
        namespace = self.probe
        gpu_query = namespace["GPU_QUERY"]
        compute_query = namespace["COMPUTE_QUERY"]
        ppu_query = ["--query-ppu=index,uuid,memory.total,memory.used,utilization.ppu",
                     "--format=csv,noheader,nounits"]
        ppu_compute_query = ["--query-compute-apps=ppu_uuid,pid,used_memory", "--format=csv,noheader,nounits"]
        proc = RemoteProbeHarness.make_proc_fds(self.root, {pid: ["/dev/alixpu_ppu1"] for pid in (41, 42)})
        device_holders = namespace["gpu_device_holders"]
        namespace["gpu_device_holders"] = lambda pids, devices: device_holders(pids, devices, proc)
        custom_output = '[{"index": 2, "memory_used_mb": 34}]'
        custom = f"printf '%s' {shlex.quote(custom_output)}"
        inventory = "1, PPU-2, 32768, 1200, 14"
        apps = "PPU-2, 43, 1200"
        probe_calls = [["nvidia-smi", *gpu_query], ["ppu-smi", *ppu_query]]
        native_calls = [*probe_calls, ["ppu-smi", *ppu_compute_query]]
        legacy_inventory_calls = [*probe_calls, ["ppu-smi", *gpu_query]]
        for command, responses, expected_calls, expected_slot, warning in (
            (None, [None, inventory, apps], native_calls,
             GpuSlotSnapshot(1, 32768, 1200, 14, [41, 43], True), None),
            (None, [None, None, inventory, None, apps],
             [*legacy_inventory_calls, ["ppu-smi", *ppu_compute_query], ["ppu-smi", *compute_query]],
             GpuSlotSnapshot(1, 32768, 1200, 14, [41, 43], True), None),
            (None, [None, "unusable inventory", inventory, ""],
             [*legacy_inventory_calls, ["ppu-smi", *ppu_compute_query]],
             GpuSlotSnapshot(1, 32768, 1200, 14, [41], True), None),
            (None, [None, inventory, ""], native_calls,
             GpuSlotSnapshot(1, 32768, 1200, 14, [41], True), None),
            (None, [None, None, None], legacy_inventory_calls,
             GpuSlotSnapshot(1, external_pids=[41], external_busy=True),
             "PPU probe returned no GPU inventory. Configured GPU indices were used."),
            (custom, [custom_output],
             [["/bin/sh", "-c", custom]], GpuSlotSnapshot(2, memory_used_mb=34), None),
            (custom, [None], [["/bin/sh", "-c", custom]], GpuSlotSnapshot(2),
             "PPU probe returned no GPU inventory. Configured GPU indices were used."),
        ):
            with self.subTest(command=command, responses=responses):
                host = self.host(accelerator="ppu", ppu_probe_cmd=command, gpu_ids=(expected_slot.index,))
                namespace["parse_processes"] = lambda: {41: 41, 42: 20, 43: 43}
                namespace["capture"] = Mock(side_effect=responses)
                request = {**build_probe_request(host, []), "managed_pgids": [20]}
                raw = RemoteProbeHarness.run(request)
                self.assertEqual([call.args[0] for call in namespace["capture"].call_args_list], expected_calls)
                self.assertEqual(json.loads(raw).get("probe_warning"), warning)
                self.assertEqual(parse_probe_response(host, raw).gpus, [expected_slot])

    def test_pid_namespace_probe_accounts_for_managed_device_holders(self):
        host = self.host()
        namespace = self.probe
        proc = RemoteProbeHarness.make_proc_fds(self.root, {
            21: ["/dev/nvidia0", "/dev/nvidia0", "/dev/nvidiactl"], 33: ["/dev/nvidia0"] * 2,
        })
        holders = namespace["count_managed_gpu_holders"]
        self.assertEqual(holders({21: 20, 33: 30, 34: 20}, {20}, 0, proc), 1)
        self.assertEqual(holders({21: 20}, {20}, 1, proc), 0)
        self.assertEqual(holders({21: 20}, {20}, 0, self.root / "missing"), 0)
        namespace["count_managed_gpu_holders"] = lambda processes, pgids, index: holders(
            processes, pgids, index, proc,
        )
        namespace["parse_processes"] = lambda: {21: 20, 33: 30}
        namespace["kill0_pgid"] = lambda pgid: False
        attempt = {"task_id": "job", "attempt": 1, "pgid": 20, "attempt_dir": str(self.root),
                   "out_dir": str(self.root), "done_markers": []}
        for lease, pgid, rows, pids, busy in (
            ([0], 20, "GPU-1, 901, 2000", [], False),
            ([0], 20, "GPU-1, 901, 2000\nGPU-1, 902, 2000", [902], True),
            ([0], 20, "GPU-1, 901, 2000\nGPU-1, [Not Supported], 2000", [], True),
            ([0], 20, "GPU-1, 21, 2000\nGPU-1, 33, 2000", [33], False),
            ([0], 20, "GPU-1, 21, 2000\nGPU-1, 901, 2000", [901], True),
            ([0], 20, "GPU-1, [Not Supported], 0", [], False),
            (None, 20, "GPU-1, 901, 2000", [901], True),
            ([0], 40, "GPU-1, 901, 2000", [901], True),
        ):
            with self.subTest(lease=lease, pgid=pgid, rows=rows):
                namespace["capture"] = lambda args: (
                    "0, GPU-1, 24000, 4000, 0" if args[1].startswith("--query-gpu") else rows
                )
                entry = {**attempt, "pgid": pgid}
                if lease is not None:
                    entry["gpu_ids"] = lease
                request = build_probe_request(host, [entry])
                self.assertEqual(request["attempts"][0]["gpu_ids"], lease or [])
                snapshot = parse_probe_response(host, RemoteProbeHarness.run(request))
                self.assertTrue(snapshot.ok)
                self.assertEqual(snapshot.gpus[0].external_pids, pids)
                self.assertIs(snapshot.gpus[0].external_busy, busy)

    def test_disconnected_mount_probe_blocks_scheduler_until_recovery(self):
        namespace = self.probe
        host = self.host(accelerator="cpu", mirror_root=str(self.root / "mirror"), min_disk_free_gb=5)
        request = build_probe_request(host, [])
        self.assertEqual(request["mirror_root"], host.mirror_root)
        namespace["parse_processes"] = lambda: {}
        remote_os = Mock()
        namespace["os"] = remote_os
        remote_os.stat.return_value.st_mode = stat.S_IFDIR
        available = Mock(f_bavail=10, f_frsize=1024 ** 3)
        for broken, code, operation in (
            (host.work_root, errno.ENOTCONN, "stat"),
            (host.work_root, errno.ESTALE, "statvfs"),
            (host.mirror_root, errno.ENOTCONN, "stat"),
        ):
            with self.subTest(broken=broken, errno=code, operation=operation):
                remote_os.reset_mock(side_effect=True)
                remote_os.statvfs.return_value = available
                failing = getattr(remote_os, operation)
                healthy = failing.return_value

                def check(candidate):
                    if str(candidate) == broken:
                        raise OSError(code, "mount unavailable")
                    return healthy

                failing.side_effect = check
                payload = namespace["probe"](request)
                self.assertEqual([call.args[0] for call in remote_os.stat.call_args_list],
                                 [Path(host.work_root), Path(host.mirror_root)])
                self.assertEqual(payload["disk_free_gb"], None if broken == host.work_root else 10)
                error = f"{errno.errorcode[code]}: {broken}"
                snapshot = parse_probe_response(host, json.dumps(payload))
                self.assertTrue(snapshot.ok)
                self.assertEqual(snapshot.mount_error, error)
                self.assertFalse(parse_probe_response(host, json.dumps({**payload, "mount_error": 5})).ok)

                cluster, _, specs, state = self.runtime([host], [TaskSpec("job", "true", gpus=0)])
                _, _, events = reconcile_host_probe(state, cluster, specs, snapshot, 1)
                self.assertEqual([event.kind for event in events], ["host_mount_error"])
                runtime = state.hosts[host.id]
                self.assertEqual((runtime.state, runtime.mount_error), ("mount_error", error))
                self.assertEqual(HostRuntime.from_dict(runtime.to_dict()).mount_error, error)
                self.assertIsNone(HostRuntime.from_dict({"state": "ready"}).mount_error)
                self.assertEqual(plan_dispatches(state, cluster, specs, state.run_id, 1)[0], [])
                self.assertEqual(reconcile_host_probe(state, cluster, specs, snapshot, 2)[2], [])
                changed = replace(snapshot, mount_error=error + " changed")
                self.assertEqual(reconcile_host_probe(state, cluster, specs, changed, 3)[2][0].kind,
                                 "host_mount_error")

                failing.side_effect = None
                recovered = parse_probe_response(host, json.dumps(namespace["probe"](request)))
                self.assertIsNone(recovered.mount_error)
                for disk_free, cordoned, expected in ((0, False, "disk_full"),
                                                      (10, True, "cordoned"),
                                                      (10, False, "ready")):
                    reconcile_host_probe(state, cluster, specs, snapshot, 4)
                    runtime.cordoned = cordoned
                    reconcile_host_probe(state, cluster, specs, replace(recovered, disk_free_gb=disk_free), 5)
                    self.assertEqual(runtime.state, expected)
                    self.assertIsNone(runtime.mount_error)
                    assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 5)
                    self.assertEqual(bool(assignments), expected == "ready")

    def test_probe_log_metadata_validation_and_legacy_defaults(self):
        host = self.host()
        namespace = self.probe
        attempt = {"pgid": None, "attempt": 1, "attempt_dir": str(self.root), "out_dir": str(self.root),
                   "done_markers": []}
        status = namespace["probe_attempt"](attempt, set())
        self.assertIsNone(status["log_size"])
        self.assertIsNone(status["log_mtime"])
        log = self.root / "task.log"
        log.write_bytes(b"progress")
        os.utime(log, (10.1234, 10.1234))
        status = namespace["probe_attempt"](attempt, set())
        snapshot = parse_probe_response(host, json.dumps({"attempts": {"job": status}}))
        self.assertTrue(snapshot.ok)
        self.assertEqual((snapshot.attempts["job"].log_size, snapshot.attempts["job"].log_mtime), (8, 10.123))
        self.assertEqual(snapshot.attempts["job"].log_tail, "progress")
        for name, value in (("log_size", True), ("log_size", -1), ("log_size", 1.0),
                            ("log_mtime", False), ("log_mtime", -1), ("log_mtime", float("inf"))):
            with self.subTest(name=name, value=value):
                self.assertFalse(parse_probe_response(host, json.dumps({"attempts": {"job": {name: value}}})).ok)
        for value in (None, "job", [1]):
            self.assertFalse(parse_probe_response(host, json.dumps({"existing_done_tasks": value})).ok)
        legacy = parse_probe_response(host, '{"attempts":{"job":{}}}')
        self.assertEqual(legacy.to_dict()["existing_done_tasks"], [])
        self.assertIsNone(legacy.attempts["job"].to_dict()["log_size"])
        self.assertIsNone(legacy.attempts["job"].to_dict()["log_mtime"])
        self.assertEqual(HostProbeSnapshot.from_dict({"host_id": "a", "ok": True}).existing_done_tasks, [])
        self.assertIsNone(HostRuntime.from_dict({}).to_dict()["draining_since"])
        old_attempt = TaskAttempt.from_dict({
            "attempt": 1, "host_id": "a", "gpu_ids": [], "out_dir": "/out",
            "attempt_dir": "/attempt", "started_at": 0,
        })
        for name in ("last_activity_at", "last_log_size", "last_log_mtime", "cancel_reason"):
            self.assertIsNone(old_attempt.to_dict()[name])


class SchedulerCoreTests(SchedulerTestBase):
    def test_off_limits_host_is_ineligible_after_runtime_uncordon(self):
        host = self.host(off_limits=True, external_gpu_policy="yield_host", gpu_ids=(0,))
        cluster, _, specs, state = self.runtime([host], [TaskSpec("work", "true")])
        runtime = state.hosts[host.id]
        runtime.cordoned = True
        runtime.cordon_reason = "external_yield"
        reconcile_host_probe(state, cluster, specs, HostProbeSnapshot(host.id, True, gpus=[{"index": 0}]), 100)
        self.assertFalse(runtime.cordoned)
        assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 100)
        self.assertEqual(assignments, [])
        override = replace(specs["work"], allow_off_limits=True)
        assignments, _ = plan_dispatches(state, cluster, {"work": override}, state.run_id, 100)
        self.assertEqual([assignment.host_id for assignment in assignments], [host.id])

    def test_batch_multi_pod_capacity_and_virtual_job_limit(self):
        batch = HostConfig("batch", work_root="/batch", backend="batch_cli", gpu_ids=(0, 1),
                           backend_config={"max_pods_per_job": 4, "max_concurrent_jobs": 2})
        ssh = HostConfig("ssh", "worker@ssh", "/ssh", gpu_ids=tuple(range(16)))
        tasks = [TaskSpec(name, "true", nodes=nodes, gpus=gpus) for name, nodes, gpus in
                 (("large", 4, 16), ("other-large", 4, 16), ("small", 1, 0))]
        self.assertTrue(host_matches_task_static(batch, tasks[0])[0])
        self.assertFalse(host_matches_task_static(ssh, tasks[0])[0])
        self.assertFalse(host_matches_task_static(batch, TaskSpec("too-many", "true", nodes=5))[0])
        cluster, manifest, specs, state = self.runtime([batch], tasks)
        slots = [GpuSlotSnapshot(index, utilization_pct=None) for index in range(2)]
        snapshot = HostProbeSnapshot("batch", True, gpus=slots, cluster_capacity={"free_pods": 5})
        reconcile_host_probe(state, cluster, specs, snapshot, 0)
        assignments, _ = plan_dispatches(state, cluster, manifest, 0)
        self.assertEqual([(item.task_id, item.gpu_ids) for item in assignments],
                         [("large", [0]), ("small", [1])])

    def test_batch_unknown_utilization_uses_log_stall_grace(self):
        batch = HostConfig("batch", work_root="/batch", backend="batch_cli")
        task = TaskSpec("work", "true", stall_timeout_s=5, log_stall_grace_s=30)
        cluster, manifest, specs, state = self.runtime([batch], [task])
        slot = GpuSlotSnapshot(0, utilization_pct=None)
        reconcile_host_probe(state, cluster, specs, HostProbeSnapshot("batch", True, gpus=[slot]), 0)
        assignments, _ = plan_dispatches(state, cluster, manifest, 0)
        mark_dispatch_started(state, assignments[0], 0, external_job_id="job/work")
        snapshot = HostProbeSnapshot("batch", True, gpus=[slot],
                                     attempts={"work": AttemptProbeStatus(pgid_alive=True, job_state="running")})
        self.assertEqual(reconcile_host_probe(state, cluster, specs, snapshot, 29)[0], [])
        preempts, _, events = reconcile_host_probe(state, cluster, specs, snapshot, 30)
        self.assertEqual([action.reason for action in preempts], ["stall_timeout"])
        self.assertTrue(any(event.kind == "task_stall_timeout" for event in events))
    def test_busy_without_pid_triggers_external_policies_on_leased_gpu(self):
        for policy in ("skip_gpu", "yield_host", "preempt_gpu"):
            with self.subTest(policy=policy):
                host = self.host(external_gpu_policy=policy, external_grace_ticks=1, yield_preempt_running=True)
                cluster, _, specs, state = self.runtime([host], [TaskSpec("job", "true")])
                state.hosts["a"].gpus = [GpuSlotSnapshot(0)]
                assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 0)
                mark_dispatch_started(state, assignments[0], 0, pgid=20)
                observation = HostProbeSnapshot("a", True, gpus=[GpuSlotSnapshot(0, external_busy=True)])
                preempts, _, events = reconcile_host_probe(state, cluster, specs, observation, 1)
                self.assertEqual(state.hosts["a"].external_gpu_ticks, {"0": 1})
                if policy == "skip_gpu":
                    self.assertEqual([event.kind for event in events], ["external_collision"])
                    self.assertEqual(preempts, [])
                else:
                    self.assertEqual([action.reason for action in preempts], ["preempted_external"])
                if policy == "yield_host":
                    self.assertEqual(state.hosts["a"].state, "cordoned")
                    self.assertEqual(state.hosts["a"].cordon_reason, "external_yield")
                    reconcile_host_probe(state, cluster, specs, HostProbeSnapshot("a", True), 2)
                    self.assertEqual(state.hosts["a"].state, "ready")

    def test_ignore_gpu_policy_preserves_known_memory_headroom(self):
        host = self.host(external_gpu_policy="ignore", min_free_mem_mb=2048)
        runtime = HostRuntime(gpus=[
            GpuSlotSnapshot(0, 4096, 3000),
            GpuSlotSnapshot(1, 4096, 2048, 100, [999], True),
            GpuSlotSnapshot(2),
        ])
        self.assertEqual(compute_free_gpus(host, runtime, set(), 0), [1, 2])

    def test_marker_precheck_completes_on_observed_host_and_unlocks_dependencies(self):
        hosts = [self.host(), self.host("b", mirror_root=str(self.root / "mirror"))]
        cluster, _, specs, state = self.runtime(hosts, [
            TaskSpec("upstream", "true", done_markers=("nested/result", "summary"), pull_max_mb=32),
            TaskSpec("downstream", "true", depends_on=("upstream",), done_markers=("done",)),
            TaskSpec("no_markers", "true"),
        ])
        probe = RemoteProbeHarness()
        _, _, events = reconcile_host_probe(state, cluster, specs, HostProbeSnapshot("a", True), 1)
        self.assertEqual(events, [])
        out_dir = Path(hosts[1].work_root) / "offline" / "outputs" / "upstream"
        (out_dir / "nested").mkdir(parents=True)
        (out_dir / "nested" / "result").touch()
        marker_checks = [
            {"task_id": "upstream", "out_dir": str(out_dir), "done_markers": ["nested/result", "summary"]},
            {"task_id": "no_markers", "out_dir": str(out_dir), "done_markers": []},
        ]
        cpu_host = self.host("b", accelerator="cpu", mirror_root=hosts[1].mirror_root)
        snapshot = probe_host(probe, cpu_host, [], marker_checks=marker_checks)
        self.assertTrue(snapshot.ok)
        self.assertEqual(snapshot.existing_done_tasks, [])
        (out_dir / "summary").touch()
        snapshot = probe_host(probe, cpu_host, [], marker_checks=marker_checks)
        self.assertEqual(snapshot.existing_done_tasks, ["upstream"])
        snapshot.existing_done_tasks[:0] = ["downstream", "unknown", "no_markers", "upstream"]
        _, pulls, events = reconcile_host_probe(state, cluster, specs, snapshot, 2)
        self.assertEqual([(event.kind, event.task_id) for event in events],
                         [("task_completed", "upstream"), ("task_ready", "downstream"),
                          ("task_completed", "downstream")])
        self.assertEqual(events[0].details, {"attempt": 0, "skipped_existing": True, "prechecked": True})
        self.assertEqual(state.tasks["upstream"].attempts, [])
        self.assertEqual(state.tasks["upstream"].completed_host, "b")
        self.assertEqual(state.tasks["upstream"].completed_out_dir, str(out_dir))
        self.assertEqual(state.tasks["downstream"].state, "completed")
        self.assertEqual(state.tasks["no_markers"].state, "ready")
        self.assertEqual([pull.task_id for pull in pulls], ["upstream", "downstream"])
        self.assertEqual((pulls[0].attempt, pulls[0].host_id, pulls[0].mirror_root, pulls[0].pull_max_mb),
                         (0, "b", hosts[1].mirror_root, 32))
        self.assertEqual(pulls[0].pull_excludes, list(specs["upstream"].pull_excludes))
        self.assertEqual(reconcile_host_probe(state, cluster, specs, snapshot, 3), ([], [], []))

    def test_non_retryable_failure_reasons_are_precise_with_zero_retry_budget(self):
        for exit_code, log, reason in (
            (42, "configuration denied", "non_retryable_exit_code"),
            (1, "configuration denied", "non_retryable_log_pattern"),
            (1, "ordinary error", "nonzero_or_missing_exit_code"),
        ):
            with self.subTest(exit_code=exit_code, log=log):
                task = TaskSpec("job", "true", gpus=0, retry_policy={
                    "max_retries": 0, "non_retryable_exit_codes": [42],
                    "non_retryable_log_patterns": ["configuration .*"],
                })
                cluster, _, specs, state = self.runtime([self.host(accelerator="cpu")], [task])
                assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 0)
                mark_dispatch_started(state, assignments[0], 0)
                snapshot = HostProbeSnapshot("a", True, attempts={
                    "job": AttemptProbeStatus(done_payload={"exit_code": exit_code}, log_tail=log),
                })
                _, _, events = reconcile_host_probe(state, cluster, specs, snapshot, 1)
                self.assertEqual(events[0].kind, "task_failed")
                self.assertEqual(events[0].details["reason"], reason)
                self.assertEqual(events[0].details.get("non_retryable", False), reason.startswith("non_retryable"))

    def gang_runtime(self, size, *, gang_hosts=None):
        cluster, _, specs, state = self.runtime([self.host(), self.host("b", speed_weight=3)], [
            TaskSpec("short", "true", est_duration_s=10),
            TaskSpec("long", "true", est_duration_s=40),
            TaskSpec("gang", "true", gpus=size, allowed_hosts=gang_hosts),
            TaskSpec("single", "true"),
        ])
        for host_rt in state.hosts.values():
            host_rt.gpus = [GpuSlotSnapshot(index) for index in range(size)]
        for task_id, host_id in (("short", "a"), ("long", "b")):
            state.tasks[task_id].state = "running"
            state.tasks[task_id].attempts.append(TaskAttempt(1, host_id, [0], "/out", "/attempt", 0))
        return cluster, specs, state

    def test_yield_gpu_and_yield_host_threshold_keep_healthy_gpus_available(self):
        for policy, threshold, occupied, expected_state in (
            ("yield_gpu", None, [0, 1], "ready"),
            ("yield_host", 2, [0], "ready"),
            ("yield_host", 2, [0, 2], "cordoned"),
        ):
            with self.subTest(policy=policy, occupied=occupied):
                host = self.host(external_gpu_policy=policy, yield_max_busy_gpus=threshold,
                                 external_grace_ticks=1, yield_preempt_running=True)
                cluster, _, specs, state = self.runtime([host], [
                    TaskSpec("collision", "true"), TaskSpec("healthy", "true"), TaskSpec("waiting", "true"),
                ])
                for task_id, gpu_ids in (("collision", [0]), ("healthy", [3])):
                    state.tasks[task_id].state = "running"
                    state.tasks[task_id].attempts.append(TaskAttempt(1, "a", gpu_ids, "/out", "/attempt", 0))
                gpus = [GpuSlotSnapshot(i, external_pids=[99] if i in occupied else []) for i in range(4)]
                kills, _, events = reconcile_host_probe(state, cluster, specs, HostProbeSnapshot("a", True, gpus=gpus), 1)
                self.assertEqual(state.hosts["a"].state, expected_state)
                if expected_state == "ready":
                    self.assertEqual([kill.task_id for kill in kills], ["collision"])
                    self.assertEqual(state.tasks["healthy"].state, "running")
                    self.assertEqual(state.tasks["collision"].state, "ready")
                    self.assertIn("external_gpu_yielded", [event.kind for event in events])
                    assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 1)
                    self.assertEqual(assignments[0].gpu_ids, [next(i for i in range(3) if i not in occupied)])
                else:
                    self.assertEqual({kill.task_id for kill in kills}, {"collision", "healthy"})
                    self.assertEqual(plan_dispatches(state, cluster, specs, state.run_id, 1)[0], [])
                    reconcile_host_probe(state, cluster, specs, HostProbeSnapshot("a", True, gpus=[
                        GpuSlotSnapshot(0, external_pids=[99]), GpuSlotSnapshot(1),
                    ]), 2)
                    self.assertEqual(state.hosts["a"].state, "ready")

    def test_drain_timeout_allows_backfill_and_unknown_estimates_rank_by_load(self):
        hosts = [self.host("a", speed_weight=10, max_drain_wait_s=9),
                 self.host("b", max_drain_wait_s=9)]
        cluster, _, specs, state = self.runtime(hosts, [
            TaskSpec("first", "true"), TaskSpec("second", "true"), TaskSpec("third", "true"),
            TaskSpec("gang", "true", gpus=4, max_drain_wait_s=3),
            TaskSpec("backfill", "true", allowed_hosts=["b"]),
        ])
        for host in hosts:
            state.hosts[host.id].gpus = [GpuSlotSnapshot(i) for i in range(4)]
        for task_id, host_id, gpu_ids in (("first", "a", [0]), ("second", "a", [1]), ("third", "b", [0, 1])):
            state.tasks[task_id].state = "running"
            state.tasks[task_id].attempts.append(TaskAttempt(1, host_id, gpu_ids, "/out", "/attempt", 0))
        assignments, events = plan_dispatches(state, cluster, specs, state.run_id, 1)
        self.assertEqual(assignments, [])
        self.assertEqual([(event.kind, event.host_id) for event in events], [("host_draining", "b")])
        self.assertEqual(state.hosts["b"].draining_since, 1)
        self.assertEqual(plan_dispatches(state, cluster, specs, state.run_id, 3)[0], [])
        assignments, events = plan_dispatches(state, cluster, specs, state.run_id, 4)
        self.assertEqual([(a.task_id, a.host_id, a.gpu_ids) for a in assignments], [("backfill", "b", [2])])
        self.assertIn(("drain_timeout", "b"), [(event.kind, event.host_id) for event in events])
        self.assertIsNone(state.hosts["b"].draining_since)

    def test_gpu_spin_watchdog_uses_log_silence_and_optional_override(self):
        for utilization, grace, deadline, reason in (
            (4, None, 5, "log_and_gpu_idle"),
            (100, None, 10, "gpu_spin_no_log"),
            (100, 7, 7, "gpu_spin_no_log"),
        ):
            with self.subTest(utilization=utilization, grace=grace):
                task = TaskSpec("job", "true", stall_timeout_s=5, log_stall_grace_s=grace)
                cluster, _, specs, state = self.runtime([self.host()], [task])
                state.tasks["job"].state = "running"
                state.tasks["job"].attempts.append(TaskAttempt(1, "a", [0], "/out", "/attempt", 0, pgid=42))
                snapshot = HostProbeSnapshot(
                    "a", True, gpus=[GpuSlotSnapshot(0, utilization_pct=utilization)],
                    attempts={"job": AttemptProbeStatus(True, log_size=0)},
                )
                self.assertEqual(reconcile_host_probe(state, cluster, specs, snapshot, deadline - 1)[0], [])
                kills, _, events = reconcile_host_probe(state, cluster, specs, snapshot, deadline)
                self.assertEqual([kill.reason for kill in kills], ["stall_timeout"])
                self.assertEqual(events[0].details["stall_reason"], reason)

    def test_gang_reserves_fastest_drain_and_dispatches_when_ready(self):
        for size in (4, 8):
            with self.subTest(size=size):
                cluster, specs, state = self.gang_runtime(size)
                assignments, events = plan_dispatches(state, cluster, specs, state.run_id, 2)
                self.assertEqual([(a.task_id, a.host_id) for a in assignments], [("single", "b")])
                self.assertEqual(state.hosts["a"].draining_for, "gang")
                self.assertEqual(state.hosts["a"].draining_since, 2)
                self.assertIsNone(state.hosts["b"].draining_for)
                self.assertEqual(events[0].kind, "host_draining")
                self.assertEqual(events[0].details, {"task_id": "gang", "gpus_needed": size, "est_drain_s": 8})
                mark_dispatch_started(state, assignments[0], 2)
                assignments, events = plan_dispatches(state, cluster, specs, state.run_id, 3)
                self.assertEqual((assignments, events), ([], []))
                state.tasks["short"].state = "completed"
                assignments, events = plan_dispatches(state, cluster, specs, state.run_id, 4)
                self.assertEqual([(a.task_id, a.host_id, a.gpu_ids) for a in assignments],
                                 [("gang", "a", list(range(size)))])
                self.assertEqual([(event.kind, event.host_id) for event in events], [("host_drain_released", "a")])
                self.assertIsNone(state.hosts["a"].draining_for)
                self.assertIsNone(state.hosts["a"].draining_since)
                state.hosts["b"].draining_for = "gang"
                state.hosts["b"].draining_since = 3
                mark_dispatch_started(state, assignments[0], 4)
                self.assertIsNone(state.hosts["b"].draining_for)
                self.assertIsNone(state.hosts["b"].draining_since)
        with self.subTest(first_free="b"):
            cluster, specs, state = self.gang_runtime(4)
            plan_dispatches(state, cluster, specs, state.run_id, 2)
            state.tasks["long"].state = "completed"
            assignments, events = plan_dispatches(state, cluster, specs, state.run_id, 3)
            self.assertEqual([(a.task_id, a.host_id) for a in assignments], [("gang", "b"), ("single", "a")])
            self.assertEqual([(event.kind, event.host_id) for event in events], [("host_drain_released", "a")])

    def test_gang_releases_invalid_reservations(self):
        for cause in ("external", "cancelled", "backoff", "cordoned", "disk_full", "preflight", "cooldown"):
            with self.subTest(cause=cause):
                cluster, specs, state = self.gang_runtime(4, gang_hosts=("a",))
                plan_dispatches(state, cluster, specs, state.run_id, 2)
                host_rt = state.hosts["a"]
                self.assertEqual(host_rt.draining_for, "gang")
                if cause == "external":
                    host_rt.gpus[0].external_busy = True
                elif cause == "cancelled":
                    state.tasks["gang"].state = "cancelled"
                elif cause == "backoff":
                    state.tasks["gang"].next_eligible_at = 100
                elif cause == "cordoned":
                    host_rt.cordoned = True
                elif cause == "disk_full":
                    host_rt.disk_full = True
                elif cause == "preflight":
                    host_rt.preflight_ok = False
                else:
                    host_rt.gpu_cooldown_until["0"] = 100
                _, events = plan_dispatches(state, cluster, specs, state.run_id, 3)
                self.assertEqual([(event.kind, event.host_id) for event in events], [("host_drain_released", "a")])
                self.assertIsNone(host_rt.draining_for)
                self.assertIsNone(host_rt.draining_since)

    def test_gang_drain_ties_use_affinity_speed_then_host_id(self):
        for recent_key, speed, expected in (("group", 3, "a"), (None, 3, "b"), (None, 1, "a")):
            with self.subTest(recent_key=recent_key, speed=speed):
                hosts = [self.host(), self.host("b", speed_weight=speed)]
                cluster, manifest, _, state = self.runtime(hosts, [
                    TaskSpec("first", "true", est_duration_s=10),
                    TaskSpec("second", "true", est_duration_s=10),
                    TaskSpec("gang", "true", gpus=4, host_affinity="prefer_key:group"),
                ])
                for task_id, host_id in (("first", "a"), ("second", "b")):
                    state.hosts[host_id].gpus = [GpuSlotSnapshot(index) for index in range(4)]
                    state.tasks[task_id].state = "running"
                    state.tasks[task_id].attempts.append(TaskAttempt(1, host_id, [0], "/out", "/attempt", 0))
                if recent_key is not None:
                    state.hosts["a"].recent_affinity_keys.append(recent_key)
                assignments, events = plan_dispatches(state, cluster, manifest, 2)
                self.assertEqual(assignments, [])
                self.assertEqual([(event.kind, event.host_id) for event in events], [("host_draining", expected)])

    def test_watchdog_tracks_progress_and_classifies_stall_after_done_payload(self):
        task = TaskSpec("job", "true", stall_timeout_s=10, retry_policy={
            "max_retries": 0, "non_retryable_log_patterns": ["configuration denied"],
        })
        cluster, _, specs, state = self.runtime([self.host()], [task])
        state.hosts["a"].gpus = [GpuSlotSnapshot(0)]
        assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 0)
        mark_dispatch_started(state, assignments[0], 0, pgid=20)
        attempt = state.tasks["job"].active_attempt

        def observe(now, size, mtime, util=0, payload=None):
            return reconcile_host_probe(state, cluster, specs, HostProbeSnapshot(
                "a", True, gpus=[GpuSlotSnapshot(0, utilization_pct=util)],
                attempts={"job": AttemptProbeStatus(True, payload, log_tail="configuration denied",
                                                    log_size=size, log_mtime=mtime)},
            ), now)

        for now, size, mtime, util, activity in (
            (5, 0, 0, 0, 0), (11, 5, 1, 0, 11), (22, 5, 1, 5, 22),
            (33, 5, 2, 0, 33), (42, 5, 2, 0, 33),
        ):
            with self.subTest(now=now):
                self.assertEqual(observe(now, size, mtime, util), ([], [], []))
                self.assertEqual(attempt.last_activity_at, activity)
        preempts, _, events = observe(43, 5, 2)
        self.assertEqual([(action.reason, action.pgid) for action in preempts], [("stall_timeout", 20)])
        self.assertEqual(attempt.state, "cancelling")
        self.assertEqual(attempt.cancel_reason, "stall_timeout")
        self.assertEqual(events[0].kind, "task_stall_timeout")
        self.assertEqual(events[0].details, {
            "attempt": 1, "stall_timeout_s": 10, "idle_s": 10, "stall_reason": "log_and_gpu_idle",
        })
        self.assertEqual(observe(45, None, None), ([], [], []))
        _, _, events = observe(46, 5, 2, payload={"exit_code": 0})
        self.assertEqual(events[0].kind, "task_failed")
        self.assertEqual(events[0].details["reason"], "stall_timeout")
        self.assertEqual(attempt.failure_kind, "task_error")

    def test_wall_timeout_takes_precedence_and_validates_both_timeout_fields(self):
        for name in ("timeout_s", "stall_timeout_s"):
            for invalid in (True, 0, -1, 1.0, "1"):
                with self.subTest(name=name, invalid=invalid), self.assertRaises(ConfigError):
                    TaskSpec("job", "true", **{name: invalid})
        task = TaskSpec("job", "true", gpus=0, timeout_s=5, stall_timeout_s=4)
        cluster, _, specs, state = self.runtime([self.host(accelerator="cpu")], [task])
        assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 0)
        mark_dispatch_started(state, assignments[0], 0, pgid=20)
        snapshot = HostProbeSnapshot("a", True, attempts={"job": AttemptProbeStatus(True)})
        preempts, _, events = reconcile_host_probe(state, cluster, specs, snapshot, 6)
        self.assertEqual([action.reason for action in preempts], ["timeout"])
        self.assertEqual(events[0].kind, "task_timeout")
        self.assertEqual(state.tasks["job"].active_attempt.cancel_reason, "timeout")
        snapshot.attempts["job"].pgid_alive = False
        _, _, events = reconcile_host_probe(state, cluster, specs, snapshot, 7)
        self.assertEqual(events[0].details["reason"], "timeout")

    def test_submitting_reserves_cpu_and_reuses_the_attempt_on_launch_failure(self):
        cluster, _, specs, state = self.runtime(
            [self.host(accelerator="cpu", max_concurrent_cpu_tasks=1)],
            [TaskSpec(name, "true", gpus=0) for name in ("job", "next")],
        )
        assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 0)
        assignment = assignments[0]
        mark_task_relaying(state, assignment, 0)
        event = mark_dispatch_submitting(state, assignment, 0, submission_key="run:job:a1")
        runtime = state.tasks[assignment.task_id]
        self.assertEqual(event.kind, "task_submitting")
        self.assertTrue(has_active_tasks(state))
        self.assertIsNone(runtime.active_attempt)
        self.assertIs(runtime.leased_attempt, runtime.submitting_attempt)
        self.assertEqual(plan_dispatches(state, cluster, specs, state.run_id, 1)[0], [])
        attempt = runtime.submitting_attempt
        mark_dispatch_launch_failed(state, assignment, specs[assignment.task_id], 2)
        self.assertEqual(runtime.attempts, [attempt])
        self.assertEqual(attempt.state, "failed")


if __name__ == "__main__":
    unittest.main()
