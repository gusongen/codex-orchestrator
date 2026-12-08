"""Read dispatch records and project fields for operator-facing views."""

import json
import math
import re
from collections import Counter
from pathlib import Path

from .env import redact_secrets


ACTIVE_TASK_STATES = {"running", "queued", "submitting"}
ACTIVE_TASK_FIELDS = ("id", "state", "host", "nodes", "gpus", "external_job_id", "last_log_line")
CAPACITY_FIELDS = ("total_gpus", "free_gpus", "leased_gpus", "external_busy_gpus",
                   "free_pods", "total_pods", "pod_gpu", "active_managed_jobs")
FAILURE_FIELDS = ("id", "host", "failure_reason", "last_log_line")
TASK_LIMIT = 64
TASK_PRIORITY = {
    state: priority
    for priority, states in enumerate((
        ("failed", "stalled", "blocked_dep"),
        ("running", "submitting", "queued", "starting"),
        ("ready", "pending"),
        ("completed", "succeeded", "done", "ok"),
        ("cancelled", "canceled"),
    ))
    for state in states
}
_CREDENTIAL = re.compile(
    r"""(?i)(?<![\w-])["']?(?:x-sidecar-token|(?:[\w-]+[_-])?(?:token|api[_-]key|password|secret))"""
    r"""["']?\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s&,;]+)"""
)


def object_fields(value):
    return value if isinstance(value, dict) else {}


