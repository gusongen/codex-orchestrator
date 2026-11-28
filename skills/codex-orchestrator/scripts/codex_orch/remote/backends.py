"""Execution adapters for the remote dispatch controller."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

from .gpu_probe import probe_host
from .models import HostConfig, HostProbeSnapshot, TaskSpec, ValidationError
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
    ) -> tuple[bool, int | None, str | None]: ...
    def kill(self, pgid: int) -> SshResult: ...
    def pull(self, *, remote_out_dir: str, local_dest_dir: Path, **kwargs: Any) -> SshResult: ...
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

    def close(self):
        close_host = getattr(self.transport, "close_host", None)
        if close_host is None:
            self.transport.close_all([self.host])
        else:
            close_host(self.host)


class BatchCliBackendStub:
    kind = "batch_cli"
    unavailable = "batch_cli execution is reserved for Phase 2 / v4.2 backend adapters (e.g. PAI DLC / Slurm)."

    def __init__(self, host: HostConfig):
        if host.backend != self.kind or not isinstance(host.backend_config, dict):
            raise ValidationError("The batch_cli backend requires backend='batch_cli' and a backend_config object.")
        self.host = host

    def preflight(self, rendered_cmd, *, timeout_s=120.0):
        return SshResult(False, 6, "", "", 0, error=self.unavailable)

    def _unsupported(self, *args, **kwargs):
        raise NotImplementedError(self.unavailable)

    probe = sync = launch = kill = pull = _unsupported

    def close(self):
        pass


def backend_for_host(host: HostConfig, transport: SshTransport | None, *, probe_fn=probe_host) -> ExecutionBackend:
    if host.backend == "batch_cli":
        return BatchCliBackendStub(host)
    if transport is None:
        raise ValidationError("The ssh_host backend requires an SSH transport.")
    return SshHostBackend(host, transport, probe_fn=probe_fn)
