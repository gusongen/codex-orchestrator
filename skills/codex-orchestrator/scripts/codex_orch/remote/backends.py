"""Execution adapters for the remote dispatch controller."""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

from ..env import build_child_env, redact_secrets
from .gpu_probe import probe_host
from .models import AttemptProbeStatus, GpuSlotSnapshot, HostConfig, HostProbeSnapshot, TaskSpec, ValidationError
from .ssh_transport import SshResult, SshTransport


@runtime_checkable
class ExecutionBackend(Protocol):
    kind: str

    def preflight(self, rendered_cmd: str, *, timeout_s: float = 120.0) -> SshResult: ...
    def probe(
        self, active_attempts: Sequence[dict[str, Any]], *, timeout_s: float = 25.0,
        marker_checks: Sequence[dict[str, Any]] = (),
    ) -> HostProbeSnapshot: ...
    def sync(self, *, local_dir: Path, remote_dir: str, **kwargs: Any) -> SshResult: ...
    def launch(
        self, *, task: TaskSpec, run_id: str, out_dir: str, attempt_dir: str,
        gpu_ids: Sequence[int], rendered_cmd: str,
    ) -> tuple[bool, int | str | None, str | None]: ...
    def kill(self, target: int | str) -> SshResult: ...
    def pull(self, *, remote_out_dir: str, local_dest_dir: Path, **kwargs: Any) -> SshResult: ...
    def mirror(self, *, remote_out_dir: str, remote_mirror_dir: str, **kwargs: Any) -> SshResult: ...
    def close(self) -> None: ...


class SshHostBackend:
    kind = "ssh_host"

    def __init__(self, host: HostConfig, transport: SshTransport, *, probe_fn: Callable = probe_host):
        self.host = host
        self.transport = transport
        self.probe_fn = probe_fn

    def preflight(self, rendered_cmd, *, timeout_s=120.0):
        return self.transport.run_preflight(self.host, rendered_cmd, timeout_s=timeout_s)

    def probe(self, active_attempts, **kwargs):
        return self.probe_fn(self.transport, self.host, active_attempts, **kwargs)

    def sync(self, **kwargs):
        return self.transport.sync_directory_tar(self.host, **kwargs)

    def launch(self, **kwargs):
        return self.transport.launch_detached(self.host, **kwargs)

    def kill(self, pgid):
        return self.transport.kill_pgid(self.host, pgid)

    def pull(self, **kwargs):
        return self.transport.pull_outputs_tar(self.host, **kwargs)

    def mirror(self, *, remote_out_dir, remote_mirror_dir, **kwargs):
        return self.transport.mirror_remote_outputs(
            self.host, out_dir=remote_out_dir, mirror_dir=remote_mirror_dir, **kwargs,
        )

    def close(self):
        close_host = getattr(self.transport, "close_host", None)
        if close_host is None:
            self.transport.close_all([self.host])
        else:
            close_host(self.host)


