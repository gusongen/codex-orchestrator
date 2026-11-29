"""Offline integration coverage for the remote scheduler and controller."""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import io
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "codex-orchestrator"
SCRIPTS = SKILL / "scripts"
SHIM = SCRIPTS / "remote_dispatch.sh"
sys.path.insert(0, str(SCRIPTS))

from codex_orch.remote.backends import BatchCliBackendStub, ExecutionBackend, SshHostBackend, backend_for_host
from codex_orch.remote import controller as controller_module
from codex_orch.remote.controller import RemoteController, main, resolve_cluster_path
from codex_orch.remote.ssh_transport import RelayError, _RELAY_REMOTE, compute_file_sha256
from codex_orch.remote.gpu_probe import REMOTE_PROBE_SCRIPT, build_probe_request, parse_probe_response, probe_host
from codex_orch.remote.models import (
    AttemptProbeStatus, ClusterConfig, ConfigError, DispatchManifest, GpuSlotSnapshot, HostConfig,
    HostProbeSnapshot, HostRuntime, RelayInput, TaskAttempt, TaskSpec, ValidationError,
    load_and_merge_additional_tasks, load_cluster_config, load_dispatch_manifest, render_task_command,
)
from codex_orch.remote.scheduler import (
    advance_dag_states, compute_free_gpus, has_active_tasks, init_run_state, is_terminal,
    mark_dispatch_launch_failed, mark_dispatch_started, mark_dispatch_submitting,
    mark_relay_failed, mark_task_relaying, needs_cross_host_relay,
    plan_dispatches, reconcile_host_probe, task_counts,
)
from codex_orch.remote.ssh_transport import ControlSocketManager, SshResult, SshTransport, safe_extract_tar_bytes
from codex_orch.schema_check import matches_schema, preflight_schema


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds=1):
        self.now += seconds


class FakeClusterTransport:
    """Simulate independent GPU leases and attempt observations at logical times."""

    def __init__(self, clock):
        self.clock = clock
        self.attempts = {}
        self.unreachable = set()
        self.external = {}
        self.disk = {}
        self.failures = {}
        self.preflight_failures = set()
        self.sync_failures = set()
        self.existing = set()
        self.calls = []
        self.next_pgid = 2000

    def probe(self, host, attempts):
        self.calls.append(("probe", host.id, attempts))
        if host.id in self.unreachable:
            return HostProbeSnapshot(host.id, False)
        gpus = [
            GpuSlotSnapshot(index, 24000, used, external_pids=pids)
            for index in host.gpu_ids or ()
            for used, pids in [self.external.get((host.id, index), (0, []))]
        ]
        statuses = {}
        for attempt in attempts:
            key = (attempt["task_id"], attempt["attempt"])
            running = self.attempts[key]
            done = self.clock() >= running["ends"]
            failure = self.failures.get(key)
            payload, log = None, ""
            if done:
                if failure == "ecc":
                    payload, log = {"exit_code": 1}, "CUDA uncorrectable ECC"
                elif failure == "nonfinite":
                    payload, log = {"exit_code": 1}, "non-finite"
                elif failure != "vanished":
                    payload = {"exit_code": 0, "skipped_existing": key[0] in self.existing}
            statuses[key[0]] = AttemptProbeStatus(
                not done and not running["killed"], payload,
                payload is not None and not payload.get("skipped_existing", False), log, key[1],
            )
        return HostProbeSnapshot(host.id, True, self.disk.get(host.id, 100), gpus, statuses)

    def launch_detached(self, host, *, task, run_id, out_dir, attempt_dir, gpu_ids, rendered_cmd,
                        submission_key=None):
        key = (task.id, int(attempt_dir.rsplit("-", 1)[1]))
        if key in self.attempts:
            raise AssertionError(f"Duplicate launch: {key}")
        for prior in self.attempts.values():
            if (prior["host"] == host.id and not prior["killed"] and prior["ends"] > self.clock()
                    and set(gpu_ids) & set(prior["gpus"])):
                raise AssertionError(f"Duplicate lease on {host.id}: {gpu_ids}")
        self.next_pgid += 1
        duration = 0 if task.id in self.existing else task.est_duration_s * (1 if host.id == "a" else 2)
        self.attempts[key] = dict(host=host.id, gpus=list(gpu_ids), start=self.clock(),
                                  ends=self.clock() + duration, pgid=self.next_pgid, killed=False)
        self.calls.append(("launch", task.id, host.id, list(gpu_ids), rendered_cmd))
        return True, self.next_pgid, None

    def kill_pgid(self, host, pgid):
        self.calls.append(("kill", host.id, pgid))
        running = next(row for row in self.attempts.values() if row["pgid"] == pgid)
        running["killed"] = True
        return self.result()

    @staticmethod
    def result(ok=True):
        return SshResult(ok, 0 if ok else 1, "", "", 0, error=None if ok else "Bearer abcdef123456")

    def run_preflight(self, host, rendered_cmd, *, timeout_s):
        self.calls.append(("preflight", host.id, rendered_cmd, timeout_s))
        return self.result(host.id not in self.preflight_failures)

    def sync_directory_tar(self, host, **kwargs):
        self.calls.append(("sync", host.id, kwargs))
        return self.result(host.id not in self.sync_failures)

    def mirror_remote_outputs(self, host, **kwargs):
        self.calls.append(("mirror", host.id, kwargs))
        return self.result()

    def pull_outputs_tar(self, host, **kwargs):
        self.calls.append(("pull", host.id, kwargs))
        return self.result()

    def close_all(self, hosts):
        self.calls.append(("close", sorted(host.id for host in hosts)))


class DispatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.run_dir = self.root / "run"
        self.cluster = self.root / "cluster.json"
        self.manifest = self.root / "manifest.json"
        self.clock = Clock()
        self.transport = FakeClusterTransport(self.clock)
        env = patch.dict(os.environ, {"PLUGIN_DATA": str(self.root / "codex-orchestrator"),
                                     "CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "0"})
        env.start()
        os.environ.pop("CODEX_ORCH_PLUGIN_DATA", None)
        self.addCleanup(env.stop)
        self.controller = RemoteController(
            transport=self.transport, clock=self.clock, sleeper=self.clock.advance,
            probe_fn=lambda transport, host, active: transport.probe(host, active),
        )

    @staticmethod
    def host(host_id="a", count=8, **options):
        return {"ssh_target": f"worker@{host_id}.example.invalid", "work_root": "/remote/work",
                "speed_weight": 2.0 if host_id == "a" else 1.0,
                "gpu_ids": list(range(count)), **options}

    @staticmethod
    def task(task_id, duration=1, **options):
        return {"id": task_id, "cmd": "true", "est_duration_s": duration, **options}

    def config(self, tasks, hosts=None, **manifest):
        self.cluster.write_text(json.dumps({"version": "1", "hosts": hosts if hosts is not None
                                            else {"a": self.host(), "b": self.host("b")}}))
        self.manifest.write_text(json.dumps({"version": "1", "run_id": "offline", "tasks": tasks, **manifest}))

    def initialize(self):
        return self.controller.initialize_run(self.run_dir, self.cluster, self.manifest)

    def tick(self, advance=0, **kwargs):
        self.clock.advance(advance)
        return self.controller.run_tick(self.run_dir, **kwargs)

    def status(self):
        return self.controller.status(self.run_dir)

    def shim(self, *args, expected=0):
        result = subprocess.run([str(SHIM), *map(str, args)], capture_output=True, text=True,
                                check=False, timeout=4)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def events(self):
        return [json.loads(line) for line in (self.run_dir / "events.jsonl").read_text().splitlines()]

    def test_batch_backend_without_adapter_fails_preflight_cleanly(self):
        self.config([self.task("job")], {"batch": {
            "work_root": "/batch", "backend": "batch_cli", "backend_config": {"queue": "training"},
        }})
        host = load_cluster_config(self.cluster).hosts["batch"]
        backend = backend_for_host(host, self.transport)
        self.assertIsInstance(backend, BatchCliBackendStub)
        self.assertIsInstance(backend, ExecutionBackend)
        self.assertEqual(backend.preflight("").exit_code, 6)
        self.assertFalse(backend.probe([]).ok)
        with self.assertRaises(ValidationError):
            BatchCliBackendStub(HostConfig("a", "worker@a", "/work"))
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
        self.assertEqual(json.loads(self.shim("validate", "--cluster", self.cluster, "--manifest",
                                             self.manifest, expected=2))["exit_code"], 2)

    def batch_host(self, **options):
        adapter = self.root / "mock adapter.py"
        adapter.write_text(r"""
import json
import os
import sys
from pathlib import Path

root, action = Path(sys.argv[1]), sys.argv[2]
request = json.load(sys.stdin)
assert request['action'] == action and request['protocol_version'] == '1'
assert request['config'] == {'opaque': ['配置', {'setting': False}]}
assert os.environ['MOCK_ADAPTER_ENV'] == 'enabled'
with (root / 'adapter-calls.jsonl').open('a') as output:
    output.write(json.dumps(request) + '\n')
controls = json.loads((root / 'adapter-controls.json').read_text())
response = {'ok': True}
if controls.get('mode') == 'malformed':
    print('Bearer secret12345')
    sys.exit(0)
if controls.get('mode') == 'nonzero':
    print('Bearer secret12345', file=sys.stderr)
    sys.exit(17)
if controls.get('mode') == 'error':
    response = {'ok': False, 'error': 'Bearer secret12345'}
elif action == 'preflight' and controls.get('offline'):
    response = {'ok': False, 'error': 'storage unavailable'}
elif action == 'probe':
    response.update(disk_free_gb=500, attempts={}, existing_done_tasks=[])
    for attempt in request['active_attempts']:
        task = attempt['task_id']
        assert attempt['external_job_id'] == 'job/' + task and attempt['pgid'] is None
        assert isinstance(attempt['done_markers'], list)
        state = controls.get(task, 'pending')
        response['attempts'][task] = dict(
            job_state=state, attempt=attempt['attempt'],
            log_tail='iteration 1\n' if state == 'running' else '',
        )
elif action == 'submit':
    response['job_id'] = 'job/' + request['task_id']
elif action == 'lookup':
    if controls.get('lookup_exit'):
        sys.exit(controls['lookup_exit'])
    if 'lookup_found' in controls:
        response['found'] = controls['lookup_found']
        if response['found'] is True:
            response['job_id'] = 'job/' + request['task_id']
elif action == 'pull':
    dest = Path(request['local_dest_dir'])
    assert dest.is_dir()
    (dest / 'metric.txt').write_text(controls.get('artifact', 'original'))
elif action == 'relay_pull':
    if controls.get('unsupported'):
        response = {'ok': False, 'unsupported': True}
    else:
        Path(request['local_cache_path']).write_text('batch artifact')
elif action == 'relay_push':
    (root / 'staged.txt').write_text(Path(request['local_cache_path']).read_text())
print(json.dumps(response))
""")
        self.batch_controls()
        return {
            "backend": "batch_cli", "work_root": "/batch",
            "backend_config": {
                "adapter_argv": [sys.executable, "-B", str(adapter), str(self.root)],
                "env": {"MOCK_ADAPTER_ENV": "enabled"}, "max_concurrent_jobs": 2,
                "config": {"opaque": ["配置", {"setting": False}]},
            },
            **options,
        }

    def batch_controls(self, **controls):
        (self.root / "adapter-controls.json").write_text(json.dumps(controls))

    def adapter_calls(self, action):
        return [entry for line in (self.root / "adapter-calls.jsonl").read_text().splitlines()
                if (entry := json.loads(line))["action"] == action]

    def test_batch_lifecycle_and_immutable_receipts(self):
        self.config([self.task("job", stall_timeout_s=5, done_markers=["done"], pull_to_local=True)],
                    {"batch": self.batch_host(mirror_root="/mirror", vars={"project": "/source"})},
                    sync={"local_dir": str(self.root), "remote_var": "project"})
        args = ("--cluster", self.cluster, "--manifest", self.manifest)
        self.assertTrue(json.loads(self.shim("validate", *args))["ok"])
        plan = json.loads(self.shim("plan", *args, "--live-probe"))
        self.assertEqual([gpu["index"] for gpu in plan["host_gpu_summary"]["batch"]["gpus"]], [0, 1])
        with patch.object(self.controller, "_spawn", return_value=987654):
            started = self.controller.start_detached(self.run_dir, self.cluster, self.manifest, sync=True)
        self.assertEqual(started["dispatched"][0]["external_job_id"], "job/job")
        self.assertEqual(self.adapter_calls("sync")[0]["remote_dir"], "/source")
        self.assertEqual(self.adapter_calls("preflight")[0]["rendered_cmd"], "")
        self.assertTrue(any(call["marker_checks"] for call in self.adapter_calls("probe")))
        self.assertEqual(next(event for event in self.events() if event["kind"] == "task_started")
                         ["details"]["external_job_id"], "job/job")
        for _ in range(2):
            self.tick(30)
            self.assertEqual(self.status()["tasks"]["job"]["attempts"][-1]["job_state"], "queued")
        self.assertEqual(self.status()["tasks"]["job"]["state"], "running")
        self.batch_controls(job="running")
        self.tick(30)
        self.assertEqual(self.controller.logs(self.run_dir, "job")["log_tail"], "iteration 1\n")
        self.batch_controls(job="succeeded")
        self.tick(1)
        self.assertTrue(self.status()["terminal"])
        self.assertEqual(self.adapter_calls("mirror")[0]["remote_mirror_dir"], "/mirror/offline/job")
        receipt = self.controller.receipt(self.run_dir, "job", artifacts=["metric.txt"])
        self.assertEqual(receipt["version"], 2)
        manifests = self.run_dir / "transfer-manifests"
        original = next(manifests.glob("*.json"))
        body = original.read_bytes()
        self.assertEqual(hashlib.sha256(body).hexdigest(), original.stem)
        generation = json.loads(body)["generation"]
        saved_file = self.run_dir / "transfers" / generation / "files" / "metric.txt"
        self.batch_controls(job="succeeded", artifact="updated")
        pulled = self.controller.pull(self.run_dir, task_id="job")
        self.assertTrue(pulled["ok"])
        self.assertEqual(original.read_bytes(), body)
        self.assertEqual(saved_file.read_text(), "original")
        self.assertEqual((self.run_dir / "results/job/metric.txt").read_text(), "updated")
        self.assertEqual(len(list(manifests.glob("*.json"))), 2)
        current, legacy = [json.loads((self.run_dir / name).read_text())
                           for name in ("state.v4.4.json", "state.json")]
        attempt = current["tasks"]["job"]["attempts"][0]
        self.assertEqual((attempt["external_job_id"], attempt["job_state"]), ("job/job", "succeeded"))
        stripped = {"external_job_id", "job_state", "last_log_line", "last_log_change_at",
                    "submission_key", "cancel_requested_at", "last_kill_at", "kill_attempts"}
        self.assertEqual(set(attempt) - set(legacy["tasks"]["job"]["attempts"][0]), stripped)
        self.assertEqual(set(current["hosts"]["batch"]) - set(legacy["hosts"]["batch"]),
                         {"mount_error", "next_preflight_at", "preflight_failures", "preflight_error"})

    def test_batch_recovers_persisted_submission_before_probing(self):
        self.config([self.task("job")], {"batch": self.batch_host()})
        self.initialize()
        original = BatchCliBackendStub.launch

        def crash_after_submit(backend, **kwargs):
            with (self.run_dir / "state.lock").open("r+b") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            summary = self.status()
            self.assertEqual(summary["tasks"]["job"]["state"], "submitting")
            self.assertEqual(summary["host_gpu_summary"]["batch"]["leased_gpu_ids"], [0])
            self.assertTrue(original(backend, **kwargs)[0])
            raise SystemExit

        with patch.object(BatchCliBackendStub, "launch", new=crash_after_submit), self.assertRaises(SystemExit):
            self.tick()
        self.assertEqual(self.adapter_calls("submit")[0]["submission_key"], "offline:job:a1")
        self.assertEqual(self.adapter_calls("submit")[0]["attempt"], 1)
        self.batch_controls(lookup_found=True, job="succeeded")
        self.assertTrue(self.tick()["terminal"])
        self.assertEqual(self.adapter_calls("lookup")[0]["submission_key"], "offline:job:a1")
        self.assertEqual(self.adapter_calls("probe")[-1]["active_attempts"][0]["external_job_id"], "job/job")
        attempts = self.status()["tasks"]["job"]["attempts"]
        self.assertEqual([(row["attempt"], row["state"]) for row in attempts], [(1, "completed")])
        self.assertEqual(len(self.adapter_calls("submit")), 1)

    def test_ambiguous_submission_retains_lease_until_lookup_recovers(self):
        self.config([self.task("first", 100), self.task("second")], {"a": self.host(count=1)})
        self.initialize()
        original = self.transport.launch_detached
        pgids = []

        def launch(*args, **kwargs):
            ok, pgid, _ = original(*args, **kwargs)
            self.assertTrue(ok)
            pgids.append(pgid)
            return False, None, "SSH connection dropped"

        result = {"ok": False, "error": "unreachable"}
        with patch.object(self.transport, "lookup_submission", create=True, return_value=result) as lookup, \
                patch.object(self.transport, "launch_detached", side_effect=launch) as mocked_launch:
            self.assertEqual(self.tick()["task_counts"], {"ready": 1, "submitting": 1})
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(self.tick(1)["dispatched"], [])
            self.assertEqual(lookup.call_count, 2)
            self.assertEqual([row[2] for row in self.transport.calls if row[0] == "probe"], [[], []])
            self.transport.unreachable.add("a")
            with patch.object(self.controller, "_spawn", return_value=987654) as spawn:
                resumed = self.controller.start_detached(self.run_dir, None, None, resume=True)
                self.assertTrue(resumed["ok"])
                spawn.assert_called_once()
            self.transport.unreachable.clear()
            result.update(ok=True, found=True, pgid=pgids[0])
            self.assertEqual(self.tick(1)["task_counts"], {"ready": 1, "running": 1})
            mocked_launch.assert_called_once()
        self.assertEqual(self.status()["tasks"]["first"]["attempts"][0]["pgid"], pgids[0])

    def test_immediate_lookup_recovers_timed_out_launch_without_a_second_attempt(self):
        self.config([self.task("job", 100)], {"a": self.host()})
        self.initialize()
        original = self.transport.launch_detached
        response = {"ok": True, "found": True}

        def launch(*args, **kwargs):
            response["pgid"] = original(*args, **kwargs)[1]
            return False, None, "SSH launch timed out"

        with patch.object(self.transport, "launch_detached", side_effect=launch) as submit, \
                patch.object(self.transport, "lookup_submission", create=True, return_value=response) as lookup:
            self.assertEqual(self.tick()["dispatched"][0]["pgid"], response["pgid"])
            submit.assert_called_once()
            lookup.assert_called_once()
        self.assertEqual(len(self.status()["tasks"]["job"]["attempts"]), 1)

    def test_batch_submission_lookup_unsupported_missing_and_host_lost(self):
        cases = [
            ({}, 0, "launch_interrupted_unverified"),
            ({"lookup_exit": 2}, 0, "launch_interrupted_unverified"),
            ({"lookup_found": 1}, 0, "launch_interrupted_unverified"),
            ({"lookup_found": False}, 0, "launch_interrupted_not_found"),
            ({"lookup_exit": 17}, 601, "host_lost"),
        ]
        for index, (controls, elapsed, reason) in enumerate(cases):
            with self.subTest(controls=controls):
                self.run_dir = self.root / f"run-{index}"
                self.config([self.task("job", retry_policy={
                    "max_infra_retries": 0 if controls.get("lookup_found") is False else 2,
                    "retry_on_host_lost": False,
                })], {"batch": self.batch_host()})
                self.initialize()
                self.batch_controls(**controls)
                with patch.object(BatchCliBackendStub, "launch", side_effect=SystemExit), \
                        self.assertRaises(SystemExit):
                    self.tick()
                if elapsed:
                    self.assertEqual(self.tick(1)["task_counts"], {"submitting": 1})
                self.assertTrue(self.tick(elapsed)["terminal"])
                changes = self.events()
                self.assertEqual(next(event for event in changes if event["kind"] == "task_failed")
                                 ["details"]["reason"], reason)
                self.assertEqual(any(event["kind"] == "task_submit_reconcile_unsupported" for event in changes),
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
        self.assertEqual(self.adapter_calls("mirror")[0]["excludes"], ["*.tmp"])
        self.assertEqual(self.adapter_calls("relay_pull")[0]["timeout_s"], 75)
        self.assertEqual(self.adapter_calls("relay_push")[0]["timeout_s"], 300.0)
        self.assertEqual(self.adapter_calls("relay_push")[-1]["remote_dst_path"], "/inputs/data")

    def test_batch_cancel_and_stop_use_external_job_id(self):
        self.config([self.task("one"), self.task("two")], {"batch": self.batch_host()})
        self.initialize()
        self.assertEqual(len(self.tick()["dispatched"]), 2)
        self.assertTrue(self.controller.cancel(self.run_dir, task_id="one")["ok"])
        stopped = self.controller.stop(self.run_dir, kill_remote=True)
        self.assertTrue(stopped["ok"])
        self.assertEqual(stopped["cancelled_tasks"], ["two"])
        self.assertEqual([call["job_id"] for call in self.adapter_calls("cancel")], ["job/one", "job/two"])
        self.assertEqual(self.transport.calls, [])

    def test_batch_and_ssh_dag_relay_in_both_directions_after_auto_resume(self):
        self.config([self.task("source", allowed_hosts=["a"])],
                    {"a": self.host(count=1), "batch": self.batch_host()})
        self.initialize()
        self.tick()
        self.tick(2)
        self.assertTrue(self.status()["terminal"])
        additional = self.root / "additional.json"
        additional.write_text(json.dumps([
            self.task("batch_job", allowed_hosts=["batch"], depends_on=["source"], relay_inputs=[
                {"from_task": "source", "rel_path": "data.txt", "target_rel_path": "input.txt"},
            ]),
            self.task("final", allowed_hosts=["a"], depends_on=["batch_job"], relay_inputs=[
                {"from_task": "batch_job", "rel_path": "data.txt", "target_rel_path": "input.txt"},
            ]),
        ]))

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
            self.assertTrue(self.adapter_calls("relay_push")[0]["stage_dst_path"].endswith("/input.txt"))
            self.batch_controls(batch_job="succeeded")
            self.assertEqual(self.tick(2)["dispatched"][0]["task_id"], "final")
            uploader.assert_called_once()
            stage.assert_called_once()
            self.assertTrue(self.adapter_calls("relay_pull")[0]["remote_src_path"].endswith("/data.txt"))
            self.tick(2)
        self.assertTrue(self.status()["terminal"])

    def test_batch_preflight_backoff_recovers(self):
        self.config([self.task("job")], {"batch": self.batch_host()})
        self.batch_controls(offline=True)
        self.initialize()
        self.tick(59)
        self.assertEqual(len(self.adapter_calls("preflight")), 1)
        self.tick(1)
        host = self.status()["hosts"]["batch"]
        self.assertEqual((host["preflight_failures"], host["next_preflight_at"]), (2, self.clock() + 180))
        self.batch_controls()
        self.tick(179)
        self.assertEqual(len(self.adapter_calls("preflight")), 2)
        self.assertEqual(self.tick(1)["dispatched"][0]["external_job_id"], "job/job")
        self.assertEqual(self.status()["hosts"]["batch"]["preflight_failures"], 0)

    def test_batch_adapter_errors_redaction_and_argv_expansion(self):
        config = self.batch_host()
        argv = config["backend_config"]["adapter_argv"]
        argv[2] = "~/mock adapter.py"
        argv[3] = "~/"
        self.config([self.task("job")], {"batch": config})
        backend = backend_for_host(load_cluster_config(self.cluster).hosts["batch"], None)
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertTrue(backend.preflight("").ok)
            for mode, exit_code, message in (
                ("malformed", 6, "invalid JSON"), ("nonzero", 17, "[REDACTED]"),
                ("error", 6, "[REDACTED]"),
            ):
                with self.subTest(mode=mode):
                    self.batch_controls(mode=mode)
                    result = backend.preflight("")
                    self.assertFalse(result.ok)
                    self.assertEqual(result.exit_code, exit_code)
                    self.assertIn(message, result.error)
                    self.assertNotIn("secret12345", result.error + result.stderr + result.stdout)
            self.batch_controls(unsupported=True)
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

    def test_controller_resumes_legacy_state_files_in_order(self):
        self.config([self.task("job", 20, allowed_hosts=["a"])])
        self.initialize()
        self.tick()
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
        self.tick()
        self.assertEqual(self.status()["tasks"]["job"]["attempts"][0]["last_log_line"], "")
        current.unlink()
        self.tick()
        self.assertEqual(self.status()["tasks"]["job"]["attempts"][0]["last_log_line"], "v4.2 log")
        current.unlink()
        previous.unlink()
        self.tick()
        self.assertEqual(self.status()["tasks"]["job"]["attempts"][0]["last_log_line"], "v4.1 log")
        current.unlink()
        intermediate.unlink()
        self.tick(20)
        self.assertTrue(self.status()["terminal"])
        self.assertTrue(current.is_file())

    def test_ssh_backend_delegates_protocol_operations(self):
        host = HostConfig("a", "worker@a", "/work")
        transport = Mock(spec=SshTransport)
        probe = Mock()
        backend = backend_for_host(host, transport, probe_fn=probe)
        self.assertIsInstance(backend, SshHostBackend)
        self.assertIsInstance(backend, ExecutionBackend)
        self.assertEqual(backend.kind, "ssh_host")
        self.assertIs(backend.preflight("true"), transport.run_preflight.return_value)
        transport.run_preflight.assert_called_once_with(host, "true", timeout_s=120.0)
        self.assertIs(backend.probe([], marker_checks=[]), probe.return_value)
        probe.assert_called_once_with(transport, host, [], marker_checks=[])
        backend.sync(local_dir=self.root, remote_dir="/src")
        transport.sync_directory_tar.assert_called_once_with(host, local_dir=self.root, remote_dir="/src")
        backend.launch(task="job")
        transport.launch_detached.assert_called_once_with(host, task="job")
        backend.kill(42)
        transport.kill_pgid.assert_called_once_with(host, 42)
        backend.pull(remote_out_dir="/out", local_dest_dir=self.root)
        transport.pull_outputs_tar.assert_called_once_with(host, remote_out_dir="/out", local_dest_dir=self.root)
        backend.close()
        transport.close_host.assert_called_once_with(host)

    def test_preflight_backoff_and_sync_recovery(self):
        self.config([self.task("job")], {"a": self.host(vars={"src": "/remote/source"})},
                    sync={"local_dir": ".", "remote_var": "src"}, preflight={"cmd": "true"})
        self.transport.sync_failures.add("a")
        self.controller.initialize_run(self.run_dir, self.cluster, self.manifest, sync=True)
        for failures, delay in enumerate((60, 180, 600), 1):
            host = self.status()["hosts"]["a"]
            self.assertEqual((host["state"], host["preflight_failures"]), ("preflight_failed", failures))
            self.assertEqual(host["next_preflight_at"], self.clock() + delay)
            self.tick(delay - 1)
            self.assertEqual(len([call for call in self.transport.calls if call[0] == "sync"]), failures)
            if delay == 600:
                self.transport.sync_failures.clear()
            self.tick(1)
        host = self.status()["hosts"]["a"]
        self.assertEqual((host["state"], host["preflight_ok"], host["preflight_failures"],
                          host["next_preflight_at"]), ("ready", True, 0, None))
        self.assertEqual([call[0] for call in self.transport.calls].count("preflight"), 1)
        self.assertIn("host_preflight_recovered", [event["kind"] for event in self.events()])

    def test_preflight_immediate_retry_on_uncordon_and_resume(self):
        for operation in ("uncordon", "resume"):
            with self.subTest(operation=operation):
                self.run_dir = self.root / operation
                self.transport.attempts.clear()
                self.config([self.task("job")], {"a": self.host()}, preflight={"cmd": "true"})
                self.transport.preflight_failures.add("a")
                self.initialize()
                self.transport.preflight_failures.clear()
                if operation == "uncordon":
                    self.controller.cordon(self.run_dir, host_id="a")
                    result = self.controller.uncordon(self.run_dir, host_id="a")
                else:
                    with patch.object(self.controller, "_spawn", return_value=os.getpid()):
                        result = self.controller.start_detached(self.run_dir, None, None, resume=True)
                self.assertTrue(result["ok"])
                self.assertEqual(self.status()["hosts"]["a"]["state"], "ready")
                self.assertIn("host_preflight_recovered", [event["kind"] for event in self.events()])

    def test_gpu_cooldown_after_ecc_expires_at_deadline(self):
        self.config([self.task("bad"), self.task("waiting")], {"a": self.host(count=1, gpu_cooldown_s=10)})
        self.transport.failures["bad", 1] = "ecc"
        self.initialize()
        self.assertEqual(self.tick()["dispatched"][0]["task_id"], "bad")
        self.assertEqual(self.tick(1)["dispatched"], [])
        self.assertEqual(self.status()["hosts"]["a"]["gpu_cooldown_until"], {"0": self.clock() + 10})
        self.assertIn("gpu_cooldown_started", [event["kind"] for event in self.events()])
        self.assertEqual(self.tick(9)["dispatched"], [])
        self.assertEqual(self.tick(1)["dispatched"][0]["gpu_ids"], [0])

    def test_logs_persist_and_cli_is_local(self):
        self.config([self.task("job", 20)], {"a": self.host(count=1)})
        self.initialize()
        self.tick()
        content = "first\n  " + "x" * 130 + "  \n\n"

        def probe(transport, host, active):
            snapshot = transport.probe(host, active)
            snapshot.attempts["job"].log_tail = content
            return snapshot

        self.controller.probe_fn = probe
        self.tick(3)
        path = self.run_dir / "logs" / "job.tail.log"
        self.assertEqual(path.read_text(), content)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        calls = list(self.transport.calls)
        self.assertEqual(self.controller.logs(self.run_dir, "job", lines=2)["log_tail"],
                         "  " + "x" * 130 + "  \n\n")
        self.assertEqual(self.shim("logs", "--run-dir", self.run_dir, "--task", "job"), content)
        data = json.loads(self.shim("logs", "--run-dir", self.run_dir, "--task", "job", "--lines", 1,
                                    "--format", "json"))
        self.assertEqual(data["log_tail"], "\n")
        self.assertEqual(self.transport.calls, calls)
        self.assertEqual(self.status()["tasks"]["job"]["attempts"][-1]["last_log_line"], "x" * 120)
        table = self.shim("status", "--run-dir", self.run_dir, "--format", "table")
        self.assertIn("ELAPSED", table)
        self.assertIn("LAST_LOG", table)
        self.assertIn("x" * 120, table)

    def test_wait_change_terminal_timeout_and_controller_stopped(self):
        self.config([self.task("short"), self.task("long", 10)], {"a": self.host(count=2)})
        self.initialize()
        self.tick()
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
        self.assertEqual(json.loads(self.shim("wait", "--run-dir", self.run_dir, "--until", "terminal",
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
        result = json.loads(self.shim("host-set", "--run-dir", self.run_dir, "--host", "a",
                                      "--ssh-target", "worker@newer"))
        self.assertEqual(result["ssh_port"], 2200)
        self.assertTrue((self.run_dir / "cluster.json").exists())
        self.assertEqual([event["kind"] for event in self.events()].count("host_updated"), 2)

    def test_add_tasks_warns_and_auto_resumes_when_controller_is_stopped(self):
        self.config([self.task("job")], {"a": self.host()})
        self.initialize()
        tasks = self.root / "additional.json"
        tasks.write_text(json.dumps({"tasks": [self.task("one")]}))
        result = self.controller.add_tasks(self.run_dir, tasks)
        self.assertIn("start --resume", result["hint"])
        tasks.write_text(json.dumps({"tasks": [self.task("two")]}))
        (self.run_dir / "stop.flag").write_text("stop")
        with patch("codex_orch.remote.controller.RemoteController", return_value=self.controller), \
                patch.object(self.controller, "_spawn", return_value=os.getpid()) as spawn, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["add-tasks", "--run-dir", str(self.run_dir), "--tasks", str(tasks),
                                   "--auto-resume"]), 0)
        spawn.assert_called_once_with(self.run_dir, 20.0, False)
        result = json.loads(stdout.getvalue())
        self.assertTrue(result["controller_alive"])
        self.assertEqual(result["added_tasks"], ["two"])
        self.assertFalse((self.run_dir / "stop.flag").exists())

    def test_add_tasks_auto_resume_reuses_controller_settings(self):
        self.config([self.task("job")], {"a": self.host()})
        with patch.object(self.controller, "_spawn", return_value=os.getpid()):
            self.controller.start_detached(self.run_dir, self.cluster, self.manifest,
                                           poll_interval_s=2.5, caffeinate=True)
        self.assertEqual(json.loads((self.run_dir / "controller.json").read_text()),
                         {"poll_interval_s": 2.5, "caffeinate": True})
        (self.run_dir / "controller.pid").unlink()
        stop_flag = self.run_dir / "stop.flag"
        stop_flag.write_text("stop")
        tasks = self.root / "additional.json"
        tasks.write_text(json.dumps({"tasks": [self.task("two")]}))

        def restart(*args):
            self.assertFalse(stop_flag.exists())
            return os.getpid()

        with patch("codex_orch.remote.controller.RemoteController", return_value=self.controller), \
                patch.object(self.controller, "_spawn", side_effect=restart) as spawn, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["add-tasks", "--run-dir", str(self.run_dir), "--tasks", str(tasks),
                                   "--auto-resume"]), 0)
        spawn.assert_called_once_with(self.run_dir, 2.5, True)
        self.assertTrue(json.loads(stdout.getvalue())["controller_alive"])

    def test_transfer_manifest_and_receipt_bytes_survive_later_pulls(self):
        self.config([self.task("job")], {"a": self.host()})
        self.initialize()
        self.tick()
        self.tick(1)
        receipt = self.controller.receipt(self.run_dir, "job")
        self.assertEqual(receipt, {
            "version": 2, "dispatch_id": "offline", "run_dir": str(self.run_dir.resolve()),
            "remote_task": "job", "attempt": 1, "completed_host": "a",
            "remote_out_dir": "/remote/work/offline/outputs/job", "done_markers": [],
            "completion": "observed_attempt", "artifacts": [],
        })
        self.assertEqual(json.loads(self.shim("receipt", "--run-dir", self.run_dir, "--task", "job")), receipt)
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
            pinned = json.loads(self.shim("receipt", "--run-dir", self.run_dir, "--task", "job",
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
        self.config([self.task("job")], {"a": self.host()})
        self.initialize()
        self.tick()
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

    def test_marker_receipt_uses_zero_after_failed_attempt(self):
        self.config([self.task("job", done_markers=["done"], retry_policy={"backoff_s": 0})],
                    {"a": self.host(count=1)})
        self.transport.failures["job", 1] = "ecc"
        self.initialize()
        self.tick()

        def probe(transport, host, active, *, marker_checks):
            snapshot = transport.probe(host, active)
            snapshot.existing_done_tasks = [check["task_id"] for check in marker_checks]
            return snapshot

        self.controller.probe_fn = probe
        self.assertEqual(self.tick(1)["dispatched"], [])
        self.assertEqual(self.status()["tasks"]["job"]["attempts"][-1]["state"], "failed")
        self.assertEqual(self.tick()["dispatched"], [])
        receipt = self.controller.receipt(self.run_dir, "job")
        self.assertEqual((receipt["attempt"], receipt["completion"]), (0, "observed_marker"))
        self.assertEqual(self.controller.pull(self.run_dir, task_id="job")["pulled"][0]["attempt"], 0)

    def test_stop_cancels_only_confirmed_kills_and_blocks_dependents(self):
        self.config([self.task("job", 100), self.task("child", depends_on=["job"])])
        self.initialize()
        self.tick()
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
        event = next(row for row in map(json.loads, (self.run_dir / "events.jsonl").read_text().splitlines())
                     if row["kind"] == "task_cancelled")
        self.assertEqual(event["details"], {"attempt": 1, "reason": "stop_kill_remote"})

    def test_table_sections_and_mutation_receipts(self):
        self.config([self.task("job", 100)])
        self.initialize()
        self.tick()
        for action in (("status",), ("cordon", "--host", "b")):
            stdout = self.shim(*action, "--run-dir", self.run_dir, "--format", "table")
            for text in ("task_counts", "\nHOSTS\n", "\nTASKS\n", "DRAINING_FOR", "ATTEMPTS"):
                self.assertIn(text, stdout)
            self.assertNotIn('"attempt_dir"', stdout)
        receipt = self.controller.uncordon(self.run_dir, host_id="b")
        self.assertEqual((receipt["ok"], receipt["action"], receipt["host_id"]), (True, "uncordon", "b"))
        self.assertIn("hosts", receipt)
        cancelled = self.controller.cancel(self.run_dir, task_id="job")
        self.assertEqual((cancelled["action"], cancelled["cancelled_tasks"]), ("cancel", ["job"]))
        stdout = self.shim("requeue", "--run-dir", self.run_dir, "--task", "job", "--format", "table")
        self.assertIn("requeued_tasks", stdout)
        self.assertIn("\nTASKS\n", stdout)
        with patch("codex_orch.remote.controller.RemoteController", return_value=self.controller), \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["plan", "--cluster", str(self.cluster), "--manifest", str(self.manifest),
                                   "--live-probe", "--format", "table"]), 0)
        for text in ("\nHOSTS / GPUS\n", "\nEXECUTION_ORDER\n", "MEM_MB", "EXT_BUSY"):
            self.assertIn(text, stdout.getvalue())

    def test_start_and_add_tasks_table_receipts(self):
        self.config([self.task("job", 100, allowed_hosts=["a"])])
        with patch("codex_orch.remote.controller.RemoteController", return_value=self.controller), \
                patch.object(self.controller, "_spawn", return_value=4321), \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["start", "--cluster", str(self.cluster), "--manifest", str(self.manifest),
                                   "--run-dir", str(self.run_dir), "--format", "table"]), 0)
        fields, tables = stdout.getvalue().split("\nHOSTS\n", 1)
        self.assertIn("controller_pid", fields)
        self.assertNotIn("host_gpu_summary", fields)
        self.assertNotIn("dispatched", fields)
        hosts, dispatched = tables.split("\nDISPATCHED\n", 1)
        self.assertEqual(hosts.splitlines()[0].split(), ["HOST", "STATE", "FREE", "LEASED", "DISK_GB", "DRAINING_FOR"])
        self.assertEqual([row.split() for row in dispatched.splitlines()],
                         [["TASK_ID", "HOST", "GPUS", "ATTEMPT", "JOB_HANDLE"], ["job", "a", "0", "1", "2001"]])

        payload = self.root / "additional.json"
        payload.write_text(json.dumps([self.task("added", depends_on=["job"])]))
        stdout = self.shim("add-tasks", "--run-dir", self.run_dir, "--tasks", payload, "--format", "table")
        fields, tables = stdout.split("\nHOSTS\n", 1)
        self.assertIn('["added"]', fields)
        self.assertNotIn("host_gpu_summary", fields)
        self.assertNotIn('"attempt_dir"', stdout)
        _, tasks = tables.split("\nTASKS\n", 1)
        self.assertEqual(tasks.splitlines()[1].split()[:2], ["added", "pending"])

    def test_add_tasks_live_and_invalid_payloads_leave_run_files_unchanged(self):
        self.config([self.task("completed"), self.task("cancelled", 100), self.task("live", 100)])
        self.initialize()
        self.tick()
        self.tick(2)
        self.controller.cancel(self.run_dir, task_id="cancelled")
        payload = self.root / "additional.json"
        payload.write_text(json.dumps([self.task("new-ready", depends_on=["completed"])]))
        receipt = self.controller.add_tasks(self.run_dir, payload)
        self.assertEqual((receipt["action"], receipt["added_tasks"]), ("add_tasks", ["new-ready"]))
        self.assertEqual(receipt["tasks"]["new-ready"]["state"], "ready")
        self.assertEqual(receipt["tasks"]["live"]["state"], "running")
        payload.write_text(json.dumps({"tasks": [self.task("new-blocked", depends_on=["cancelled"]),
                                                  self.task("new-pending", depends_on=["live"])]}))
        receipt = json.loads(self.shim("add-tasks", "--run-dir", self.run_dir, "--tasks", payload))
        self.assertEqual(receipt["added_tasks"], ["new-blocked", "new-pending"])
        self.assertEqual(receipt["tasks"]["new-blocked"]["state"], "blocked_dep")
        self.assertEqual(receipt["tasks"]["new-pending"]["state"], "pending")
        self.assertEqual(stat.S_IMODE((self.run_dir / "manifest.snapshot.json").stat().st_mode), 0o600)
        paths = [self.run_dir / name for name in ("manifest.snapshot.json", "state.json",
                                                "summary.json", "events.jsonl")]
        before = [path.read_bytes() for path in paths]
        for invalid in ([self.task("live")], [self.task("x", depends_on=["y"]), self.task("y", depends_on=["x"])]):
            payload.write_text(json.dumps(invalid))
            self.assertFalse(json.loads(self.shim("add-tasks", "--run-dir", self.run_dir,
                                                  "--tasks", payload, expected=2))["ok"])
            self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertIn("new-ready", [row["task_id"] for row in self.tick()["dispatched"]])

    def test_stall_watchdog_kills_then_settles_failure(self):
        self.config([self.task("stall", 100, stall_timeout_s=5)])
        self.initialize()
        started = self.tick()["dispatched"][0]
        killed = self.tick(6)["preempted"]
        self.assertEqual([(row["reason"], row["pgid"]) for row in killed], [("stall_timeout", started["pgid"])])
        task = self.status()["tasks"]["stall"]
        self.assertEqual((task["state"], task["attempts"][0]["state"]), ("running", "cancelling"))
        observed = [row for call in self.transport.calls if call[0] == "probe" for row in call[2]]
        self.assertEqual(observed[-1]["gpu_ids"], started["gpu_ids"])
        self.assertTrue(self.tick(1)["terminal"])
        self.assertEqual(self.status()["tasks"]["stall"]["state"], "failed")
        events = [json.loads(row) for row in (self.run_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1]["details"]["reason"], "stall_timeout")

    def test_watchdog_retains_gpu_lease_after_cancel_escalation_until_process_exits(self):
        self.config([self.task("job", 500, timeout_s=2, retry_policy={"max_retries": 1, "backoff_s": 30}),
                     self.task("next")],
                    {"a": self.host(count=1, gpu_cooldown_s=90)})
        self.initialize()
        self.tick()
        with patch.object(self.transport, "kill_pgid", side_effect=[
            self.transport.result(False), self.transport.result(), self.transport.result(), self.transport.result(),
        ]) as kill:
            self.tick(3)
            attempt = self.status()["tasks"]["job"]["attempts"][0]
            self.assertEqual((attempt["state"], attempt["last_kill_at"], attempt["kill_attempts"]),
                             ("cancelling", 0.0, 1))
            self.tick(1)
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
        self.assertEqual(sum(event["kind"] == "task_timeout" for event in self.events()), 1)
        self.assertEqual([event["details"]["kill_attempts"] for event in self.events()
                          if event["kind"] == "task_cancel_retry"], [2, 3, 4])
        self.assertEqual([event["details"] for event in self.events() if event["kind"] == "task_cancel_escalated"],
                         [{"attempt": 1, "kill_attempts": 4, "reason": "timeout", "lease_retained": True}])

        self.transport.attempts[("job", 1)]["killed"] = True
        self.assertEqual([row["task_id"] for row in self.tick(1)["dispatched"]], ["next"])
        job = self.status()["tasks"]["job"]
        self.assertEqual((job["state"], job["retries_used"], job["attempts"][0]["state"]), ("ready", 1, "failed"))

    def test_missing_remote_handle_fails_all_kill_paths_closed(self):
        self.config([self.task("job", 100, timeout_s=2)], {"a": self.host(count=1)})
        self.initialize()
        self.tick()
        path = self.run_dir / "state.v4.4.json"
        data = json.loads(path.read_text())
        data["tasks"]["job"]["attempts"][0]["pgid"] = None
        path.write_text(json.dumps(data))
        with patch.object(self.transport, "kill_pgid") as kill:
            cancelled = self.controller.cancel(self.run_dir, task_id="job")
            self.assertFalse(cancelled["ok"])
            self.assertEqual(cancelled["failed_kills"], ["job"])
            cordoned = self.controller.cordon(self.run_dir, host_id="a", preempt=True)
            self.assertFalse(cordoned["ok"])
            self.assertEqual(cordoned["failed_kills"], ["job"])
            self.assertEqual(self.tick(3)["preempted"], [])
            stopped = self.controller.stop(self.run_dir, kill_remote=True)
            self.assertFalse(stopped["ok"])
            self.assertEqual(stopped["failed_kills"], ["job"])
            kill.assert_not_called()
        self.assertEqual(self.status()["tasks"]["job"]["state"], "running")
        self.assertEqual([event["details"]["error"] for event in self.events()
                          if event["kind"] == "remote_kill_failed"],
                         ["Missing remote job handle (pgid/external_job_id)"] * 4)

    def test_cross_host_marker_precheck_unlocks_dependent_without_launch(self):
        self.config([self.task("existing", done_markers=["done"]),
                     self.task("ineligible", done_markers=["done"], allowed_hosts=["a"]),
                     self.task("child", depends_on=["existing"])])
        self.initialize()
        requests = {}

        def probe(transport, host, active, *, marker_checks):
            requests[host.id] = marker_checks
            result = transport.probe(host, active)
            if host.id == "b":
                result.existing_done_tasks = [check["task_id"] for check in marker_checks]
            return result

        self.controller.probe_fn = probe
        dispatched = {row["task_id"] for row in self.tick()["dispatched"]}
        self.assertEqual(requests["b"], [{"task_id": "existing",
                                          "out_dir": "/remote/work/offline/outputs/existing",
                                          "done_markers": ["done"]}])
        self.assertEqual(dispatched, {"ineligible", "child"})
        existing = self.status()["tasks"]["existing"]
        self.assertEqual((existing["state"], existing["completed_host"], existing["attempts"]),
                         ("completed", "b", []))

    def test_pull_task_completed_by_existing_marker(self):
        self.config([self.task("existing", done_markers=["done"])], {"a": self.host()})
        self.initialize()

        def probe(transport, host, active, *, marker_checks):
            snapshot = transport.probe(host, active)
            snapshot.existing_done_tasks = [check["task_id"] for check in marker_checks]
            return snapshot

        self.controller.probe_fn = probe
        self.assertEqual(self.tick()["dispatched"], [])
        self.assertEqual(self.status()["tasks"]["existing"]["attempts"], [])
        receipt = self.controller.pull(self.run_dir, task_id="existing")
        self.assertTrue(receipt["ok"])
        record, = receipt["pulled"]
        self.assertEqual(record, {
            "task_id": "existing", "attempt": 0, "ok": True, "errors": {},
            "manifest_sha256": record["manifest_sha256"],
            "local_dest": str((self.run_dir / "results" / "existing").resolve()),
        })
        self.assertRegex(record["manifest_sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(self.transport.calls[-1][:2], ("pull", "a"))

    def test_cross_host_marker_precheck_cascades_before_relay_or_launch(self):
        self.config([
            self.task("upstream", allowed_hosts=["b"], done_markers=["done"]),
            self.task("downstream", allowed_hosts=["a"], depends_on=["upstream"], done_markers=["done"],
                      relay_inputs=[{"from_task": "upstream", "rel_path": "artifact", "target_rel_path": "artifact"}]),
            self.task("final", allowed_hosts=["b"], depends_on=["downstream"], done_markers=["done"]),
        ])
        for upstream_exists in (True, False):
            with self.subTest(upstream_exists=upstream_exists):
                self.run_dir = self.root / str(upstream_exists)
                self.initialize()
                markers = {"downstream", "final"}
                if upstream_exists:
                    markers.add("upstream")
                requests = {}

                def probe(transport, host, active, *, marker_checks):
                    requests[host.id] = [check["task_id"] for check in marker_checks]
                    snapshot = transport.probe(host, active)
                    snapshot.existing_done_tasks = [task_id for task_id in requests[host.id] if task_id in markers]
                    return snapshot

                self.controller.probe_fn = probe
                with patch.object(self.transport, "relay_file", create=True) as relay, \
                        patch.object(self.transport, "launch_detached", wraps=self.transport.launch_detached) as launch:
                    receipt = self.tick()
                relay.assert_not_called()
                self.assertEqual(requests, {"a": ["downstream"], "b": ["upstream", "final"]})
                tasks = self.status()["tasks"]
                events = [json.loads(line) for line in (self.run_dir / "events.jsonl").read_text().splitlines()]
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

    def _configure_relay(self, target_host):
        self.config([
            self.task("parent", allowed_hosts=["a"]),
            self.task("child", allowed_hosts=[target_host], depends_on=["parent"],
                      cmd="cat {dep.parent.out_dir}/model/data {inputs_dir}/model",
                      retry_policy={"backoff_s": 1}, relay_inputs=[
                          {"from_task": "parent", "rel_path": "model/data",
                           "target_rel_path": "model", "max_bytes": 123},
                      ]),
            self.task("grandchild", depends_on=["child"]),
        ], hosts={"a": self.host(work_root="/source"), "b": self.host("b", work_root="/target")})
        self.initialize()
        self.tick()

    def test_relay_stages_target_paths_and_releases_state_lock(self):
        for target in ("a", "b"):
            with self.subTest(target=target):
                self.run_dir = self.root / target
                self.transport.attempts.clear()
                self._configure_relay(target)
                ready_states = []

                def relay(src, src_path, dst, dst_path, *, local_cache_path, max_bytes):
                    with (self.run_dir / "state.lock").open("rb") as handle:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    ready_states.append(self.status()["tasks"]["child"]["state"])
                    self.assertEqual((src.id, dst.id, max_bytes), ("a", "b", 123))
                    self.assertEqual(src_path, "/source/offline/outputs/parent/model/data")
                    self.assertEqual(dst_path, "/target/offline/relay_cache/parent/model/data")
                    self.assertEqual(local_cache_path, self.run_dir / "relay_cache/parent/model/data")
                    return {"ok": True}

                prior = len(self.transport.calls)
                with patch.object(self.transport, "relay_file", create=True, side_effect=relay) as transfer, \
                        patch.object(self.transport, "stage_local_input", create=True, return_value=True) as stage:
                    child = self.tick(2)["dispatched"][0]
                self.assertEqual(transfer.call_count, int(target == "b"))
                self.assertEqual(ready_states, ["relaying"] if target == "b" else [])
                self.assertEqual(child["task_id"], "child")
                parent = "/target/offline/relay_cache/parent" if target == "b" else "/source/offline/outputs/parent"
                inputs = f"{'/target' if target == 'b' else '/source'}/offline/inputs/child/model"
                self.assertEqual(stage.call_args.args[1:], (f"{parent}/model/data", inputs))
                calls = self.transport.calls[prior:]
                self.assertIn(f"{parent}/model/data {inputs}", next(row[-1] for row in calls if row[0] == "launch"))
                self.assertEqual(self.status()["tasks"]["child"]["state"], "running")
                events = [json.loads(row) for row in (self.run_dir / "events.jsonl").read_text().splitlines()]
                self.assertEqual([row["kind"] for row in events
                                  if row["task_id"] == "child" and row["kind"] != "task_ready"],
                                 ["relay_started", "relay_completed", "task_submitting", "task_started"] if target == "b"
                                 else ["task_submitting", "task_started"])

    def test_relay_failures_preserve_retry_policy_and_block_descendants(self):
        for retryable in (False, True):
            with self.subTest(retryable=retryable):
                self.run_dir = self.root / str(retryable)
                self.transport.attempts.clear()
                self._configure_relay("b")
                reason = "relay_source_unreachable" if retryable else "relay_exceeds_max_bytes"
                error = RelayError("Relay failed.", reason=reason, retryable=retryable)
                with patch.object(self.transport, "relay_file", create=True, side_effect=error):
                    self.assertEqual(self.tick(2)["dispatched"], [])
                status = self.status()
                child = status["tasks"]["child"]
                self.assertEqual(child["attempts"][0]["failure_kind"], "infra_error")
                self.assertEqual(child["state"], "ready" if retryable else "failed")
                self.assertEqual(status["tasks"]["grandchild"]["state"], "pending" if retryable else "blocked_dep")
                if retryable:
                    with patch.object(self.transport, "relay_file", create=True, return_value={"ok": True}), \
                            patch.object(self.transport, "stage_local_input", create=True, return_value=True):
                        self.assertEqual(self.tick(121)["dispatched"][0]["attempt"], 2)

    def test_dispatch_registry_prunes_and_isolates_plugin_data(self):
        self.config([self.task("job")])
        plugin = Path(os.environ["PLUGIN_DATA"])
        plugin.mkdir()
        registry = plugin / "dispatch_runs.json"
        old = self.root / "old"
        old.mkdir()
        registry.write_text(json.dumps({"runs": {
            "old": {"run_dir": str(old), "terminal": True, "updated_at": 1},
            "missing": {"run_dir": str(self.root / "missing"), "updated_at": 1},
        }}))
        self.initialize()
        entries = json.loads(registry.read_text())["runs"]
        self.assertEqual(list(entries), [str(self.run_dir.resolve())])
        self.assertEqual(stat.S_IMODE(registry.stat().st_mode), 0o600)
        self.assertEqual(entries[str(self.run_dir.resolve())]["task_counts"], {"ready": 1})
        isolated = self.root / "isolated" / "codex-orchestrator"
        with patch.dict(os.environ, {"PLUGIN_DATA": str(isolated), "CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "1"}):
            os.environ.pop("CODEX_ORCH_PLUGIN_DATA", None)
            self.tick()
            self.assertFalse(isolated.exists())
        self.assertEqual(json.loads(registry.read_text())["runs"], entries)

    def test_dispatch_registry_caps_terminal_runs_and_keeps_ownership(self):
        self.config([self.task("job")])
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conversation-42"}):
            self.initialize()
        registry = Path(os.environ["PLUGIN_DATA"]) / "dispatch_runs.json"
        entries = json.loads(registry.read_text())["runs"]
        run_key = str(self.run_dir.resolve())
        owner = {"workspace_dir": str(Path.cwd().resolve()), "conversation_id": "conversation-42"}
        self.assertEqual({key: entries[run_key][key] for key in owner}, owner)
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

    def test_add_tasks_prepares_all_files_and_heals_split_commit(self):
        self.config([self.task("parent")])
        self.initialize()
        self.tick()
        self.tick(2)
        new_tasks = self.root / "added.json"
        new_tasks.write_text(json.dumps([self.task("child", depends_on=["parent"])]))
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
        self.config([self.task("parent")], {"a": self.host(count=1)})
        self.initialize()
        self.tick()
        self.clock.advance(2)
        new_tasks = self.root / "added.json"
        new_tasks.write_text(json.dumps([self.task("child", depends_on=["parent"])]))
        run_tick = self.controller.run_tick
        futures = []

        def add_while_draining():
            metadata = json.loads((self.run_dir / "controller.meta.json").read_text())
            self.assertEqual(metadata["pid"], os.getpid())
            self.assertTrue(metadata["lock_backed"])
            lock = self.run_dir / "controller.lock"
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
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

    def test_stop_unlinks_reused_pid_and_unheld_controller_lease(self):
        self.config([self.task("job")])
        self.initialize()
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
        args = ["--cluster", self.cluster, "--manifest", self.manifest]
        self.assertEqual(json.loads(self.shim("validate", *args, expected=2))["exit_code"], 2)
        self.assertEqual(json.loads(self.shim("start", *args, "--run-dir", self.run_dir, expected=2))["exit_code"], 2)
        self.assertFalse(self.run_dir.exists())
        self.shim("start", "--cluster", self.root / "missing", "--manifest", self.manifest,
                  "--run-dir", self.run_dir, expected=2)
        self.assertFalse(self.run_dir.exists())

    def test_cli_local_plan_validate_status_and_path_precedence(self):
        self.config([self.task("fast"), self.task("long", 9),
                     self.task("root"), self.task("child", depends_on=["root"])])
        args = ["--cluster", self.cluster, "--manifest", self.manifest]
        with patch.dict(os.environ, {"CODEX_ORCH_CLUSTER_CONFIG": str(self.cluster)}):
            self.assertEqual(resolve_cluster_path(None), self.cluster)
            self.assertEqual(resolve_cluster_path(str(self.manifest)), self.manifest)
            with self.assertRaises(ValidationError):
                resolve_cluster_path(str(self.root))
            self.assertTrue(json.loads(self.shim("validate", "--manifest", self.manifest))["ok"])
        with patch.dict(os.environ, {"CODEX_ORCH_CLUSTER_CONFIG": ""}), patch.object(Path, "home", return_value=self.root):
            with self.assertRaises(ValidationError):
                resolve_cluster_path(None)
            default = self.root / ".config" / "codex-orchestrator" / "clusters.json"
            default.parent.mkdir(parents=True)
            default.write_text(self.cluster.read_text())
            del os.environ["CODEX_ORCH_CLUSTER_CONFIG"]
            self.assertEqual(resolve_cluster_path(None), default)
        plan = json.loads(self.shim("plan", *args))
        self.assertEqual(plan["execution_order"][:2], ["root", "long"])
        self.assertEqual(plan["eligible_hosts"]["child"], ["a", "b"])
        self.assertEqual(self.transport.calls, [])
        live = self.controller.plan(self.cluster, self.manifest, live_probe=True)
        self.assertEqual(len(live["host_gpu_summary"]["a"]["gpus"]), 8)
        self.assertEqual(live["host_gpu_summary"]["b"]["disk_free_gb"], 100)
        self.initialize()
        self.cluster.unlink()
        self.manifest.unlink()
        self.assertEqual(json.loads(self.shim("status", "--run-dir", self.run_dir))["run_id"], "offline")
        self.assertIn("task_counts", self.shim("--format", "table", "status", "--run-dir", self.run_dir))
        self.assertEqual(stat.S_IMODE(SHIM.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self.run_dir.stat().st_mode), 0o700)
        for name in ("state.lock", "state.json", "summary.json", "events.jsonl",
                     "cluster.snapshot.json", "manifest.snapshot.json"):
            self.assertEqual(stat.S_IMODE((self.run_dir / name).stat().st_mode), 0o600)

    def test_heterogeneous_work_stealing_beats_static_split(self):
        durations = [5] * 8 + [3] * 8 + [2] * 4 + [1] * 4
        tasks = [self.task(f"task-{i:02}", duration) for i, duration in enumerate(durations)]
        self.config(tasks)
        self.initialize()
        start = self.clock()
        first = self.tick()["dispatched"]
        self.assertEqual([entry["task_id"] for entry in first[:8]], [t["id"] for t in tasks[:8]])
        self.assertEqual([entry["host_id"] for entry in first], ["a"] * 8 + ["b"] * 8)
        for index in range(1, 25):
            tick = self.tick(1)
            if index == 5:
                self.assertEqual(len(tick["dispatched"]), 8)
                self.assertTrue(all(row["host_id"] == "a" for row in tick["dispatched"]))
                self.assertTrue(all(row["ends"] > self.clock() for row in
                                    list(self.transport.attempts.values())[8:16]))
            if tick["terminal"]:
                break
        self.assertTrue(tick["terminal"])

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
        self.config([
            self.task("fail", retry_policy={"max_retries": 2, "non_retryable_log_patterns": ["non-finite"]}),
            self.task("blocked", depends_on=["fail"]),
            self.task("independent", allowed_hosts=["b"]),
            self.task("child", depends_on=["independent"], host_affinity="prefer_dep_host",
                      cmd="echo {dep.independent.out_dir}"),
            self.task("aggregate", depends_on=["blocked", "child"], allow_partial_deps=True),
        ])
        self.transport.failures["fail", 1] = "nonfinite"
        self.initialize()
        self.tick()
        for _ in range(8):
            self.tick(1)
        summary = self.status()["tasks"]
        self.assertEqual(summary["fail"]["state"], "failed")
        self.assertEqual(len(summary["fail"]["attempts"]), 1)
        self.assertEqual(summary["blocked"]["state"], "blocked_dep")
        self.assertEqual(summary["child"]["completed_host"], "b")
        self.assertEqual(summary["independent"]["state"], "completed")
        self.assertEqual(summary["aggregate"]["state"], "completed")
        self.assertIn("/outputs/independent", next(c[-1] for c in self.transport.calls if c[:2] == ("launch", "child")))

    def test_infrastructure_failure_retries_on_other_host(self):
        for failure in ("ecc", "vanished"):
            with self.subTest(failure=failure):
                self.run_dir = self.root / failure
                self.transport.attempts.clear()
                self.config([self.task("task", retry_policy={"backoff_s": 0})])
                self.transport.failures["task", 1] = failure
                self.initialize()
                self.assertEqual(self.tick()["dispatched"][0]["host_id"], "a")
                self.assertEqual(self.tick(1)["dispatched"][0]["host_id"], "b")
                runtime = self.status()["tasks"]["task"]
                self.assertEqual(runtime["attempts"][0]["failure_kind"], "infra_error")
                self.assertGreater(runtime["failed_infra_hosts"]["a"], self.clock())
                self.assertTrue(self.tick(2)["terminal"])

    def test_skip_gpu_and_cross_container_vram(self):
        self.config([self.task(f"task-{i}", 100) for i in range(8)], {"a": self.host()})
        self.transport.external = {("a", 3): (8700, [88]), ("a", 5): (8700, [99])}
        self.initialize()
        first = self.tick()
        self.assertEqual([a["gpu_ids"][0] for a in first["dispatched"]], [0, 1, 2, 4, 6, 7])
        self.transport.external = {("a", 3): (8700, []), ("a", 0): (18000, [])}
        second = self.tick(1)
        self.assertEqual([a["gpu_ids"] for a in second["dispatched"]], [[5]])
        self.assertFalse(second["preempted"])
        self.assertEqual(second["task_counts"], {"ready": 1, "running": 7})

    def test_external_preempt_gpu_and_yield_host(self):
        for policy in ("preempt_gpu", "yield_host"):
            with self.subTest(policy=policy):
                self.run_dir = self.root / policy
                self.transport.attempts.clear()
                self.transport.external.clear()
                self.config([self.task("one", 100), self.task("two", 100)], {
                    "a": self.host(count=2, external_gpu_policy=policy, external_grace_ticks=2,
                                   yield_preempt_running=True),
                    "b": self.host("b", count=2),
                })
                self.initialize()
                self.tick()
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
        self.config([self.task("existing", done_markers=["result"]), self.task("running", 200),
                     self.task("finishes", 40)], {"a": self.host(count=3)})
        self.transport.existing.add("existing")
        self.initialize()
        self.tick()
        self.tick(1)
        self.assertEqual(self.status()["tasks"]["existing"]["state"], "completed")
        self.transport.unreachable.add("a")
        self.tick(1)
        self.tick(1)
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
        self.config([self.task("task")], {"a": self.host(min_disk_free_gb=10)})
        self.transport.disk["a"] = 9
        self.initialize()
        self.assertEqual(self.tick()["dispatched"], [])
        self.assertEqual(self.status()["hosts"]["a"]["state"], "disk_full")
        self.transport.disk["a"] = 10
        self.assertEqual(len(self.tick(1)["dispatched"]), 1)

    def test_failed_yield_kill_keeps_lease_and_retries(self):
        self.config([self.task("parent", 30, retry_policy={"max_preempt_retries": 0}),
                     self.task("child", depends_on=["parent"])],
                    {"a": self.host(count=1, external_gpu_policy="yield_host",
                                    external_grace_ticks=2, yield_preempt_running=True),
                     "b": self.host("b", count=1)})
        self.initialize()
        self.tick()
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
        self.config([self.task("task", 10)])
        self.initialize()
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

    def test_dispatch_before_mirror_and_pull_with_exclusions(self):
        self.config([self.task("first", pull_to_local=True), self.task("second", depends_on=["first"])],
                    {"a": self.host(count=1, mirror_root="/remote/mirror")})
        self.initialize()
        self.tick()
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
        self.config([self.task("first", pull_to_local=True), self.task("next", 5, depends_on=["first"])],
                    {"a": self.host(count=1)})
        self.initialize()
        self.tick()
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
        with patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(main(["requeue", "--run-dir", str(self.run_dir), "--failed"]), 0)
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
            with self.subTest(mode=mode):
                self.run_dir = self.root / mode
                self.config([self.task("job")], preflight={"cmd": "echo {work_root}", "timeout_s": 12})
                failed = self.transport.preflight_failures if mode == "preflight" else self.transport.unreachable
                failed.update(("a", "b"))
                with patch("codex_orch.remote.controller.RemoteController", return_value=self.controller):
                    with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                        exit_code = main(["start", "--cluster", str(self.cluster), "--manifest",
                                          str(self.manifest), "--run-dir", str(self.run_dir)])
                self.assertEqual(exit_code, 6)
                self.assertFalse(json.loads(stdout.getvalue())["ok"])
                self.assertFalse((self.run_dir / "controller.pid").exists())
                self.assertEqual(self.status()["task_counts"], {"ready": 1})
                failed.clear()

    def test_sync_failure_and_skipping_preflight(self):
        self.config([self.task("job")], {"a": self.host(vars={"src": "/remote/source"}),
                                         "b": self.host("b", vars={"src": "/remote/source"})},
                    sync={"local_dir": ".", "remote_var": "src", "excludes": ["*.pt"]},
                    preflight={"cmd": "false"})
        self.transport.sync_failures.add("b")
        summary = self.controller.initialize_run(self.run_dir, self.cluster, self.manifest,
                                                 sync=True, skip_preflight=True)
        self.assertTrue(summary["hosts"]["a"]["preflight_ok"])
        self.assertEqual(summary["hosts"]["b"]["state"], "preflight_failed")
        self.assertEqual([call[0] for call in self.transport.calls], ["sync", "sync"])
        self.assertEqual(self.transport.calls[0][2]["local_dir"], self.root)
        self.assertEqual(self.transport.calls[0][2]["excludes"], ("*.pt",))

    def test_detached_start_first_tick_and_resume(self):
        self.config([self.task("job", 5)])
        with patch("codex_orch.remote.controller.subprocess.Popen") as popen, \
                patch.object(controller_module, "_process_start", return_value="mock-start"):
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
        self.config([self.task("job", 20)])
        self.initialize()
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


class LocalTransportTests(unittest.TestCase):
    def test_ssh_submission_lookup_and_idempotent_launch(self):
        transport = SshTransport(socket_dir=self.root / "sockets")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        setsid = bin_dir / "setsid"
        session = "import os, sys; os.setsid(); os.execv(sys.argv[1], sys.argv[1:])"
        setsid.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(session)} \"$@\"\n")
        setsid.chmod(0o700)
        run_remote = transport.run_remote
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                out_dir = self.root / f"out-{fallback}"
                attempt_dir = self.root / f"attempt-{fallback}"
                task = TaskSpec("job", "true")
                started, release = out_dir / "started", out_dir / "release"
                cmd = f'printf "start\\n" >> {shlex.quote(str(started))}\n' + (
                    f'for i in 1 2 3 4 5; do [ ! -f {shlex.quote(str(release))} ] || break; sleep 1; done'
                )
                kwargs = {"task": task, "run_id": "run", "out_dir": str(out_dir),
                          "attempt_dir": str(attempt_dir), "gpu_ids": [], "rendered_cmd": cmd,
                          "submission_key": "run:job:a1"}

                def remote(host, command, **options):
                    if fallback:
                        command = command.replace("if command -v python3 >/dev/null 2>&1; then", "if false; then", 1)
                        command = f"PATH={shlex.quote(str(bin_dir))}:\"$PATH\"\n{command}"
                    return run_remote(host, command, **options)

                def lookup(key=kwargs["submission_key"]):
                    return transport.lookup_submission(self.host, attempt_dir=str(attempt_dir), submission_key=key)

                def wait_for(path):
                    deadline = time.monotonic() + 4
                    while not path.is_file() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(path.is_file(), str(path))

                with patch.object(transport, "_argv", return_value=["bash", "-c"]), \
                        patch.object(transport, "run_remote", side_effect=remote):
                    self.assertEqual(lookup(), {"ok": True, "found": False, "pgid": None, "done_payload": None})
                    ok, pgid, error = transport.launch_detached(self.host, **kwargs)
                    self.assertTrue(ok, error)
                    try:
                        wait_for(started)
                        self.assertEqual(lookup(), {"ok": True, "found": True, "pgid": pgid, "done_payload": None})
                        self.assertFalse(lookup("other:key:a1")["found"])
                        self.assertEqual(transport.launch_detached(self.host, **kwargs), (True, pgid, None))
                    finally:
                        release.touch()
                    wait_for(attempt_dir / "done.json")
                    self.assertEqual(lookup()["done_payload"]["submission_key"], kwargs["submission_key"])
                    self.assertEqual(transport.launch_detached(self.host, **kwargs), (True, pgid, None))
                    self.assertEqual(started.read_text().splitlines(), ["start"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir="/tmp", prefix="rd-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.host = HostConfig("a", "worker@a.example.invalid", str(self.root))

    def test_control_socket_length_and_mode(self):
        manager = ControlSocketManager(self.root / "sockets")
        self.assertLess(len(os.fsencode(manager.control_path().replace("%C", "0" * 40))), 104)
        self.assertEqual(stat.S_IMODE(manager.sock_dir.stat().st_mode), 0o700)

    def test_controller_control_sockets_are_private_per_run(self):
        controller = RemoteController()
        paths = [self.root / name for name in ("run-a", "run-b")]
        with ThreadPoolExecutor(2) as pool:
            run_a, run_b = pool.map(controller._transport_for, paths)
        base = Path(f"/tmp/co-ssh-{os.geteuid()}")
        self.assertEqual(stat.S_IMODE(base.stat().st_mode), 0o700)
        sockets = []
        for path, transport in zip(paths, (run_a, run_b)):
            manager = transport._sockets
            self.addCleanup(manager.sock_dir.rmdir)
            digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:10]
            self.assertEqual(manager.sock_dir, base / digest)
            self.assertEqual(stat.S_IMODE(manager.sock_dir.stat().st_mode), 0o700)
            self.assertEqual(RemoteController()._transport_for(path)._sockets.sock_dir, manager.sock_dir)
            socket = Path(manager.control_path().replace("%C", "0" * 40))
            self.assertLess(len(os.fsencode(socket)), 104)
            socket.touch()
            self.addCleanup(socket.unlink, missing_ok=True)
            sockets.append(socket)
        self.assertNotEqual(*sockets)

        def close_socket(argv, **kwargs):
            option = next(arg for arg in argv if arg.startswith("ControlPath="))
            Path(option.removeprefix("ControlPath=").replace("%C", "0" * 40)).unlink()

        with patch.object(run_a, "_runner", side_effect=close_socket) as runner:
            run_a.close_all([self.host])
            runner.assert_called_once()
        self.assertTrue(run_a._sockets.sock_dir.is_dir())
        self.assertFalse(sockets[0].exists())
        self.assertTrue(sockets[1].exists())

    def test_relay_upload_only_uses_sequential_destination_writes(self):
        target = self.root / "target"
        part = target.with_suffix(".part")
        content = b"good input"
        digest = hashlib.sha256(content).hexdigest()
        original_open, original_fdopen, original_fchmod = os.open, os.fdopen, os.fchmod
        for offset in (0, 4):
            with self.subTest(offset=offset):
                part.write_bytes(content[:offset] + b"stale bytes")
                target.unlink(missing_ok=True)
                accesses = []
                descriptors = set()

                def guard_open(path, flags, *args):
                    access = flags & os.O_ACCMODE
                    if Path(path) == part:
                        accesses.append(access)
                        self.assertIn(access, (os.O_RDONLY, os.O_WRONLY))
                        if access == os.O_WRONLY:
                            required = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                            self.assertEqual(flags & required, required)
                    fd = original_open(path, flags, *args)
                    if Path(path) == part:
                        descriptors.add(fd)
                    else:
                        descriptors.discard(fd)
                    return fd

                @contextmanager
                def guarded_file(fd, mode):
                    with original_fdopen(fd, mode) as handle:
                        proxy = Mock(wraps=handle)
                        proxy.seek.side_effect = AssertionError("Destination seek")
                        proxy.truncate.side_effect = AssertionError("Destination truncate")
                        yield proxy

                def guard_fdopen(fd, mode):
                    if fd in descriptors:
                        self.assertIn(mode, ("rb", "wb"))
                        return guarded_file(fd, mode)
                    return original_fdopen(fd, mode)

                def guard_fchmod(fd, mode):
                    if fd in descriptors:
                        raise OSError(errno.ENOTSUP, "chmod unsupported")
                    return original_fchmod(fd, mode)

                with patch.object(os, "open", side_effect=guard_open), \
                        patch.object(os, "fdopen", side_effect=guard_fdopen), \
                        patch.object(os, "fchmod", side_effect=guard_fchmod), \
                        patch.object(os, "fsync", side_effect=OSError(errno.EINVAL, "fsync unsupported")), \
                        patch.object(sys, "argv", ["relay", "upload", str(target), str(offset), str(len(content)), digest]), \
                        patch.object(sys, "stdin", Mock(buffer=io.BytesIO(content[offset:]))):
                    exec(_RELAY_REMOTE, {})
                self.assertEqual(target.read_bytes(), content)
                self.assertFalse(part.exists())
                self.assertEqual(accesses, [os.O_RDONLY, os.O_WRONLY] if offset else [os.O_WRONLY])

    def test_relay_hash_cache_resume_restart_and_limit(self):
        def loopback(argv, **kwargs):
            self.assertFalse(kwargs["shell"])
            return subprocess.run(shlex.split(argv[-1]), **kwargs)

        transport = SshTransport(socket_dir=self.root / "sockets", runner=loopback)
        destination_host = HostConfig("b", "worker@b.example.invalid", str(self.root))
        content = bytes(range(256)) * 400
        digest = hashlib.sha256(content).hexdigest()
        source = self.root / "source data"
        source.write_bytes(content)
        cache = self.root / "cache/local"
        cache.parent.mkdir()
        target = self.root / "remote/destination"
        remote_part = target.with_suffix(".part")
        local_part = cache.with_suffix(".part")

        def transfer(**kwargs):
            return transport.relay_file(self.host, str(source), destination_host, str(target),
                                        local_cache_path=cache, **kwargs)

        def assert_transfer(downloaded, uploaded, *, hit=False):
            self.assertEqual(transfer(), {"ok": True, "cache_hit": hit, "size": len(content), "sha256": digest,
                                          "downloaded_bytes": downloaded, "uploaded_bytes": uploaded})
            self.assertEqual(compute_file_sha256(target), digest)
            self.assertFalse(remote_part.exists())

        assert_transfer(len(content), len(content))
        self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(cache.parent.stat().st_mode), 0o700)
        assert_transfer(0, 0, hit=True)
        staged = self.root / "inputs/staged"
        self.assertTrue(transport.stage_local_input(destination_host, str(target), str(staged)))
        self.assertEqual(staged.read_bytes(), content)
        for valid in (True, False):
            with self.subTest(valid=valid):
                target.unlink()
                cache.unlink()
                local_part.write_bytes(content[:701] if valid else b"x" * 701)
                remote_part.write_bytes(content[:999] if valid else b"x" * 999)
                assert_transfer(len(content) - (701 if valid else 0), len(content) - (999 if valid else 0))
                self.assertFalse(local_part.exists())
        target.write_bytes(b"x" * len(content))
        assert_transfer(0, len(content))
        with self.assertRaises(RelayError) as exceeded:
            transfer(max_bytes=len(content) - 1)
        self.assertEqual((exceeded.exception.reason, exceeded.exception.retryable),
                         ("relay_exceeds_max_bytes", False))
        source.unlink()
        source.mkdir()
        with self.assertRaises(RelayError) as missing:
            transfer()
        self.assertEqual((missing.exception.reason, missing.exception.retryable), ("relay_missing_source", False))

    @staticmethod
    def archive(entries):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as archive:
            for name, kind, content in entries:
                member = tarfile.TarInfo(name)
                member.type = kind
                if kind == tarfile.REGTYPE:
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
                else:
                    member.linkname = content
                    archive.addfile(member)
        return output.getvalue()

    def test_tar_safety_and_valid_outputs(self):
        for name, kind, content in [
            ("../escape", tarfile.REGTYPE, b"bad"),
            ("/etc/passwd", tarfile.REGTYPE, b"bad"),
            ("symlink", tarfile.SYMTYPE, "../escape"),
            ("hardlink", tarfile.LNKTYPE, "target"),
            ("big", tarfile.REGTYPE, b"x" * (1024 * 1024 + 1)),
        ]:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    safe_extract_tar_bytes(self.archive([(name, kind, content)]), self.root / "bad", max_mb=1)
        self.assertFalse((self.root / "escape").exists())
        outputs = {"diag_results.json": b"{}", "per_window_metrics.npz": b"test data"}
        safe_extract_tar_bytes(self.archive([(name, tarfile.REGTYPE, content)
                                             for name, content in outputs.items()]), self.root / "safe")
        for name, content in outputs.items():
            self.assertEqual((self.root / "safe" / name).read_bytes(), content)

    def test_pull_transport_reports_only_sorted_regular_members(self):
        remote = self.root / "remote-out"
        remote.mkdir()
        (remote / "empty-dir").mkdir()
        (remote / "z.txt").write_bytes(b"second")
        (remote / "a.txt").write_bytes(b"first")
        (remote / "omit.pt").write_bytes(b"excluded")
        transport = SshTransport(socket_dir=self.root / "sockets")
        dest = self.root / "local-out"
        with patch.object(transport, "_argv", return_value=["bash", "-c"]):
            result = transport.pull_outputs_tar(
                self.host, remote_out_dir=str(remote), local_dest_dir=dest, excludes=("*.pt",),
            )
        self.assertTrue(result.ok, result.error or result.stderr)
        self.assertEqual(result.members, [
            {"relative_path": name, "size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
            for name, content in (("a.txt", b"first"), ("z.txt", b"second"))
        ])
        self.assertFalse((dest / "omit.pt").exists())

    def test_local_wrapper_cuda_and_done_marker_skip(self):
        transport = SshTransport(socket_dir=self.root / "sockets")
        task = TaskSpec("job", "unused", done_markers=("diag_results.json",))
        out_dir = self.root / "out"
        out_dir.mkdir()
        for n in (1, 2):
            attempt_dir = self.root / f"attempt-{n}"
            attempt_dir.mkdir()
            cmd = ('printf "%s" "$CUDA_VISIBLE_DEVICES" > "$OUT_DIR/diag_results.json"'
                   if n == 1 else "exit 99")
            env, wrapper = transport.build_remote_wrapper(
                host=self.host, task=task, run_id="local", out_dir=str(out_dir),
                attempt_dir=str(attempt_dir), gpu_ids=[3, 6], rendered_cmd=cmd,
            )
            (attempt_dir / "env.sh").write_text(env)
            subprocess.run(["sh", "-s"], input=wrapper, text=True, check=True, timeout=3)
            done = json.loads((attempt_dir / "done.json").read_text())
            self.assertEqual(done["exit_code"], 0)
            self.assertEqual(done["skipped_existing"], n == 2)
            self.assertEqual(list(attempt_dir.glob("*done*")), [attempt_dir / "done.json"])
            self.assertEqual((out_dir / "diag_results.json").read_text(), "3,6")

    def test_wrapper_shell_errors_and_ppu_cpu_environment(self):
        transport = SshTransport(socket_dir=self.root / "sockets")
        for first_line, enabled, host_value, task_env, expected, exit_code in (
            ("false", False, {}, {}, "1", 1),
            ("true", False, {}, {}, "1", 0),
            ("false", True, {"PYTHONUNBUFFERED": "host"}, {}, "host", 0),
            ("false", False, {"PYTHONUNBUFFERED": "host"},
             {"PYTHONUNBUFFERED": "task", "DISPATCH_ALLOW_SHELL_ERRORS": "1"}, "task", 0),
        ):
            with self.subTest(first_line=first_line, enabled=enabled, task_env=task_env):
                host = replace(self.host, accelerator="ppu", env=host_value,
                               setup_cmd='test -z "$UNSET_DISPATCH_TEST_VARIABLE"')
                task = TaskSpec("job", "unused", gpus=0, allow_shell_errors=enabled, env=task_env)
                env, wrapper = transport.build_remote_wrapper(
                    host=host, task=task, run_id="local", out_dir=str(self.root),
                    attempt_dir=str(self.root), gpu_ids=[],
                    rendered_cmd=f"{first_line}\n"
                                 'printf "%s,%s,%s\n" "$PYTHONUNBUFFERED" "${CUDA_VISIBLE_DEVICES-unset}" '
                                 '"${PPU_VISIBLE_DEVICES-unset}"',
                )
                self.assertTrue(wrapper.startswith("#!/usr/bin/env bash\n"))
                (self.root / "env.sh").write_text(env)
                result = subprocess.run(["sh", "-s"], input=wrapper, text=True, timeout=3)
                self.assertEqual(result.returncode, exit_code)
                done = json.loads((self.root / "done.json").read_text())
                self.assertEqual(done["exit_code"], exit_code)
                self.assertEqual((self.root / "task.log").read_text().splitlines(),
                                 [] if exit_code else [f"{expected},,"])

    def test_preflight_uses_bash_and_disables_nounset_for_setup(self):
        def loopback(argv, **kwargs):
            return subprocess.run(["/bin/sh", "-c", argv[-1]], **kwargs)

        transport = SshTransport(socket_dir=self.root / "sockets", runner=loopback)
        host = replace(self.host, setup_cmd='[[ -z "$UNSET_DISPATCH_TEST_VARIABLE" ]]')
        result = transport.run_preflight(host, "printf ready")
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(result.stdout, "ready")

    def test_local_probe_cpu_and_nvidia_unsupported_fields(self):
        def execute(host, env=None):
            request = build_probe_request(host, [])
            result = subprocess.run([sys.executable, "-I", "-B", "-c", REMOTE_PROBE_SCRIPT],
                                    input=json.dumps(request), text=True, capture_output=True,
                                    env=env, timeout=4, check=True)
            return parse_probe_response(host, result.stdout)

        cpu = execute(HostConfig("cpu", self.host.ssh_target, str(self.root), accelerator="cpu"))
        self.assertTrue(cpu.ok)
        self.assertEqual(cpu.gpus, [])
        self.assertGreaterEqual(cpu.disk_free_gb, 0)
        smi = self.root / "nvidia-smi"
        smi.write_text("""#!/bin/sh
case "$1" in
    --query-gpu=*) printf '0, GPU-1, 24000, 8700, [Not Supported]\n' ;;
    --query-compute-apps=*) printf 'GPU-1, [Not Supported], 8700\n' ;;
esac
""")
        smi.chmod(0o755)
        gpu = execute(self.host, {**os.environ, "PATH": f"{self.root}{os.pathsep}{os.defpath}"})
        self.assertTrue(gpu.ok)
        self.assertEqual(gpu.gpus[0].memory_used_mb, 8700)
        self.assertEqual(gpu.gpus[0].utilization_pct, 0)
        self.assertEqual(gpu.gpus[0].external_pids, [])
        self.assertTrue(gpu.gpus[0].external_busy)


class SchedulerCoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def host(self, host_id="a", **options):
        return HostConfig(host_id, f"worker@{host_id}.example.invalid", str(self.root / host_id), **options)

    def runtime(self, hosts, tasks):
        cluster = ClusterConfig({host.id: host for host in hosts})
        manifest = DispatchManifest(tuple(tasks), run_id="offline")
        specs = {task.id: task for task in manifest.tasks}
        state = init_run_state(cluster, manifest, cluster_path="cluster.json", manifest_path="tasks.json", now=0)
        advance_dag_states(state, specs, 0)
        return cluster, manifest, specs, state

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
        proc = self.root / "proc"
        descriptors = proc / "21" / "fd"
        descriptors.mkdir(parents=True)
        (descriptors / "3").symlink_to("/dev/alixpu_ppu0")

        host = self.host(accelerator="ppu", env={"PATH": str(bin_dir), "PPU_SDK": str(self.root)})
        attempt = {"task_id": "job", "attempt": 1, "pgid": 20, "attempt_dir": str(self.root),
                   "out_dir": str(self.root), "done_markers": [], "gpu_ids": [0]}
        request = build_probe_request(host, [attempt])
        namespace = {}
        exec(REMOTE_PROBE_SCRIPT, namespace)
        holders = namespace["count_managed_gpu_holders"]
        namespace["count_managed_gpu_holders"] = lambda processes, pgids, index: holders(
            processes, pgids, index, proc,
        )
        namespace["parse_processes"] = lambda: {21: 20}
        output = io.StringIO()
        namespace["print"] = output.write
        with patch.dict(os.environ, {"PATH": str(self.root)}, clear=True):
            namespace["main"](request)
            self.assertEqual(os.environ["PATH"], str(self.root))
            self.assertNotIn("PPU_SDK", os.environ)
            with patch.dict(namespace, {"parse_processes": Mock(side_effect=RuntimeError)}):
                with self.assertRaises(RuntimeError):
                    namespace["main"](request)
            self.assertEqual(os.environ["PATH"], str(self.root))
            self.assertNotIn("PPU_SDK", os.environ)

        raw = output.getvalue()
        self.assertNotIn("probe_warning", json.loads(raw))
        snapshot = parse_probe_response(host, raw)
        self.assertTrue(snapshot.ok)
        self.assertEqual(snapshot.gpus, [
            GpuSlotSnapshot(0, memory_total_mb=32768, memory_used_mb=4600, utilization_pct=37,
                            external_pids=[902], external_busy=True),
        ])

    def test_ppu_probe_falls_back_and_honors_custom_command(self):
        namespace = {}
        exec(REMOTE_PROBE_SCRIPT, namespace)
        gpu_query = namespace["GPU_QUERY"]
        compute_query = namespace["COMPUTE_QUERY"]
        ppu_query = ["--query-ppu=index,uuid,memory.total,memory.used,utilization.ppu",
                     "--format=csv,noheader,nounits"]
        ppu_compute_query = ["--query-compute-apps=ppu_uuid,pid,used_memory", "--format=csv,noheader,nounits"]
        proc = self.root / "proc"
        for pid in (41, 42):
            directory = proc / str(pid) / "fd"
            directory.mkdir(parents=True)
            (directory / "3").symlink_to("/dev/alixpu_ppu1")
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
                output = io.StringIO()
                namespace["print"] = output.write
                request = build_probe_request(host, [])
                request["managed_pgids"] = [20]
                namespace["main"](request)
                self.assertEqual([call.args[0] for call in namespace["capture"].call_args_list], expected_calls)
                raw = output.getvalue()
                self.assertEqual(json.loads(raw).get("probe_warning"), warning)
                self.assertEqual(parse_probe_response(host, raw).gpus, [expected_slot])

    def test_pid_namespace_probe_accounts_for_managed_device_holders(self):
        host = self.host()
        namespace = {}
        exec(REMOTE_PROBE_SCRIPT, namespace)
        proc = self.root / "proc"
        for pid in (21, 33):
            directory = proc / str(pid) / "fd"
            directory.mkdir(parents=True)
            for fd in ("3", "4"):
                (directory / fd).symlink_to("/dev/nvidia0")
        (proc / "21" / "fd" / "5").symlink_to("/dev/nvidiactl")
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
                output = io.StringIO()
                namespace["print"] = lambda value: output.write(value)
                namespace["main"](request)
                snapshot = parse_probe_response(host, output.getvalue())
                self.assertTrue(snapshot.ok)
                self.assertEqual(snapshot.gpus[0].external_pids, pids)
                self.assertIs(snapshot.gpus[0].external_busy, busy)

    def test_disconnected_mount_probe_blocks_scheduler_until_recovery(self):
        namespace = {}
        exec(REMOTE_PROBE_SCRIPT, namespace)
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

        class ProbeTransport:
            def run_remote(self, host, command, *, timeout_s):
                result = subprocess.run(command, shell=True, text=True, capture_output=True, timeout=timeout_s)
                return SshResult(result.returncode == 0, result.returncode, result.stdout, result.stderr, 0.0)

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
        snapshot = probe_host(ProbeTransport(), cpu_host, [], marker_checks=marker_checks)
        self.assertTrue(snapshot.ok)
        self.assertEqual(snapshot.existing_done_tasks, [])
        (out_dir / "summary").touch()
        snapshot = probe_host(ProbeTransport(), cpu_host, [], marker_checks=marker_checks)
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
                self.host(**{key: value})
        for key in ("log_stall_grace_s", "max_drain_wait_s"):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                TaskSpec("a", "true", **{key: 0})
        self.assertIsNone(HostRuntime.from_dict({"state": "preflight_failed"}).next_preflight_at)
        self.assertEqual(HostRuntime.from_dict({}).preflight_failures, 0)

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

    def test_gang_can_dispatch_elsewhere_and_release_original_reservation(self):
        cluster, specs, state = self.gang_runtime(4)
        plan_dispatches(state, cluster, specs, state.run_id, 2)
        state.tasks["long"].state = "completed"
        assignments, events = plan_dispatches(state, cluster, specs, state.run_id, 3)
        self.assertEqual([(a.task_id, a.host_id) for a in assignments], [("gang", "b"), ("single", "a")])
        self.assertEqual([(event.kind, event.host_id) for event in events], [("host_drain_released", "a")])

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

    def test_additional_tasks_load_and_layer_manifest_defaults(self):
        cluster = ClusterConfig({"a": self.host(vars={"workspace": "/work"})})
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
        cluster = ClusterConfig({"a": self.host()})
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

    def test_probe_log_metadata_validation_and_legacy_defaults(self):
        host = self.host()
        namespace = {}
        exec(REMOTE_PROBE_SCRIPT, namespace)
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

    def test_dispatch_start_accepts_relaying_task(self):
        cluster, _, specs, state = self.runtime([self.host(accelerator="cpu")], [TaskSpec("job", "true", gpus=0)])
        assignments, _ = plan_dispatches(state, cluster, specs, state.run_id, 0)
        mark_task_relaying(state, assignments[0], 0)
        mark_dispatch_started(state, assignments[0], 1, pgid=20)
        self.assertEqual(state.tasks["job"].state, "running")
        self.assertEqual(state.tasks["job"].active_attempt.pgid, 20)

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
