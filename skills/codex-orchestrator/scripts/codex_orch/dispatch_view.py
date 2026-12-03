"""Read dispatch records and project fields for operator-facing views."""

import json
import math
import re
from pathlib import Path

from .env import redact_secrets


ACTIVE_TASK_STATES = {"running", "queued", "submitting"}
ACTIVE_TASK_FIELDS = ("id", "state", "host", "nodes", "gpus", "external_job_id", "last_log_line")
CAPACITY_FIELDS = ("total_gpus", "free_gpus", "leased_gpus", "external_busy_gpus",
                   "free_pods", "total_pods", "pod_gpu", "active_managed_jobs")
FAILURE_FIELDS = ("id", "host", "failure_reason", "last_log_line")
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


def task_details(tasks, specs):
    resources = {task["id"]: task for task in (specs if isinstance(specs, list) else [])
                 if isinstance(task, dict)
                 and isinstance(task.get("id"), str)}
    active, failures = [], []
    for task_id, task in object_fields(tasks).items():
        task = object_fields(task)
        state = task.get("state")
        attempts = task.get("attempts")
        attempt = object_fields(attempts[-1]) if isinstance(attempts, list) and attempts else {}
        if not isinstance(state, str):
            continue
        spec = resources.get(task_id, {})
        row = {"id": task_id, "host": attempt.get("host_id"),
               "last_log_line": attempt.get("last_log_line", "")}
        if state in ACTIVE_TASK_STATES:
            active.append(dict(row, state="queued" if state == "running" and attempt.get("job_state") == "queued" else state,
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
    return dict(result, node_gpu_histogram=histogram, leased_gpus=leased,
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

    def text(key):
        return safe_text(summary.get(key), secret=secret) or safe_text(entry.get(key), secret=secret)

    return {
        "run_id": text("run_id") or safe_text(run_dir.name, secret=secret),
        "queue_name": text("queue_name"),
        "workspace_root": text("workspace_root"),
        "run_dir": safe_text(str(run_dir), secret=secret),
        "controller_alive": summary.get("controller_alive") is True,
        "terminal": terminal,
        "stale_controller": not terminal and summary.get("controller_alive") is False,
        "task_counts": {safe_text(key, secret=secret): count for key, count in counts.items()
                        if type(count) is int and count >= 0},
        "hosts": host_details(summary.get("host_gpu_summary", summary.get("hosts", entry.get("hosts"))),
                              secret=secret),
        "active_tasks": compact_tasks(summary.get("active_tasks"), ACTIVE_TASK_FIELDS, secret=secret),
        "recent_failures": compact_tasks(summary.get("recent_failures"), FAILURE_FIELDS, 5, secret=secret),
        "updated_at": number(summary.get("updated_at"), number(entry.get("updated_at"), 0)),
    }
