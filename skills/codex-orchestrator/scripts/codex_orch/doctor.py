"""Check the local Codex Orchestrator installation without changing it."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from . import env, profiles


PLUGIN_ROOT = Path(__file__).resolve().parents[4]
MAX_JSON_BYTES = 2 * 1024 * 1024


def _read_json(path: Path) -> object:
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("symlink")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        if info.st_size > MAX_JSON_BYTES:
            raise ValueError(f"exceeds {MAX_JSON_BYTES} bytes")
        raw = stream.read(MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError(f"exceeds {MAX_JSON_BYTES} bytes")
    return json.loads(raw)


def _python_check() -> dict:
    version = ".".join(map(str, sys.version_info[:3]))
    supported = sys.version_info >= (3, 9)
    return {"status": "ok" if supported else "error", "version": version, "executable": sys.executable,
            "detail": f"Python {version} ({sys.executable}); requires Python >= 3.9"}


def _executables_check(codex_bin: Path | None) -> dict:
    git = shutil.which("git")
    codex = shutil.which(os.path.abspath(codex_bin) if codex_bin is not None else "codex")
    codex_detail = codex or f"missing ({codex_bin or 'PATH'})"
    return {"status": "ok" if git and codex else "error", "git": git, "codex": codex,
            "detail": f"git={git or 'missing'}, codex={codex_detail}"}


def _profiles_check(path: Path) -> tuple[dict, dict | None]:
    try:
        config = profiles.load_profiles(path)
    except (ValueError, RecursionError) as exc:
        return {"status": "error", "path": str(path), "detail": str(exc)}, None
    return {"status": "ok", "path": str(path), "detail": f"valid profiles at {path}"}, config


def _hook_commands(config: object) -> Iterator[str]:
    if not isinstance(config, dict) or not config:
        raise ValueError("expected a non-empty hook configuration object")
    for events in config.values():
        if not isinstance(events, dict) or not events:
            raise ValueError("expected hook events to be a non-empty object")
        for entries in events.values():
            if not isinstance(entries, list) or not entries:
                raise ValueError("expected a non-empty list of event hooks")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("expected a hook object")
                if "command" in entry and "hooks" in entry:
                    raise ValueError("expected a command or a hook group")
                hooks = entry.get("hooks", [entry])
                if not isinstance(hooks, list) or not hooks:
                    raise ValueError("expected a non-empty list of hooks")
                for hook in hooks:
                    if not isinstance(hook, dict) or not isinstance(hook.get("command"), str):
                        raise ValueError("expected a hook command string")
                    yield hook["command"]


def _check_hook_target(plugin_root: Path, argument: str) -> None:
    parts = Path(argument).parts
    if ".." in parts or not parts:
        raise ValueError(f"hook target must stay within the plugin root: {argument}")
    target = plugin_root
    for part in parts:
        target /= part
        mode = os.lstat(target).st_mode
        if stat.S_ISLNK(mode):
            raise ValueError(f"symlinked hook target: {argument}")
    if not stat.S_ISREG(mode):
        raise ValueError(f"hook target is not a regular file: {argument}")


def _hooks_check(plugin_root: Path) -> dict:
    path = plugin_root / "hooks.json"
    count = 0
    try:
        for command in _hook_commands(_read_json(path)):
            argv = shlex.split(command)
            if not argv or not shutil.which(argv[0]):
                raise ValueError(f"missing hook interpreter in {command!r}")
            for argument in argv[1:]:
                if argument.startswith(("./", "../", "skills/")):
                    _check_hook_target(plugin_root, argument)
            count += 1
    except (OSError, ValueError, RecursionError) as exc:
        return {"status": "error", "path": str(path), "detail": str(exc)}
    return {"status": "ok", "path": str(path), "commands": count,
            "detail": f"checked {count} hook commands in {path}"}


def _plugin_data_check() -> dict:
    try:
        path = env.plugin_data_dir()
    except (OSError, RuntimeError, ValueError) as exc:
        return {"status": "error", "detail": str(exc)}
    result = {"path": str(path), "status": "error"}
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return {**result, "status": "ok", "detail": "absent (unused)"}
    except (OSError, ValueError) as exc:
        return {**result, "detail": str(exc)}
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return {**result, "detail": "symlink"}
    if not stat.S_ISDIR(info.st_mode):
        return {**result, "detail": "not_a_directory"}
    if info.st_uid != os.getuid() or mode & 0o077:
        return {**result, "detail": f"unsafe owner or permissions (uid {info.st_uid}, mode {mode:#05o})"}
    return {**result, "status": "ok", "detail": "0700 private directory"}


def _cache_models(data: object) -> dict[str, set[str]]:
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError("unfamiliar models cache schema")
    models = {}
    for entry in data["models"]:
        if not isinstance(entry, dict):
            raise ValueError("unfamiliar models cache entry")
        slug, levels = entry.get("slug"), entry.get("supported_reasoning_levels")
        if not isinstance(slug, str) or not slug.strip() or not isinstance(levels, list) or slug in models:
            raise ValueError("unfamiliar models cache entry")
        efforts = set()
        for level in levels:
            effort = level.get("effort") if isinstance(level, dict) else level
            if not isinstance(effort, str) or not effort.strip():
                raise ValueError("unfamiliar models cache reasoning level")
            efforts.add(effort)
        models[slug] = efforts
    return models


def _models_cache_check(path: Path, config: dict | None) -> dict:
    result = {"path": str(path), "status": "advisory", "matched_models": [],
              "missing_models": [], "missing_efforts": []}
    try:
        cached = _cache_models(_read_json(path))
    except (OSError, ValueError, RecursionError) as exc:
        return {**result, "detail": str(exc)}
    if config is None:
        return {**result, "detail": "comparison unavailable because profiles failed validation"}

    defaults = config["defaults"]
    preset = config["fast_preset"]
    pairs = {(model, defaults.get("effort_by_mode", {}).get(mode, defaults["effort"]))
             for mode, model in defaults["model_by_mode"].items()}
    pairs.add((preset["model"], preset["effort"]))
    models = (set(config["models"]) | {model for model, _ in pairs}) - {"inherit"}
    matched_models = sorted(models & cached.keys())
    missing_models = sorted(models - cached.keys())
    missing_efforts = [{"model": model, "effort": effort} for model, effort in sorted(pairs)
                       if model in models and model in cached and effort != "inherit" and effort not in cached[model]]
    mismatch = bool(missing_models or missing_efforts)
    detail = (f"{len(matched_models)} matched models, {len(missing_models)} missing models, "
              f"{len(missing_efforts)} missing configured efforts")
    return {**result, "status": "advisory" if mismatch else "ok", "detail": detail,
            "matched_models": matched_models, "missing_models": missing_models, "missing_efforts": missing_efforts}


def _disk_space_check(path: Path | None) -> dict:
    try:
        directory = path.parent if path is not None else Path.home()
        try:
            usage = shutil.disk_usage(directory)
        except (FileNotFoundError, NotADirectoryError):
            directory = Path.home()
            usage = shutil.disk_usage(directory)
        free_pct = 100.0 * usage.free / usage.total if usage.total else 0.0
    except (OSError, RuntimeError, ValueError) as exc:
        return {"status": "advisory", "detail": str(exc)}
    return {"status": "advisory" if free_pct < 15.0 else "ok", "path": str(directory),
            "free_bytes": usage.free, "free_pct": free_pct,
            "detail": f"{usage.free} bytes free ({free_pct:.1f}%) at {directory}"}


def _plugin_git_status(plugin_root: Path) -> dict:
    git_env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    git_env.pop("GIT_CONFIG", None)
    command = ["git", "-C", str(plugin_root), "--no-optional-locks"]
    try:
        # A status refresh can invoke configured clean filters even with optional locks disabled.
        filters = subprocess.run(
            [*command, "config", "--null", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process|required)$"],
            env=git_env, capture_output=True, timeout=10, check=False,
        )
        if filters.returncode not in (0, 1):
            return {"status": "advisory", "detail": "Could not read Git filter configuration safely."}
        overrides = ["-c", "core.fsmonitor=false"]
        for key in sorted(set(filters.stdout.rstrip(b"\0").split(b"\0")) - {b""}):
            value = "false" if key.endswith(b".required") else ""
            overrides.extend(("-c", f"{os.fsdecode(key)}={value}"))
        # Ignore submodule worktree dirtiness to avoid running status with a separate repository's filters.
        result = subprocess.run(
            [*command, *overrides, "status", "--porcelain", "--ignore-submodules=dirty"],
            env=git_env, capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {"status": "advisory", "detail": str(exc)}
    if result.returncode:
        return {"status": "advisory", "detail": "Plugin Git status is unavailable. Check that it is a Git checkout."}
    modified = len(result.stdout.splitlines())
    return {"status": "advisory" if modified else "ok", "modified_count": modified,
            "detail": f"{modified} changed or untracked paths"}


def _config_mapping(path: Path, key: str) -> dict:
    data = _read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get(key), dict):
        raise ValueError(f"expected a {key} object")
    entries = data[key]
    if any(not isinstance(entry, dict) for entry in entries.values()):
        raise ValueError(f"expected objects within {key}")
    return entries


def _controller_missing(pid: object) -> bool:
    if pid is None:
        return True
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        pass
    return False


def _dispatch_registry_check(path: Path | None) -> dict:
    result = {"stale_count": 0, "stale_runs": []}
    if path is None:
        return {**result, "status": "advisory", "detail": "Plugin data directory is unavailable."}
    registry = path / "dispatch_runs.json"
    result["path"] = str(registry)
    try:
        entries = _config_mapping(registry, "runs")
    except FileNotFoundError:
        return {**result, "status": "ok", "detail": "No dispatch registry found."}
    except (OSError, ValueError, RecursionError) as exc:
        return {**result, "status": "advisory", "detail": str(exc)}

    cutoff = time.time() - 3600
    stale = []
    for key, entry in sorted(entries.items()):
        updated_at = entry.get("updated_at")
        if (entry.get("terminal") is not True and type(updated_at) in (int, float)
                and -float("inf") < updated_at < cutoff and _controller_missing(entry.get("controller_pid"))):
            stale.append(key)
    detail = f"{len(stale)} stale dispatch runs older than 3600 seconds without a live controller."
    return {**result, "status": "advisory" if stale else "ok", "detail": detail,
            "stale_count": len(stale), "stale_runs": stale}


def _cluster_config_check() -> dict:
    result = {"total_hosts": 0, "off_limits_hosts": 0, "monitor_probe_off_hosts": 0}
    try:
        configured = os.environ.get("CODEX_ORCH_CLUSTER_CONFIG")
        path = (Path(configured).expanduser() if configured is not None else
                Path.home() / ".config" / "codex-orchestrator" / "clusters.json")
        result["path"] = str(path)
        hosts = _config_mapping(path, "hosts")
    except FileNotFoundError:
        return {**result, "status": "ok", "detail": "No cluster configuration found."}
    except (OSError, RuntimeError, ValueError) as exc:
        return {**result, "status": "advisory", "detail": str(exc)}
    off_limits = sum(host.get("off_limits") is True for host in hosts.values())
    probe_off = sum(host.get("monitor_probe") == "off" for host in hosts.values())
    return {**result, "status": "ok", "total_hosts": len(hosts), "off_limits_hosts": off_limits,
            "monitor_probe_off_hosts": probe_off,
            "detail": f"{len(hosts)} hosts, {off_limits} off limits, {probe_off} with monitor probes off"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codex-orch doctor", description=__doc__, allow_abbrev=False)
    parser.add_argument("--profiles-file", type=Path, default=profiles.default_profiles_path(),
                        help="profiles JSON to validate (default: bundled profiles)")
    parser.add_argument("--codex-bin", type=Path, help="Codex executable (default: search PATH)")
    parser.add_argument("--models-cache", type=Path, help="explicitly compare against a local Codex models cache")
    parser.add_argument("--operational", action="store_true", help="include read-only local operational checks")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    args = parser.parse_args(argv)

    profile_check, config = _profiles_check(args.profiles_file)
    checks = {"python": _python_check(), "executables": _executables_check(args.codex_bin),
              "profiles": profile_check, "hooks": _hooks_check(PLUGIN_ROOT), "plugin_data": _plugin_data_check()}
    if args.models_cache is not None:
        checks["models_cache"] = _models_cache_check(args.models_cache, config)
    ok = all(check["status"] != "error" for check in checks.values())
    report = {"ok": ok, "checks": checks}
    if args.operational:
        data_check = checks["plugin_data"]
        path = Path(data_check["path"]) if "path" in data_check else None
        report["operational"] = {
            "disk_space": _disk_space_check(path),
            "plugin_git_status": _plugin_git_status(PLUGIN_ROOT),
            "dispatch_registry": _dispatch_registry_check(path if data_check["status"] == "ok" else None),
            "cluster_config": _cluster_config_check(),
        }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for name, check in checks.items():
            print(f"{name}: {check['status']} - {check['detail']}")
            if name == "models_cache":
                for key in ("missing_models", "missing_efforts"):
                    if check[key]:
                        print(f"  {key}: {json.dumps(check[key])}")
        if args.operational:
            print("Operational checks")
            for name, check in report["operational"].items():
                print(f"  {name}: {check['status']} - {check['detail']}")
                for run in check.get("stale_runs", []):
                    print(f"    {json.dumps(run)}")
    return 0 if ok else 1
