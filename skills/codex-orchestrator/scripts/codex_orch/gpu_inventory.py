"""Build the local GPU inventory and refresh its probe cache in a separate worker."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from . import dispatch_view as view
from .remote.models import VALID_ID_RE, ValidationError, load_cluster_config


CACHE_FILENAME = "cluster_gpu_cache.json"
PROBE_LOCK_FILENAME = "cluster_gpu_probe.lock"
AUTO_PROBE_INTERVAL_S = 60
STALE_AFTER_S = 180
_HARDWARE = re.compile(r"(?<![a-z0-9])(a100|l20z|h100|h800|4090|5090|ppu)(?![a-z0-9])", re.I)
_TOTAL_FIELDS = ("total_gpus", "free_gpus", "leased_gpus")
_STATES = {"ready", "unreachable", "unprobed", "error", "preflight_failed",
           "preflight_pending", "mount_error", "cordoned", "draining", "offline", "unknown", "disk_full"}
_PROBE_FAILURES = {
    "ssh_timeout": re.compile(r"\btimed out\b|\btimeout expired\b", re.I),
    "ssh_auth_or_hostkey": re.compile(
        r"permission denied|authentication failed|host[ -]key|remote host identification has changed|"
        r"too many authentication failures|possible dns spoofing", re.I),
    "ssh_unreachable": re.compile(
        r"connection refused|no route to host|network is unreachable|host is unreachable|"
        r"could not resolve hostname|connection (?:closed|reset)|name or service not known", re.I),
    "command_failed": re.compile(
        r"command (?:not found|failed)|exited with (?:status|code)|non-zero exit status|"
        r"invalid (?:gpu|probe) (?:response|output)|probe returned invalid|"
        r"nvidia-smi has failed|failed to initialize nvml", re.I),
}


def resolve_cluster_file(cluster_path=None) -> Path | None:
    path = Path(cluster_path or os.environ.get("CODEX_ORCH_CLUSTER_PATH")
                or Path.home() / ".config/codex-orchestrator/clusters.json").expanduser()
    try:
        return path if path.is_file() else None
    except (OSError, ValueError):
        return None


def configured_hosts(cluster_path=None):
    path = resolve_cluster_file(cluster_path)
    if path is not None:
        try:
            return load_cluster_config(path).hosts
        except (OSError, ValueError, RecursionError):
            pass
    return {}


def hardware_label(host_cfg_dict) -> str:
    tags = host_cfg_dict.get("tags")
    for tag in tags if isinstance(tags, (tuple, list)) else ():
        if isinstance(tag, str) and (chip := _HARDWARE.search(tag)):
            return chip[1].upper()
    if host_cfg_dict.get("accelerator") == "ppu":
        return "PPU"
    return "DLC" if host_cfg_dict.get("backend") == "batch_cli" else "GPU"


def _adapter_config(host):
    return view.object_fields(view.object_fields(host.get("backend_config")).get("config"))


def resource_pool_key(host_id, host_cfg_dict) -> str:
    if host_cfg_dict.get("backend") == "batch_cli":
        config = _adapter_config(host_cfg_dict)
        return f"pool:{config.get('profile') or config.get('resource_id') or host_id}"
    return f"host:{host_id}"


def _diagnostic_reason(value):
    if isinstance(value, str):
        for reason, pattern in _PROBE_FAILURES.items():
            if value == f"GPU probe failed ({reason})" or pattern.search(value):
                return reason
    return None


def _diagnostic(value, fallback, *, secret=None):
    # Publish only fixed messages. SSH and adapter output can contain credentials and paths.
    if not view.safe_text(value, secret=secret):
        return None
    reason = _diagnostic_reason(value) if fallback == "GPU probe failed" else None
    return view.safe_text(f"{fallback} ({reason})" if reason else fallback, secret=secret)


def _read_cache(directory):
    return view.object_fields(view.read_object(directory / CACHE_FILENAME).get("hosts"))


def _timestamp(row, key):
    return view.number(row.get(key), float("-inf"))


def _dispatch_records(directory):
    observations = defaultdict(list)
    tasks = defaultdict(list)
    active_paths = set()
    ssh_leases = defaultdict(set)
    for path, entry in view.registry_entries(directory):
        summary = view.read_object(path / "summary.json")
        terminal = summary.get("terminal", entry.get("terminal")) is True
        if not terminal and summary.get("controller_alive") is False:
            continue
        if not terminal:
            active_paths.add(str(path))
        updated = view.number(summary.get("updated_at"), view.number(entry.get("updated_at"), 0))
        hosts = view.object_fields(summary.get("host_gpu_summary", summary.get("hosts", entry.get("hosts"))))
        for host_id, row in hosts.items():
            if not VALID_ID_RE.fullmatch(host_id) or not isinstance(row, dict):
                continue
            observations[host_id].append((row, updated, "live_dispatch"))
            if not terminal:
                ssh_leases[host_id].update(view.gpu_ids(row.get("leased_gpu_ids")))
        active = summary.get("active_tasks")
        for row in active if isinstance(active, list) and not terminal else ():
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            host_id = row.get("host")
            if isinstance(host_id, str) and VALID_ID_RE.fullmatch(host_id):
                tasks[host_id].append(dict(row, run_dir=str(path)))

    leases = view.object_fields(view.read_object(directory / "dispatch_leases.json").get("hosts"))
    for host_id, entries in leases.items():
        for path, lease in view.object_fields(entries).items():
            if path in active_paths:
                ssh_leases[host_id].update(view.gpu_ids(view.object_fields(lease).get("gpu_ids")))
    return observations, tasks, ssh_leases


def _host_inventory(host_id, config, records, tasks, ssh_leases, secret):
    backend = config.get("backend", "ssh_host")
    accelerator = config.get("accelerator", "nvidia")
    records = [
        (view.host_fields(dict(row, backend=backend), secret=secret), updated, source)
        for row, updated, source in records if row.get("backend", backend) in (backend, None)
    ]
    capacities = [
        record for record in records
        if record[0]["probed_at"] is not None or record[0]["reachable"] is True
        or any(record[0][key] is not None for key in ("total_gpus", "free_gpus", "free_pods"))
    ]
    attempts = [
        record for record in records
        if record[0]["last_attempt_at"] is not None or record[0]["reachable"] is not None
        or record[0]["error"] or record[0]["warning"] or record[0]["state"] in _STATES - {"unprobed", "ready"}
    ]
    capacity, _, source = max(capacities, key=lambda record: (
        _timestamp(record[0], "probed_at"), record[1], record[2]),
        default=({}, 0, "unprobed"))
    status, _, status_source = max(attempts, key=lambda record: (
        view.number(record[0]["last_attempt_at"], _timestamp(record[0], "probed_at")),
        record[1], record[2]), default=({}, 0, "unprobed"))
    if source == "unprobed":
        source = status_source
    reachable = status.get("reachable")
    state = status.get("state")
    if state not in _STATES or (state == "ready" and reachable is False):
        state = "ready" if reachable is True else "unreachable" if reachable is False else (
            "error" if status.get("error") else "unprobed"
        )
    off_limits = config.get("off_limits") is True
    if off_limits and state == "unprobed":
        state = "off_limits"

    adapter = _adapter_config(config)
    auto_endpoint = (adapter.get("gateway_ssh_target") == "auto" if backend == "batch_cli"
                     else config.get("ssh_target") == "auto")
    endpoint_configured = bool(source != "unprobed" or not auto_endpoint or config.get("agents_md_path")
                               or adapter.get("agents_file") or os.environ.get("CODEX_ORCH_AGENTS_MD"))
    result = {key: capacity.get(key) for key in view.CAPACITY_FIELDS}
    gpus = capacity.get("gpus", [])
    if backend == "batch_cli":
        result["leased_gpus"], result["active_managed_jobs"] = view.managed_batch_load(tasks)
    else:
        result["leased_gpus"] = len(ssh_leases)
        free_ids = capacity.get("free_gpu_ids", [])
        if free_ids:
            result["free_gpus"] = len(set(free_ids) - ssh_leases)
    result["external_busy_gpus"] = view.external_busy_gpus(
        result["total_gpus"], result["free_gpus"], result["leased_gpus"])
    return dict(result, host_id=view.safe_text(host_id, secret=secret), backend=backend, accelerator=accelerator,
                hardware_label=hardware_label(config), endpoint_configured=endpoint_configured,
                monitor_probe=config.get("monitor_probe", "auto"), off_limits=off_limits,
                summary_excluded=_adapter_config(config).get("monitor_summary_exclude") is True,
                reachable=reachable, state=state,
                source=source, probed_at=capacity.get("probed_at"), last_attempt_at=status.get("last_attempt_at"),
                node_gpu_histogram=capacity.get("node_gpu_histogram"), gpus=gpus,
                **view.monitor_metadata(capacity, secret=secret),
                disk_free_gb=capacity.get("disk_free_gb"),
                warning=_diagnostic(status.get("warning"), "GPU probe reported a warning", secret=secret),
                error=_diagnostic(status.get("error"), "GPU probe failed", secret=secret),
                error_reason=_diagnostic_reason(status.get("error")))


def _sum_known(rows, field):
    values = [row[field] for row in rows if row[field] is not None and row[field] >= 0]
    return sum(values) if values else None


def build_inventory(plugin_data_dir, *, cluster_path=None, probe_in_flight=False, secret=None) -> dict:
    directory = Path(plugin_data_dir)
    configs = configured_hosts(cluster_path)
    cache = _read_cache(directory)
    observations, tasks, ssh_leases = _dispatch_records(directory)
    hosts = []
    pools = defaultdict(list)
    pool_tasks = defaultdict(list)
    for host_id in sorted(configs.keys() | observations.keys()):
        records = observations.get(host_id, [])
        if isinstance(cached := cache.get(host_id), dict):
            records = [*records, (cached, 0, "probe_cache")]
        if host_id in configs:
            config = configs[host_id].to_dict()
        else:
            observed = max(records, key=lambda record: (
                _timestamp(record[0], "last_attempt_at"), record[1], record[2]))[0]
            config = {
                "backend": "batch_cli" if observed.get("backend") == "batch_cli" else "ssh_host",
                "accelerator": observed.get("accelerator") if observed.get("accelerator") in ("ppu", "cpu") else "nvidia",
            }
        host = _host_inventory(host_id, config, records, tasks.get(host_id, ()), ssh_leases[host_id], secret)
        hosts.append(host)
        pool_key = resource_pool_key(host_id, config)
        if host["backend"] == "batch_cli":
            pool_tasks[pool_key].extend(tasks.get(host_id, ()))
        if host["reachable"] is True and not host["summary_excluded"]:
            pools[pool_key].append(host)

    selected = []
    for pool_key, aliases in pools.items():
        aliases.sort(key=lambda row: _timestamp(row, "probed_at"), reverse=True)
        representative = dict(aliases[0])
        for field in _TOTAL_FIELDS:
            representative[field] = next(
                (row[field] for row in aliases if row[field] is not None and row[field] >= 0), None)
        if representative["backend"] == "batch_cli":
            representative["leased_gpus"], _ = view.managed_batch_load(pool_tasks[pool_key])
        selected.append(representative)
    totals_by_accelerator = {}
    for accelerator in ("ppu", "nvidia"):
        rows = [row for row in selected if row["accelerator"] == accelerator]
        totals_by_accelerator[accelerator] = {
            **{field: _sum_known(rows, field) for field in _TOTAL_FIELDS},
            "covered_hosts": sum(row["total_gpus"] is not None and row["total_gpus"] >= 0 for row in rows),
        }

    covered = [row for row in selected if row["total_gpus"] is not None and row["total_gpus"] >= 0]
    summary = dict(
        configured_hosts=len(configs),
        probed_hosts=sum(host["source"] != "unprobed" for host in hosts),
        reachable_hosts=sum(host["reachable"] is True for host in hosts),
        unreachable_hosts=sum(host["reachable"] is False for host in hosts),
        unprobed_hosts=sum(host["source"] == "unprobed" for host in hosts),
        totals_by_accelerator=totals_by_accelerator,
        **{field: _sum_known(covered, field) for field in _TOTAL_FIELDS},
    )
    return dict(hosts=hosts, summary=summary, probe_in_flight=bool(probe_in_flight),
                auto_probe_interval_s=AUTO_PROBE_INTERVAL_S)


def _write_cache(directory, cache):
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            json.dump({"hosts": cache}, handle, allow_nan=False)
        os.chmod(temporary, 0o600)
        os.replace(temporary, directory / CACHE_FILENAME)
    finally:
        temporary.unlink(missing_ok=True)


def _probe_ssh_host(transport, host, attempts, **options):
    from .remote.gpu_probe import probe_host

    failure = None

    def run_remote(*args, **kwargs):
        nonlocal failure
        result = transport.run_remote(*args, **kwargs)
        if not result.ok:
            reason = _diagnostic_reason(f"{result.error or ''}\n{result.stderr}")
            if result.timed_out:
                reason = "ssh_timeout"
            elif reason is None and 0 < result.exit_code < 255:
                reason = "command_failed"
            if reason is not None:
                failure = f"GPU probe failed ({reason})"
        return result

    snapshot = probe_host(SimpleNamespace(run_remote=run_remote), host, attempts, **options)
    return replace(snapshot, error=failure) if failure is not None else snapshot


def _probe_hosts(targets, controller, workspace, leases, timeout_s, now, cache):
    from .remote.models import HostRuntime
    from .remote.scheduler import compute_free_gpus

    def observe(host):
        prior = view.object_fields(cache.get(host.id))
        result = dict(prior) if prior.get("backend") in (None, host.backend) else {}
        result.update(backend=host.backend, accelerator=host.accelerator, last_attempt_at=now)
        result.setdefault("probed_at", None)
        records = view.object_fields(leases.get(host.id)).values()
        options = {}
        gpu_pgids = defaultdict(set)
        if host.backend == "batch_cli":
            jobs = (record.get("external_job_ids") for record in records)
            options["all_managed_job_ids"] = sorted({job for ids in jobs if isinstance(ids, list)
                                                    for job in ids if isinstance(job, str)})
        else:
            # Probe every physical GPU, including GPUs excluded from dispatch on this host.
            host = replace(host, gpu_ids=None)
            for record in records:
                for gpu in view.gpu_ids(record.get("gpu_ids")):
                    gpu_pgids[gpu].update(view.gpu_ids(record.get("managed_pgids")))
            options.update(managed_pgids=sorted({pid for record in records
                                                 for pid in view.gpu_ids(record.get("managed_pgids"))}),
                           sibling_gpu_pgids={gpu: sorted(pgids) for gpu, pgids in gpu_pgids.items()})
        try:
            probe_timeout = host.backend_config.get("timeout_s", timeout_s) if host.backend == "batch_cli" else timeout_s
            snapshot = controller._backend(None, host, workspace=workspace).probe([], timeout_s=probe_timeout, **options)
            error = None
            if not snapshot.ok:
                error = ("[REDACTED]" if view.safe_text(snapshot.error) == "[REDACTED]" else
                         _diagnostic(snapshot.error, "GPU probe failed") or "GPU probe failed")
            result.update(reachable=snapshot.ok, state="ready" if snapshot.ok else "unreachable",
                          warning=_diagnostic(snapshot.warning, "GPU probe reported a warning"), error=error)
            if snapshot.ok:
                result.update(probed_at=now, disk_free_gb=view.number(snapshot.disk_free_gb))
                if host.backend == "batch_cli":
                    result.update(view.batch_capacity(snapshot.cluster_capacity), gpus=[], free_gpu_ids=[])
                else:
                    free = compute_free_gpus(host, HostRuntime(gpus=snapshot.gpus), set(gpu_pgids), now)
                    result.update(total_gpus=len(snapshot.gpus), free_gpus=len(free), free_gpu_ids=free,
                                  gpus=view.gpu_details([gpu.to_dict() for gpu in snapshot.gpus[:32]]))
        except (OSError, ValueError, RuntimeError, TypeError, subprocess.SubprocessError) as exc:
            result.update(reachable=False, state="error", warning=None,
                          error=_diagnostic(str(exc), "GPU probe failed") or "GPU probe failed")

        for field in (*view.CAPACITY_FIELDS, "node_gpu_histogram", "disk_free_gb"):
            result.setdefault(field, None)
        result.setdefault("gpus", [])
        return host.id, result

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(targets)))) as pool:
        cache.update(pool.map(observe, targets))


def probe_cluster_once(plugin_data_dir, *, host_ids=None, reason="manual", cluster_path=None,
                       min_interval_s=55.0, timeout_s=10.0, clock=time.time, allow_off_limits=False) -> dict:
    from .remote.controller import RemoteController, _live_dispatch_leases
    from .remote.ssh_transport import SshTransport

    if reason not in ("manual", "auto"):
        raise ValueError("Invalid probe reason")
    directory = Path(plugin_data_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / PROBE_LOCK_FILENAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped": "in_flight"}
        path = resolve_cluster_file(cluster_path)
        if path is None:
            return {"ok": False, "error": "cluster_not_found"}
        cluster = load_cluster_config(path)
        cache = {host_id: view.host_fields(row) for host_id, row in _read_cache(directory).items()
                 if isinstance(row, dict)}
        now = clock()
        requested = set(host_ids) if host_ids is not None else cluster.hosts.keys()
        targets = [
            host for host in cluster.hosts.values()
            if host.id in requested and host.monitor_probe != "off"
            and (allow_off_limits or not host.off_limits)
            and (reason == "manual" or (host.monitor_probe == "auto" and
                 now - _timestamp(view.object_fields(cache.get(host.id)), "last_attempt_at") >= min_interval_s))
        ]
        if not targets:
            return {"ok": True, "probed_hosts": 0}

        workspace = None
        if cluster.agents_md_path is not None:
            agents_file = (path.resolve().parent / Path(cluster.agents_md_path).expanduser()).resolve()
            workspace = agents_file.parent
            targets = [replace(host, agents_md_path=str(agents_file))
                       if host.agents_md_path == cluster.agents_md_path else host for host in targets]
        transport = SshTransport(socket_dir=Path(f"/tmp/co-mon-ssh-{os.geteuid()}"), control_persist="no")
        leases = _live_dispatch_leases(directory / "dispatch_leases.json")
        controller = RemoteController(transport=transport, probe_fn=_probe_ssh_host)
        _probe_hosts(targets, controller, workspace, leases, timeout_s, now, cache)
        _write_cache(directory, cache)
        return {"ok": True, "probed_hosts": len(targets)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-data", required=True, type=Path)
    parser.add_argument("--cluster", type=Path)
    parser.add_argument("--reason", choices=("manual", "auto"), default="manual")
    parser.add_argument("--host", action="append")
    parser.add_argument("--allow-off-limits", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = probe_cluster_once(args.plugin_data, host_ids=args.host, reason=args.reason,
                                    cluster_path=args.cluster, allow_off_limits=args.allow_off_limits)
    except (OSError, ValidationError, RecursionError):
        return 1
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
