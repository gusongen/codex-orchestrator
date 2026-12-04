"""Deterministic scheduling decisions over caller-supplied state and probes."""

from __future__ import annotations

import re
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Iterator, Sequence

from .models import (
    TERMINAL_TASK_STATES,
    VALID_ID_RE,
    ClusterConfig,
    DispatchManifest,
    GpuSlotSnapshot,
    HostConfig,
    HostProbeSnapshot,
    HostRuntime,
    RelayInput,
    RunState,
    TaskAttempt,
    TaskRuntime,
    TaskSpec,
    ValidationError,
    _JsonRecord,
    host_matches_task_static,
)

_INFRA_LOG = re.compile(
    r"uncorrectable ECC|NCCL (?:error|failure)|\bbus error\b|"
    r"transport error|connection reset by peer|Transport endpoint is not connected|Stale file handle",
    re.IGNORECASE,
)


@dataclass
class SchedulerEvent(_JsonRecord):
    ts: float
    kind: str
    task_id: str | None = None
    host_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class DispatchAssignment(_JsonRecord):
    task_id: str
    host_id: str
    gpu_ids: list[int]
    attempt: int
    out_dir: str
    attempt_dir: str


@dataclass
class PreemptAction(_JsonRecord):
    task_id: str
    attempt: int
    host_id: str
    pgid: int | None
    gpu_ids: list[int]
    reason: str
    external_job_id: str | None = None

    @property
    def target(self) -> int | str | None:
        if self.external_job_id:
            return self.external_job_id
        if type(self.pgid) is int and self.pgid > 1:
            return self.pgid
        return None


@dataclass
class PullAction(_JsonRecord):
    task_id: str
    attempt: int
    host_id: str
    out_dir: str
    mirror_root: str | None
    pull_to_local: bool
    pull_excludes: tuple[str, ...] | list[str]
    pull_max_mb: int


def init_run_state(
    cluster: ClusterConfig, manifest: DispatchManifest, *,
    cluster_path: str, manifest_path: str, now: float,
) -> RunState:
    run_id = manifest.run_id
    if run_id is None:
        run_id = f"run-{int(now * 1_000_000)}"
    return RunState(
        run_id=run_id, cluster_path=cluster_path, manifest_path=manifest_path, created_at=now,
        tasks={task.id: TaskRuntime() for task in manifest.tasks},
        hosts={host_id: HostRuntime(preflight_ok=manifest.preflight is None) for host_id in cluster.hosts},
    )


def advance_dag_states(
    state: RunState, tasks_by_id: dict[str, TaskSpec], now: float,
) -> list[SchedulerEvent]:
    events = []
    pending = sorted(task_id for task_id, runtime in state.tasks.items() if runtime.state == "pending")
    successors = {task_id: [] for task_id in state.tasks}
    for task_id in pending:
        for dep in dict.fromkeys(tasks_by_id[task_id].depends_on):
            successors[dep].append(task_id)
    queue = deque(pending)
    while queue:
        task_id = queue.popleft()
        runtime = state.tasks[task_id]
        if runtime.state != "pending":
            continue
        task = tasks_by_id[task_id]
        deps = [state.tasks[dep].state for dep in task.depends_on]
        failed_dep = any(status in TERMINAL_TASK_STATES and status != "completed" for status in deps)
        all_terminal = all(status in TERMINAL_TASK_STATES for status in deps)
        if all(status == "completed" for status in deps) or (
            task.allow_partial_deps and all_terminal and "completed" in deps
        ):
            runtime.state = "ready"
        elif failed_dep and (not task.allow_partial_deps or all_terminal):
            runtime.state = "blocked_dep"
            queue.extend(successors[task_id])
        else:
            continue
        events.append(SchedulerEvent(now, f"task_{runtime.state}", task_id=task_id))
    return events


def _active_on(state: RunState, host_id: str) -> Iterator[tuple[str, TaskRuntime, TaskAttempt]]:
    for task_id in sorted(state.tasks):
        runtime = state.tasks[task_id]
        attempt = runtime.active_attempt
        if attempt is not None and attempt.host_id == host_id:
            yield task_id, runtime, attempt


def _non_retryable_reason(task: TaskSpec, exit_code: int | None, log_tail: str) -> str | None:
    policy = task.retry_policy
    if exit_code in policy.non_retryable_exit_codes:
        return "non_retryable_exit_code"
    if any(re.search(pattern, log_tail) for pattern in policy.non_retryable_log_patterns):
        return "non_retryable_log_pattern"
    return None


