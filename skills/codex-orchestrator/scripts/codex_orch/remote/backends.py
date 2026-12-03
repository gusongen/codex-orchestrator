"""Execution adapters for the remote dispatch controller."""

from __future__ import annotations

import inspect
import json
import math
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

from ..env import build_child_env, redact_secrets
from .gpu_probe import probe_host
from .models import AttemptProbeStatus, GpuSlotSnapshot, HostConfig, HostProbeSnapshot, TaskSpec, ValidationError
from .models import merge_backend_config
from .ssh_transport import DEFAULT_RELAY_MAX_BYTES, RelayError, SshResult, SshTransport


@dataclass(frozen=True)
class BackendCapabilities:
    supports_lookup_submission: bool = False
    supports_direct_relay: bool = False
    supports_ssh_target: bool = False
    requires_preflight: bool = False
    stages_inputs_via_relay: bool = False
    supports_marker_checks: bool = False


@runtime_checkable
class ExecutionBackend(Protocol):
    kind: str

    @property
    def capabilities(self) -> BackendCapabilities: ...
    def preflight(self, rendered_cmd: str, *, timeout_s: float = 120.0) -> SshResult: ...
    def probe(
        self, active_attempts: Sequence[dict[str, Any]], *, timeout_s: float = 25.0,
        marker_checks: Sequence[dict[str, Any]] = (),
    ) -> HostProbeSnapshot: ...
    def sync(self, *, local_dir: Path, remote_dir: str, **kwargs: Any) -> SshResult: ...
    def launch(
        self, *, task: TaskSpec, run_id: str, out_dir: str, attempt_dir: str,
        gpu_ids: Sequence[int], rendered_cmd: str, attempt: int | None = None,
        submission_key: str | None = None,
    ) -> tuple[bool, int | str | None, str | None]: ...
    def lookup_submission(
        self, *, task_id: str, attempt: int, attempt_dir: str, submission_key: str,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]: ...
    def kill(self, target: int | str) -> SshResult: ...
    def pull(self, *, remote_out_dir: str, local_dest_dir: Path, **kwargs: Any) -> SshResult: ...
    def mirror(self, *, remote_out_dir: str, remote_mirror_dir: str, **kwargs: Any) -> SshResult: ...
    def relay_pull(
        self, remote_src_path: str, local_cache_path: Path, max_bytes: int | None, *,
        timeout_s: float = 300.0,
    ) -> SshResult: ...
    def relay_push(
        self, local_cache_path: Path, remote_dst_path: str, stage_dst_path: str | None = None, *,
        timeout_s: float = 300.0,
    ) -> SshResult: ...
    def stage_local_input(self, src_path: str, dst_path: str, **kwargs: Any) -> bool: ...
    def close(self) -> None: ...


def cache_adapter_relay(backend: ExecutionBackend, remote_src_path: str, local_cache_path: Path,
                        max_bytes: int | None) -> SshResult:
    limit = DEFAULT_RELAY_MAX_BYTES if max_bytes is None else max_bytes
    local_cache_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".relay-", dir=local_cache_path.parent) as temporary:
        candidate = Path(temporary) / "file"
        result = backend.relay_pull(remote_src_path, candidate, limit)
        if not result.ok:
            return result
        if candidate.is_symlink() or not candidate.is_file():
            raise RelayError("Adapter did not produce a regular relay file.",
                             reason="relay_missing_source", retryable=False)
        if candidate.stat().st_size > limit:
            raise RelayError("Relay download exceeds the byte limit.",
                             reason="relay_exceeds_max_bytes", retryable=False)
        os.replace(candidate, local_cache_path)
        return result