class BatchCliBackend:
    kind = "batch_cli"

    def __init__(self, host: HostConfig):
        if host.backend != self.kind:
            raise ValidationError("BatchCliBackend requires backend='batch_cli'.")
        self.host = host

    def _invoke(self, action, *, call_timeout=None, **fields):
        host = self.host
        settings = host.backend_config
        argv = settings.get("adapter_argv")
        if not argv:
            return SshResult(False, 6, "", "", 0, error="batch_cli host requires backend_config.adapter_argv"), {}
        timeout = settings.get("timeout_s", 60.0)
        if call_timeout is not None:
            timeout = min(timeout, call_timeout)
        payload = {
            "protocol_version": "1", "action": action, "host_id": host.id,
            "work_root": host.work_root, "accelerator": host.accelerator,
            "gpu_ids": host.gpu_ids, "env": host.env, "vars": host.vars,
            "setup_cmd": host.setup_cmd, "config": settings.get("config", {}), **fields,
        }
        started = time.monotonic()

        def result(ok, code, stderr="", *, error=None, timed_out=False, unsupported=False):
            return SshResult(
                ok, code, "", redact_secrets(stderr), time.monotonic() - started,
                timed_out=timed_out, error=redact_secrets(error) if error else None,
                unsupported=unsupported,
            )

        try:
            process = subprocess.run(
                [*(os.path.expanduser(arg) for arg in argv), action],
                input=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                capture_output=True, shell=False, timeout=timeout,
                env={**build_child_env(), **settings.get("env", {})},
            )
        except subprocess.TimeoutExpired as exc:
            return result(False, 124, (exc.stderr or b"").decode("utf-8", "replace"),
                          error=f"batch_cli {action} timed out", timed_out=True), {}
        except (OSError, ValueError, OverflowError) as exc:
            return result(False, 6, error=f"batch_cli {action} could not invoke adapter: {exc}"), {}
        stderr = process.stderr.decode("utf-8", "replace")
        if process.returncode:
            return result(False, process.returncode, stderr,
                          error=f"batch_cli {action} adapter exited with status {process.returncode}"
                                + (f": {stderr.strip()}" if stderr.strip() else "")), {}
        try:
            reply = json.loads(process.stdout.decode("utf-8"))
            if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
                raise ValueError
        except (ValueError, RecursionError):
            return result(False, 6, stderr, error=f"batch_cli {action} returned an invalid JSON response"), {}
        ok = reply["ok"]
        error = reply.get("error")
        return result(ok, 0 if ok else 6, stderr,
                      error=None if ok else (error if isinstance(error, str) and error else
                                             stderr.strip() or f"batch_cli {action} failed"),
                      unsupported=not ok and reply.get("unsupported") is True), reply

    def preflight(self, rendered_cmd, *, timeout_s=None):
        timeout = self.host.backend_config.get("timeout_s", 60.0) if timeout_s is None else timeout_s
        return self._invoke("preflight", call_timeout=timeout, rendered_cmd=rendered_cmd, timeout_s=timeout)[0]

    def probe(self, active_attempts, *, timeout_s=None, marker_checks=()):
        timeout = self.host.backend_config.get("timeout_s", 60.0) if timeout_s is None else timeout_s
        result, reply = self._invoke(
            "probe", call_timeout=timeout, active_attempts=list(active_attempts),
            marker_checks=list(marker_checks), timeout_s=timeout,
        )
        disk = reply.get("disk_free_gb")
        mount_error = reply.get("mount_error")
        warning = reply.get("warning")
        try:
            if disk is not None and (type(disk) not in (int, float) or not math.isfinite(disk) or disk < 0):
                raise ValueError
            gpus = reply.get("gpus")
            if gpus is None:
                indices = self.host.gpu_ids
                if self.host.accelerator == "cpu":
                    indices = ()
                elif indices is None:
                    indices = range(self.host.backend_config.get("max_concurrent_jobs", 1))
                gpus = [GpuSlotSnapshot(index) for index in indices]
            else:
                gpus = self._parse_slots(gpus)
            attempts = self._parse_attempts(reply.get("attempts", {}))
            existing = reply.get("existing_done_tasks", [])
            if not isinstance(existing, list) or not all(isinstance(item, str) for item in existing):
                raise ValueError
        except (ValueError, TypeError, OverflowError, ValidationError):
            return HostProbeSnapshot(self.host.id, False, error="batch_cli probe returned invalid status data")
        return HostProbeSnapshot(
            self.host.id, result.ok, disk, gpus, attempts, existing,
            redact_secrets(mount_error) if isinstance(mount_error, str) else None,
            redact_secrets(warning) if isinstance(warning, str) else None, result.error,
        )

    @staticmethod
    def _parse_slots(data):
        if not isinstance(data, list):
            raise ValueError
        slots = [GpuSlotSnapshot.from_dict(slot) for slot in data]
        for slot in slots:
            if any(type(value) is not int or value < 0 for value in (
                slot.index, slot.memory_total_mb, slot.memory_used_mb, slot.utilization_pct,
            )):
                raise ValueError
            if (type(slot.external_busy) is not bool or not isinstance(slot.external_pids, list)
                    or any(type(pid) is not int for pid in slot.external_pids)):
                raise ValueError
        if len({slot.index for slot in slots}) != len(slots):
            raise ValueError
        return slots

    @staticmethod
    def _parse_attempts(data):
        if not isinstance(data, dict):
            raise ValueError
        attempts = {}
        for task_id, entry in data.items():
            if not isinstance(entry, dict):
                raise ValueError
            state = entry.get("job_state")
            if state == "pending":
                state = "queued"
            if state not in ("queued", "running", "succeeded", "failed", "cancelled"):
                raise ValueError
            exit_code = None
            if state == "succeeded":
                exit_code = 0
            elif state == "failed":
                reported = entry.get("exit_code")
                exit_code = reported if type(reported) is int and reported else 1
            elif state == "cancelled":
                exit_code = 143
            tail, size, mtime = entry.get("log_tail", ""), entry.get("log_size"), entry.get("log_mtime")
            attempt = entry.get("attempt")
            if (not isinstance(tail, str) or (size is not None and (type(size) is not int or size < 0))
                    or (mtime is not None and (type(mtime) not in (int, float) or not math.isfinite(mtime)))
                    or (attempt is not None and type(attempt) is not int)):
                raise ValueError
            attempts[task_id] = AttemptProbeStatus(
                pgid_alive=state in ("queued", "running"),
                done_payload=None if exit_code is None else {"exit_code": exit_code},
                done_markers_present=bool(entry.get("done_markers_present", state == "succeeded")),
                log_tail=redact_secrets(tail), attempt=attempt, log_size=size, log_mtime=mtime,
                job_state=state,
            )
        return attempts

    def launch(self, *, task, run_id, out_dir, attempt_dir, gpu_ids, rendered_cmd):
        result, reply = self._invoke(
            "submit", task_id=task.id, task_name=task.name, run_id=run_id, out_dir=out_dir,
            attempt_dir=attempt_dir, gpus=task.gpus, gpu_ids=list(gpu_ids), rendered_cmd=rendered_cmd,
            task_env=task.env, done_markers=task.done_markers, timeout_s=task.timeout_s,
            allow_shell_errors=task.allow_shell_errors,
        )
        if not result.ok:
            return False, None, result.error
        job_id = reply.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            return False, None, "batch_cli submit requires a non-empty job_id"
        return True, job_id, None

    def _timed_action(self, action, timeout_s, **payload):
        timeout = self.host.backend_config.get("timeout_s", 60.0) if timeout_s is None else timeout_s
        return self._invoke(action, call_timeout=timeout, timeout_s=timeout, **payload)[0]

    def kill(self, target, *, timeout_s=None):
        return self._timed_action("cancel", timeout_s, job_id=str(target))

    def pull(self, *, remote_out_dir, local_dest_dir, excludes=(), max_mb=1024, timeout_s=None):
        try:
            local_dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return SshResult(False, 6, "", "", 0, error=redact_secrets(str(exc)))
        return self._timed_action(
            "pull", timeout_s, remote_out_dir=remote_out_dir, local_dest_dir=str(local_dest_dir),
            excludes=excludes, max_mb=max_mb,
        )

    def sync(self, *, local_dir, remote_dir, excludes=(), timeout_s=None):
        return self._timed_action(
            "sync", timeout_s, local_dir=str(local_dir), remote_dir=remote_dir, excludes=excludes,
        )

    def mirror(self, *, remote_out_dir, remote_mirror_dir, excludes=(), timeout_s=None):
        return self._timed_action(
            "mirror", timeout_s, remote_out_dir=remote_out_dir, remote_mirror_dir=remote_mirror_dir,
        )

    def relay_pull(self, remote_src_path, local_cache_path, max_bytes):
        return self._invoke(
            "relay_pull", remote_src_path=remote_src_path,
            local_cache_path=str(local_cache_path), max_bytes=max_bytes,
        )[0]

    def relay_push(self, local_cache_path, remote_dst_path, stage_dst_path):
        return self._invoke(
            "relay_push", local_cache_path=str(local_cache_path),
            remote_dst_path=remote_dst_path, stage_dst_path=stage_dst_path,
        )[0]

    def close(self):
        pass


BatchCliBackendStub = BatchCliBackend


def backend_for_host(host: HostConfig, transport: SshTransport | None, *, probe_fn=probe_host) -> ExecutionBackend:
    if host.backend == "batch_cli":
        return BatchCliBackend(host)
    if transport is None:
        raise ValidationError("The ssh_host backend requires an SSH transport.")
    return SshHostBackend(host, transport, probe_fn=probe_fn)