def _finish_failure(
    task: TaskSpec, runtime: TaskRuntime, attempt: TaskAttempt, *,
    kind: str, reason: str, now: float, retryable: bool = True,
) -> SchedulerEvent:
    policy = task.retry_policy
    attempt.state = "preempted" if kind == "preempted_external" else "failed"
    attempt.failure_kind = kind
    attempt.finished_at = now

    if kind == "infra_error":
        counter, limit = "infra_retries_used", policy.max_infra_retries
    elif kind == "preempted_external":
        counter, limit = "preempt_retries_used", policy.max_preempt_retries
    else:
        counter, limit = "retries_used", policy.max_retries

    used = getattr(runtime, counter)
    if retryable and used < limit:
        setattr(runtime, counter, used + 1)
        runtime.state = "ready"
        runtime.next_eligible_at = now + (0 if kind == "preempted_external" else policy.backoff_s)
        if kind == "infra_error":
            runtime.failed_infra_hosts[attempt.host_id] = now + max(policy.backoff_s * 4, 120)
    else:
        runtime.state = "failed"

    event_kind = "task_preempted" if kind == "preempted_external" else (
        "task_requeued" if runtime.state == "ready" else "task_failed"
    )
    return SchedulerEvent(now, event_kind, task.id, attempt.host_id, {
        "attempt": attempt.attempt, "failure_kind": kind, "reason": reason,
        "exit_code": attempt.exit_code, "state": runtime.state,
    })


def _preempt(task_id: str, attempt: TaskAttempt, reason: str) -> PreemptAction:
    return PreemptAction(
        task_id, attempt.attempt, attempt.host_id, attempt.pgid, list(attempt.gpu_ids), reason,
        external_job_id=attempt.external_job_id,
    )


def _start_gpu_cooldown(
    host: HostConfig, host_rt: HostRuntime, task_id: str, attempt: TaskAttempt, now: float,
) -> list[SchedulerEvent]:
    if not host.gpu_cooldown_s or not attempt.gpu_ids:
        return []
    until = now + host.gpu_cooldown_s
    for gpu in attempt.gpu_ids:
        host_rt.gpu_cooldown_until[str(gpu)] = until
    return [SchedulerEvent(now, "gpu_cooldown_started", task_id, host.id, {
        "gpu_ids": list(attempt.gpu_ids), "until": until,
    })]


CANCEL_RETRY_INTERVAL_S = 20.0
MAX_CANCEL_ATTEMPTS = 4