class SshHostBackend:
    kind = "ssh_host"

    def __init__(self, host: HostConfig, transport: SshTransport, *, probe_fn: Callable = probe_host):
        if host.ssh_target == "auto":
            raise ValidationError(f"Resolve the AGENTS.md SSH endpoint for host {host.id!r} before using SSH.")
        self.host = host
        self.transport = transport
        self.probe_fn = probe_fn

    @property
    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            supports_lookup_submission=callable(getattr(self.transport, "lookup_submission", None)),
            supports_direct_relay=True, supports_ssh_target=True,
        )

    def preflight(self, rendered_cmd, *, timeout_s=120.0):
        return self.transport.run_preflight(self.host, rendered_cmd, timeout_s=timeout_s)

    def probe(self, active_attempts, **kwargs):
        return self.probe_fn(self.transport, self.host, active_attempts, **kwargs)

    def sync(self, **kwargs):
        return self.transport.sync_directory_tar(self.host, **kwargs)

    def launch(self, *, attempt=None, submission_key=None, **kwargs):
        if submission_key is not None:
            launch = self.transport.launch_detached
            try:
                inspect.signature(launch).bind_partial(self.host, submission_key=submission_key)
            except (TypeError, ValueError):
                pass
            else:
                kwargs["submission_key"] = submission_key
        return self.transport.launch_detached(self.host, **kwargs)

    def lookup_submission(self, *, task_id, attempt, attempt_dir, submission_key, timeout_s=30.0):
        if not self.capabilities.supports_lookup_submission:
            return {"ok": False, "unsupported": True}
        return self.transport.lookup_submission(
            self.host, attempt_dir=attempt_dir, submission_key=submission_key, timeout_s=timeout_s,
        )

    def kill(self, pgid):
        return self.transport.kill_pgid(self.host, pgid)

    def pull(self, **kwargs):
        return self.transport.pull_outputs_tar(self.host, **kwargs)

    def mirror(self, *, remote_out_dir, remote_mirror_dir, **kwargs):
        return self.transport.mirror_remote_outputs(
            self.host, out_dir=remote_out_dir, mirror_dir=remote_mirror_dir, **kwargs,
        )

    def relay_file(self, remote_src_path, destination, remote_dst_path, *, local_cache_path, max_bytes):
        return self.transport.relay_file(
            self.host, remote_src_path, destination.host, remote_dst_path,
            local_cache_path=local_cache_path, max_bytes=max_bytes,
        )

    def relay_pull(self, remote_src_path, local_cache_path, max_bytes, *, timeout_s=300.0):
        kwargs = {} if timeout_s == 300.0 else {"timeout_s": timeout_s}
        self.transport.download_relay_file(self.host, remote_src_path, local_cache_path, max_bytes, **kwargs)
        return SshResult(True, 0, "", "", 0)

    def relay_push(self, local_cache_path, remote_dst_path, stage_dst_path=None, *, timeout_s=300.0):
        kwargs = {} if timeout_s == 300.0 else {"timeout_s": timeout_s}
        self.transport.upload_relay_file(self.host, remote_dst_path, local_cache_path, **kwargs)
        if stage_dst_path and not self.stage_local_input(remote_dst_path, stage_dst_path):
            raise RelayError("Could not stage the relayed input.", reason="relay_stage_failed", retryable=True)
        return SshResult(True, 0, "", "", 0)

    def stage_local_input(self, src_path, dst_path):
        return self.transport.stage_local_input(self.host, src_path, dst_path)

    def close(self):
        close_host = getattr(self.transport, "close_host", None)
        if close_host is None:
            self.transport.close_all([self.host])
        else:
            close_host(self.host)


