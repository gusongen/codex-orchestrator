"""Shared offline fixtures for remote dispatch, backend, and probe tests."""

from __future__ import annotations

import base64
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1] / "skills" / "codex-orchestrator"
SCRIPTS = SKILL / "scripts"
SHIM = SCRIPTS / "remote_dispatch.sh"
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))
try:
    from codex_orch.remote import backends, controller
    from codex_orch.remote.gpu_probe import REMOTE_PROBE_SCRIPT
    from codex_orch.remote.models import ClusterConfig, DispatchManifest, HostConfig
    from codex_orch.remote.scheduler import advance_dag_states, init_run_state
    from codex_orch.remote.ssh_transport import SshResult
finally:
    sys.path.remove(str(SCRIPTS))


def use_real_fsync(fn):
    fn._use_real_fsync = True
    return fn


def use_real_process_start(fn):
    fn._use_real_process_start = True
    return fn


class FileTestBase(unittest.TestCase):
    temp_options = {}

    def setUp(self):
        directory = tempfile.TemporaryDirectory(**self.temp_options)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def assert_mode(self, path, mode):
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, str(path))

    def install_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value


class DispatchTestBase(FileTestBase):
    """Isolate controller state using the transport factory supplied by the test suite."""

    def setUp(self):
        super().setUp()
        self.run_dir, self.cluster, self.manifest = (
            self.root / name for name in ("run", "cluster.json", "manifest.json")
        )
        self.clock, self.transport, self.controller = self.make_controller()
        self.install_patch(patch.dict(os.environ, {
            "PLUGIN_DATA": str(self.root / "codex-orchestrator"),
            "CODEX_ORCH_DISABLE_DISPATCH_REGISTRY": "1",
        }))
        os.environ.pop("CODEX_ORCH_PLUGIN_DATA", None)
        method = getattr(self, self._testMethodName, None)
        if not getattr(method, "_use_real_fsync", False):
            self.install_patch(patch.object(controller.os, "fsync", new=lambda fd: None))
        if not getattr(method, "_use_real_process_start", False):
            self.install_patch(patch.object(controller, "_process_start", new=lambda pid: "fixture-start"))

    def make_controller(self):
        transport = self.transport_factory()
        clock = transport.clock
        instance = controller.RemoteController(
            transport=transport, clock=clock, sleeper=clock.advance,
            probe_fn=lambda transport, host, active: transport.probe(host, active),
        )
        return clock, transport, instance

    @contextmanager
    def subtest_run(self, name, **params):
        with self.subTest(**(params or {"run": name})):
            clock, transport, instance = self.make_controller()
            with patch.multiple(self, run_dir=self.root / str(name), clock=clock,
                                transport=transport, controller=instance):
                yield

    @staticmethod
    def host(host_id="a", count=8, **options):
        return {"ssh_target": f"worker@{host_id}.example.invalid", "work_root": "/remote/work",
                "speed_weight": 2.0 if host_id == "a" else 1.0,
                "gpu_ids": list(range(count)), **options}

    @staticmethod
    def task(task_id, duration=1, **options):
        return {"id": task_id, "cmd": "true", "est_duration_s": duration, **options}

    def config(self, tasks, hosts=None, **manifest):
        if hosts is None:
            hosts = {"a": self.host(), "b": self.host("b")}
        self.cluster.write_text(json.dumps({"version": "1", "hosts": hosts}))
        self.manifest.write_text(json.dumps({"version": "1", "run_id": "offline", "tasks": tasks, **manifest}))

    def initialize(self, **kwargs):
        return self.controller.initialize_run(self.run_dir, self.cluster, self.manifest, **kwargs)

    def start_run(self, tasks, hosts=None, *, tick=True, **manifest):
        self.config(tasks, hosts, **manifest)
        initialized = self.initialize()
        return self.tick() if tick else initialized

    def tick(self, advance=0, **kwargs):
        self.clock.advance(advance)
        return self.controller.run_tick(self.run_dir, **kwargs)

    def status(self):
        return self.controller.status(self.run_dir)

    @property
    def run_args(self):
        return "--run-dir", self.run_dir

    @property
    def config_args(self):
        return "--cluster", self.cluster, "--manifest", self.manifest

    def cli(self, *args, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(controller, "RemoteController", return_value=self.controller), \
                patch.multiple(sys, stdout=stdout, stderr=stderr):
            code = controller.main(list(map(str, args)))
        self.assertEqual(code, expected, stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue()

    def write_tasks_file(self, tasks):
        path = self.root / "additional.json"
        path.write_text(json.dumps(tasks))
        return path

    def install_marker_probe(self, observed_on_host):
        requests = {}

        def probe(transport, host, active, *, marker_checks):
            requests[host.id] = marker_checks
            snapshot = transport.probe(host, active)
            snapshot.existing_done_tasks = [check["task_id"] for check in marker_checks
                                            if check["task_id"] in observed_on_host.get(host.id, ())]
            return snapshot

        self.controller.probe_fn = probe
        return requests

    def events(self):
        return [json.loads(line) for line in (self.run_dir / "events.jsonl").read_text().splitlines()]

    def event_kinds(self):
        return [event["kind"] for event in self.events()]


class RemoteProbeHarness:
    """Execute the probe in a namespace restored after each test or invocation."""

    @staticmethod
    @lru_cache(maxsize=1)
    def _namespace():
        namespace = {"__name__": "_remote_probe"}
        exec(REMOTE_PROBE_SCRIPT, namespace)
        return namespace

    @classmethod
    def isolated_namespace(cls):
        return patch.dict(cls._namespace())

    @staticmethod
    def make_proc_fds(root, devices_by_pid):
        proc = root / "proc"
        for pid, devices in devices_by_pid.items():
            descriptors = proc / str(pid) / "fd"
            descriptors.mkdir(parents=True)
            for fd, device in enumerate(devices, 3):
                (descriptors / str(fd)).symlink_to(device)
        return proc

    def run_remote(self, host, command, *, timeout_s):
        executable, flag, script, encoded = shlex.split(command)
        assert (executable, flag, script) == ("python3", "-c", REMOTE_PROBE_SCRIPT)
        return SshResult(True, 0, self.run(json.loads(base64.b64decode(encoded))), "", 0.0)

    @classmethod
    def run(cls, request):
        with cls.isolated_namespace() as namespace:
            output = io.StringIO()
            namespace["print"] = output.write
            namespace["main"](request)
            return output.getvalue()


class InProcessBatchAdapter:
    """Run the adapter at the subprocess boundary, including JSON encoding and decoding."""

    CONFIG = {"opaque": ["配置", {"setting": False}]}
    ENV = {"MOCK_ADAPTER_ENV": "enabled"}

    def __init__(self, root, fields, respond):
        self.fields, self.respond = fields, respond
        self.argv = [sys.executable, "-B", str(root / "mock adapter.py"), str(root)]
        self.controls = {}
        self.requests = []

    def patch(self):
        return patch.object(backends, "subprocess",
                            SimpleNamespace(run=self.run, TimeoutExpired=subprocess.TimeoutExpired))

    def host_config(self, **options):
        return {"backend": "batch_cli", "work_root": "/batch",
                "backend_config": {"adapter_argv": self.argv.copy(), "env": self.ENV,
                                   "max_concurrent_jobs": 2, "config": self.CONFIG}, **options}

    def calls(self, action):
        return [request for request in self.requests if request["action"] == action]

    def run(self, argv, *, input, capture_output, shell, timeout, env):
        action = argv[-1]
        assert argv[:-1] == self.argv and capture_output and shell is False
        assert env["MOCK_ADAPTER_ENV"] == self.ENV["MOCK_ADAPTER_ENV"]
        request = json.loads(input.decode("utf-8"))
        common = {"protocol_version", "action", "host_id", "work_root", "accelerator", "gpu_ids",
                  "env", "vars", "setup_cmd", "config", "timeout_s",
                  "max_concurrent_jobs", "workspace_dir"}
        additions = {
            "submit": {"nodes", "priority", "backend_overrides", "explicit_fields"},
            "server_dry_run": {"nodes", "priority", "backend_overrides", "explicit_fields", "server_dry_run"},
            "probe": {"all_managed_job_ids"},
        }
        optional = {"attempt", "submission_key"} if action == "submit" else set()
        assert request.keys() - optional == common | set(self.fields[action].split()) | additions.get(action, set()), request
        assert request["action"] == action and request["protocol_version"] == "1"
        expected_config = {**self.CONFIG, **request.get("backend_overrides", {})}
        if "envs" in request.get("backend_overrides", {}):
            expected_config["envs"] = {**self.CONFIG.get("envs", {}), **request["backend_overrides"]["envs"]}
        if action == "server_dry_run":
            expected_config["server_dry_run"] = True
        assert request["config"] == expected_config
        assert isinstance(request["host_id"], str) and request["host_id"]
        assert request["work_root"].startswith("/")
        assert request["accelerator"] in ("nvidia", "ppu", "cpu")
        ids = request["gpu_ids"]
        assert ids is None or (isinstance(ids, list) and all(type(index) is int for index in ids))
        assert isinstance(request["env"], dict) and isinstance(request["vars"], dict)
        assert request["setup_cmd"] is None or isinstance(request["setup_cmd"], str)
        if action not in ("submit", "server_dry_run"):
            assert 0 < timeout <= request["timeout_s"]
        elif optional & request.keys():
            assert type(request["attempt"]) is int and request["attempt"] > 0
            assert request["submission_key"] == f'{request["run_id"]}:{request["task_id"]}:a{request["attempt"]}'
        self.requests.append(request)
        code, reply = self.respond(action, request, self.controls)
        return subprocess.CompletedProcess(argv, code, json.dumps(reply).encode("utf-8"), b"")


class SchedulerTestBase(FileTestBase):
    def host(self, host_id="a", **options):
        return HostConfig(host_id, f"worker@{host_id}.example.invalid", str(self.root / host_id), **options)

    def runtime(self, hosts, tasks):
        cluster = ClusterConfig({host.id: host for host in hosts})
        manifest = DispatchManifest(tuple(tasks), run_id="offline")
        specs = {task.id: task for task in manifest.tasks}
        state = init_run_state(cluster, manifest, cluster_path="cluster.json", manifest_path="tasks.json", now=0)
        advance_dag_states(state, specs, 0)
        return cluster, manifest, specs, state