def _reconcile_attempt(
    task: TaskSpec, runtime: TaskRuntime, attempt: TaskAttempt, snapshot: HostProbeSnapshot,
    host: HostConfig, host_rt: HostRuntime, now: float, preempts: list[PreemptAction],
    pulls: list[PullAction], events: list[SchedulerEvent],
) -> None:
    status = snapshot.attempts.get(task.id)
    # An omitted observation says nothing about process liveness.
    if status is None or (status.attempt is not None and status.attempt != attempt.attempt):
        return
    if status.job_state is not None:
        if status.job_state == "queued" or attempt.job_state == "queued":
            attempt.last_activity_at = now
            attempt.last_log_change_at = now
        attempt.job_state = status.job_state
    log_line = next((line.strip()[:120] for line in reversed(status.log_tail.splitlines()) if line.strip()), "")
    log_tail_changed = bool(log_line and log_line != attempt.last_log_line)
    if status.log_tail:
        attempt.last_log_line = log_line
    payload = status.done_payload
    if payload is not None:
        attempt.exit_code = payload.get("exit_code")
    timed_out = attempt.state == "cancelling"
    if timed_out and status.pgid_alive and payload is None:
        last_kill = attempt.last_kill_at
        if last_kill is None:
            last_kill = attempt.cancel_requested_at if attempt.cancel_requested_at is not None else 0.0
        retry_immediately = attempt.last_kill_at == 0.0 and attempt.cancel_requested_at != 0.0
        if not retry_immediately and now - last_kill < CANCEL_RETRY_INTERVAL_S:
            return
        reason = attempt.cancel_reason or "timeout"
        if attempt.kill_attempts < MAX_CANCEL_ATTEMPTS:
            attempt.kill_attempts += 1
            attempt.last_kill_at = now
            preempts.append(_preempt(task.id, attempt, reason))
            events.append(SchedulerEvent(now, "task_cancel_retry", task.id, host.id, {
                "attempt": attempt.attempt, "kill_attempts": attempt.kill_attempts, "reason": reason,
            }))
        elif attempt.kill_attempts == MAX_CANCEL_ATTEMPTS:
            # Persist the escalation while the cancelling attempt still owns its lease.
            attempt.kill_attempts = MAX_CANCEL_ATTEMPTS + 1
            attempt.last_kill_at = now
            events.append(SchedulerEvent(now, "task_cancel_escalated", task.id, host.id, {
                "attempt": attempt.attempt, "kill_attempts": MAX_CANCEL_ATTEMPTS,
                "reason": reason, "lease_retained": True,
            }))
        return
    if not timed_out and attempt.cancel_reason is None and payload is not None and attempt.exit_code == 0 and (
        not task.done_markers or status.done_markers_present or payload.get("skipped_existing")
    ):
        attempt.state = runtime.state = "completed"
        attempt.finished_at = now
        runtime.completed_host = host.id
        runtime.completed_out_dir = attempt.out_dir
        events.append(SchedulerEvent(now, "task_completed", task.id, host.id, {"attempt": attempt.attempt}))
        if not payload.get("skipped_existing") or task.pull_to_local or host.mirror_root:
            pulls.append(PullAction(
                task.id, attempt.attempt, host.id, attempt.out_dir, host.mirror_root,
                task.pull_to_local, task.pull_excludes, task.pull_max_mb,
            ))
        if task.host_affinity.startswith("prefer_key:"):
            key = task.host_affinity[len("prefer_key:"):]
            if key not in host_rt.recent_affinity_keys:
                host_rt.recent_affinity_keys.append(key)
        return

    if attempt.cancel_reason == "stall_timeout" and (payload is not None or not status.pgid_alive):
        kind, reason = "task_error", "stall_timeout"
    elif timed_out or (attempt.cancel_reason == "timeout" and (payload is not None or not status.pgid_alive)):
        kind, reason = "task_error", "timeout"
    elif payload is not None:
        if attempt.exit_code == 0:
            kind, reason = "task_error", "missing_done_markers"
        elif _INFRA_LOG.search(status.log_tail):
            kind, reason = "infra_error", "infrastructure_log"
        else:
            kind, reason = "task_error", "nonzero_or_missing_exit_code"
    elif not status.pgid_alive:
        kind, reason = "infra_error", "process_vanished"
    else:
        if attempt.last_activity_at is None:
            attempt.last_activity_at = attempt.started_at
        log_changed = (
            (status.log_size is not None and attempt.last_log_size is not None
             and status.log_size != attempt.last_log_size)
            or (status.log_mtime is not None and attempt.last_log_mtime is not None
                and status.log_mtime != attempt.last_log_mtime)
            or (attempt.last_log_size is None and status.log_size is not None and status.log_size > 0)
            or (status.log_size is None and status.log_mtime is None and log_tail_changed)
        )
        if status.log_size is not None:
            attempt.last_log_size = status.log_size
        if status.log_mtime is not None:
            attempt.last_log_mtime = status.log_mtime
        if attempt.last_log_change_at is None:
            attempt.last_log_change_at = attempt.started_at
        if log_changed:
            attempt.last_log_change_at = now
        samples = [gpu.utilization_pct for gpu in host_rt.gpus if gpu.index in attempt.gpu_ids]
        utilization = max((sample for sample in samples if sample is not None), default=None)
        if utilization is None and not samples and host.backend == "ssh_host":
            utilization = 0
        if log_changed or (utilization is not None and utilization > 0):
            attempt.last_activity_at = now
        silent_s = now - attempt.last_log_change_at
        stall_reason = None
        if task.stall_timeout_s is not None:
            if utilization is not None and utilization < 5 and silent_s >= task.stall_timeout_s:
                stall_reason = "log_and_gpu_idle"
            elif (utilization is None or utilization >= 5) and silent_s >= (
                task.log_stall_grace_s or 2 * task.stall_timeout_s
            ):
                stall_reason = "log_stall_unknown_gpu_utilization" if utilization is None else "gpu_spin_no_log"
        if task.timeout_s is not None and now - attempt.started_at > task.timeout_s:
            attempt.cancel_reason = "timeout"
            attempt.state = "cancelling"
            preempts.append(_preempt(task.id, attempt, "timeout"))
            events.append(SchedulerEvent(now, "task_timeout", task.id, host.id, {"attempt": attempt.attempt}))
        elif stall_reason is not None:
            attempt.cancel_reason = "stall_timeout"
            attempt.state = "cancelling"
            preempts.append(_preempt(task.id, attempt, "stall_timeout"))
            events.append(SchedulerEvent(now, "task_stall_timeout", task.id, host.id, {
                "attempt": attempt.attempt, "stall_timeout_s": task.stall_timeout_s, "idle_s": round(silent_s, 2),
                "stall_reason": stall_reason,
            }))
        if attempt.state == "cancelling":
            attempt.cancel_requested_at = attempt.last_kill_at = now
            attempt.kill_attempts = 1
        return

    nr_reason = None
    if reason not in ("timeout", "stall_timeout", "missing_done_markers"):
        nr_reason = _non_retryable_reason(task, attempt.exit_code, status.log_tail)
    event = _finish_failure(
        task, runtime, attempt, kind=kind, reason=nr_reason or reason, now=now,
        retryable=nr_reason is None,
    )
    if nr_reason is not None:
        event.details["non_retryable"] = True
    events.append(event)
    if kind == "infra_error" or _INFRA_LOG.search(status.log_tail):
        events.extend(_start_gpu_cooldown(host, host_rt, task.id, attempt, now))


def _unreachable(
    state: RunState, host: HostConfig, host_rt: HostRuntime, tasks_by_id: dict[str, TaskSpec], now: float,
) -> list[SchedulerEvent]:
    host_id = host.id
    events = []
    host_rt.consecutive_probe_failures += 1
    if host_rt.first_probe_failure_at is None:
        host_rt.first_probe_failure_at = now
    if host_rt.consecutive_probe_failures < 3:
        return events
    if host_rt.state != "unreachable":
        events.append(SchedulerEvent(now, "host_unreachable", host_id=host_id))
    host_rt.state = "unreachable"
    host_rt.next_probe_at = now + 30 * 2 ** min(2, host_rt.consecutive_probe_failures - 3)
    outage_since = host_rt.last_ok_at
    if outage_since is None:
        outage_since = host_rt.first_probe_failure_at
    for task_id, runtime, attempt in _active_on(state, host_id):
        task = tasks_by_id[task_id]
        if task.retry_policy.retry_on_host_lost and now - outage_since > state.host_lost_timeout_s:
            events.append(_finish_failure(
                task, runtime, attempt, kind="infra_error", reason="host_lost", now=now,
            ))
            events.extend(_start_gpu_cooldown(host, host_rt, task_id, attempt, now))
    return events