class BatchCliBackend:
    kind = "batch_cli"

    def __init__(self, host: HostConfig, *, workspace_dir=None):
        if host.backend != self.kind:
            raise ValidationError("BatchCliBackend requires backend='batch_cli'.")
        self.host = host
        self.workspace_dir = workspace_dir

    @property
    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            supports_lookup_submission=True, requires_preflight=True,
            stages_inputs_via_relay=True, supports_marker_checks=True,
        )

    def _invoke(self, action, *, call_timeout=None, **fields):
        host = self.host
        settings = host.backend_config
        argv = settings.get("adapter_argv")
        if not argv:
            return SshResult(False, 6, "", "", 0, error="batch_cli host requires backend_config.adapter_argv"), {}
        relay_timeout = call_timeout if action in ("relay_pull", "relay_push") else None
        timeout = settings.get("timeout_s", 60.0 if relay_timeout is None else relay_timeout)
        if call_timeout is not None:
            timeout = min(timeout, call_timeout)
        config = dict(fields.pop("config", settings.get("config", {})))
        if host.agents_md_path and "agents_file" not in config:
            agents_file = Path(host.agents_md_path).expanduser()
            if not agents_file.is_absolute():
                agents_file = (Path(self.workspace_dir or Path.cwd()).expanduser() / agents_file).resolve()
            config["agents_file"] = str(agents_file)
        payload = {
            "protocol_version": "1", "action": action, "host_id": host.id,
            "work_root": host.work_root, "accelerator": host.accelerator,
            "gpu_ids": host.gpu_ids, "env": host.env, "vars": host.vars,
            "setup_cmd": host.setup_cmd, "config": config, **fields,
            "max_concurrent_jobs": settings.get("max_concurrent_jobs", 1),
            "workspace_dir": str(self.workspace_dir) if self.workspace_dir is not None else None,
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

    def probe(self, active_attempts, *, timeout_s=None, marker_checks=(), all_managed_job_ids=None):
        timeout = self.host.backend_config.get("timeout_s", 60.0) if timeout_s is None else timeout_s
        result, reply = self._invoke(
            "probe", call_timeout=timeout, active_attempts=list(active_attempts),
            marker_checks=list(marker_checks), timeout_s=timeout,
            all_managed_job_ids=list(all_managed_job_ids or ()),
        )
        disk = reply.get("disk_free_gb")
        mount_error = reply.get("mount_error")
        warning = reply.get("warning")
        try:
            capacity = reply.get("cluster_capacity")
            if capacity is not None and not isinstance(capacity, dict):
                raise ValueError
            if disk is not None and (type(disk) not in (int, float) or not math.isfinite(disk) or disk < 0):
                raise ValueError
            gpus = reply.get("gpus")
            if gpus is None:
                indices = self.host.gpu_ids
                if self.host.accelerator == "cpu":
                    indices = ()
                elif indices is None:
                    indices = range(self.host.backend_config.get("max_concurrent_jobs", 1))
                gpus = [GpuSlotSnapshot(index, utilization_pct=None) for index in indices]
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
            cluster_capacity=capacity,
        )

    @staticmethod
    def _parse_slots(data):
        if not isinstance(data, list):
            raise ValueError
        slots = [GpuSlotSnapshot.from_dict(slot) for slot in data]
        for slot in slots:
            if any(type(value) is not int or value < 0 for value in (
                slot.index, slot.memory_total_mb, slot.memory_used_mb,
            )):
                raise ValueError
            utilization = slot.utilization_pct
            if utilization is not None and (
                type(utilization) not in (int, float) or not math.isfinite(utilization) or utilization < 0
            ):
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

    def _submit(self, *, task, run_id, out_dir, attempt_dir, gpu_ids, rendered_cmd,
                attempt=None, submission_key=None, server_dry_run=False):
        optional = {}
        if attempt is not None:
            optional["attempt"] = attempt
        if submission_key is not None:
            optional["submission_key"] = submission_key
        if server_dry_run:
            optional["server_dry_run"] = True
        config = merge_backend_config(self.host.backend_config.get("config", {}), task.backend_overrides)
        if server_dry_run:
            config["server_dry_run"] = True
        return self._invoke(
            "server_dry_run" if server_dry_run else "submit",
            task_id=task.id, task_name=task.name, run_id=run_id, out_dir=out_dir,
            attempt_dir=attempt_dir, gpus=task.gpus, gpu_ids=list(gpu_ids), rendered_cmd=rendered_cmd,
            task_env=task.env, done_markers=task.done_markers, timeout_s=task.timeout_s,
            nodes=task.nodes, priority=task.priority, config=config,
            backend_overrides=task.backend_overrides, explicit_fields=list(task.explicit_fields),
            allow_shell_errors=task.allow_shell_errors, **optional,
        )

    def launch(self, **kwargs):
        result, reply = self._submit(**kwargs)
        if not result.ok:
            return False, None, result.error
        job_id = reply.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            return False, None, "batch_cli submit requires a non-empty job_id"
        return True, job_id, None

    def server_dry_run(self, **kwargs):
        result, reply = self._submit(server_dry_run=True, **kwargs)
        return {**reply, "ok": result.ok, **({"error": result.error} if result.error else {})}

    def triage(self, host, external_job_id, max_events=30, max_lines=120):
        if host.id != self.host.id:
            raise ValidationError("Triage host does not match the adapter host")
        timeout = self.host.backend_config.get("timeout_s", 60.0)
        result, reply = self._invoke("triage", job_id=external_job_id,
                                     max_events=max_events, max_lines=max_lines, timeout_s=timeout)
        if result.exit_code == 2 or result.unsupported:
            return {"ok": False, "unsupported": True}
        return {**reply, "ok": result.ok, **({"error": result.error} if result.error else {})}

    def lookup_submission(self, *, task_id, attempt, attempt_dir, submission_key, timeout_s=30.0):
        result, reply = self._invoke(
            "lookup", call_timeout=timeout_s, timeout_s=timeout_s, task_id=task_id, attempt=attempt,
            attempt_dir=attempt_dir, submission_key=submission_key,
        )
        if result.exit_code == 2 or reply.get("unsupported") is True:
            return {"ok": False, "unsupported": True}
        if not result.ok:
            return {"ok": False, "error": result.error}
        if type(reply.get("found")) is not bool:
            return {"ok": False, "unsupported": True}
        if reply["found"]:
            job_id = reply.get("external_job_id") or reply.get("job_id")
            if not isinstance(job_id, str) or not job_id.strip():
                return {"ok": False, "error": "batch_cli lookup did not return a valid job_id"}
            reply["external_job_id"] = job_id
        return reply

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
            excludes=list(excludes),
        )

    def relay_pull(self, remote_src_path, local_cache_path, max_bytes, *, timeout_s=300.0):
        limit = DEFAULT_RELAY_MAX_BYTES if max_bytes is None else max_bytes
        return self._timed_action(
            "relay_pull", timeout_s, remote_src_path=remote_src_path,
            local_cache_path=str(local_cache_path), max_bytes=limit,
        )

    def relay_push(self, local_cache_path, remote_dst_path, stage_dst_path=None, *, timeout_s=300.0):
        return self._timed_action(
            "relay_push", timeout_s, local_cache_path=str(local_cache_path),
            remote_dst_path=remote_dst_path, stage_dst_path=stage_dst_path,
        )

    def stage_local_input(self, src_path, dst_path, *, local_cache_path=None, max_bytes=None):
        if local_cache_path is None:
            with tempfile.TemporaryDirectory(prefix="dispatch-relay-") as temporary:
                return self.stage_local_input(
                    src_path, dst_path, local_cache_path=Path(temporary) / "file", max_bytes=max_bytes,
                )
        result = cache_adapter_relay(self, src_path, local_cache_path, max_bytes)
        reason = "relay_source_unreachable"
        if result.ok:
            result = self.relay_push(local_cache_path, dst_path)
            reason = "relay_upload_failed"
        if not result.ok:
            raise RelayError(result.error or reason, reason="relay_unsupported" if result.unsupported else reason,
                             retryable=not result.unsupported)
        return True

    def close(self):
        pass


BatchCliBackendStub = BatchCliBackend


def backend_for_host(host: HostConfig, transport: SshTransport | None, *,
                     probe_fn=probe_host, workspace_dir=None) -> ExecutionBackend:
    if host.backend == "batch_cli":
        return BatchCliBackend(host, workspace_dir=workspace_dir)
    if transport is None:
        raise ValidationError("The ssh_host backend requires an SSH transport.")
    return SshHostBackend(host, transport, probe_fn=probe_fn)
