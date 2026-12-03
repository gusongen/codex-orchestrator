"""Offline loopback and filesystem tests for SSH transport."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    from ._remote_support import DispatchTestBase, FileTestBase, RemoteProbeHarness
except ImportError:
    from _remote_support import DispatchTestBase, FileTestBase, RemoteProbeHarness

from codex_orch.remote.controller import RemoteController
from codex_orch.remote.gpu_probe import REMOTE_PROBE_SCRIPT, build_probe_request, parse_probe_response
from codex_orch.remote.models import AttemptProbeStatus, GpuSlotSnapshot, HostConfig, HostProbeSnapshot, TaskSpec
from codex_orch.remote.ssh_transport import (
    ControlSocketManager, RelayError, SshResult, SshTransport, _LOOKUP_SUBMISSION, _RELAY_REMOTE,
    compute_file_sha256, host_key_diagnostic, safe_extract_tar_bytes,
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds=1):
        self.now += seconds


class FakeClusterTransport:
    """Simulate independent GPU leases and attempt observations at logical times."""

    def __init__(self):
        self.clock = Clock()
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
        self.attempts[key] = dict(host=host.id, gpus=list(gpu_ids),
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


class SimulatedDispatchTestBase(DispatchTestBase):
    transport_factory = FakeClusterTransport


class SshSubmissionRecoveryTests(SimulatedDispatchTestBase):
    def test_ssh_submission_lookup_recovers_ambiguous_launch(self):
        for immediate in (True, False):
            with self.subtest_run(str(immediate), immediate=immediate):
                tasks = [self.task("job", 100)]
                if not immediate:
                    tasks.append(self.task("next"))
                self.start_run(tasks, {"a": self.host(count=1)}, tick=False)
                original = self.transport.launch_detached
                response = {"ok": True, "found": True} if immediate else {"ok": False, "error": "unreachable"}
                pgids = []

                def launch(*args, **kwargs):
                    ok, pgid, _ = original(*args, **kwargs)
                    self.assertTrue(ok)
                    pgids.append(pgid)
                    if immediate:
                        response["pgid"] = pgid
                    return False, None, "SSH launch timed out" if immediate else "SSH connection dropped"

                with patch.object(self.transport, "launch_detached", side_effect=launch) as submit, \
                        patch.object(self.transport, "lookup_submission", create=True, return_value=response) as lookup:
                    first = self.tick()
                    lookup.assert_called_once()
                    if immediate:
                        self.assertEqual(first["dispatched"][0]["pgid"], pgids[0])
                    else:
                        self.assertEqual(first["task_counts"], {"ready": 1, "submitting": 1})
                        self.assertEqual(self.tick(1)["dispatched"], [])
                        self.assertEqual(lookup.call_count, 2)
                        self.assertEqual([row[2] for row in self.transport.calls if row[0] == "probe"], [[], []])
                        self.transport.unreachable.add("a")
                        with patch.object(self.controller, "_spawn", return_value=987654) as spawn:
                            self.assertTrue(self.controller.start_detached(self.run_dir, None, None, resume=True)["ok"])
                            spawn.assert_called_once()
                        self.transport.unreachable.clear()
                        response.update(ok=True, found=True, pgid=pgids[0])
                        self.assertEqual(self.tick(1)["task_counts"], {"ready": 1, "running": 1})
                    submit.assert_called_once()
                attempts = self.status()["tasks"]["job"]["attempts"]
                self.assertEqual([attempt["pgid"] for attempt in attempts], pgids)


class HostKeyDiagnosticTests(unittest.TestCase):
    def test_recognizes_openssh_signatures_and_preserves_the_message(self):
        host = HostConfig("dsw", "worker@rebuilt.example.invalid", "/work", ssh_port=2209)
        for message in (
            "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\n",
            "Host key verification failed.\n",
            "Offending ED25519 key in /etc/ssh/ssh_known_hosts:7\n",
            "@ WARNING: POSSIBLE DNS SPOOFING DETECTED! @\n",
        ):
            with self.subTest(message=message):
                diagnostic = host_key_diagnostic(host, message)
                self.assertTrue(diagnostic.startswith(message))
                for phrase in ("dsw", "ssh_target=worker@rebuilt.example.invalid", "ssh_port=2209",
                               "host key fingerprint", "trusted channel", "known_hosts"):
                    self.assertIn(phrase, diagnostic)
        self.assertIsNone(host_key_diagnostic(host, "ssh: connect to host: Connection refused"))
        raw = "Host key verification failed."
        self.assertEqual(host_key_diagnostic(host, "generic failure", raw), host_key_diagnostic(host, raw))


class LocalTransportTests(FileTestBase):
    temp_options = {"dir": "/tmp", "prefix": "rd-"}

    def setUp(self):
        super().setUp()
        self.host = HostConfig("a", "worker@a.example.invalid", str(self.root))
        self.transport = SshTransport(socket_dir=self.root / "sockets")

    @staticmethod
    def run_remote_python(argv, *, shell, stdin=None, stdout=None, capture_output=False, **options):
        executable, flag, script, *args = shlex.split(argv[-1])
        assert (executable, flag) == ("python3", "-c") and shell is False
        assert script in (_LOOKUP_SUBMISSION, _RELAY_REMOTE)
        capture = io.StringIO()
        stdin = None if stdin == subprocess.DEVNULL else SimpleNamespace(buffer=stdin)
        stdout = capture if capture_output else SimpleNamespace(buffer=stdout)
        code, namespace = 0, {}
        with patch.multiple(sys, argv=["-c", *args], stdin=stdin, stdout=stdout):
            try:
                exec(script, namespace)
            except SystemExit as exc:
                code = exc.code
            finally:
                # The real lookup process closes its launch lock when it exits.
                if "lock" in namespace:
                    os.close(namespace["lock"])
        return subprocess.CompletedProcess(argv, code, capture.getvalue().encode() if capture_output else None, b"")

    def test_ssh_submission_lookup_and_idempotent_launch(self):
        transport = self.transport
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
                    f'for ((i=0; i<120; i++)); do [ ! -f {shlex.quote(str(release))} ] || break; sleep 0.05; done'
                )
                kwargs = {"task": task, "run_id": "run", "out_dir": str(out_dir),
                          "attempt_dir": str(attempt_dir), "gpu_ids": [], "rendered_cmd": cmd,
                          "submission_key": "run:job:a1"}

                def remote(host, command, **options):
                    if fallback and command.startswith("if command -v python3"):
                        command = command.replace("if command -v python3 >/dev/null 2>&1; then", "if false; then", 1)
                        # Keep the real launch-record handshake with a shorter polling interval.
                        command = command.replace("            sleep 1\n", "            sleep 0.05\n")
                        command = f"PATH={shlex.quote(str(bin_dir))}:\"$PATH\"\n{command}"
                    return run_remote(host, command, **options)

                def lookup(key=kwargs["submission_key"], *, real=False):
                    def read():
                        return transport.lookup_submission(self.host, attempt_dir=str(attempt_dir), submission_key=key)

                    if real:
                        return read()
                    with patch.object(transport, "_runner", new=self.run_remote_python):
                        return read()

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
                        self.assertEqual(lookup(real=not fallback),
                                         {"ok": True, "found": True, "pgid": pgid, "done_payload": None})
                        self.assertFalse(lookup("other:key:a1")["found"])
                        self.assertEqual(transport.launch_detached(self.host, **kwargs), (True, pgid, None))
                    finally:
                        release.touch()
                    wait_for(attempt_dir / "done.json")
                    self.assertEqual(lookup()["done_payload"]["submission_key"], kwargs["submission_key"])
                    self.assertEqual(transport.launch_detached(self.host, **kwargs), (True, pgid, None))
                    self.assertEqual(started.read_text().splitlines(), ["start"])

    def test_control_socket_length_and_mode(self):
        manager = ControlSocketManager(self.root / "sockets")
        self.assertLess(len(os.fsencode(manager.control_path().replace("%C", "0" * 40))), 104)
        self.assert_mode(manager.sock_dir, 0o700)

    def test_controller_control_sockets_are_private_per_run(self):
        controller = RemoteController()
        paths = [self.root / name for name in ("run-a", "run-b")]
        with ThreadPoolExecutor(2) as pool:
            run_a, run_b = pool.map(controller._transport_for, paths)
        base = Path(f"/tmp/co-ssh-{os.geteuid()}")
        self.assert_mode(base, 0o700)
        sockets = []
        for path, transport in zip(paths, (run_a, run_b)):
            manager = transport._sockets
            self.addCleanup(manager.sock_dir.rmdir)
            digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:10]
            self.assertEqual(manager.sock_dir, base / digest)
            self.assert_mode(manager.sock_dir, 0o700)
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
        self.assert_mode(cache, 0o600)
        self.assert_mode(cache.parent, 0o700)
        with patch.object(transport, "_runner", new=self.run_remote_python):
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
        transport = self.transport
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

    def run_wrapper(self, host, task, out_dir, attempt_dir, gpu_ids, cmd, *, exit_code=0):
        env, wrapper = self.transport.build_remote_wrapper(
            host=host, task=task, run_id="local", out_dir=str(out_dir), attempt_dir=str(attempt_dir),
            gpu_ids=gpu_ids, rendered_cmd=cmd,
        )
        self.assertTrue(wrapper.startswith("#!/usr/bin/env bash\n"))
        (attempt_dir / "env.sh").write_text(env)
        result = subprocess.run(["sh", "-s"], input=wrapper, text=True, timeout=3)
        self.assertEqual(result.returncode, exit_code)
        done = json.loads((attempt_dir / "done.json").read_text())
        self.assertEqual(done["exit_code"], exit_code)
        return done

    def test_local_wrapper_cuda_and_done_marker_skip(self):
        task = TaskSpec("job", "unused", done_markers=("diag_results.json",))
        out_dir = self.root / "out"
        out_dir.mkdir()
        for n in (1, 2):
            attempt_dir = self.root / f"attempt-{n}"
            attempt_dir.mkdir()
            cmd = ('printf "%s" "$CUDA_VISIBLE_DEVICES" > "$OUT_DIR/diag_results.json"'
                   if n == 1 else "exit 99")
            done = self.run_wrapper(self.host, task, out_dir, attempt_dir, [3, 6], cmd)
            self.assertEqual(done["skipped_existing"], n == 2)
            self.assertEqual(list(attempt_dir.glob("*done*")), [attempt_dir / "done.json"])
            self.assertEqual((out_dir / "diag_results.json").read_text(), "3,6")

    def test_wrapper_shell_errors_and_ppu_cpu_environment(self):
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
                cmd = (f"{first_line}\n"
                       'printf "%s,%s,%s\n" "$PYTHONUNBUFFERED" "${CUDA_VISIBLE_DEVICES-unset}" '
                       '"${PPU_VISIBLE_DEVICES-unset}"')
                self.run_wrapper(host, task, self.root, self.root, [], cmd, exit_code=exit_code)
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
        cpu_host = replace(self.host, id="cpu", accelerator="cpu")
        cpu = parse_probe_response(cpu_host, RemoteProbeHarness.run(build_probe_request(cpu_host, [])))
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
        result = subprocess.run([sys.executable, "-I", "-B", "-c", REMOTE_PROBE_SCRIPT],
                                input=json.dumps(build_probe_request(self.host, [])), text=True,
                                capture_output=True, timeout=4, check=True,
                                env={**os.environ, "PATH": f"{self.root}{os.pathsep}{os.defpath}"})
        gpu = parse_probe_response(self.host, result.stdout)
        self.assertTrue(gpu.ok)
        self.assertEqual(gpu.gpus[0].memory_used_mb, 8700)
        self.assertEqual(gpu.gpus[0].utilization_pct, 0)
        self.assertEqual(gpu.gpus[0].external_pids, [])
        self.assertTrue(gpu.gpus[0].external_busy)


if __name__ == "__main__":
    unittest.main()