def _external_pressure(gpu: GpuSlotSnapshot, host: HostConfig) -> bool:
    return (
        gpu.external_busy or gpu.memory_used_mb > host.external_mem_threshold_mb
        or (gpu.utilization_pct is not None and gpu.utilization_pct > host.max_gpu_util_pct)
    )


def _reconcile_external(
    state: RunState, host: HostConfig, host_rt: HostRuntime, tasks_by_id: dict[str, TaskSpec],
    managed_gpus: set[int], now: float, preempts: list[PreemptAction], events: list[SchedulerEvent],
) -> None:
    occupied = {
        gpu.index for gpu in host_rt.gpus
        if gpu.external_pids or gpu.external_busy or (
            gpu.index not in managed_gpus and _external_pressure(gpu, host)
        )
    }
    host_rt.external_gpu_ticks = {
        str(gpu.index): host_rt.external_gpu_ticks.get(str(gpu.index), 0) + 1 if gpu.index in occupied else 0
        for gpu in sorted(host_rt.gpus, key=lambda slot: slot.index)
    }
    host_rt.external_host_ticks = host_rt.external_host_ticks + 1 if occupied else 0

    policy = host.external_gpu_policy
    if policy == "yield_host" and host.yield_max_busy_gpus is not None:
        if len(occupied) < host.yield_max_busy_gpus:
            policy = "yield_gpu"
    if (not occupied or policy != "yield_host") and host_rt.cordon_reason == "external_yield":
        host_rt.cordoned = False
        host_rt.cordon_reason = None
        if host_rt.state == "cordoned":
            host_rt.state = "ready"
        events.append(SchedulerEvent(now, "host_resumed", host_id=host.id))
    yield_preempt = False
    if (policy == "yield_host" and occupied and host_rt.external_host_ticks >= host.external_grace_ticks
            and not host_rt.cordoned):
        host_rt.cordoned = True
        host_rt.cordon_reason = "external_yield"
        host_rt.state = "cordoned"
        events.append(SchedulerEvent(now, "host_yielded", host_id=host.id))
        yield_preempt = host.yield_preempt_running

    collision_gpus = {gpu.index for gpu in host_rt.gpus if gpu.external_pids or gpu.external_busy}
    for task_id, runtime, attempt in _active_on(state, host.id):
        collisions = sorted(collision_gpus.intersection(attempt.gpu_ids))
        if policy == "skip_gpu" and collisions:
            events.append(SchedulerEvent(now, "external_collision", task_id, host.id, {"gpu_ids": collisions}))
        if attempt.state == "cancelling":
            continue
        yield_gpu = policy == "yield_gpu" and bool(collisions)
        if yield_preempt or yield_gpu or (policy == "preempt_gpu" and any(
            host_rt.external_gpu_ticks[str(gpu)] >= host.external_grace_ticks for gpu in collisions
        )):
            preempts.append(_preempt(task_id, attempt, "preempted_external"))
            events.append(_finish_failure(
                tasks_by_id[task_id], runtime, attempt,
                kind="preempted_external", reason="preempted_external", now=now,
            ))
            if yield_gpu:
                events.append(SchedulerEvent(now, "external_gpu_yielded", task_id, host.id, {"gpu_ids": collisions}))


def reconcile_existing_done_tasks(
    state: RunState, cluster: ClusterConfig, tasks_by_id: dict[str, TaskSpec],
    snapshots: Sequence[HostProbeSnapshot], now: float,
) -> tuple[list[PullAction], list[SchedulerEvent]]:
    """Apply observed markers as their tasks become ready through DAG promotion."""
    pulls: list[PullAction] = []
    events = advance_dag_states(state, tasks_by_id, now)
    observations = [(cluster.hosts[snapshot.host_id], dict.fromkeys(snapshot.existing_done_tasks))
                    for snapshot in snapshots if snapshot.ok and snapshot.existing_done_tasks]
    while observations:
        previous_count = len(events)
        for host, task_ids in observations:
            for task_id in task_ids:
                task = tasks_by_id.get(task_id)
                runtime = state.tasks.get(task_id)
                if (task is None or not task.done_markers or runtime is None or runtime.state != "ready"
                        or not host_matches_task_static(host, task)[0]):
                    continue
                if any(attempt.state in ("running", "submitting", "cancelling") for attempt in runtime.attempts):
                    continue
                out_dir = f"{host.work_root.rstrip('/')}/{state.run_id}/outputs/{task_id}"
                runtime.state = "completed"
                runtime.completed_host = host.id
                runtime.completed_out_dir = out_dir
                events.append(SchedulerEvent(now, "task_completed", task_id, host.id, {
                    "attempt": 0, "skipped_existing": True, "prechecked": True,
                }))
                if task.pull_to_local or host.mirror_root:
                    pulls.append(PullAction(
                        task_id, 0, host.id, out_dir, host.mirror_root,
                        task.pull_to_local, list(task.pull_excludes), task.pull_max_mb,
                    ))
        if len(events) == previous_count:
            break
        events.extend(advance_dag_states(state, tasks_by_id, now))
    return pulls, events


