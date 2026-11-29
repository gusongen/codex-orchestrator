"""Persist and operate a multi-host remote dispatch run."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import heapq
import inspect
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Sequence

from ..env import ensure_private_dir, plugin_data_dir, redact_secrets
from .backends import backend_for_host, cache_adapter_relay
from .gpu_probe import probe_host
from .models import (
    TERMINAL_TASK_STATES, VALID_ID_RE, ClusterConfig, DispatchManifest, HostConfig, HostProbeSnapshot,
    RunState, TaskRuntime, TaskSpec, ValidationError, host_matches_task_static,
    load_and_merge_additional_tasks, load_cluster_config, load_dispatch_manifest, render_task_command,
    validate_manifest_against_cluster,
)
from .scheduler import (
    DispatchAssignment, PreemptAction, PullAction, SchedulerEvent, _downstream_counts, _finish_failure,
    _start_gpu_cooldown, advance_dag_states,
    build_summary, compute_free_gpus, init_run_state, is_run_terminal,
    mark_dispatch_launch_failed, mark_dispatch_started, mark_dispatch_submitting, plan_dispatches,
    reconcile_existing_done_tasks,
    reconcile_host_probe,
    mark_relay_failed, mark_task_relaying, needs_cross_host_relay,
)
from .ssh_transport import RelayError, SshTransport, compute_file_sha256


_STATE_FILES = ("state.v4.4.json", "state.v4.2.json", "state.v4.1.json", "state.json")
_WATCHDOG_REASONS = ("timeout", "stall_timeout")
_OWNERSHIP_FIELDS = ("workspace_dir", "conversation_id")


def resolve_cluster_path(explicit: str | None) -> Path:
    configured = explicit if explicit is not None else os.environ.get("CODEX_ORCH_CLUSTER_CONFIG")
    try:
        path = (Path(configured).expanduser() if configured is not None else
                Path.home() / ".config" / "codex-orchestrator" / "clusters.json")
        if path.is_file():
            return path
    except (OSError, RuntimeError) as exc:
        raise ValidationError(f"Cannot resolve the cluster configuration: {exc}") from exc
    raise ValidationError(f"Cluster configuration is not a file: {path}")


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {redact_secrets(key): _redact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def _prepared_text(path: Path, content: str):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        yield temporary
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _atomic_text(path: Path, content: str) -> None:
    with _prepared_text(path, content) as temporary:
        os.replace(temporary, path)


def _write_json_files(run_dir: Path, records) -> None:
    with ExitStack() as stack:
        prepared = []
        for name, data in records:
            path = run_dir / name
            temporary = stack.enter_context(_prepared_text(
                path, json.dumps(data, sort_keys=True, allow_nan=False) + "\n",
            ))
            prepared.append((temporary, path))
        for temporary, path in prepared:
            os.replace(temporary, path)


def _write_json(path: Path, data: Any) -> None:
    _write_json_files(path.parent, ((path.name, data),))


@contextmanager
def _locked(run_dir: Path, name: str = "state.lock"):
    fd = os.open(run_dir / name, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _append_events(run_dir: Path, events: Sequence[SchedulerEvent]) -> None:
    fd = os.open(run_dir / "events.jsonl", os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(_event_records(events))
        handle.flush()
        os.fsync(handle.fileno())


def _confirmed_launch_failure(reason: str | None) -> bool:
    detail = (reason or "").lower()
    return any(message in detail for message in (
        "validation failed", "validation error", "invalid task", "could not invoke adapter",
        "requires backend_config.adapter_argv", "remote environment variable names must be shell identifiers",
    ))


def _event_records(events: Sequence[SchedulerEvent]) -> str:
    return "".join(json.dumps(_redact(event.to_dict()), allow_nan=False) + "\n" for event in events)


def _update_dispatch_registry(run_dir: Path, summary: dict[str, Any]) -> None:
    if os.environ.get("CODEX_ORCH_DISABLE_DISPATCH_REGISTRY") == "1":
        return
    try:
        directory = ensure_private_dir(plugin_data_dir())
        path = directory / "dispatch_runs.json"
        with _locked(directory, "dispatch_runs.lock"):
            try:
                data = _read_json(path)
            except (FileNotFoundError, ValueError):
                data = {}
            entries = data.get("runs", {}) if isinstance(data, dict) else {}
            now = time.time()
            runs = {}
            if isinstance(entries, dict):
                for key, entry in entries.items():
                    if not isinstance(entry, dict):
                        continue
                    directory_name = entry.get("run_dir")
                    updated_at = entry.get("updated_at")
                    if (not isinstance(directory_name, str) or not Path(directory_name).is_dir()
                            or type(updated_at) not in (int, float) or not math.isfinite(updated_at)
                            or (entry.get("terminal") is True and updated_at < now - 7 * 86400)):
                        continue
                    runs[key] = entry
            resolved = str(run_dir.resolve())
            metadata = _controller_metadata(run_dir)
            previous = runs.get(resolved, {})
            ownership = {key: previous.get(key) or metadata.get(key) for key in _OWNERSHIP_FIELDS}
            runs[resolved] = {key: summary[key] for key in (
                "run_id", "controller_pid", "terminal", "task_counts",
            )}
            runs[resolved].update({key: value for key, value in ownership.items() if value})
            runs[resolved].update(run_dir=resolved, updated_at=now)
            active = {key: entry for key, entry in runs.items() if entry.get("terminal") is not True}
            terminal = sorted(
                ((key, entry) for key, entry in runs.items() if entry.get("terminal") is True),
                key=lambda pair: pair[1]["updated_at"], reverse=True,
            )[:32]
            _write_json(path, {"version": "1", "runs": {**active, **dict(terminal)}})
    except (OSError, RuntimeError, ValueError, OverflowError):
        pass


def _pid(run_dir: Path) -> int | None:
    try:
        pid = int((run_dir / "controller.pid").read_text(encoding="ascii"))
        return pid if pid > 1 else None
    except (FileNotFoundError, ValueError):
        return None


def _alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_start(pid: int) -> str:
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            return stat.rsplit(") ", 1)[1].split()[19]
        except (OSError, IndexError):
            pass
    try:
        result = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                                text=True, timeout=2.0, check=False)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""


def _controller_metadata(run_dir: Path) -> dict:
    try:
        data = _read_json(run_dir / "controller.meta.json")
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _run_ownership(local_dir: Path | None) -> dict:
    metadata = {"workspace_dir": str((local_dir if local_dir is not None else Path.cwd()).resolve())}
    conversation = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    if VALID_ID_RE.fullmatch(conversation) and redact_secrets(conversation) == conversation:
        metadata["conversation_id"] = conversation
    return metadata


def _write_controller_owner(run_dir: Path, pid: int, *, lock_backed: bool) -> None:
    metadata = _controller_metadata(run_dir)
    metadata.update(pid=pid, process_start=_process_start(pid), lock_backed=lock_backed)
    _write_json(run_dir / "controller.meta.json", metadata)
    _atomic_text(run_dir / "controller.pid", f"{pid}\n")


def _controller_alive(run_dir: Path, pid: int | None) -> bool:
    if pid is None:
        return False
    metadata = _controller_metadata(run_dir)
    recorded_pid = metadata.get("pid")
    if metadata.get("lock_backed") is True:
        if recorded_pid != pid:
            return False
        try:
            fd = os.open(run_dir / "controller.lock", os.O_WRONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            finally:
                os.close(fd)
            return False
    if not _alive(pid):
        return False
    recorded_start = metadata.get("process_start") if recorded_pid == pid else None
    return not recorded_start or _process_start(pid) == recorded_start


def _existing_run(run_dir: Path) -> Path:
    run_dir = Path(run_dir).expanduser().absolute()
    if run_dir.is_symlink() or not any((run_dir / name).is_file() for name in _STATE_FILES):
        raise ValidationError(f"No initialized run at {run_dir}")
    return run_dir


def _read_current(run_dir: Path, current: str, compatible: str) -> Any:
    try:
        return _read_json(run_dir / current)
    except FileNotFoundError:
        return _read_json(run_dir / compatible)


def _load_run(run_dir: Path) -> tuple[ClusterConfig, DispatchManifest, RunState]:
    cluster = ClusterConfig.from_dict(_read_current(run_dir, "cluster.json", "cluster.snapshot.json"))
    manifest = DispatchManifest.from_dict(_read_current(run_dir, "manifest.json", "manifest.snapshot.json"))
    state = _load_state(run_dir)
    tasks = {task.id: task for task in manifest.tasks}
    missing = tasks.keys() - state.tasks.keys()
    if missing:
        for task_id in sorted(missing):
            state.tasks[task_id] = TaskRuntime()
        events = advance_dag_states(state, tasks, time.time())
        # A manifest can survive an interrupted add_tasks commit ahead of its snapshots.
        _write_json_files(run_dir, [*_manifest_records(manifest), *_state_records(state)])
        _append_events(run_dir, events)
    return cluster, manifest, state


def _load_state(run_dir: Path) -> RunState:
    for name in _STATE_FILES[:-1]:
        try:
            return RunState.from_dict(_read_json(run_dir / name))
        except FileNotFoundError:
            continue
    return RunState.from_dict(_read_json(run_dir / _STATE_FILES[-1]))


# The vendored codex-rsi receipt reader loads the v4.0 files using strict dataclass constructors.
# Keep those files readable while the controller uses the complete records above.
def _write_cluster(run_dir: Path, cluster: ClusterConfig) -> None:
    data = cluster.to_dict()
    _write_json(run_dir / "cluster.json", data)
    for host in data["hosts"].values():
        for key in ("backend", "backend_config", "yield_max_busy_gpus", "gpu_cooldown_s", "max_drain_wait_s"):
            host.pop(key, None)
        if not host["ssh_target"]:
            host["ssh_target"] = "batch-backend.invalid"
        if host["external_gpu_policy"] == "yield_gpu":
            host["external_gpu_policy"] = "skip_gpu"
    _write_json(run_dir / "cluster.snapshot.json", data)


def _manifest_records(manifest: DispatchManifest):
    data = manifest.to_dict()
    yield "manifest.json", deepcopy(data)
    for task in [*data["tasks"], data.get("defaults", {})]:
        for key in ("allow_shell_errors", "log_stall_grace_s", "max_drain_wait_s"):
            task.pop(key, None)
    yield "manifest.snapshot.json", data


def _write_manifest(run_dir: Path, manifest: DispatchManifest) -> None:
    _write_json_files(run_dir, _manifest_records(manifest))


def _state_records(state: RunState):
    data = state.to_dict()
    yield _STATE_FILES[0], deepcopy(data)
    for host in data["hosts"].values():
        for key in ("mount_error", "next_preflight_at", "preflight_failures", "preflight_error"):
            host.pop(key, None)
    for task in data["tasks"].values():
        for attempt in task["attempts"]:
            for key in ("last_log_line", "last_log_change_at", "external_job_id", "job_state", "submission_key",
                        "cancel_requested_at", "last_kill_at", "kill_attempts"):
                attempt.pop(key, None)
    yield "state.json", data


def _write_state(run_dir: Path, state: RunState) -> None:
    _write_json_files(run_dir, _state_records(state))


def _task_order(manifest: DispatchManifest) -> list[str]:
    tasks = {task.id: task for task in manifest.tasks}
    downstream = _downstream_counts(tasks)
    waiting = {task.id: len(set(task.depends_on)) for task in manifest.tasks}
    successors: dict[str, list[str]] = {task_id: [] for task_id in tasks}
    ready = []

    def offer(task: TaskSpec) -> None:
        heapq.heappush(ready, (-task.priority, -downstream[task.id], -task.gpus,
                              -task.est_duration_s, task.manifest_index, task.id))

    for task in manifest.tasks:
        for dep in dict.fromkeys(task.depends_on):
            successors[dep].append(task.id)
        if not waiting[task.id]:
            offer(task)
    order = []
    while ready:
        *_, task_id = heapq.heappop(ready)
        order.append(task_id)
        for successor in successors[task_id]:
            waiting[successor] -= 1
            if waiting[successor] == 0:
                offer(tasks[successor])
    return order


def _attempts_on(state: RunState, host_id: str, *, include_submitting=False):
    for task_id, runtime in state.tasks.items():
        attempt = runtime.leased_attempt if include_submitting else runtime.active_attempt
        if attempt is not None and attempt.host_id == host_id:
            yield task_id, runtime, attempt


def _preflight_command(manifest: DispatchManifest, host: HostConfig, run_id: str) -> str:
    return render_task_command(
        TaskSpec("preflight", manifest.preflight.cmd, gpus=0), host, run_id=run_id,
        out_dir=host.work_root, attempt_dir=host.work_root, gpu_ids=[], dep_out_dirs={},
    )


def _configuration(cluster_path: Path, manifest_path: Path):
    cluster = load_cluster_config(Path(cluster_path).expanduser())
    manifest = load_dispatch_manifest(Path(manifest_path).expanduser())
    warnings = validate_manifest_against_cluster(manifest, cluster)
    if manifest.preflight is not None:
        if manifest.preflight.timeout_s <= 0:
            raise ValidationError("The preflight timeout must be positive.")
        for host in cluster.hosts.values():
            _preflight_command(manifest, host, manifest.run_id or "validation")
    return cluster, manifest, warnings


def _validation_receipt(cluster, manifest, warnings):
    return {"ok": True, "run_id": manifest.run_id, "hosts": len(cluster.hosts),
            "tasks": len(manifest.tasks), "warnings": warnings}


def _poll_interval(value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValidationError("The poll interval must be finite and positive.")


def _error(result) -> str:
    return redact_secrets((result.error or result.stderr or f"Exit status {result.exit_code}")[:2048])


def _completed_attempt(runtime: TaskRuntime) -> int:
    last = runtime.attempts[-1] if runtime.attempts else None
    return last.attempt if last and last.state == "completed" else 0


def _member_name(relative: str) -> str:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValidationError(f"Invalid transfer member path: {relative!r}")
    return path.as_posix()


def _verified_member(root: Path, item: dict[str, Any]) -> Path:
    name = _member_name(item["relative_path"])
    path = root / name
    if (path.resolve(strict=True) != path or not path.is_file()
            or path.stat().st_size != item["size_bytes"]
            or compute_file_sha256(path) != item["sha256"]):
        raise ValidationError(f"File differs from its transfer manifest: {path}")
    return path


def _publish_files(source: Path, local: Path, members: list[dict[str, Any]]) -> None:
    targets = []
    local.mkdir(parents=True, exist_ok=True)
    for item in members:
        name = _member_name(item["relative_path"])
        path = source / name
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValidationError(f"Transfer source is not a regular file: {path}")
        target = local / name
        if target.resolve() != target or target.is_symlink():
            raise ValidationError(f"Output destination resolves through a symlink: {target}")
        if target.exists() and not target.is_file():
            raise ValidationError(f"Output destination is not a regular file: {target}")
        targets.append((path, target))
    for path, target in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                with path.open("rb") as content:
                    shutil.copyfileobj(content, handle)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)


class RemoteController:
    def __init__(
        self, *, transport: SshTransport | None = None, clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None, probe_fn: Callable | None = None,
    ):
        self._transport = transport
        self._run_transports: dict[Path | None, SshTransport] = {}
        self._transport_lock = Lock()
        self.clock = time.time if clock is None else clock
        self.sleeper = time.sleep if sleeper is None else sleeper
        self.probe_fn = probe_host if probe_fn is None else probe_fn
        self._interrupted = False

    @property
    def transport(self) -> SshTransport:
        return self._transport_for(None)

    def _transport_for(self, run_dir: Path | None) -> SshTransport:
        if self._transport is not None:
            return self._transport
        run_path = Path(run_dir).expanduser().resolve() if run_dir is not None else None
        with self._transport_lock:
            if run_path not in self._run_transports:
                socket_dir = None
                if run_path is not None:
                    base = ensure_private_dir(Path(f"/tmp/co-ssh-{os.geteuid()}"))
                    run_hash = hashlib.sha256(str(run_path).encode()).hexdigest()[:10]
                    socket_dir = base / run_hash
                self._run_transports[run_path] = SshTransport(socket_dir=socket_dir)
            return self._run_transports[run_path]

    def _backend(self, run_dir, host):
        transport = self._transport_for(run_dir) if host.backend == "ssh_host" else None
        return backend_for_host(host, transport, probe_fn=self.probe_fn)

    def validate(self, cluster_path: Path, manifest_path: Path) -> dict[str, Any]:
        return _validation_receipt(*_configuration(cluster_path, manifest_path))

    def plan(self, cluster_path: Path, manifest_path: Path, *, live_probe: bool = False) -> dict[str, Any]:
        cluster, manifest, warnings = _configuration(cluster_path, manifest_path)
        result = _validation_receipt(cluster, manifest, warnings)
        result["eligible_hosts"] = {
            task.id: sorted(host.id for host in cluster.hosts.values()
                            if host_matches_task_static(host, task)[0])
            for task in manifest.tasks
        }
        result["execution_order"] = _task_order(manifest)
        if live_probe:
            snapshots = self._probe(cluster, {host_id: [] for host_id in cluster.hosts})
            result["host_gpu_summary"] = {snapshot.host_id: snapshot.to_dict() for snapshot in snapshots}
        return result

    def _probe(self, cluster, attempts, *, run_dir=None, marker_checks=None) -> list[HostProbeSnapshot]:
        if not attempts:
            return []
        accepts_checks = False
        if marker_checks is not None:
            try:
                inspect.signature(self.probe_fn).bind(None, None, [], marker_checks=[])
            except (TypeError, ValueError):
                pass
            else:
                accepts_checks = True
        def observe(host_id, active):
            backend = self._backend(run_dir, cluster.hosts[host_id])
            checks = (
                {"marker_checks": marker_checks.get(host_id, ())}
                if marker_checks is not None and (accepts_checks or backend.capabilities.supports_marker_checks) else {}
            )
            return backend.probe(active, **checks)

        with ThreadPoolExecutor(max_workers=min(16, len(attempts))) as pool:
            futures = [pool.submit(observe, host_id, active) for host_id, active in sorted(attempts.items())]
            return [future.result() for future in futures]

    def _summary(self, run_dir, cluster, state, *, probes=(), pulled=None) -> dict[str, Any]:
        summary = build_summary(state)
        try:
            previous = _read_json(run_dir / "summary.json")
        except FileNotFoundError:
            previous = {}
        pulled_tasks = previous.get("pulled_tasks", {})
        if pulled is not None:
            pulled_tasks.update(pulled)
        observed = previous.get("host_gpu_summary", {})
        for snapshot in probes:
            host = observed.setdefault(snapshot.host_id, {})
            host["ok"] = snapshot.ok
            for key in ("error", "warning"):
                value = getattr(snapshot, key)
                if value:
                    host[key] = value
                else:
                    host.pop(key, None)
            if snapshot.ok:
                host["disk_free_gb"] = snapshot.disk_free_gb
        probed_hosts = {snapshot.host_id for snapshot in probes}
        hosts = {}
        for host_id, runtime in state.hosts.items():
            leased = {gpu for _, _, attempt in _attempts_on(state, host_id, include_submitting=True)
                      for gpu in attempt.gpu_ids}
            hosts[host_id] = {
                **observed.get(host_id, {}), "state": runtime.state, "preflight_ok": runtime.preflight_ok,
                "draining_for": runtime.draining_for, "mount_error": runtime.mount_error,
                "gpus": [gpu.to_dict() for gpu in runtime.gpus], "leased_gpu_ids": sorted(leased),
                "free_gpu_ids": (
                    compute_free_gpus(cluster.hosts[host_id], runtime, leased, self.clock())
                    if runtime.state == "ready" and not runtime.consecutive_probe_failures else []
                ),
            }
            if runtime.preflight_error:
                hosts[host_id]["error"] = runtime.preflight_error
            elif host_id not in probed_hosts and observed.get(host_id, {}).get("preflight_ok") is False:
                hosts[host_id].pop("error", None)
        pid = _pid(run_dir)
        summary.update(updated_at=self.clock(), controller_pid=pid, controller_alive=_controller_alive(run_dir, pid),
                       pulled_tasks=pulled_tasks, host_gpu_summary=hosts, run_dir=str(run_dir))
        _write_json(run_dir / "summary.json", summary)
        _update_dispatch_registry(run_dir, summary)
        return summary

    def _persist(self, run_dir, cluster, state, events, *, probes=()) -> dict[str, Any]:
        _write_state(run_dir, state)
        _append_events(run_dir, events)
        return self._summary(run_dir, cluster, state, probes=probes)

    def _prepare_run(self, run_dir, cluster_path, manifest_path, sync):
        cluster, manifest, _ = _configuration(cluster_path, manifest_path)
        local_dir = None
        if sync and manifest.sync is not None:
            local_dir = Path(manifest.sync.local_dir).expanduser()
            if not local_dir.is_absolute():
                local_dir = Path(manifest_path).expanduser().absolute().parent / local_dir
            if not local_dir.is_dir():
                raise ValidationError(f"Synchronization source is not a directory: {local_dir}")
        directory = ensure_private_dir(Path(run_dir).expanduser().absolute())
        return directory, cluster, manifest, local_dir

    def _prepare_host(self, run_dir, host, manifest, run_id, runtime, local_dir, skip_preflight):
        backend = self._backend(run_dir, host)
        error = None
        try:
            if local_dir is not None:
                remote_dir = host.vars.get(manifest.sync.remote_var)
                if not remote_dir or not remote_dir.startswith("/") or ".." in Path(remote_dir).parts:
                    error = f"Invalid synchronization destination variable {manifest.sync.remote_var!r}"
                else:
                    result = backend.sync(
                        local_dir=local_dir, remote_dir=remote_dir, excludes=manifest.sync.excludes,
                    )
                    if not result.ok:
                        error = _error(result)
            if error is None:
                if manifest.preflight is not None and not skip_preflight:
                    result = backend.preflight(_preflight_command(manifest, host, run_id),
                                               timeout_s=manifest.preflight.timeout_s)
                elif backend.capabilities.requires_preflight:
                    result = backend.preflight("")
                else:
                    result = None
                if result is not None and not result.ok:
                    error = _error(result)
        except (OSError, ValueError, RuntimeError) as exc:
            error = redact_secrets(str(exc))

        now = self.clock()
        failed_before = runtime.state == "preflight_failed"
        runtime.preflight_ok = error is None
        runtime.preflight_error = error
        if error is not None:
            runtime.state = "preflight_failed"
            runtime.preflight_failures += 1
            runtime.next_preflight_at = now + (60, 180, 600)[min(runtime.preflight_failures - 1, 2)]
            return [SchedulerEvent(now, "host_preflight_failed", host_id=host.id, details={"error": error})]
        runtime.state = "cordoned" if runtime.cordoned else "ready"
        runtime.preflight_failures = 0
        runtime.next_preflight_at = None
        runtime.next_probe_at = now
        if failed_before:
            return [SchedulerEvent(now, "host_preflight_recovered", host_id=host.id)]
        return []

    def _retry_preflight(self, run_dir, cluster, manifest, state, *, force=False, host_id=None):
        now = self.clock()
        due = [
            (cluster.hosts[hid], runtime) for hid, runtime in state.hosts.items()
            if runtime.state == "preflight_failed"
            and (cluster.hosts[hid].backend != "batch_cli" or cluster.hosts[hid].backend_config.get("adapter_argv"))
            and (host_id is None or hid == host_id)
            and (force or runtime.next_preflight_at is None or now >= runtime.next_preflight_at)
        ]
        if not due:
            return []
        try:
            settings = _read_json(run_dir / "preflight.json")
        except FileNotFoundError:
            settings = {}
        local_dir = Path(settings["local_dir"]) if settings.get("local_dir") else None
        events = []
        for host, runtime in due:
            events.extend(self._prepare_host(run_dir, host, manifest, state.run_id, runtime,
                                             local_dir, settings.get("skip_preflight", False)))
        return events

    def _initialize(self, run_dir, cluster, manifest, cluster_path, manifest_path, local_dir, skip_preflight):
        with _locked(run_dir):
            if _controller_alive(run_dir, _pid(run_dir)):
                raise ValidationError("A controller is already running.")
            if any((run_dir / name).exists() for name in _STATE_FILES):
                raise ValidationError(f"Run already initialized at {run_dir}. Use --resume.")
        now = self.clock()
        state = init_run_state(cluster, manifest, cluster_path=str(cluster_path),
                               manifest_path=str(manifest_path), now=now)
        events = [SchedulerEvent(now, "run_initialized")]
        for host_id, host in sorted(cluster.hosts.items()):
            events.extend(self._prepare_host(run_dir, host, manifest, state.run_id, state.hosts[host_id],
                                             local_dir, skip_preflight))
        events.extend(advance_dag_states(state, {task.id: task for task in manifest.tasks}, self.clock()))
        with _locked(run_dir):
            (run_dir / "stop.flag").unlink(missing_ok=True)
            (run_dir / "controller.pid").unlink(missing_ok=True)
            _write_json(run_dir / "controller.meta.json", _run_ownership(local_dir))
            _write_cluster(run_dir, cluster)
            _write_json(run_dir / "preflight.json", {
                "local_dir": str(local_dir) if local_dir is not None else None, "skip_preflight": skip_preflight,
            })
            _write_manifest(run_dir, manifest)
            return self._persist(run_dir, cluster, state, events)

    def initialize_run(
        self, run_dir: Path, cluster_path: Path, manifest_path: Path, *,
        sync: bool = False, skip_preflight: bool = False,
    ) -> dict[str, Any]:
        run_dir, cluster, manifest, local_dir = self._prepare_run(run_dir, cluster_path, manifest_path, sync)
        with _locked(run_dir, "dispatch.lock"):
            return self._initialize(run_dir, cluster, manifest, cluster_path, manifest_path, local_dir,
                                    skip_preflight)

    def _kill(self, run_dir, cluster, actions):
        events, failed = [], set()
        for action in actions:
            if action.target is None:
                failed.add(action.task_id)
                events.append(SchedulerEvent(
                    self.clock(), "remote_kill_failed", action.task_id, action.host_id,
                    {"reason": action.reason, "error": "Missing remote job handle (pgid/external_job_id)"},
                ))
                continue
            result = self._backend(run_dir, cluster.hosts[action.host_id]).kill(action.target)
            if not result.ok:
                failed.add(action.task_id)
            events.append(SchedulerEvent(
                self.clock(), "remote_killed" if result.ok else "remote_kill_failed",
                action.task_id, action.host_id, {"pgid": action.pgid, "reason": action.reason,
                                                **({"external_job_id": action.external_job_id} if action.external_job_id else {}),
                                                **({} if result.ok else {"error": _error(result)})},
            ))
        return events, failed

    def _relay_input(self, run_dir, src_host, src_path, dst_host, dst_path, stage_path, relay):
        cache = run_dir / "relay_cache" / relay.from_task / relay.rel_path
        source, destination = (self._backend(run_dir, host) for host in (src_host, dst_host))
        if source.capabilities.supports_direct_relay and destination.capabilities.supports_direct_relay:
            source.relay_file(
                src_path, destination, dst_path, local_cache_path=cache, max_bytes=relay.max_bytes,
            )
            if stage_path and not destination.stage_local_input(dst_path, stage_path):
                raise RelayError("Could not stage the relayed input.", reason="relay_stage_failed", retryable=True)
        else:
            transfer = (source.relay_pull(src_path, cache, relay.max_bytes)
                        if source.capabilities.supports_direct_relay
                        else cache_adapter_relay(source, src_path, cache, relay.max_bytes))
            self._check_relay_result(transfer, "relay_source_unreachable")
            self._check_relay_result(destination.relay_push(cache, dst_path, stage_path), "relay_upload_failed")

    @staticmethod
    def _check_relay_result(result, reason):
        if not result.ok:
            raise RelayError(_error(result), reason="relay_unsupported" if result.unsupported else reason,
                             retryable=not result.unsupported)

    def _lookup_submission(self, backend, task_id, attempt):
        if not backend.capabilities.supports_lookup_submission or not attempt.submission_key:
            return {"ok": False, "unsupported": True}
        try:
            return backend.lookup_submission(
                task_id=task_id, attempt=attempt.attempt, attempt_dir=attempt.attempt_dir,
                submission_key=attempt.submission_key,
            )
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": redact_secrets(str(exc))}

    def _settle_submission(self, state, assignment, task, host, now, reply, *, missing_reason):
        attempt = state.tasks[task.id].submitting_attempt
        if reply.get("ok") is True and reply.get("found") is True:
            pgid, job_id = reply.get("pgid"), reply.get("external_job_id")
            if (type(pgid) is int and pgid > 1) or (isinstance(job_id, str) and job_id.strip()):
                state.hosts[host.id].next_probe_at = now
                return [mark_dispatch_started(state, assignment, now, pgid=pgid, external_job_id=job_id)]
        events = []
        retryable = True
        if reply.get("ok") is True and reply.get("found") is False:
            reason = missing_reason
        elif reply.get("unsupported") is True:
            reason = "launch_interrupted_unverified"
            retryable = task.retry_policy.retry_on_host_lost
            events.append(SchedulerEvent(now, "task_submit_reconcile_unsupported", task.id, host.id,
                                         {"attempt": assignment.attempt}))
        elif now - attempt.started_at > state.host_lost_timeout_s:
            reason = "host_lost"
            retryable = task.retry_policy.retry_on_host_lost
        else:
            return events
        events.append(mark_dispatch_launch_failed(state, assignment, task, now, reason=reason, retryable=retryable))
        events.extend(_start_gpu_cooldown(host, state.hosts[host.id], task.id, attempt, now))
        return events

    def _run_tick(self, run_dir, *, force_probe, retry_preflight_now=False):
        with _locked(run_dir):
            cluster, manifest, state = _load_run(run_dir)
        # Dispatch operations serialize host mutations. Readers can continue during remote preflight.
        recovery = self._retry_preflight(run_dir, cluster, manifest, state, force=retry_preflight_now)
        tasks = {task.id: task for task in manifest.tasks}
        for task_id, runtime in state.tasks.items():
            attempt = runtime.submitting_attempt
            if attempt is None:
                continue
            host = cluster.hosts[attempt.host_id]
            assignment = DispatchAssignment(
                task_id, host.id, attempt.gpu_ids, attempt.attempt, attempt.out_dir, attempt.attempt_dir,
            )
            reply = self._lookup_submission(self._backend(run_dir, host), task_id, attempt)
            recovery.extend(self._settle_submission(
                state, assignment, tasks[task_id], host, self.clock(), reply,
                missing_reason="launch_interrupted_not_found",
            ))
        with _locked(run_dir):
            now = self.clock()
            # With dispatch.lock held, a persisted relay can only belong to an interrupted tick.
            recovered = recovery
            for task_id, runtime in state.tasks.items():
                if runtime.state == "relaying":
                    runtime.state = "ready"
                    recovered.append(SchedulerEvent(now, "relay_interrupted", task_id))
            if recovered:
                self._persist(run_dir, cluster, state, recovered)
            requests = {
                host_id: [
                    {"task_id": task_id, "attempt": attempt.attempt, "pgid": attempt.pgid,
                     "external_job_id": attempt.external_job_id, "gpu_ids": list(attempt.gpu_ids),
                     "attempt_dir": attempt.attempt_dir, "out_dir": attempt.out_dir,
                     "done_markers": list(tasks[task_id].done_markers)}
                    for task_id, _, attempt in _attempts_on(state, host_id)
                ]
                for host_id, runtime in state.hosts.items()
                if runtime.preflight_ok
                and (force_probe or runtime.next_probe_at <= now)
            }
            marker_checks = {}
            for host_id in requests:
                host = cluster.hosts[host_id]
                marker_checks[host_id] = [
                    {"task_id": task.id, "done_markers": list(task.done_markers),
                     "out_dir": f"{host.work_root.rstrip('/')}/{state.run_id}/outputs/{task.id}"}
                    for task in manifest.tasks
                    if state.tasks[task.id].state in ("ready", "pending") and task.done_markers
                    and host_matches_task_static(host, task)[0]
                ]

        snapshots = self._probe(cluster, requests, run_dir=run_dir, marker_checks=marker_checks)
        pulls, preempts, events = [], [], []
        with _locked(run_dir):
            state = _load_state(run_dir)
            before = {task_id: deepcopy(runtime) for task_id, runtime in state.tasks.items()
                      if runtime.active_attempt is not None}
            pending_dag = [task_id for task_id, runtime in state.tasks.items() if runtime.state == "pending"]
            now = self.clock()
            for snapshot in snapshots:
                if snapshot.ok:
                    for task_id, _, attempt in _attempts_on(state, snapshot.host_id):
                        status = snapshot.attempts.get(task_id)
                        if (status is not None and status.log_tail
                                and status.attempt in (None, attempt.attempt)):
                            log_dir = ensure_private_dir(run_dir / "logs")
                            _atomic_text(log_dir / f"{task_id}.tail.log", status.log_tail)
                kills, transfers, changes = reconcile_host_probe(
                    state, cluster, tasks, snapshot, now, defer_existing_done=True,
                )
                for event in changes:
                    if event.kind == "task_completed" and not event.details.get("prechecked"):
                        payload = snapshot.attempts[event.task_id].done_payload
                        event.details["skipped_existing"] = bool(payload.get("skipped_existing"))
                        state.tasks[event.task_id].attempts[-1].failure_kind = None
                    elif event.kind == "task_cancel_escalated":
                        attempt = state.tasks[event.task_id].attempts[-1]
                        events.extend(_start_gpu_cooldown(
                            cluster.hosts[snapshot.host_id], state.hosts[snapshot.host_id], event.task_id, attempt, now,
                        ))
                if snapshot.ok:
                    planned = {action.task_id for action in kills}
                    for task_id, runtime, attempt in _attempts_on(state, snapshot.host_id):
                        if attempt.failure_kind == "preempted_external" and task_id not in planned:
                            kills.append(PreemptAction(task_id, attempt.attempt, snapshot.host_id,
                                                       attempt.pgid, attempt.gpu_ids, "preempted_external",
                                                       external_job_id=attempt.external_job_id))
                            changes.append(_finish_failure(tasks[task_id], runtime, attempt,
                                                           kind="preempted_external",
                                                           reason="preempted_external", now=now))
                preempts.extend(kills)
                pulls.extend(transfers)
                events.extend(changes)
            pending = {}
            for action in preempts:
                if action.reason in _WATCHDOG_REASONS:
                    continue
                # Keep the lease until SSH confirms the kill. Persist the intended transition
                # only after that confirmation so a failed kill cannot duplicate a task.
                pending[action.task_id] = state.tasks[action.task_id]
                state.tasks[action.task_id] = before[action.task_id]
                restored = state.tasks[action.task_id].active_attempt
                restored.failure_kind = "preempted_external"
                restored.last_log_line = pending[action.task_id].attempts[-1].last_log_line
            deferred = {task_id: [] for task_id in pending}
            retained = []
            for event in events:
                if event.task_id in pending and event.kind in ("task_preempted", "external_gpu_yielded"):
                    deferred[event.task_id].append(event)
                else:
                    retained.append(event)
            events = retained
            if pending:
                # Recalculate DAG decisions against confirmed transitions only.
                for task_id in pending_dag:
                    state.tasks[task_id].state = "pending"
                events = [event for event in events if event.kind not in ("task_ready", "task_blocked_dep")]
                events.extend(advance_dag_states(state, tasks, now))
            self._persist(run_dir, cluster, state, events, probes=snapshots)

        kill_events, failed_kills = self._kill(run_dir, cluster, preempts)
        with _locked(run_dir):
            state = _load_state(run_dir)
            now = self.clock()
            for action in preempts:
                if action.task_id in failed_kills:
                    if action.reason in _WATCHDOG_REASONS:
                        state.tasks[action.task_id].active_attempt.last_kill_at = 0.0
                elif action.reason not in _WATCHDOG_REASONS:
                    state.tasks[action.task_id] = pending[action.task_id]
                    kill_events.extend(deferred[action.task_id])
            # A preemption can change dependency eligibility only after the kill is confirmed.
            transfers, events = reconcile_existing_done_tasks(state, cluster, tasks, snapshots, now)
            pulls.extend(transfers)
            # The scheduler records an outage after three failures. Only dispatch to
            # hosts whose most recent observation succeeded, including during that grace period.
            unavailable = [host for host in state.hosts.values() if host.consecutive_probe_failures]
            saved = [host.preflight_ok for host in unavailable]
            for host in unavailable:
                host.preflight_ok = False
            assignments, changes = plan_dispatches(state, cluster, tasks, state.run_id, now)
            for host, preflight_ok in zip(unavailable, saved):
                host.preflight_ok = preflight_ok
            self._persist(run_dir, cluster, state, kill_events + events + changes)

        dispatched = []
        for assignment in assignments:
            if self._interrupted or (run_dir / "stop.flag").exists():
                break
            host = cluster.hosts[assignment.host_id]
            task = tasks[assignment.task_id]
            run_root = f"{host.work_root.rstrip('/')}/{state.run_id}"
            inputs_dir = f"{run_root}/inputs/{task.id}"
            dep_dirs = {dep: state.tasks[dep].completed_out_dir for dep in task.depends_on
                        if state.tasks[dep].completed_out_dir is not None}
            backend = self._backend(run_dir, host)
            relays = list(needs_cross_host_relay(state, task, host.id))
            if backend.capabilities.stages_inputs_via_relay:
                relays.extend(relay for relay in task.relay_inputs
                              if state.tasks[relay.from_task].completed_host == host.id and relay.target_rel_path)
            if relays:
                with _locked(run_dir):
                    state = _load_state(run_dir)
                    changes = mark_task_relaying(state, assignment, self.clock())
                    self._persist(run_dir, cluster, state, changes)
                try:
                    for relay in relays:
                        dep = state.tasks[relay.from_task]
                        src_path = f"{dep.completed_out_dir.rstrip('/')}/{relay.rel_path}"
                        stage_path = f"{inputs_dir}/{relay.target_rel_path}" if relay.target_rel_path else None
                        if dep.completed_host == host.id:
                            cache = run_dir / "relay_cache" / relay.from_task / relay.rel_path
                            if not backend.stage_local_input(
                                src_path, stage_path, local_cache_path=cache, max_bytes=relay.max_bytes,
                            ):
                                raise RelayError("Could not stage the input.", reason="relay_stage_failed", retryable=True)
                            continue
                        cache_dir = f"{run_root}/relay_cache/{relay.from_task}"
                        dst_path = f"{cache_dir}/{relay.rel_path}"
                        self._relay_input(run_dir, cluster.hosts[dep.completed_host], src_path,
                                          host, dst_path, stage_path, relay)
                        dep_dirs[relay.from_task] = cache_dir
                except Exception as exc:
                    reason = exc.reason if isinstance(exc, RelayError) else "relay_transport_error"
                    retryable = exc.retryable if isinstance(exc, RelayError) else True
                    with _locked(run_dir):
                        state = _load_state(run_dir)
                        changes = mark_relay_failed(
                            state, manifest, assignment, reason, self.clock(), retryable=retryable,
                        )
                        self._persist(run_dir, cluster, state, changes)
                    continue
                with _locked(run_dir):
                    _append_events(run_dir, [SchedulerEvent(
                        self.clock(), "relay_completed", task.id, host.id,
                        {"attempt": assignment.attempt, "files": len(relays)},
                    )])
            options = dict(run_id=state.run_id, out_dir=assignment.out_dir,
                           attempt_dir=assignment.attempt_dir, gpu_ids=assignment.gpu_ids)
            reply = None
            try:
                for relay in task.relay_inputs:
                    dep = state.tasks[relay.from_task]
                    if (not backend.capabilities.stages_inputs_via_relay
                            and dep.completed_host == host.id and relay.target_rel_path):
                        src_path = f"{dep.completed_out_dir.rstrip('/')}/{relay.rel_path}"
                        stage_path = f"{inputs_dir}/{relay.target_rel_path}"
                        if not backend.stage_local_input(src_path, stage_path):
                            raise ValidationError("Could not stage the same-host input.")
                command = render_task_command(
                    task, host, dep_out_dirs=dep_dirs, inputs_dir=inputs_dir, **options,
                )
            except Exception as exc:
                ok, handle, reason = False, None, str(exc)
            else:
                if self._interrupted or (run_dir / "stop.flag").exists():
                    if relays:
                        with _locked(run_dir):
                            state = _load_state(run_dir)
                            state.tasks[task.id].state = "ready"
                            self._persist(run_dir, cluster, state, [
                                SchedulerEvent(self.clock(), "relay_interrupted", task.id, host.id),
                            ])
                    break
                submission_key = f"{state.run_id}:{task.id}:a{assignment.attempt}"
                with _locked(run_dir):
                    now = self.clock()
                    event = mark_dispatch_submitting(state, assignment, now, submission_key=submission_key)
                    self._persist(run_dir, cluster, state, [event])
                try:
                    ok, handle, reason = backend.launch(
                        task=task, rendered_cmd=command, attempt=assignment.attempt,
                        submission_key=submission_key, **options,
                    )
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                    ok, handle, reason = False, None, redact_secrets(str(exc))
                if not ok and not _confirmed_launch_failure(reason):
                    reply = self._lookup_submission(backend, task.id, state.tasks[task.id].submitting_attempt)
            with _locked(run_dir):
                state = _load_state(run_dir)
                now = self.clock()
                if reply is not None:
                    events = self._settle_submission(
                        state, assignment, task, host, now, reply, missing_reason="launch_interrupted_not_found",
                    )
                elif ok:
                    events = [mark_dispatch_started(
                        state, assignment, now, pgid=handle if type(handle) is int else None,
                        external_job_id=handle if isinstance(handle, str) and handle else None,
                    )]
                else:
                    events = [mark_dispatch_launch_failed(
                        state, assignment, task, now, reason=(reason or "launch_failed")[:2048],
                    )]
                    events.extend(_start_gpu_cooldown(
                        host, state.hosts[host.id], task.id, state.tasks[task.id].attempts[-1], now,
                    ))
                if events:
                    attempt = state.tasks[task.id].active_attempt
                    if attempt is not None:
                        record = {**assignment.to_dict(), "pgid": attempt.pgid}
                        if attempt.external_job_id is not None:
                            record["external_job_id"] = attempt.external_job_id
                        dispatched.append(record)
                    self._persist(run_dir, cluster, state, [*events, *advance_dag_states(state, tasks, now)])

        return {
            "run_id": state.run_id, "terminal": is_run_terminal(state),
            "task_counts": build_summary(state)["task_counts"], "dispatched": dispatched,
            "preempted": [action.to_dict() for action in preempts if action.task_id not in failed_kills],
        }, pulls

    def run_tick(
        self, run_dir: Path, *, force_probe: bool = False, sync_pulls: bool = True,
        pull_executor: ThreadPoolExecutor | None = None,
    ) -> dict[str, Any]:
        run_dir = _existing_run(run_dir)
        with _locked(run_dir, "dispatch.lock"):
            return self._tick_receipt(run_dir, force_probe, sync_pulls, pull_executor)

    def _tick_receipt(self, run_dir, force_probe, sync_pulls, pull_executor, *, retry_preflight_now=False):
        receipt, pulls = self._run_tick(
            run_dir, force_probe=force_probe, retry_preflight_now=retry_preflight_now,
        )
        receipt["pulled"] = []
        for action in pulls:
            if not action.mirror_root and not action.pull_to_local:
                continue
            if sync_pulls or pull_executor is None:
                receipt["pulled"].append(self._pull_action(run_dir, receipt["run_id"], action))
            else:
                pull_executor.submit(self._pull_action, run_dir, receipt["run_id"], action)
        return {**receipt, "host_gpu_summary": self.status(run_dir)["host_gpu_summary"]}

    def _stage_transfer(self, run_dir, backend, run_id, action, dest):
        directory = run_dir.resolve()
        requested = Path(os.path.abspath(dest if dest is not None else directory / "results" / action.task_id))
        local = requested.resolve()
        results = directory / "results"
        if requested.is_symlink() or any(
            part.is_symlink() for part in (requested, *requested.parents)
            if part.is_relative_to(directory) or part.is_relative_to(run_dir)
        ):
            raise ValidationError(f"Output destination resolves through a symlink: {requested}")
        if local.is_relative_to(directory) and not local.is_relative_to(results):
            raise ValidationError("A destination inside the run directory must be under results.")

        transfers = ensure_private_dir(directory / "transfers")
        stage = Path(tempfile.mkdtemp(prefix="pull-", dir=transfers))
        try:
            files = ensure_private_dir(stage / "files")
            result = backend.pull(
                remote_out_dir=action.out_dir, local_dest_dir=files, excludes=action.pull_excludes,
                max_mb=action.pull_max_mb,
            )
            if not result.ok:
                raise ValidationError(_error(result))
            members = result.members
            if not members:
                members = []
                remaining = action.pull_max_mb * 1024 * 1024
                for path in files.rglob("*"):
                    if path.is_symlink() or not path.is_file():
                        continue
                    size = path.stat().st_size
                    remaining -= size
                    if remaining < 0:
                        raise ValidationError("Pulled outputs exceed the byte limit.")
                    members.append({"relative_path": path.relative_to(files).as_posix(),
                                    "size_bytes": size, "sha256": compute_file_sha256(path)})
            members.sort(key=lambda item: item["relative_path"])
            manifest = {
                "version": 1, "run_dir": str(directory), "dispatch_id": run_id, "remote_task": action.task_id,
                "attempt": action.attempt, "completed_host": action.host_id, "remote_out_dir": action.out_dir,
                "generation": stage.name, "members": members,
            }
            body = json.dumps(manifest, sort_keys=True, allow_nan=False) + "\n"
            sha = hashlib.sha256(body.encode()).hexdigest()
            manifests = ensure_private_dir(directory / "transfer-manifests")
            _publish_files(files, local, members)
            _atomic_text(manifests / f"{sha}.json", body)
            return sha, str(local)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    def _pull_action(self, run_dir, run_id, action, dest=None):
        with _locked(run_dir, f".pull-{action.task_id}.lock"):
            with _locked(run_dir):
                cluster, _, _ = _load_run(run_dir)
            host = cluster.hosts[action.host_id]
            backend = self._backend(run_dir, host)
            errors = {}
            sha = local = None
            if action.mirror_root:
                mirror_dir = f"{action.mirror_root.rstrip('/')}/{run_id}/{action.task_id}"
                result = backend.mirror(
                    remote_out_dir=action.out_dir, remote_mirror_dir=mirror_dir, excludes=action.pull_excludes,
                )
                if not result.ok:
                    errors["mirror"] = _error(result)
            if action.pull_to_local:
                try:
                    sha, local = self._stage_transfer(run_dir, backend, run_id, action, dest)
                except (OSError, ValueError, RuntimeError) as exc:
                    errors["local"] = redact_secrets(str(exc))
            record = {"task_id": action.task_id, "ok": not errors, "attempt": action.attempt, "errors": errors,
                      "manifest_sha256": sha, "local_dest": local}
            with _locked(run_dir):
                cluster, _, state = _load_run(run_dir)
                kind = "outputs_pulled" if record["ok"] else "outputs_pull_failed"
                _append_events(run_dir, [SchedulerEvent(self.clock(), kind, action.task_id, host.id, record)])
                self._summary(run_dir, cluster, state, pulled={action.task_id: record})
            return record

    def receipt(self, run_dir: Path, task_id: str, *, artifacts: Sequence[str] = ()) -> dict[str, Any]:
        try:
            directory = _existing_run(run_dir).resolve()
            if not VALID_ID_RE.fullmatch(task_id):
                raise ValidationError(f"Invalid task ID: {task_id!r}")
            transfer_lock = _locked(directory, f".pull-{task_id}.lock") if artifacts else nullcontext()
            with transfer_lock:
                with _locked(directory):
                    _, manifest, state = _load_run(directory)
                    runtime = state.tasks.get(task_id)
                    task = next((task for task in manifest.tasks if task.id == task_id), None)
                    if task is None or runtime is None or runtime.state != "completed":
                        raise ValidationError(f"Remote task has not completed: {task_id}")
                    attempt = _completed_attempt(runtime)
                    receipt = {
                        "version": 2, "dispatch_id": state.run_id, "run_dir": str(directory),
                        "remote_task": task_id, "attempt": attempt, "completed_host": runtime.completed_host,
                        "remote_out_dir": runtime.completed_out_dir, "done_markers": list(task.done_markers),
                        "completion": "observed_marker" if attempt == 0 else "observed_attempt", "artifacts": [],
                    }
                    if not artifacts:
                        return receipt
                    pulls = _read_json(directory / "summary.json").get("pulled_tasks", {})
                    pull = pulls.get(task_id, {})
                receipt.update(self._receipt_artifacts(directory, receipt, pull, artifacts))
                return receipt
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
            return {"ok": False, "error": str(exc), "exit_code": 2}

    def _receipt_artifacts(self, directory, receipt, pull, artifacts):
        sha = pull.get("manifest_sha256")
        if (not pull.get("ok") or pull.get("attempt") != receipt["attempt"]
                or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)
                or not pull.get("local_dest")):
            raise ValidationError("Pull outputs of the completed attempt before binding artifacts.")
        manifest_path = directory / "transfer-manifests" / f"{sha}.json"
        if manifest_path.resolve(strict=True) != manifest_path:
            raise ValidationError("The transfer manifest resolves through a symlink.")
        raw = manifest_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValidationError("Transfer manifest digest mismatch.")
        manifest = json.loads(raw)
        keys = ("run_dir", "dispatch_id", "remote_task", "attempt", "completed_host", "remote_out_dir")
        if manifest["version"] != 1 or any(manifest[key] != receipt[key] for key in keys):
            raise ValidationError("Transfer manifest does not belong to this completed dispatch attempt.")
        generation = manifest["generation"]
        if not re.fullmatch(r"pull-[a-zA-Z0-9_-]+", generation):
            raise ValidationError("Invalid transfer generation.")
        members = {item["relative_path"]: item for item in manifest["members"]}
        root = directory / "transfers" / generation / "files"
        local = Path(pull["local_dest"])
        verified = []
        for name in dict.fromkeys(_member_name(relative) for relative in artifacts):
            if name not in members:
                raise ValidationError(f"File absent from transfer manifest: {name}")
            item = members[name]
            path = _verified_member(root, item)
            _verified_member(local, item)
            verified.append({**item, "path": str(path)})
        return {"manifest_sha256": sha, "artifacts": verified}

    def logs(self, run_dir: Path, task_id: str, *, lines: int = 60) -> dict[str, Any]:
        if type(lines) is not int or lines < 1:
            raise ValidationError("The line count must be a positive integer.")
        run_dir = _existing_run(run_dir)
        with _locked(run_dir):
            if task_id not in _load_state(run_dir).tasks:
                raise ValidationError(f"Unknown task: {task_id}")
            path = run_dir / "logs" / f"{task_id}.tail.log"
            if path.is_symlink() or path.parent.is_symlink():
                raise ValidationError("The local log tail resolves through a symlink.")
            try:
                tail = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                tail = ""
        return {"ok": True, "task_id": task_id, "log_tail": "".join(tail.splitlines(keepends=True)[-lines:])}

    def wait(self, run_dir: Path, *, until: str = "change", timeout_s: float = 1800,
             poll_interval_s: float = 15) -> dict[str, Any]:
        if until not in ("change", "terminal") or not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValidationError("Wait requires a nonnegative finite timeout and a valid stopping condition.")
        _poll_interval(poll_interval_s)
        directory = _existing_run(run_dir)
        events_path = directory / "events.jsonl"
        start = self.clock()
        with _locked(directory):
            initial = {tid: task.state for tid, task in _load_state(directory).tasks.items()}
            offset = events_path.stat().st_size if events_path.exists() else 0
        observed = {"completed", "failed", "stalled", "cancelled"}
        terminal_events = {f"task_{name}" for name in observed}
        new_events = []
        changed = set()
        while True:
            with _locked(directory):
                state = _load_state(directory)
                alive = _controller_alive(directory, _pid(directory))
                terminal = is_run_terminal(state)
                batch = []
                if events_path.exists():
                    with events_path.open("rb") as handle:
                        handle.seek(offset)
                        batch = [json.loads(line) for line in handle if line.strip()]
                        offset = handle.tell()
            new_events.extend(batch)
            changed.update(tid for tid, task in state.tasks.items()
                           if task.state in observed and initial.get(tid) != task.state)
            changed.update(event["task_id"] for event in batch if event["kind"] in terminal_events)
            elapsed = self.clock() - start
            if terminal:
                reason, code = "terminal", 0
            elif until == "change" and changed:
                reason, code = "change", 0
            elif not alive:
                reason, code = "controller_stopped", 1
            elif elapsed >= timeout_s:
                reason, code = "timeout", 124
            else:
                self.sleeper(min(poll_interval_s, timeout_s - elapsed))
                continue
            return {"ok": code == 0, "reason": reason, "elapsed_s": elapsed,
                    "changed_tasks": sorted(changed), "new_events": new_events,
                    "task_counts": build_summary(state)["task_counts"], "terminal": terminal,
                    "controller_alive": alive, "exit_code": code}

    def host_set(self, run_dir: Path, host_id: str, *, ssh_target: str,
                 ssh_port: int | None = None) -> dict[str, Any]:
        directory = _existing_run(run_dir)
        with _locked(directory, "dispatch.lock"), _locked(directory):
            cluster, _, state = _load_run(directory)
            host = cluster.hosts.get(host_id)
            if host is None:
                raise ValidationError(f"Unknown host: {host_id}")
            backend = self._backend(directory, host)
            if not backend.capabilities.supports_ssh_target:
                raise ValidationError(f"Host {host_id!r} does not use SSH.")
            updated = replace(host, ssh_target=ssh_target, ssh_port=host.ssh_port if ssh_port is None else ssh_port)
            backend.close()
            cluster.hosts[host_id] = updated
            _write_cluster(directory, cluster)
            now = self.clock()
            runtime = state.hosts[host_id]
            if runtime.state == "preflight_failed":
                runtime.next_preflight_at = now
            runtime.next_probe_at = now
            details = {"ssh_target": updated.ssh_target, "ssh_port": updated.ssh_port}
            self._persist(directory, cluster, state, [SchedulerEvent(now, "host_updated", host_id=host_id,
                                                                    details=details)])
            return {"ok": True, "action": "host_set", "host_id": host_id, **details}

    def status(self, run_dir: Path, *, refresh: bool = False) -> dict[str, Any]:
        run_dir = _existing_run(run_dir)
        if refresh:
            self.run_tick(run_dir, force_probe=True)
        with _locked(run_dir):
            summary = _read_json(run_dir / "summary.json")
            pid = _pid(run_dir)
            return {**summary, "controller_pid": pid, "controller_alive": _controller_alive(run_dir, pid), "observed_at": self.clock()}

    def run_loop(
        self, run_dir: Path, *, poll_interval_s: float = 20.0, max_ticks: int | None = None,
    ) -> int:
        return self._run_loop(run_dir, poll_interval_s, max_ticks, detached=False)

    def _run_loop(self, run_dir, poll_interval_s, max_ticks, *, detached, caffeinate=False):
        _poll_interval(poll_interval_s)
        if max_ticks is not None and max_ticks < 0:
            raise ValidationError("The maximum tick count must be nonnegative.")
        run_dir = _existing_run(run_dir)
        received = None
        lease_fd = None
        previous = {}
        pid = os.getpid()

        def on_signal(sig, _frame):
            nonlocal received
            received = sig
            self._interrupted = True

        def stopping():
            return received is not None or (run_dir / "stop.flag").exists()

        def release_controller(cluster, state):
            nonlocal lease_fd
            try:
                for host in cluster.hosts.values():
                    self._backend(run_dir, host).close()
            finally:
                try:
                    if _pid(run_dir) == pid:
                        (run_dir / "controller.pid").unlink(missing_ok=True)
                    metadata = _controller_metadata(run_dir)
                    if metadata.get("pid") == pid:
                        _write_json(run_dir / "controller.meta.json",
                                    {key: metadata[key] for key in _OWNERSHIP_FIELDS if key in metadata})
                finally:
                    os.close(lease_fd)
                    lease_fd = None
                self._summary(run_dir, cluster, state)

        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous[sig] = signal.signal(sig, on_signal)
            with _locked(run_dir, "dispatch.lock"), _locked(run_dir):
                cluster, _, state = _load_run(run_dir)
                owner = _pid(run_dir)
                if _controller_alive(run_dir, owner) and not (detached and owner in (pid, os.getppid())):
                    raise ValidationError("A controller is already running.")
                fd = os.open(run_dir / "controller.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    os.close(fd)
                    raise ValidationError("A controller is already running.") from exc
                except OSError:
                    os.close(fd)
                    raise
                lease_fd = fd
                _write_json(run_dir / "controller.json",
                            {"poll_interval_s": float(poll_interval_s), "caffeinate": bool(caffeinate)})
                _write_controller_owner(run_dir, pid, lock_backed=True)
                self._summary(run_dir, cluster, state)
            ticks = 0

            def can_continue():
                return not stopping() and (max_ticks is None or ticks < max_ticks)

            while True:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    terminal = is_run_terminal(state)
                    while not terminal and can_continue():
                        terminal = self.run_tick(run_dir, sync_pulls=False, pull_executor=pool)["terminal"]
                        ticks += 1
                        if terminal or not can_continue():
                            break
                        remaining = poll_interval_s
                        while remaining > 0 and not stopping():
                            duration = min(remaining, 0.5)
                            self.sleeper(duration)
                            remaining -= duration
                # A concurrent add_tasks may have made the run active while pulls drained.
                with _locked(run_dir, "dispatch.lock"), _locked(run_dir):
                    cluster, _, state = _load_run(run_dir)
                    if can_continue() and not is_run_terminal(state):
                        continue
                    release_controller(cluster, state)
                    break
        finally:
            try:
                if lease_fd is not None:
                    with _locked(run_dir, "dispatch.lock"), _locked(run_dir):
                        try:
                            cluster, _, state = _load_run(run_dir)
                            release_controller(cluster, state)
                        finally:
                            if lease_fd is not None:
                                os.close(lease_fd)
            finally:
                self._interrupted = False
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
        return 128 + received if received is not None else 0

    def start_detached(
        self, run_dir: Path, cluster_path: Path | None, manifest_path: Path | None, *,
        poll_interval_s: float = 20.0, caffeinate: bool = False, sync: bool = False,
        resume: bool = False,
    ) -> dict[str, Any]:
        return self._start(run_dir, cluster_path, manifest_path, poll_interval_s=poll_interval_s,
                           caffeinate=caffeinate, sync=sync, resume=resume, skip_preflight=False)

    def _start(self, run_dir, cluster_path, manifest_path, *, poll_interval_s, caffeinate,
               sync, resume, skip_preflight):
        _poll_interval(poll_interval_s)
        if resume:
            run_dir = _existing_run(run_dir)
        else:
            if manifest_path is None:
                raise ValidationError("--manifest is required for a fresh start.")
            cluster_path = cluster_path if cluster_path is not None else resolve_cluster_path(None)
            run_dir, cluster, manifest, local_dir = self._prepare_run(run_dir, cluster_path, manifest_path, sync)
        with _locked(run_dir, "dispatch.lock"):
            if resume:
                with _locked(run_dir):
                    if _controller_alive(run_dir, _pid(run_dir)):
                        raise ValidationError("A controller is already running.")
                    cluster, _, _ = _load_run(run_dir)
                    (run_dir / "stop.flag").unlink(missing_ok=True)
                    (run_dir / "controller.pid").unlink(missing_ok=True)
            else:
                self._initialize(run_dir, cluster, manifest, cluster_path, manifest_path,
                                 local_dir, skip_preflight)
            _write_json(run_dir / "controller.json",
                        {"poll_interval_s": float(poll_interval_s), "caffeinate": bool(caffeinate)})
            tick = self._tick_receipt(run_dir, True, True, None, retry_preflight_now=resume)
            hosts = tick["host_gpu_summary"]
            with _locked(run_dir):
                state = _load_state(run_dir)
            progressed = any(
                runtime.state in ("completed", "submitting")
                or any(attempt.pgid or attempt.external_job_id for attempt in runtime.attempts)
                for runtime in state.tasks.values()
            )
            healthy = any(host.get("ok") and host["preflight_ok"] and host["state"] == "ready"
                          for host in hosts.values())
            pid = None
            if not healthy and not progressed and not tick["terminal"]:
                errors = [f"{host_id}: {host['error']}" for host_id, host in hosts.items() if host.get("error")]
                return {**tick, **({"error": "; ".join(errors)} if errors else {}), "ok": False, "exit_code": 6,
                        "run_dir": str(run_dir), "controller_pid": pid}
            if not tick["terminal"]:
                with _locked(run_dir):
                    if not (run_dir / "stop.flag").exists():
                        pid = self._spawn(run_dir, poll_interval_s, caffeinate)
                        _write_controller_owner(run_dir, pid, lock_backed=False)
                        cluster, _, state = _load_run(run_dir)
                        self._summary(run_dir, cluster, state)
            return {"ok": True, "run_id": tick["run_id"], "run_dir": str(run_dir),
                    "controller_pid": pid, "dispatched": tick["dispatched"],
                    "task_counts": tick["task_counts"], "host_gpu_summary": hosts}

    def _spawn(self, run_dir, interval, caffeinate):
        scripts = Path(__file__).resolve().parents[2]
        entry = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from codex_orch.remote.controller import _detached_main; "
            "sys.exit(_detached_main(sys.argv[2], float(sys.argv[3]), sys.argv[4] == '1'))"
        )
        command = [sys.executable, "-I", "-B", "-c", entry, str(scripts), str(run_dir),
                   str(interval), str(int(bool(caffeinate)))]
        if caffeinate and shutil.which("caffeinate"):
            command = ["caffeinate", "-i", *command]
        fd = os.open(run_dir / "controller.log", os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as log:
            os.fchmod(log.fileno(), 0o600)
            process = subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT)
        return process.pid

    def _cordon(self, run_dir, host_id, gpu, cordoned, preempt, reason):
        run_dir = _existing_run(run_dir)
        receipt = {"action": "cordon" if cordoned else "uncordon", "host_id": host_id}
        with _locked(run_dir, "dispatch.lock"):
            with _locked(run_dir):
                cluster, manifest, state = _load_run(run_dir)
                if host_id not in state.hosts:
                    raise ValidationError(f"Unknown host: {host_id}")
                if gpu is not None and (type(gpu) is not int or gpu < 0):
                    raise ValidationError("The GPU index must be a nonnegative integer.")
                runtime = state.hosts[host_id]
                if gpu is None:
                    runtime.cordoned = cordoned
                    runtime.cordon_reason = reason if cordoned else None
                    if runtime.state in ("ready", "cordoned"):
                        runtime.state = "cordoned" if cordoned else "ready"
                else:
                    indices = set(runtime.cordoned_gpus)
                    (indices.add if cordoned else indices.discard)(gpu)
                    runtime.cordoned_gpus = sorted(indices)
                event = SchedulerEvent(self.clock(), "host_cordoned" if cordoned else "host_uncordoned",
                                       host_id=host_id, details={"gpu": gpu, "reason": reason})
                recovery = [] if cordoned else self._retry_preflight(
                    run_dir, cluster, manifest, state, force=True, host_id=host_id,
                )
                summary = self._persist(run_dir, cluster, state, [event, *recovery])
                affected = {
                    task_id: attempt for task_id, _, attempt in _attempts_on(state, host_id, include_submitting=True)
                    if preempt and (gpu is None or gpu in attempt.gpu_ids)
                }
            if not affected:
                return {**summary, **receipt, "ok": True}
            actions = [PreemptAction(task_id, a.attempt, host_id, a.pgid, a.gpu_ids, reason,
                                   external_job_id=a.external_job_id)
                       for task_id, a in affected.items()]
            events, failed = self._kill(run_dir, cluster, actions)
            with _locked(run_dir):
                state = _load_state(run_dir)
                now = self.clock()
                for task_id in affected.keys() - failed:
                    task = state.tasks[task_id]
                    attempt = task.active_attempt
                    attempt.state = "preempted"
                    attempt.failure_kind = "preempted_external"
                    attempt.finished_at = now
                    task.state = "ready"
                    task.next_eligible_at = now
                    events.append(SchedulerEvent(now, "task_preempted", task_id, host_id,
                                                 {"reason": reason, "attempt": attempt.attempt}))
                summary = self._persist(run_dir, cluster, state, events)
            return {**summary, **receipt, "ok": not failed, "failed_kills": sorted(failed)}

    def cordon(
        self, run_dir: Path, *, host_id: str, gpu: int | None = None, preempt: bool = False,
        reason: str = "operator_cordon",
    ) -> dict[str, Any]:
        return self._cordon(run_dir, host_id, gpu, True, preempt, reason)

    def uncordon(self, run_dir: Path, *, host_id: str, gpu: int | None = None) -> dict[str, Any]:
        return self._cordon(run_dir, host_id, gpu, False, False, None)

    def requeue(
        self, run_dir: Path, *, task_id: str | None = None, failed_only: bool = False,
        clear_infra_cooldown: bool = False,
    ) -> dict[str, Any]:
        if task_id is None and not failed_only:
            raise ValidationError("Specify a task or --failed.")
        run_dir = _existing_run(run_dir)
        with _locked(run_dir, "dispatch.lock"), _locked(run_dir):
            cluster, manifest, state = _load_run(run_dir)
            eligible = {"failed", "blocked_dep"} if failed_only else {"failed", "blocked_dep", "cancelled"}
            if task_id is not None and (task_id not in state.tasks or state.tasks[task_id].state not in eligible):
                raise ValidationError(f"Task is unknown or cannot be requeued: {task_id}")
            now = self.clock()
            events = []
            requeued = []
            for tid, runtime in state.tasks.items():
                if runtime.state not in eligible or (task_id is not None and tid != task_id):
                    continue
                runtime.state = "pending"
                runtime.next_eligible_at = now
                runtime.retries_used = runtime.infra_retries_used = runtime.preempt_retries_used = 0
                if clear_infra_cooldown:
                    runtime.failed_infra_hosts.clear()
                requeued.append(tid)
                events.append(SchedulerEvent(now, "task_requeued", tid, details={"reason": "operator_requeue"}))
            events.extend(advance_dag_states(state, {task.id: task for task in manifest.tasks}, now))
            summary = self._persist(run_dir, cluster, state, events)
            return {**summary, "ok": True, "action": "requeue", "requeued_tasks": sorted(requeued)}

    def add_tasks(self, run_dir: Path, tasks_path: Path, *, auto_resume: bool = False) -> dict[str, Any]:
        run_dir = _existing_run(run_dir)
        with _locked(run_dir, "dispatch.lock"), _locked(run_dir):
            cluster, manifest, state = _load_run(run_dir)
            combined, new_tasks = load_and_merge_additional_tasks(manifest, tasks_path, cluster)
            added = [task.id for task in new_tasks]
            for task_id in added:
                state.tasks[task_id] = TaskRuntime()
            now = self.clock()
            events = advance_dag_states(state, {task.id: task for task in combined.tasks}, now)
            events.append(SchedulerEvent(now, "tasks_added", details={"task_ids": added}))
            _write_json_files(run_dir, [*_manifest_records(combined), *_state_records(state)])
            _append_events(run_dir, events)
            summary = self._summary(run_dir, cluster, state)
            result = {"ok": True, "action": "add_tasks", "added_tasks": added}
            if not summary["controller_alive"]:
                if auto_resume and not is_run_terminal(state):
                    try:
                        settings = _read_json(run_dir / "controller.json")
                    except (OSError, ValueError):
                        settings = {}
                    if not isinstance(settings, dict):
                        settings = {}
                    poll_interval_s = settings.get("poll_interval_s", 20.0)
                    if (type(poll_interval_s) not in (float, int)
                            or not 0 < poll_interval_s <= sys.float_info.max):
                        poll_interval_s = 20.0
                    caffeinate = settings.get("caffeinate") is True
                    try:
                        (run_dir / "stop.flag").unlink(missing_ok=True)
                        pid = self._spawn(run_dir, float(poll_interval_s), caffeinate)
                    except OSError as exc:
                        result["warning"] = f"Tasks were added, but the controller could not restart: {exc}"
                    else:
                        _write_controller_owner(run_dir, pid, lock_backed=False)
                        summary = self._summary(run_dir, cluster, state)
                else:
                    result["hint"] = "The controller is stopped. Use start --resume to dispatch ready tasks."
            return {**summary, **result}

    def cancel(
        self, run_dir: Path, *, task_id: str | None = None, cancel_all: bool = False,
    ) -> dict[str, Any]:
        if (task_id is not None) == cancel_all:
            raise ValidationError("Specify a task or --all.")
        run_dir = _existing_run(run_dir)
        with _locked(run_dir, "dispatch.lock"):
            with _locked(run_dir):
                cluster, manifest, state = _load_run(run_dir)
                if task_id is not None and task_id not in state.tasks:
                    raise ValidationError(f"Unknown task: {task_id}")
                selected = {
                    tid: runtime.leased_attempt for tid, runtime in state.tasks.items()
                    if runtime.state not in TERMINAL_TASK_STATES and (cancel_all or tid == task_id)
                }
            kills = [PreemptAction(tid, a.attempt, a.host_id, a.pgid, a.gpu_ids, "operator_cancel",
                                   external_job_id=a.external_job_id)
                     for tid, a in selected.items() if a is not None]
            events, failed = self._kill(run_dir, cluster, kills)
            with _locked(run_dir):
                state = _load_state(run_dir)
                now = self.clock()
                for tid in sorted(selected.keys() - failed):
                    runtime = state.tasks[tid]
                    attempt = runtime.active_attempt
                    if attempt is not None:
                        attempt.state = "cancelled"
                        attempt.finished_at = now
                    runtime.state = "cancelled"
                    events.append(SchedulerEvent(now, "task_cancelled", tid))
                events.extend(advance_dag_states(state, {task.id: task for task in manifest.tasks}, now))
                summary = self._persist(run_dir, cluster, state, events)
            return {**summary, "ok": not failed, "failed_kills": sorted(failed), "action": "cancel",
                    "cancelled_tasks": sorted(selected.keys() - failed)}

    def pull(
        self, run_dir: Path, *, task_id: str | None = None, dest: Path | None = None,
    ) -> dict[str, Any]:
        run_dir = _existing_run(run_dir)
        with _locked(run_dir):
            cluster, manifest, state = _load_run(run_dir)
            if task_id is not None and (task_id not in state.tasks or state.tasks[task_id].state != "completed"):
                raise ValidationError(f"Task is unknown or has not completed: {task_id}")
            actions = []
            for task in manifest.tasks:
                runtime = state.tasks[task.id]
                if runtime.state != "completed" or (task_id is not None and task.id != task_id):
                    continue
                attempt_no = _completed_attempt(runtime)
                actions.append(PullAction(
                    task.id, attempt_no, runtime.completed_host,
                    runtime.completed_out_dir, cluster.hosts[runtime.completed_host].mirror_root,
                    True, task.pull_excludes, task.pull_max_mb,
                ))
        if dest is not None:
            dest = Path(dest).expanduser()
        pulled = [
            self._pull_action(run_dir, state.run_id, action,
                              dest / action.task_id if dest is not None and task_id is None else dest)
            for action in actions
        ]
        return {"run_id": state.run_id, "ok": all(record["ok"] for record in pulled), "pulled": pulled}

    def stop(self, run_dir: Path, *, kill_remote: bool = False) -> dict[str, Any]:
        run_dir = _existing_run(run_dir)
        with _locked(run_dir):
            cluster, _, state = _load_run(run_dir)
            _atomic_text(run_dir / "stop.flag", "stop\n")
            pid = _pid(run_dir)
            if _controller_alive(run_dir, pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    (run_dir / "controller.pid").unlink(missing_ok=True)
            else:
                (run_dir / "controller.pid").unlink(missing_ok=True)
            self._persist(run_dir, cluster, state, [SchedulerEvent(self.clock(), "stop_requested")])
        for _ in range(10):
            if _pid(run_dir) != pid or not _controller_alive(run_dir, pid):
                break
            self.sleeper(0.5)
        failed = set()
        cancelled = []
        if kill_remote:
            with _locked(run_dir, "dispatch.lock"):
                with _locked(run_dir):
                    cluster, manifest, state = _load_run(run_dir)
                    actions = [PreemptAction(tid, a.attempt, host_id, a.pgid, a.gpu_ids, "operator_stop",
                                   external_job_id=a.external_job_id)
                               for host_id in state.hosts for tid, _, a in _attempts_on(state, host_id, include_submitting=True)]
                events, failed = self._kill(run_dir, cluster, actions)
                with _locked(run_dir):
                    state = _load_state(run_dir)
                    now = self.clock()
                    for action in actions:
                        if action.task_id in failed:
                            continue
                        runtime = state.tasks[action.task_id]
                        attempt = runtime.active_attempt
                        if attempt is None or attempt.attempt != action.attempt:
                            continue
                        attempt.state = runtime.state = "cancelled"
                        attempt.finished_at = now
                        attempt.cancel_reason = "stop_kill_remote"
                        cancelled.append(action.task_id)
                        events.append(SchedulerEvent(
                            now, "task_cancelled", action.task_id, attempt.host_id,
                            {"attempt": attempt.attempt, "reason": "stop_kill_remote"},
                        ))
                    events.extend(advance_dag_states(state, {task.id: task for task in manifest.tasks}, now))
                    summary = self._persist(run_dir, cluster, state, events)
            return {**summary, "ok": not failed, "failed_kills": sorted(failed),
                    "cancelled_tasks": sorted(cancelled)}
        summary = self.status(run_dir)
        _update_dispatch_registry(run_dir, summary)
        return {**summary, "ok": not failed and not summary["controller_alive"],
                "failed_kills": sorted(failed), "cancelled_tasks": []}


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error(redact_secrets(message))


def _parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="remote_dispatch.sh")
    parser.add_argument("--format", choices=("json", "table"), default="json")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "plan", "start", "run", "tick", "status", "cordon", "uncordon",
                 "requeue", "cancel", "add-tasks", "pull", "stop", "logs", "wait", "host-set", "receipt"):
        command = commands.add_parser(name)
        command.add_argument("--format", choices=("json", "text") if name == "logs" else ("json", "table"),
                             default=argparse.SUPPRESS)
        if name == "logs":
            command.set_defaults(format="text")
        if name in ("validate", "plan", "start"):
            command.add_argument("--cluster")
            command.add_argument("--manifest", type=Path, required=name != "start")
        if name not in ("validate", "plan"):
            command.add_argument("--run-dir", type=Path, required=True)
        if name in ("start", "run"):
            command.add_argument("--poll-interval-s", "--poll-interval", type=float, default=20.0)
        if name == "plan":
            command.add_argument("--live-probe", action="store_true")
        elif name == "start":
            for flag in ("caffeinate", "sync", "resume", "skip-preflight"):
                command.add_argument(f"--{flag}", action="store_true")
        elif name == "run":
            command.add_argument("--max-ticks", type=int)
        elif name == "tick":
            command.add_argument("--force-probe", action="store_true")
        elif name == "status":
            command.add_argument("--refresh", action="store_true")
        elif name in ("cordon", "uncordon"):
            command.add_argument("--host", "--host-id", dest="host_id", required=True)
            command.add_argument("--gpu", type=int)
            if name == "cordon":
                command.add_argument("--preempt", action="store_true")
                command.add_argument("--reason", default="operator_cordon")
        elif name in ("requeue", "cancel"):
            target = command.add_mutually_exclusive_group(required=True)
            target.add_argument("--task", "--task-id", dest="task_id")
            if name == "requeue":
                target.add_argument("--failed", dest="failed_only", action="store_true")
                command.add_argument("--clear-infra-cooldown", action="store_true")
            else:
                target.add_argument("--all", dest="cancel_all", action="store_true")
        elif name == "pull":
            command.add_argument("--task", "--task-id", dest="task_id")
            command.add_argument("--dest", type=Path)
        elif name in ("logs", "receipt"):
            command.add_argument("--task", dest="task_id", required=True)
            if name == "logs":
                command.add_argument("--lines", type=int, default=60)
            else:
                command.add_argument("--artifact", dest="artifacts", action="append", default=[])
        elif name == "wait":
            command.add_argument("--until", choices=("change", "terminal"), default="change")
            command.add_argument("--timeout", dest="timeout_s", type=float, default=1800)
            command.add_argument("--poll-interval", dest="poll_interval_s", type=float, default=15)
        elif name == "host-set":
            command.add_argument("--host", dest="host_id", required=True)
            command.add_argument("--ssh-target", required=True)
            command.add_argument("--ssh-port", type=int)
        elif name == "stop":
            command.add_argument("--kill-remote", action="store_true")
        elif name == "add-tasks":
            command.add_argument("--tasks", dest="tasks_path", type=Path, required=True)
            command.add_argument("--auto-resume", action="store_true")
    return parser


def _table(title, columns, rows) -> None:
    print(f"\n{title}")
    cells = [columns, *[tuple("-" if item is None else str(item) for item in row) for row in rows]]
    widths = [max(map(len, column)) for column in zip(*cells)]
    for row in cells:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())


def _emit(result: dict[str, Any], output_format: str) -> None:
    result = _redact(result)
    limit = 1024 * 1024
    encoded = json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    if len(encoded) > limit:
        result = {key: result[key] for key in ("ok", "run_id", "task_counts", "exit_code") if key in result}
        result["truncated"] = True
        encoded = json.dumps(result, separators=(",", ":"))
    if output_format == "text":
        if result.get("ok"):
            print(result["log_tail"], end="")
        else:
            print(result["error"], file=sys.stderr)
        return
    if output_format == "json":
        print(encoded)
        return

    hosts = result.get("host_gpu_summary")
    live_plan = hosts is not None and "execution_order" in result
    status = hosts is not None and not live_plan and isinstance(result.get("tasks"), dict)
    start_receipt = hosts is not None and not live_plan and not status and isinstance(result.get("dispatched"), list)
    sections = {"host_gpu_summary", "execution_order"} if live_plan else set()
    if status:
        sections.update(("hosts", "host_gpu_summary", "tasks", "pulled_tasks"))
    if start_receipt:
        sections.update(("host_gpu_summary", "dispatched"))
    print(f"{'FIELD':<24} VALUE")
    for key, value in result.items():
        if key not in sections:
            print(f"{key:<24} {json.dumps(value, ensure_ascii=True)}")
    if live_plan:
        _table("HOSTS / GPUS", ("HOST", "OK", "DISK_GB", "GPU", "MEM_MB", "UTIL%", "EXT_BUSY"), [
            (host_id, host.get("ok"), host.get("disk_free_gb"), gpu.get("index"),
             f"{gpu['memory_used_mb']}/{gpu['memory_total_mb']}" if gpu else None,
             gpu.get("utilization_pct"),
             bool(gpu.get("external_busy") or gpu.get("external_pids")) if gpu else None)
            for host_id, host in sorted(hosts.items()) for gpu in (host.get("gpus") or [{}])
        ])
        _table("EXECUTION_ORDER", ("TASK_ID",), [(tid,) for tid in result["execution_order"]])
    if status or start_receipt:
        _table("HOSTS", ("HOST", "STATE", "FREE", "LEASED", "DISK_GB", "DRAINING_FOR"), [
            (host_id, host["state"], ",".join(map(str, host["free_gpu_ids"])) or "-",
             ",".join(map(str, host["leased_gpu_ids"])) or "-", host.get("disk_free_gb"),
             host.get("draining_for"))
            for host_id, host in sorted(hosts.items())
        ])
    if start_receipt:
        _table("DISPATCHED", ("TASK_ID", "HOST", "GPUS", "ATTEMPT", "JOB_HANDLE"), [
            (item["task_id"], item["host_id"], ",".join(map(str, item.get("gpu_ids", []))) or "-",
             item["attempt"], item["pgid"] if item["pgid"] is not None else item.get("external_job_id"))
            for item in result["dispatched"]
        ])
    if status:
        rows = []
        for task_id, task in sorted(result["tasks"].items()):
            attempts = task["attempts"]
            last = attempts[-1] if attempts else {}
            end = last.get("finished_at")
            if end is None:
                end = result.get("observed_at", result["updated_at"])
            elapsed = f"{max(0, end - last['started_at']):.1f}s" if last else None
            rows.append((task_id, task["state"], task.get("completed_host") or last.get("host_id"),
                         ",".join(map(str, last.get("gpu_ids", []))) or "-", len(attempts),
                         last.get("exit_code"), last.get("failure_kind") or last.get("cancel_reason"),
                         elapsed, last.get("last_log_line") or None))
        _table("TASKS", ("TASK_ID", "STATE", "HOST", "GPUS", "ATTEMPTS", "EXIT", "FAILURE", "ELAPSED", "LAST_LOG"), rows)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = vars(_parser().parse_args(argv))
    except SystemExit as exc:
        return int(exc.code)
    command = args.pop("command")
    output_format = args.pop("format")
    controller = RemoteController()
    try:
        if command in ("validate", "plan", "start"):
            cluster = args.pop("cluster")
            args["cluster_path"] = None if args.get("resume") else resolve_cluster_path(cluster)
            args["manifest_path"] = args.pop("manifest")
        if command == "run":
            return controller.run_loop(**args)
        method = {"start": controller._start, "tick": controller.run_tick}.get(command)
        result = (method or getattr(controller, command.replace("-", "_")))(**args)
        if command in ("receipt", "wait", "logs") and output_format == "json":
            print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        elif command == "logs" and output_format == "text":
            print(result["log_tail"], end="")
        else:
            _emit(result, output_format)
        return result.get("exit_code", 0 if result.get("ok", True) else 1)
    except ValidationError as exc:
        _emit({"ok": False, "error": str(exc)[:2048], "exit_code": 2}, output_format)
        return 2
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)[:2048], "exit_code": 1}, output_format)
        return 1


def _detached_main(run_dir: str, interval: float, caffeinate: bool = False) -> int:
    try:
        return RemoteController()._run_loop(Path(run_dir), interval, None, detached=True, caffeinate=caffeinate)
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)[:2048], "exit_code": 1}, "json")
        return 1


if __name__ == "__main__":
    sys.exit(main())