def read_object(path):
    try:
        if path.is_file() and not path.is_symlink():
            return object_fields(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def registry_entries(directory):
    entries = object_fields(read_object(directory / "dispatch_runs.json").get("runs"))
    for entry in entries.values():
        entry = object_fields(entry)
        path = entry.get("run_dir")
        if isinstance(path, str) and "\0" not in path and Path(path).is_absolute():
            yield Path(path), entry


def number(value, default=None):
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return default


def timestamp(value):
    if type(value) not in (int, float):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def integer(value, default=None):
    return value if type(value) is int else default


def safe_text(value, limit=None, *, secret=None):
    if not isinstance(value, str):
        return None
    if secret:
        value = value.replace(secret, "[REDACTED]")
    value = _CREDENTIAL.sub("[REDACTED]", redact_secrets(value))
    return value[:limit] if limit is not None else value


def compact_tasks(rows, fields, limit=None, *, secret=None):
    if not isinstance(rows, list):
        return []
    tasks = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        tasks.append({
            key: number(row.get(key)) if key in ("nodes", "gpus")
            else safe_text(row.get(key), 200 if key in ("last_log_line", "failure_reason") else None,
                           secret=secret)
            for key in fields
        })
        if len(tasks) == limit:
            break
    return tasks


def display_state(state, attempt):
    return "queued" if state == "running" and attempt.get("job_state") == "queued" else state


def latest_attempt(task):
    attempts = task.get("attempts")
    if isinstance(attempts, list) and attempts:
        return object_fields(attempts[-1]), len(attempts)
    return {}, 0


def task_details(tasks, specs):
    resources = {task["id"]: task for task in (specs if isinstance(specs, list) else [])
                 if isinstance(task, dict)
                 and isinstance(task.get("id"), str)}
    active, failures = [], []
    for task_id, task in object_fields(tasks).items():
        task = object_fields(task)
        state = task.get("state")
        attempt, _ = latest_attempt(task)
        if not isinstance(state, str):
            continue
        spec = resources.get(task_id, {})
        row = {"id": task_id, "host": attempt.get("host_id"),
               "last_log_line": attempt.get("last_log_line", "")}
        if state in ACTIVE_TASK_STATES:
            active.append(dict(row, state=display_state(state, attempt),
                               nodes=spec.get("nodes", 1), gpus=spec.get("gpus"),
                               external_job_id=attempt.get("external_job_id")))
        elif state in ("failed", "stalled"):
            failures.append((number(attempt.get("finished_at"), 0),
                             dict(row, failure_reason=attempt.get("failure_kind") or attempt.get("cancel_reason"))))
    failures.sort(key=lambda pair: pair[0], reverse=True)
    return (compact_tasks(active, ACTIVE_TASK_FIELDS),
            compact_tasks([row for _, row in failures], FAILURE_FIELDS, 5))


def gpu_ids(values):
    return [value for value in values if type(value) is int and value >= 0] if isinstance(values, list) else []


def execution_host(task, attempt):
    for host in (attempt.get("host_id"), task.get("completed_host")):
        if isinstance(host, str) and host:
            return host
    return None


def project_task(task_id, task, state, attempt, attempt_count, *, secret):
    ids = gpu_ids(attempt.get("gpu_ids"))
    metadata = object_fields(task.get("metadata"))
    row = {
        "id": safe_text(task_id, 256, secret=secret),
        "state": safe_text(state, 64, secret=secret),
        "raw_state": safe_text(task.get("state"), 64, secret=secret) or "",
        "attempt_count": attempt_count,
        "retries_used": max(0, integer(task.get("retries_used"), 0)),
        "host": safe_text(execution_host(task, attempt), 256, secret=secret),
        "gpu_ids": ids[:32],
        "nodes": integer(attempt.get("nodes"), integer(task.get("nodes"), integer(metadata.get("nodes")))),
        "gpus": len(ids) if ids else integer(task.get("gpus"), integer(metadata.get("gpus"))),
        "job_state": safe_text(attempt.get("job_state"), 64, secret=secret),
        "started_at": timestamp(attempt.get("started_at")),
        "finished_at": timestamp(attempt.get("finished_at")),
        "exit_code": integer(attempt.get("exit_code")),
        "failure_kind": safe_text(attempt.get("failure_kind"), 200, secret=secret),
        "cancel_reason": safe_text(attempt.get("cancel_reason"), 200, secret=secret),
        "last_log_change_at": timestamp(attempt.get("last_log_change_at")),
        "last_log_line": safe_text(attempt.get("last_log_line"), 200, secret=secret),
    }
    for key, limit in (("external_job_id", 256), ("out_dir", 1024), ("attempt_dir", 1024)):
        value = safe_text(attempt.get(key), secret=secret)
        row[key] = value[:limit] if value is not None else None
        row[key + "_truncated"] = value is not None and len(value) > limit
    return row


def run_task_details(tasks, counts, *, secret):
    recorded = isinstance(tasks, (dict, list))
    if isinstance(tasks, dict):
        entries = tasks.items()
    elif isinstance(tasks, list):
        entries = ((object_fields(task).get("id"), task) for task in tasks)
    else:
        entries = ()

    display_counts = Counter()
    hosts = Counter()
    finished_at = None
    ordered = []
    for task_id, task in entries:
        task = object_fields(task)
        task_id = task_id if isinstance(task_id, str) else ""
        raw_state = task.get("state")
        attempt, attempt_count = latest_attempt(task)
        state = display_state(raw_state if isinstance(raw_state, str) else "unknown", attempt)
        display_counts[safe_text(state, secret=secret)] += 1
        host = execution_host(task, attempt)
        if host is not None:
            hosts[host] += 1
        end = timestamp(attempt.get("finished_at"))
        if end is not None and (finished_at is None or end > finished_at):
            finished_at = end
        ordered.append((TASK_PRIORITY.get(state, 5), task_id, state, task, attempt, attempt_count))

    if not recorded:
        for state, count in counts.items():
            if type(count) is int and count >= 0:
                display_counts[safe_text(state, secret=secret)] += count
    ordered.sort(key=lambda row: (row[0], row[1]))
    total = len(ordered) if recorded else sum(display_counts.values())
    host_counts = Counter()
    for host, count in hosts.items():
        host_counts[safe_text(host, 256, secret=secret)] += count
    sorted_hosts = sorted(host_counts, key=lambda host: (-host_counts[host], host))
    rows = [project_task(task_id, task, state, attempt, attempt_count, secret=secret)
            for _, task_id, state, task, attempt, attempt_count in ordered[:TASK_LIMIT]]
    return {
        "task_total": total,
        "display_counts": dict(display_counts),
        "primary_task_id": (rows[0]["id"] or None) if recorded and total == 1 else None,
        "execution_hosts": sorted_hosts[:4],
        "execution_host_count": len(hosts),
        "execution_host_task_counts": dict(host_counts),
        "last_task_finished_at": finished_at,
        "tasks": rows,
        "tasks_truncated": total > len(rows),
        "tasks_recorded": recorded,
    }


def gpu_histogram(value):
    if not isinstance(value, dict):
        return None
    return {str(key): count for key, count in value.items()
            if re.fullmatch(r"[0-9]+", str(key)) and type(count) is int and count >= 0}


def gpu_details(value):
    if not isinstance(value, list):
        return []
    return [
        {"index": row["index"], "memory_used_mb": number(row.get("memory_used_mb")),
         "memory_total_mb": number(row.get("memory_total_mb")),
         "utilization_pct": number(row.get("utilization_pct")),
         "external_busy": row.get("external_busy") is True}
        for row in value[:32]
        if isinstance(row, dict) and type(row.get("index")) is int and row["index"] >= 0
    ]


def managed_batch_load(tasks):
    jobs = {}
    unknown = False
    for task in tasks:
        if task.get("state") not in ("running", "submitting"):
            continue
        job = task.get("external_job_id")
        key = ("job", job) if isinstance(job, str) and job else ("task", task.get("run_dir"), task.get("id"))
        nodes, gpus = task.get("nodes"), task.get("gpus")
        if type(nodes) is int and nodes > 0 and type(gpus) is int and gpus > 0:
            jobs.setdefault(key, nodes * gpus)
        else:
            unknown = True
            jobs.setdefault(key, 0)
    return (None if unknown else sum(jobs.values())), len(jobs)


def external_busy_gpus(total, free, leased):
    if all(type(count) is int and count >= 0 for count in (total, free, leased)) and total >= free + leased:
        return total - free - leased
    return None


def monitor_metadata(capacity, secret=None):
    capacity = object_fields(capacity)
    rows = capacity.get("node_details")
    rows = rows if isinstance(rows, list) else []
    return {
        **{key: safe_text(capacity.get(key), secret=secret)
           for key in ("quota_name", "quota_id", "gpu_type", "capacity_source")},
        "nodes_known": capacity.get("nodes_known") is True,
        "actual_utilization_pct": number(capacity.get("actual_utilization_pct")),
        "node_details": [
            {**{key: safe_text(row.get(key), secret=secret) for key in ("name", "state", "gpu_type")},
             **{key: number(row.get(key)) for key in ("total", "allocated", "free")}}
            for row in rows[:1000] if isinstance(row, dict)
        ],
    }


def batch_capacity(capacity, leased=None):
    capacity = object_fields(capacity)
    result = {key: number(capacity.get(key)) for key in (
        "total_gpus", "free_gpus", "free_pods", "total_pods", "pod_gpu", "active_managed_jobs",
    )}
    raw_histogram = capacity.get("node_gpu_histogram")
    histogram = gpu_histogram(raw_histogram)
    if result["free_gpus"] is None and raw_histogram and histogram is not None:
        free = 0
        for index, count in histogram.items():
            try:
                free += int(index) * count
            except ValueError:
                continue
        result["free_gpus"] = free
    return dict(result, **monitor_metadata(capacity), node_gpu_histogram=histogram, leased_gpus=leased,
                external_busy_gpus=external_busy_gpus(result["total_gpus"], result["free_gpus"], leased))


def host_fields(host, *, secret=None):
    is_batch = host.get("backend") == "batch_cli"
    raw_gpus = host.get("gpus")
    gpus = [] if is_batch else gpu_details(raw_gpus)
    capacity = object_fields(host.get("cluster_capacity"))
    free_ids = host.get("free_gpu_ids")
    fallback = batch_capacity(capacity) if is_batch else {
        "total_gpus": len(raw_gpus) if gpus else None,
        "free_gpus": len(set(gpu_ids(free_ids))) if isinstance(free_ids, list) and gpus else None,
        "free_pods": number(capacity.get("free_pods")),
    }
    reachable = host.get("ok", host.get("reachable"))
    return {
        **{key: safe_text(host.get(key), secret=secret)
           for key in ("backend", "accelerator", "state", "warning", "error")},
        **{key: number(host.get(key, fallback.get(key))) for key in CAPACITY_FIELDS},
        "node_gpu_histogram": gpu_histogram(host.get("node_gpu_histogram", capacity.get("node_gpu_histogram"))),
        **monitor_metadata(host if "node_details" in host else capacity, secret=secret),
        "reachable": reachable if type(reachable) is bool else None,
        "disk_free_gb": number(host.get("disk_free_gb")),
        "free_gpu_ids": gpu_ids(free_ids),
        "leased_gpu_ids": gpu_ids(host.get("leased_gpu_ids")),
        "probed_at": number(host.get("probed_at")),
        "last_attempt_at": number(host.get("last_attempt_at")),
        "gpus": gpus,
    }


def host_details(hosts, *, secret=None):
    return {safe_text(host_id, secret=secret): host_fields(host, secret=secret)
            for host_id, host in object_fields(hosts).items() if isinstance(host, dict)}


def lease_details(hosts, run_paths=None, *, secret=None):
    result = {}
    for host_id, entries in object_fields(hosts).items():
        for run_path, lease in object_fields(entries).items():
            if not isinstance(lease, dict) or (run_paths is not None and run_path not in run_paths):
                continue
            string_ids = lease.get("external_job_ids")
            result.setdefault(safe_text(host_id, secret=secret), {})[safe_text(run_path, secret=secret)] = {
                "run_id": safe_text(lease.get("run_id"), secret=secret),
                "gpu_ids": gpu_ids(lease.get("gpu_ids")),
                "managed_pgids": gpu_ids(lease.get("managed_pgids")),
                "external_job_ids": [safe_text(job, secret=secret) for job in string_ids if isinstance(job, str)]
                if isinstance(string_ids, list) else [],
            }
    return result


def run_details(run_dir, entry, summary, *, secret=None):
    counts = object_fields(summary.get("task_counts", entry.get("task_counts")))
    terminal = summary.get("terminal", entry.get("terminal")) is True
    alive = summary.get("controller_alive")
    safe_counts = {safe_text(key, secret=secret): count for key, count in counts.items()
                   if type(count) is int and count >= 0}

    def text(key):
        return safe_text(summary.get(key), secret=secret) or safe_text(entry.get(key), secret=secret)

    return {
        "run_id": text("run_id") or safe_text(run_dir.name, secret=secret),
        "queue_name": text("queue_name"),
        "workspace_root": text("workspace_root"),
        "run_dir": safe_text(str(run_dir), secret=secret),
        "controller_alive": alive is True,
        "terminal": terminal,
        "stale_controller": not terminal and alive is False,
        "task_counts": safe_counts,
        "hosts": host_details(summary.get("host_gpu_summary", summary.get("hosts", entry.get("hosts"))),
                              secret=secret),
        "active_tasks": compact_tasks(summary.get("active_tasks"), ACTIVE_TASK_FIELDS, secret=secret),
        "recent_failures": compact_tasks(summary.get("recent_failures"), FAILURE_FIELDS, 5, secret=secret),
        "updated_at": number(summary.get("updated_at"), number(entry.get("updated_at"), 0)),
        "created_at": timestamp(summary.get("created_at")),
        "controller_status": "alive" if alive is True else "lost" if alive is False else "unknown",
        **run_task_details(summary.get("tasks"), counts, secret=secret),
    }