def reconcile_host_probe(
    state: RunState, cluster: ClusterConfig, tasks_by_id: dict[str, TaskSpec],
    snapshot: HostProbeSnapshot, now: float, *, defer_existing_done: bool = False,
) -> tuple[list[PreemptAction], list[PullAction], list[SchedulerEvent]]:
    """Apply a probe. Execute returned preemptions before launching replacements."""
    host = cluster.hosts[snapshot.host_id]
    host_rt = state.hosts[host.id]
    preempts: list[PreemptAction] = []
    pulls: list[PullAction] = []
    if not snapshot.ok:
        events = _unreachable(state, host, host_rt, tasks_by_id, now)
        events.extend(advance_dag_states(state, tasks_by_id, now))
        return preempts, pulls, events

    events: list[SchedulerEvent] = []
    host_rt.consecutive_probe_failures = 0
    host_rt.first_probe_failure_at = None
    host_rt.last_ok_at = now
    host_rt.next_probe_at = now
    if snapshot.mount_error and (host_rt.state != "mount_error" or host_rt.mount_error != snapshot.mount_error):
        events.append(SchedulerEvent(now, "host_mount_error", host_id=host.id, details={
            "mount_error": snapshot.mount_error,
        }))
    host_rt.mount_error = snapshot.mount_error
    was_disk_full = host_rt.disk_full or host_rt.state == "disk_full"
    host_rt.disk_full = was_disk_full
    if snapshot.disk_free_gb is not None:
        host_rt.disk_full = snapshot.disk_free_gb < host.min_disk_free_gb
        if host_rt.disk_full and not was_disk_full:
            events.append(SchedulerEvent(now, "host_disk_full", host_id=host.id, details={
                "disk_free_gb": snapshot.disk_free_gb,
            }))
    host_rt.state = "disk_full" if host_rt.disk_full else ("cordoned" if host_rt.cordoned else "ready")
    host_rt.gpus = [GpuSlotSnapshot.from_dict(gpu.to_dict()) for gpu in snapshot.gpus]
    host_rt.cluster_capacity = snapshot.cluster_capacity
    host_rt.sibling_gpu_ids = snapshot.sibling_gpu_ids

    for task_id, runtime, attempt in _active_on(state, host.id):
        _reconcile_attempt(
            tasks_by_id[task_id], runtime, attempt, snapshot, host, host_rt, now, preempts, pulls, events,
        )
    managed_gpus = {gpu for runtime in state.tasks.values()
                    if (attempt := runtime.leased_attempt) is not None and attempt.host_id == host.id
                    for gpu in attempt.gpu_ids}
    _reconcile_external(state, host, host_rt, tasks_by_id, managed_gpus | set(host_rt.sibling_gpu_ids),
                        now, preempts, events)
    if host_rt.mount_error:
        host_rt.state = "mount_error"
    if defer_existing_done:
        events.extend(advance_dag_states(state, tasks_by_id, now))
    else:
        transfers, changes = reconcile_existing_done_tasks(state, cluster, tasks_by_id, (snapshot,), now)
        pulls.extend(transfers)
        events.extend(changes)
    return preempts, pulls, events


def compute_free_gpus(
    host_cfg: HostConfig, host_rt: HostRuntime, leased_gpus: set[int], now: float,
) -> list[int]:
    return _usable_gpus(host_cfg, host_rt, leased_gpus, now)


def _usable_gpus(
    host_cfg: HostConfig, host_rt: HostRuntime, leased_gpus: set[int], now: float, *,
    include_leased: bool = False,
) -> list[int]:
    if host_cfg.accelerator == "cpu":
        return []
    excluded = set(host_rt.cordoned_gpus) | set(host_rt.sibling_gpu_ids)
    allowed = None if host_cfg.gpu_ids is None else set(host_cfg.gpu_ids)
    free = set()
    for gpu in host_rt.gpus:
        if gpu.index in excluded or (allowed is not None and gpu.index not in allowed):
            continue
        if host_rt.gpu_cooldown_until.get(str(gpu.index), now) > now:
            continue
        leased = gpu.index in leased_gpus
        if leased and not include_leased:
            continue
        if include_leased or host_cfg.external_gpu_policy != "ignore":
            if gpu.external_pids or gpu.external_busy or (not leased and _external_pressure(gpu, host_cfg)):
                continue
        if (not leased and gpu.memory_total_mb > 0
                and gpu.memory_total_mb - gpu.memory_used_mb < host_cfg.min_free_mem_mb):
            continue
        free.add(gpu.index)
    return sorted(free)


