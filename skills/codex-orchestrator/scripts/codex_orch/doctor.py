"""Check the local Codex Orchestrator installation without changing it."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import stat
import sys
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codex-orch doctor", description=__doc__, allow_abbrev=False)
    parser.add_argument("--profiles-file", type=Path, default=profiles.default_profiles_path(),
                        help="profiles JSON to validate (default: bundled profiles)")
    parser.add_argument("--codex-bin", type=Path, help="Codex executable (default: search PATH)")
    parser.add_argument("--models-cache", type=Path, help="explicitly compare against a local Codex models cache")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    args = parser.parse_args(argv)

    profile_check, config = _profiles_check(args.profiles_file)
    checks = {"python": _python_check(), "executables": _executables_check(args.codex_bin),
              "profiles": profile_check, "hooks": _hooks_check(PLUGIN_ROOT), "plugin_data": _plugin_data_check()}
    if args.models_cache is not None:
        checks["models_cache"] = _models_cache_check(args.models_cache, config)
    ok = all(check["status"] != "error" for check in checks.values())
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}, indent=2))
    else:
        for name, check in checks.items():
            print(f"{name}: {check['status']} - {check['detail']}")
            if name == "models_cache":
                for key in ("missing_models", "missing_efforts"):
                    if check[key]:
                        print(f"  {key}: {json.dumps(check[key])}")
    return 0 if ok else 1