def _downstream_counts(tasks_by_id: dict[str, TaskSpec]) -> dict[str, int]:
    descendants: dict[str, set[str]] = {task_id: set() for task_id in tasks_by_id}
    direct_dependents = Counter(dep for task in tasks_by_id.values() for dep in set(task.depends_on))
    queue = deque(task_id for task_id in tasks_by_id if not direct_dependents[task_id])
    while queue:
        task_id = queue.popleft()
        for dep in set(tasks_by_id[task_id].depends_on):
            descendants[dep].add(task_id)
            descendants[dep].update(descendants[task_id])
            direct_dependents[dep] -= 1
            if not direct_dependents[dep]:
                queue.append(dep)
    return {task_id: len(children) for task_id, children in descendants.items()}


def _primary_dep_host(state: RunState, task: TaskSpec) -> str | None:
    """Choose the host with the most completed dependencies, breaking ties by host ID."""
    hosts = Counter(
        state.tasks[dep].completed_host for dep in dict.fromkeys(task.depends_on)
        if state.tasks[dep].state == "completed" and state.tasks[dep].completed_host is not None
    )
    return min(hosts, key=lambda host: (-hosts[host], host), default=None)


def _new_assignment(task: TaskSpec, runtime: TaskRuntime, host: HostConfig, gpu_ids: list[int],
                    run_id: str) -> DispatchAssignment:
    next_attempt = len(runtime.attempts) + 1
    root = f"{host.work_root.rstrip('/')}/{run_id}"
    return DispatchAssignment(
        task.id, host.id, gpu_ids, next_attempt, f"{root}/outputs/{task.id}",
        f"{root}/tasks/{task.id}/attempt-{next_attempt:03d}",
    )


def _host_ready(host_rt: HostRuntime) -> bool:
    return (
        host_rt.state == "ready" and host_rt.preflight_ok
        and not (host_rt.cordoned or host_rt.disk_full or host_rt.mount_error)
    )


def _release_drain(host_rt: HostRuntime, host_id: str, now: float) -> SchedulerEvent:
    task_id = host_rt.draining_for
    host_rt.draining_for = None
    host_rt.draining_since = None
    return SchedulerEvent(now, "host_drain_released", task_id, host_id, {"task_id": task_id})


def _release_task_drains(state: RunState, task_id: str, now: float) -> list[SchedulerEvent]:
    return [
        _release_drain(host_rt, host_id, now) for host_id, host_rt in sorted(state.hosts.items())
        if host_rt.draining_for == task_id
    ]


def plan_dispatches(
    state: RunState, cluster: ClusterConfig, tasks_by_id: dict[str, TaskSpec] | DispatchManifest,
    run_id: str | float | None = None, now: float | None = None,
) -> tuple[list[DispatchAssignment], list[SchedulerEvent]]:
    """Propose assignments from a manifest or a task map and explicit run ID."""
    if isinstance(tasks_by_id, DispatchManifest):
        if now is None and isinstance(run_id, (int, float)):
            now = run_id
        run_id = state.run_id
        tasks_by_id = {task.id: task for task in tasks_by_id.tasks}
    if not isinstance(run_id, str) or not VALID_ID_RE.fullmatch(run_id):
        raise ValidationError(f"Invalid run ID: {run_id!r}")
    if now is None:
        raise TypeError("plan_dispatches requires a scheduling timestamp")
    events = []
    leases: dict[str, set[int]] = {host_id: set() for host_id in cluster.hosts}
    cpu_tasks: Counter[str] = Counter()
    active_tasks: Counter[str] = Counter()
    free_pods = {}
    for host_id, runtime in state.hosts.items():
        count = (runtime.cluster_capacity or {}).get("free_pods")
        if type(count) is int:
            free_pods[host_id] = count
    unknown_estimates = set()
    drain_by_host: dict[str, float] = {host_id: 0.0 for host_id in cluster.hosts}
    for task_id, runtime in state.tasks.items():
        attempt = runtime.leased_attempt
        if attempt is not None:
            active_tasks[attempt.host_id] += 1
            if tasks_by_id[task_id].est_duration_s == 0:
                unknown_estimates.add(attempt.host_id)
            if attempt.state == "running":
                remaining = tasks_by_id[task_id].est_duration_s - (now - attempt.started_at)
                drain_by_host[attempt.host_id] = max(drain_by_host[attempt.host_id], remaining)
            if attempt.gpu_ids:
                leases[attempt.host_id].update(attempt.gpu_ids)
            else:
                cpu_tasks[attempt.host_id] += 1

    timed_out_drains = set()
    for host_id, host_rt in sorted(state.hosts.items()):
        if host_rt.draining_for is None:
            continue
        task = tasks_by_id.get(host_rt.draining_for)
        runtime = state.tasks.get(host_rt.draining_for)
        host = cluster.hosts.get(host_id)
        if (
            task is None or runtime is None or runtime.state != "ready" or runtime.next_eligible_at > now
            or host is None or not _host_ready(host_rt) or not host_matches_task_static(host, task)[0]
            or (task.host_affinity == "require_dep_host" and host_id != _primary_dep_host(state, task))
            or len(_usable_gpus(host, host_rt, leases[host_id], now, include_leased=True)) < task.gpus
        ):
            events.append(_release_drain(host_rt, host_id, now))
            continue
        limit = task.max_drain_wait_s if task.max_drain_wait_s is not None else host.max_drain_wait_s
        if limit is not None and host_rt.draining_since is not None and now - host_rt.draining_since >= limit:
            timed_out_drains.add((host_id, task.id))
            _release_drain(host_rt, host_id, now)
            events.append(SchedulerEvent(now, "drain_timeout", task.id, host_id, {"max_drain_wait_s": limit}))

    events.extend(advance_dag_states(state, tasks_by_id, now))
    downstream = _downstream_counts(tasks_by_id)
    ready = sorted(
        (tasks_by_id[task_id] for task_id, rt in state.tasks.items()
         if rt.state == "ready" and rt.next_eligible_at <= now),
        key=lambda task: (
            -task.priority, -downstream[task.id], -task.gpus, -task.est_duration_s,
            task.manifest_index, task.id,
        ),
    )
    assignments = []
    for task in ready:
        runtime = state.tasks[task.id]
        dep_host = _primary_dep_host(state, task)
        affinity_key = task.host_affinity.partition(":")[2]
        candidates = []
        drain_candidates = []
        for host_id, host in cluster.hosts.items():
            host_rt = state.hosts[host_id]
            if (
                not _host_ready(host_rt)
                or host_rt.draining_for not in (None, task.id)
                or not host_matches_task_static(host, task)[0]
                or (task.host_affinity == "require_dep_host" and host_id != dep_host)
            ):
                continue
            affinity_bonus = 0.0
            if task.host_affinity == "prefer_dep_host" and host_id == dep_host:
                affinity_bonus += 100.0
            if affinity_key and affinity_key in host_rt.recent_affinity_keys:
                affinity_bonus += 50.0
            free_gpus = []
            if host.backend == "batch_cli":
                if active_tasks[host_id] >= host.backend_config.get("max_concurrent_jobs", 1):
                    continue
                if host_id in free_pods and free_pods[host_id] < task.nodes:
                    continue
                if host.accelerator != "cpu":
                    free_gpus = compute_free_gpus(host, host_rt, leases[host_id], now)
                    if not free_gpus:
                        continue
            elif task.gpus:
                free_gpus = compute_free_gpus(host, host_rt, leases[host_id], now)
                if len(free_gpus) < task.gpus:
                    if (
                        task.gpus > 1 and host_rt.draining_for is None
                        and (host_id, task.id) not in timed_out_drains
                        and len(_usable_gpus(host, host_rt, leases[host_id], now, include_leased=True)) >= task.gpus
                    ):
                        drain_candidates.append((drain_by_host[host_id], -affinity_bonus, -host.speed_weight, host_id))
                    continue
            elif cpu_tasks[host_id] >= host.max_concurrent_cpu_tasks:
                continue

            cooling = runtime.failed_infra_hosts.get(host_id, now) > now
            score = 10.0 * host.speed_weight - (500.0 if cooling else 0.0) + affinity_bonus
            candidates.append((cooling, -score, host_id, free_gpus))
        if not candidates:
            if drain_candidates and not any(host.draining_for == task.id for host in state.hosts.values()):
                candidate_ids = [candidate[-1] for candidate in drain_candidates]
                if unknown_estimates.intersection(candidate_ids):
                    host_id = min(candidate_ids, key=lambda hid: (active_tasks[hid], len(leases[hid]), hid))
                else:
                    host_id = min(drain_candidates)[-1]
                estimate = drain_by_host[host_id]
                host_rt = state.hosts[host_id]
                host_rt.draining_for = task.id
                host_rt.draining_since = now
                events.append(SchedulerEvent(now, "host_draining", task.id, host_id, {
                    "task_id": task.id, "gpus_needed": task.gpus, "est_drain_s": round(estimate, 2),
                }))
            continue
        _, _, host_id, free_gpus = min(candidates)
        host = cluster.hosts[host_id]
        if host.backend == "batch_cli":
            active_tasks[host_id] += 1
            if host_id in free_pods:
                free_pods[host_id] -= task.nodes
        gpu_ids = free_gpus[:1 if host.backend == "batch_cli" else task.gpus]
        if gpu_ids:
            leases[host_id].update(gpu_ids)
        else:
            cpu_tasks[host_id] += 1
        assignments.append(_new_assignment(task, runtime, host, gpu_ids, run_id))
        if task.gpus > 1:
            events.extend(_release_task_drains(state, task.id, now))
    return assignments, events


def _validate_assignment(
    state: RunState, assignment: DispatchAssignment, now: float, allowed_states: tuple[str, ...],
) -> TaskRuntime:
    runtime = state.tasks[assignment.task_id]
    if (
        runtime.state not in allowed_states or runtime.next_eligible_at > now
        or assignment.attempt != len(runtime.attempts) + 1
    ):
        raise ValidationError(f"Stale dispatch assignment for task {assignment.task_id!r}")
    return runtime


def _record_attempt(state: RunState, assignment: DispatchAssignment, now: float) -> TaskAttempt:
    runtime = _validate_assignment(state, assignment, now, ("ready", "relaying"))
    attempt = TaskAttempt(
        assignment.attempt, assignment.host_id, list(assignment.gpu_ids),
        assignment.out_dir, assignment.attempt_dir, now,
    )
    runtime.attempts.append(attempt)
    return attempt


def mark_dispatch_submitting(
    state: RunState, assignment: DispatchAssignment, now: float, *, submission_key: str,
) -> SchedulerEvent:
    attempt = _record_attempt(state, assignment, now)
    attempt.state = state.tasks[assignment.task_id].state = "submitting"
    attempt.submission_key = submission_key
    _release_task_drains(state, assignment.task_id, now)
    return SchedulerEvent(now, "task_submitting", assignment.task_id, assignment.host_id, {
        "attempt": attempt.attempt, "gpu_ids": list(attempt.gpu_ids), "submission_key": submission_key,
    })


def _dispatch_attempt(state: RunState, assignment: DispatchAssignment, now: float) -> TaskAttempt:
    attempt = state.tasks[assignment.task_id].submitting_attempt
    if attempt is None:
        return _record_attempt(state, assignment, now)
    if (attempt.attempt, attempt.host_id, attempt.attempt_dir) != (
        assignment.attempt, assignment.host_id, assignment.attempt_dir,
    ):
        raise ValidationError(f"Stale dispatch assignment for task {assignment.task_id!r}")
    return attempt


def mark_dispatch_started(
    state: RunState, assignment: DispatchAssignment, now: float, *, pgid: int | None = None,
    external_job_id: str | None = None,
) -> SchedulerEvent:
    attempt = _dispatch_attempt(state, assignment, now)
    attempt.pgid = pgid
    attempt.external_job_id = external_job_id
    attempt.state = state.tasks[assignment.task_id].state = "running"
    _release_task_drains(state, assignment.task_id, now)
    return SchedulerEvent(
        now, "task_started", assignment.task_id, assignment.host_id,
        {"attempt": assignment.attempt, "gpu_ids": list(assignment.gpu_ids), "pgid": pgid,
         **({"external_job_id": external_job_id} if external_job_id else {})},
    )


def mark_dispatch_launch_failed(
    state: RunState, assignment: DispatchAssignment, task: TaskSpec, now: float, *,
    reason: str = "launch_failed", retryable: bool = True,
) -> SchedulerEvent:
    if task.id != assignment.task_id:
        raise ValidationError(f"Launch failure assignment is for a different task: {assignment.task_id!r}")
    attempt = _dispatch_attempt(state, assignment, now)
    return _finish_failure(
        task, state.tasks[task.id], attempt, kind="infra_error", reason=reason, now=now,
        retryable=retryable and _non_retryable_reason(task, None, reason) is None,
    )


def needs_cross_host_relay(state: RunState, task: TaskSpec, target_host_id: str) -> list[RelayInput]:
    return [
        relay for relay in task.relay_inputs
        if state.tasks[relay.from_task].state == "completed"
        and state.tasks[relay.from_task].completed_host not in (None, target_host_id)
    ]


def mark_task_relaying(state: RunState, assignment: DispatchAssignment, now: float) -> list[SchedulerEvent]:
    runtime = _validate_assignment(state, assignment, now, ("ready",))
    runtime.state = "relaying"
    return [SchedulerEvent(now, "relay_started", assignment.task_id, assignment.host_id, {
        "attempt": assignment.attempt,
    })]


def mark_relay_failed(
    state: RunState, manifest: DispatchManifest, assignment: DispatchAssignment, reason: str,
    now: float, *, retryable: bool,
) -> list[SchedulerEvent]:
    tasks_by_id = {task.id: task for task in manifest.tasks}
    task = tasks_by_id[assignment.task_id]
    runtime = _validate_assignment(state, assignment, now, ("relaying",))
    attempt = _record_attempt(state, assignment, now)
    failure = _finish_failure(
        task, runtime, attempt, kind="infra_error", reason=reason, now=now, retryable=retryable,
    )
    return [failure, *advance_dag_states(state, tasks_by_id, now)]


def has_active_tasks(state: RunState) -> bool:
    return any(runtime.state in ("running", "submitting", "relaying") for runtime in state.tasks.values())


def task_counts(state: RunState) -> dict[str, int]:
    return dict(sorted(Counter(runtime.state for runtime in state.tasks.values()).items()))


def build_summary(state: RunState) -> dict[str, Any]:
    return {
        "run_id": state.run_id,
        "created_at": state.created_at,
        "terminal": is_run_terminal(state),
        "task_counts": task_counts(state),
        "tasks": {task_id: runtime.to_dict() for task_id, runtime in sorted(state.tasks.items())},
        "hosts": {host_id: runtime.to_dict() for host_id, runtime in sorted(state.hosts.items())},
    }


def is_run_terminal(state: RunState) -> bool:
    return all(runtime.state in TERMINAL_TASK_STATES for runtime in state.tasks.values())


is_terminal = is_run_terminal
