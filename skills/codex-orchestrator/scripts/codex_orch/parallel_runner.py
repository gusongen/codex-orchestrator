"""Run parallel workers and verify their patches against pinned Git bases."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from pathlib import Path
from threading import Lock
from typing import NamedTuple

from . import process_identity, profiles, supervisor, verify
from .env import ensure_private_dir
from .schema_check import preflight_schema
from .supervisor import _read_darwin_process_info

MODES = ("consult", "implement", "review", "research", "critique", "analyze")
SPEEDS = ("default", "fast", "ultrafast", "inherit")
STDOUT_MODES = ("auto", "compact", "facts", "full")
OVERRIDES = {
    "model": "--model",
    "effort": "--effort",
    "speed": "--speed",
    "verbosity": "--verbosity",
    "timeout": "--timeout",
    "stall_timeout": "--stall-timeout",
    "stdout_mode": "--stdout-mode",
    "max_cmds": "--max-cmds",
}
BOOLEAN_FLAGS = ("fast", "ephemeral", "structured", "ignore_rules", "use_rules",
                 "ignore_user_config", "use_user_config", "no_mcp", "with_mcp", "web_search",
                 "no_clarity_footer")
MANIFEST_HELP = """Manifest schema
  A JSON array of tasks or an object containing a "tasks" array.
  name          Unique task name using A-Z, a-z, 0-9, dot, underscore or hyphen.
  spec          Spec file path, optional in the effective review mode.
  dir           Working directory.
  mode          consult, implement, review, research, critique or analyze.
  model, effort, speed, verbosity
                String overrides for the corresponding worker flags.
  timeout, stall_timeout
                Positive integer seconds.
  stdout_mode   auto, compact, facts or full. Defaults to the worker mode profile.
  max_cmds      Non-negative integer. Zero disables the worker command budget.
  add_dirs      Array of directory paths appended to CLI --add-dir values.
  images        Array of image paths appended to CLI --image values.
  extra_configs Array of configuration strings appended to CLI -c values.
  allowed_paths, protected_paths
                Arrays of Git-root-relative globs for managed-worktree edits.
  schema        Custom output schema path overriding CLI --schema.
  structured, ephemeral, web_search, no_clarity_footer
                Booleans overriding the corresponding worker flags.
  Relative spec, dir, add_dirs, images and schema paths use the current
  directory first, then the manifest's parent directory.
  Other task fields default to CLI values.
"""


def integer(value, positive=False):
    if not re.fullmatch(r"[0-9]+", value) or (positive and int(value) == 0):
        kind = "positive" if positive else "non-negative"
        raise argparse.ArgumentTypeError(f"expected a {kind} integer")
    return int(value)


def directory(value):
    path = Path(value)
    if not value or not path.is_dir():
        raise ValueError(f"directory does not exist: {value!r}")
    return path.resolve()


def readable_file(value):
    path = Path(value)
    if not path.is_file() or not os.access(path, os.R_OK):
        raise ValueError(f"expected a readable file: {value!r}")
    return path.resolve()


def argument_path(validate):
    def parse(value):
        try:
            return validate(value)
        except (ValueError, OSError, RuntimeError) as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return parse


def usage():
    parser = argparse.ArgumentParser(
        prog="run_codex_parallel.sh",
        description="Run parallel Codex workers with Git isolation and patch verification.",
        epilog=MANIFEST_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--out-dir", required=True, metavar="DIR",
                        help="output directory for per-task artifacts and parallel-summary.json")
    parser.add_argument("--mode", choices=MODES, default="consult",
                        help="default worker mode (default: consult)")
    parser.add_argument("--max-parallel", type=lambda value: integer(value, positive=True),
                        default=4, metavar="N", help="maximum concurrent workers (default: 4)")
    parser.add_argument("--dir", default=".", metavar="DIR",
                        help="default working directory (default: current directory)")
    parser.add_argument("--model", help="default worker model")
    parser.add_argument("--effort", help="default worker reasoning effort")
    parser.add_argument("--speed", choices=SPEEDS, help="default worker speed tier")
    parser.add_argument("--verbosity", help="default worker output verbosity (low, medium, high or inherit)")
    parser.add_argument("--no-clarity-footer", action="store_true",
                        help="skip the Output Clarity Contract in worker exec prompts")
    parser.add_argument("--fast", action="store_true", help="enable the worker fast preset")
    parser.add_argument("--ephemeral", action="store_true", help="use ephemeral worker sessions")
    parser.add_argument("--web-search", action="store_true", help="enable web search for workers")
    parser.add_argument("--image", type=argument_path(readable_file), action="append", default=[],
                        metavar="FILE", help="attach an image to each worker prompt (repeatable)")
    parser.add_argument("--timeout", type=integer, metavar="SECONDS",
                        help="worker timeout in seconds (0 uses the worker mode default)")
    parser.add_argument("--stall-timeout", type=lambda value: integer(value, positive=True),
                        metavar="SECONDS", help="worker inactivity timeout in seconds")
    parser.add_argument("--stdout-mode", choices=STDOUT_MODES,
                        help="worker output preview mode (defaults by worker mode)")
    parser.add_argument("--max-cmds", type=integer, metavar="N",
                        help="worker command budget (0 disables it)")
    parser.add_argument("-c", "--config", action="append", default=[], metavar="K=V",
                        help="append a worker configuration (repeatable)")
    parser.add_argument("--add-dir", type=argument_path(directory), action="append", default=[],
                        metavar="DIR", help="add a writable directory for implement (repeatable)")

    rules = parser.add_mutually_exclusive_group()
    rules.add_argument("--ignore-rules", action="store_true", help="skip user rules")
    rules.add_argument("--use-rules", action="store_true", help="load user rules")
    config = parser.add_mutually_exclusive_group()
    config.add_argument("--ignore-user-config", action="store_true", help="skip user config")
    config.add_argument("--use-user-config", action="store_true", help="load user config")
    mcp = parser.add_mutually_exclusive_group()
    mcp.add_argument("--no-mcp", action="store_true", help="disable MCP for workers")
    mcp.add_argument("--with-mcp", action="store_true", help="enable MCP for workers")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--structured", action="store_true", help="use the bundled output schema")
    output.add_argument("--schema", type=argument_path(readable_file), metavar="FILE",
                        help="use a custom worker output schema")
    isolation = parser.add_mutually_exclusive_group()
    isolation.add_argument("--worktree", action="store_true",
                           help="require a managed Git worktree for every task")
    isolation.add_argument("--shared-dir", action="store_true",
                           help="run directly in each task directory (implement defaults to "
                                "managed worktrees in Git repositories with a valid HEAD)")
    parser.add_argument("--allow-shared-non-git", action="store_true",
                        help="allow concurrent implement tasks without Git worktrees")
    parser.add_argument("--keep-worktrees", action="store_true",
                        help="preserve successful worktrees as well as failed worktrees")
    parser.add_argument("--dirty-policy", choices=("fail", "head"), default="fail",
                        help="refuse dirty checkouts or explicitly use clean HEAD for managed worktrees")
    parser.add_argument("--profiles-file", type=argument_path(readable_file), metavar="FILE",
                        help="forward a custom profiles file to every worker")
    parser.add_argument("--contract", type=argument_path(readable_file), metavar="FILE",
                        help="load a trusted contract instead of the pinned Git contract")
    verification = parser.add_mutually_exclusive_group()
    verification.add_argument("--verify-cmd", metavar="CMD_OR_JSON_ARGV",
                              help="run a host command against the combined patches")
    verification.add_argument("--verify-preset", metavar="NAME",
                              help="run a host command from the trusted contract")
    parser.add_argument("--verify-timeout", type=lambda value: integer(value, positive=True),
                        default=120, metavar="SECONDS", help="host verification timeout (default: 120)")
    parser.add_argument("--verify-isolate-home", action="store_true",
                        help="use a temporary home for host verification")
    parser.add_argument("--no-ownership-table", action="store_true",
                        help="skip ownership table injection into worker specs")
    tasks = parser.add_mutually_exclusive_group(required=True)
    tasks.add_argument("--task", action="append", metavar="NAME:SPEC[:DIR]",
                       help="define a task (repeatable, empty SPEC allowed in review)")
    tasks.add_argument("--manifest", metavar="FILE.json", help="load task definitions from JSON")
    return parser


def git(path, *args, check=True, **kwargs):
    return subprocess.run(["git", "-C", str(path), *args], check=check,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)


def git_path(output):
    return Path(os.fsdecode(output[:-1] if output.endswith(b"\n") else output))


def repo_for(path):
    try:
        root = git(path, "rev-parse", "--show-toplevel", check=False)
        if root.returncode == 0 and git(path, "rev-parse", "--verify", "HEAD", check=False).returncode == 0:
            return git_path(root.stdout).resolve()
    except FileNotFoundError:
        pass
    return None


def error_text(exc):
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        return os.fsdecode(exc.stderr).strip()
    return str(exc)


def manifest_path(value, parent, validate):
    if not isinstance(value, str) or not value:
        raise ValueError("expected a non-empty path string")
    path = Path(value)
    if parent is not None and not path.is_absolute() and not path.exists():
        path = parent / path
    return validate(str(path))


def value_list(entry, key):
    values = entry.get(key, [])
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError(f"{key} must be an array of strings")
    return values


def task_entries(options):
    if options.manifest is not None:
        manifest = readable_file(options.manifest)
        entries = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(entries, dict):
            entries = entries.get("tasks")
        if not isinstance(entries, list) or not entries:
            raise ValueError("manifest must contain a non-empty task array")
        return entries, manifest.parent

    entries = []
    for raw in options.task:
        parts = raw.split(":", 2)
        if len(parts) < 2:
            raise ValueError(f"invalid --task {raw!r}, expected NAME:SPEC[:DIR]")
        name, spec = parts[:2]
        entry = {"name": name}
        if spec:
            entry["spec"] = spec
        if len(parts) == 3 and parts[2]:
            entry["dir"] = parts[2]
        entries.append(entry)
    return entries, None


def prepare_tasks(options, out_dir, verify_requested):
    config = profiles.load_profiles(options.profiles_file)
    entries, parent = task_entries(options)
    default_dir = directory(options.dir)
    tasks = []
    seen = set()
    repos = {}
    locks = {}
    contracts = {}
    verification_commands = {}
    isolate_home = options.verify_isolate_home or verify.verify_isolate_home_from_env()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("each manifest task must be an object")
        name = entry.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise ValueError(f"invalid task name: {name!r}")
        # Dot paths and orchestration artifacts cannot serve as task output directories.
        output_key = name.casefold()
        if (output_key in (".", "..", "_worktrees", "parallel-summary.json")
                or (verify_requested and re.fullmatch(r"verification(?:-[0-9]+)?\.json", output_key))):
            raise ValueError(f"reserved task name: {name!r}")
        if output_key in seen:
            raise ValueError(f"duplicate task output name: {name!r}")
        seen.add(output_key)
        try:
            mode = entry.get("mode", options.mode)
            if mode not in MODES or mode not in config["valid_modes"]:
                raise ValueError(f"mode must be one of {', '.join(MODES)}")
            if "spec" in entry:
                spec = manifest_path(entry["spec"], parent, readable_file)
            elif mode == "review":
                spec = None
            else:
                raise ValueError(f"a spec file is required in {mode} mode")
            target = (manifest_path(entry["dir"], parent, directory)
                      if "dir" in entry else default_dir)
            overrides = {key: entry.get(key, getattr(options, key)) for key in OVERRIDES}
            for key in ("model", "effort", "speed", "verbosity"):
                if key in entry and not isinstance(entry[key], str):
                    raise ValueError(f"{key} must be a string")
            if overrides["effort"] and overrides["effort"] not in config["valid_efforts"]:
                raise ValueError(f"invalid effort: {overrides['effort']!r}")
            if overrides["speed"] is not None and overrides["speed"] not in SPEEDS:
                raise ValueError("speed must be default, fast, ultrafast, or inherit")
            if overrides["speed"] is not None and overrides["speed"] not in config["valid_speeds"]:
                raise ValueError(f"invalid speed: {overrides['speed']!r}")
            valid_verbosities = config.get("valid_verbosities", ("low", "medium", "high", "inherit"))
            if overrides["verbosity"] is not None and overrides["verbosity"] not in valid_verbosities:
                raise ValueError(f"invalid verbosity: {overrides['verbosity']!r}")
            if overrides["stdout_mode"] is not None and (
                overrides["stdout_mode"] not in config.get("valid_stdout_modes", STDOUT_MODES)
            ):
                raise ValueError(f"invalid stdout_mode: {overrides['stdout_mode']!r}")
            for key, minimum in (("timeout", 0), ("stall_timeout", 1), ("max_cmds", 0)):
                if key in entry and (type(entry[key]) is not int or entry[key] < minimum):
                    raise ValueError(f"{key} must be an integer >= {minimum}")
            flags = {key: getattr(options, key) for key in BOOLEAN_FLAGS}
            for key in ("structured", "ephemeral", "web_search", "no_clarity_footer"):
                value = entry.get(key, flags[key])
                if type(value) is not bool:
                    raise ValueError(f"{key} must be a boolean")
                flags[key] = value
            task_schema = (manifest_path(entry["schema"], parent, readable_file)
                           if "schema" in entry else options.schema)
            if flags["structured"] and task_schema is not None:
                raise ValueError("--structured and --schema are mutually exclusive")
            if task_schema is not None:
                _, schema_error = preflight_schema(task_schema)
                if schema_error:
                    raise ValueError(schema_error)
            images = options.image + [
                manifest_path(path, parent, readable_file) for path in value_list(entry, "images")
            ]
            add_dirs = options.add_dir + [
                manifest_path(path, parent, directory) for path in value_list(entry, "add_dirs")
            ]
            if add_dirs and mode != "implement":
                raise ValueError("--add-dir is supported only in implement mode")
            configs = options.config + value_list(entry, "extra_configs")
            extra_allowed = value_list(entry, "allowed_paths")
            extra_protected = value_list(entry, "protected_paths")

            root = repo_for(target)
            if options.worktree and root is None:
                raise ValueError("--worktree requires a Git work tree with a valid HEAD")
            if root is None:
                isolation = "none" if mode == "implement" else "shared-dir"
            elif options.shared_dir or (mode != "implement" and not options.worktree):
                isolation = "shared-dir"
            else:
                isolation = "managed-worktree"
            if root is not None and root not in repos:
                base_oid = git(root, "rev-parse", "--verify", "HEAD").stdout.decode("ascii").strip()
                dirty = bool(git(
                    root, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none",
                ).stdout)
                common_dir = (root / git_path(git(root, "rev-parse", "--git-common-dir").stdout)).resolve()
                repos[root] = (base_oid, dirty, common_dir, locks.setdefault(common_dir, Lock()))
            base_oid, dirty, common_dir, lock = repos.get(root, (None, False, None, None))
            group = (root, base_oid)
            if group not in contracts:
                contracts[group] = ({}, "none") if root is None and options.contract is None else (
                    verify.load_trusted_contract(root or target, base_oid, contract_path=options.contract)
                )
            plan = verify.resolve_host_verification_plan(
                root or target, base_oid, loaded_contract=contracts[group],
                verify_cmd=options.verify_cmd if root is not None else None,
                verify_preset=options.verify_preset if root is not None else None,
                verify_timeout_s=options.verify_timeout, extra_allowed=extra_allowed,
                extra_protected=extra_protected,
                dirty_policy="head" if options.dirty_policy == "head" else None,
                isolate_home=isolate_home,
            )
            if isolation == "managed-worktree" and dirty and plan.dirty_policy != "head":
                raise ValueError(f"Git checkout has uncommitted changes at {root}. "
                                 "Commit, stash, or remove local changes, or explicitly pass "
                                 "--dirty-policy head to start from clean HEAD.")
            if plan.max_timeout_s is not None:
                overrides["timeout"] = verify.clamp_worker_timeout(
                    overrides["timeout"], mode_timeout=profiles.default_timeout(config, mode=mode),
                    max_timeout_s=plan.max_timeout_s,
                )
            if verify_requested and root is not None:
                verification_commands.setdefault(group, plan)
            allowed = entry.get("allowed_paths", plan.contract_allowed)
            if isolation != "managed-worktree" and (
                (mode == "implement" and (verify_requested or options.contract is not None
                                          or plan.contract_allowed or plan.protected_paths))
                or extra_allowed or extra_protected
            ):
                raise ValueError("parallel path policies and verification require a managed Git worktree")
        except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            raise ValueError(f"task {name!r}: {error_text(exc)}") from exc

        tasks.append({
            "name": name, "mode": mode, "spec": spec, "dir": target, "out_dir": out_dir / name,
            "overrides": overrides, "flags": flags, "add_dirs": add_dirs, "configs": configs,
            "images": images, "schema": task_schema,
            "allowed_paths": allowed, "protected_paths": plan.protected_paths, "verification_plan": plan,
            "declares_paths": "allowed_paths" in entry or "protected_paths" in entry,
            "profiles_file": options.profiles_file,
            "contract": options.contract if mode == "implement" else None,
            "isolation": isolation, "git_root": root, "git_common_dir": common_dir, "lock": lock,
            "base_oid": base_oid, "base_dirty_warning": dirty, "worktree": None,
            "worktree_registered": False, "setup_error": "",
            "external_add_dirs": [str(path) for path in add_dirs
                                  if isolation != "managed-worktree" or not path.is_relative_to(root)],
        })
    non_git_writes = sum(task["mode"] == "implement" and task["git_root"] is None for task in tasks)
    if non_git_writes >= 2 and options.max_parallel > 1 and not options.allow_shared_non_git:
        raise ValueError("multiple non-Git implement tasks require --allow-shared-non-git, "
                         "a single implement task, or serial execution with --max-parallel 1")
    if verify_requested and not any(task["isolation"] == "managed-worktree" for task in tasks):
        raise ValueError("combined verification requires at least one managed Git worktree")
    return tasks, verification_commands


def ownership_table(tasks, options):
    if options.no_ownership_table or len(tasks) < 2 or not any(
        task["mode"] == "implement" or task["declares_paths"] for task in tasks
    ):
        return None

    def cell(patterns, empty):
        return ", ".join(patterns).replace("|", r"\|").replace("\n", " ").replace("\r", " ") or empty

    lines = [
        "## Parallel Ownership Table (Auto-Injected)",
        "",
        "| Task | Allowed paths | Protected paths |",
        "| --- | --- | --- |",
    ]
    for task in tasks:
        allowed = cell(task["allowed_paths"], "(unspecified)")
        protected = cell(task["protected_paths"], "(none)")
        lines.append(f"| {task['name']} | {allowed} | {protected} |")
    lines.extend(["", "Edit only within your scope and never edit sibling-owned paths."])

    source_specs = {task["spec"] for task in tasks if task["spec"] is not None}
    for task in tasks:
        if task["spec"] is not None:
            path = task["out_dir"] / "effective_spec.md"
            if path.resolve() in source_specs:
                raise ValueError(f"effective spec path overlaps a source spec: {path}")
            task["effective_spec"] = path
    return ("\n\n" + "\n".join(lines) + "\n").encode("utf-8")


def add_worktree(root, path, base_oid, lock):
    with lock:
        if path.exists() or path.is_symlink():
            raise ValueError(f"worktree path already exists: {path}")
        git(root, "worktree", "add", "--detach", str(path), base_oid)


def remove_worktree(root, path, lock, *, registered=True):
    if not registered:
        return
    with lock:
        git(root, "worktree", "remove", "--force", str(path))
        git(root, "worktree", "prune")


def translate(path, root, worktree):
    try:
        relative = path.relative_to(root)
    except ValueError:
        return path
    mapped = worktree / relative
    try:
        mapped.resolve().relative_to(worktree.resolve())
    except ValueError as exc:
        raise ValueError(f"directory resolves outside the worktree: {mapped}") from exc
    # A directory in the original checkout may contain only untracked files.
    mapped.mkdir(parents=True, exist_ok=True)
    return mapped


def worker_command(run_codex, task, invocation_id):
    target = task["dir"]
    add_dirs = task["add_dirs"]
    if task["worktree"] is not None:
        root, worktree = task["git_root"], task["worktree"]
        target = translate(target, root, worktree)
        add_dirs = [translate(path, root, worktree) for path in add_dirs]
    cmd = [run_codex, task["mode"], "--dir", str(target), "--out-dir", str(task["out_dir"]),
           "--invocation-id", invocation_id]
    if task.get("live_group_id") is not None:
        cmd.extend(["--live-group-id", task["live_group_id"], "--live-task-key", task["name"],
                    "--live-workspace-dir", str(task["dir"])])
    spec = task.get("effective_spec", task["spec"])
    if spec is not None:
        cmd.extend(["--spec", str(spec)])
    if task["profiles_file"] is not None:
        cmd.extend(["--profiles-file", str(task["profiles_file"])])
    if task["contract"] is not None:
        cmd.extend(["--contract", str(task["contract"])])
    for key, flag in OVERRIDES.items():
        value = task["overrides"][key]
        if value is not None and (key != "timeout" or value != 0):
            cmd.extend([flag, str(value)])
    cmd.extend("--" + key.replace("_", "-") for key, enabled in task["flags"].items() if enabled)
    if task["schema"] is not None:
        cmd.extend(["--schema", str(task["schema"])])
    for path in task["images"]:
        cmd.extend(["--image", str(path)])
    for path in add_dirs:
        cmd.extend(["--add-dir", str(path)])
    for config in task["configs"]:
        cmd.extend(["-c", config])
    return cmd


def atomic_write(path, content):
    temp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    temp_path = Path(temp.name)
    try:
        with temp:
            temp.write(content)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def fingerprint(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_worker_summary(path, previous, invocation_id):
    if not path.is_file():
        raise ValueError("worker summary.json is missing or is not a file")
    if fingerprint(path) == previous:
        raise ValueError("worker summary.json was not refreshed")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"invalid worker summary.json: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("worker summary.json must be a JSON object")
    if data.get("invocation_id") != invocation_id:
        raise ValueError("worker summary.json invocation_id does not match this invocation")
    return data


class _ProcessIdentity(NamedTuple):
    table_start: str | None
    process_start: str | None
    darwin_start: str | None = None

    def expected_table_start(self):
        if self.table_start or self.darwin_start:
            return self.table_start or self.darwin_start
        if sys.platform.startswith("linux") and (self.process_start or "").isdecimal():
            return self.process_start
        return None


def _read_linux_process_info(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        fields = stat.rsplit(") ", 1)[1].split()
        if fields[0] != "Z":
            return int(fields[1]), int(fields[2]), fields[19]
    except (OSError, IndexError, ValueError):
        pass
    return None


def _read_linux_process_table(*, timeout_s):
    deadline = time.monotonic() + timeout_s
    table = {}
    try:
        with os.scandir("/proc") as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    return None
                if entry.name.isdecimal():
                    pid = int(entry.name)
                    row = _read_linux_process_info(pid)
                    if row is not None:
                        table[pid] = row
    except OSError:
        return None
    return table


def _read_single_process(pid, *, timeout_s):
    if sys.platform.startswith("linux"):
        return _read_linux_process_info(pid)
    if sys.platform == "darwin":
        row = _read_darwin_process_info(pid)
        if row is not None:
            ppid, pgid, start = row
            return ppid, pgid, supervisor._darwin_start_token(start)
        return None
    table = supervisor._read_process_table(pid=pid, timeout_s=timeout_s)
    return table.get(pid) if table is not None else None


def _cancel_duration(variable, default):
    try:
        value = float(os.environ.get(variable, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


class ParallelCancellation:
    def __init__(self, stack):
        self._stack = stack
        self._received = {}
        self._lock = Lock()
        self._active = set()
        self._descendants = {}
        self._registries = {}
        self._registered_groups = set()
        self._term_deadline = None
        self._cleanup_deadline = None
        self._cleanup_finished = False
        self.uncleaned_descendants = []
        self._read_process_table = supervisor._read_process_table
        if sys.platform == "darwin":
            self._read_process_table = supervisor._read_darwin_process_table
        elif sys.platform.startswith("linux"):
            self._read_process_table = _read_linux_process_table
        self._grace = _cancel_duration("CODEX_ORCH_PARALLEL_CANCEL_GRACE_S", 3.0)
        self._escalation = _cancel_duration("CODEX_ORCH_PARALLEL_CANCEL_ESCALATION_S", 2.0)
        self._read_fd, self._write_fd = os.pipe()
        stack.callback(os.close, self._read_fd)
        stack.callback(os.close, self._write_fd)
        os.set_blocking(self._write_fd, False)
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(signum, self._receive_signal)
            stack.callback(signal.signal, signum, previous)

    @property
    def signum(self):
        return self._received.get("first", (None,))[0]

    def _receive_signal(self, signum, _frame):
        # A single dict operation claims the first signal even if handlers nest.
        received = (signum,)
        if self._received.setdefault("first", received) is received:
            with suppress(OSError):
                os.write(self._write_fd, b"\0")

    def start_wrapper(self, cmd, stdout, stderr, task_out):
        with self._lock:
            if self.signum is not None:
                return None
            fd, registry = tempfile.mkstemp(prefix=".child-processes-", suffix=".jsonl", dir=task_out)
            os.close(fd)
            self._stack.callback(Path(registry).unlink, missing_ok=True)
            env = {**os.environ, supervisor.PROCESS_REGISTRY_ENV: registry}
            if self.signum is not None:
                return None
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                    env=env, start_new_session=True)
            self._active.add(proc)
            self._registries[registry] = 0
            if self.signum is not None:
                self._forward_term()
            return proc

    def wait_wrapper(self, proc):
        while True:
            with self._lock:
                if self.signum is not None:
                    self._forward_term()
                # A group leader's PID remains reserved until this critical section reaps it.
                rc = proc.poll()
                if rc is not None:
                    self._active.remove(proc)
                    return rc
                if self._cleanup_finished:
                    return -self.signum
            time.sleep(0.02)

    def _read_registries(self, deadline):
        for path, offset in self._registries.items():
            if time.monotonic() >= deadline:
                break
            with suppress(OSError):
                with open(path, "rb") as registry:
                    registry.seek(offset)
                    while time.monotonic() < deadline:
                        line = registry.readline()
                        if not line.endswith(b"\n"):
                            break
                        self._registries[path] = registry.tell()
                        try:
                            entry = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(entry, dict):
                            continue
                        pid, pgid = entry.get("pid"), entry.get("pgid")
                        start, darwin_start = entry.get("start"), entry.get("darwin_start")
                        if type(pid) is int and pid > 1 and pid != os.getpid() and pgid == pid:
                            start = start if isinstance(start, str) and start else None
                            darwin_start = darwin_start if isinstance(darwin_start, str) and darwin_start else None
                            if start or darwin_start:
                                self._registered_groups.add(pgid)
                                self._descendants[pid] = _ProcessIdentity(None, start, darwin_start)

    def _verify_without_table(self, pid, identity, deadline):
        expected = identity.expected_table_start()
        if expected:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            row = _read_single_process(pid, timeout_s=min(0.1, remaining))
            if row is not None:
                if row[2] == expected:
                    return row[1], expected
                # A native mismatch establishes PID reuse even if ps reports the same second.
                del self._descendants[pid]
                self._registered_groups.discard(pid)
                return None
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            if pid not in self._registered_groups:
                del self._descendants[pid]
            return None
        except (OSError, OverflowError):
            return None
        remaining = deadline - time.monotonic()
        if identity.process_start is not None and remaining > 0:
            live_start = process_identity.read_process_start(pid, timeout_s=min(0.1, remaining))
            if live_start == identity.process_start:
                return pgid, live_start
        return None

    def _refresh_descendants(self, deadline, *, for_signaling=False):
        # Read registrations before sampling so a new entry cannot postdate the table.
        self._read_registries(deadline)
        remaining = deadline - time.monotonic()
        # Leave time for single-PID verification if the full table times out.
        timeout = min(0.2, remaining / 2 if for_signaling else remaining)
        table = self._read_process_table(timeout_s=timeout) if timeout > 0 else None
        verified = {}
        seen = set(self._descendants)
        for pid, identity in list(self._descendants.items()):
            if time.monotonic() >= deadline:
                break
            if table is None:
                if for_signaling:
                    target = self._verify_without_table(pid, identity, deadline)
                    if target is not None:
                        verified[pid] = target
                continue

            row = table.get(pid)
            if row is None:
                if pid not in self._registered_groups:
                    del self._descendants[pid]
                continue
            _, pgid, table_start = row
            expected = identity.expected_table_start()
            if expected is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                live_start = process_identity.read_process_start(pid, timeout_s=min(0.1, remaining))
                if live_start is None or not self._matches_snapshot(pid, row, deadline):
                    continue
                matches = live_start == identity.process_start
            else:
                matches = expected == table_start
            if not matches:
                del self._descendants[pid]
                self._registered_groups.discard(pid)
                continue
            if for_signaling and expected is not None and not self._matches_snapshot(pid, row, deadline):
                continue
            native_start = table_start if sys.platform == "darwin" else identity.darwin_start
            self._descendants[pid] = _ProcessIdentity(table_start, identity.process_start, native_start)
            verified[pid] = (pgid, table_start or identity.process_start)

        def discover(pid):
            if pid in seen:
                return
            seen.add(pid)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            row = table[pid]
            process_start = process_identity.read_process_start(pid, timeout_s=min(0.1, remaining))
            if self._matches_snapshot(pid, row, deadline):
                _, pgid, table_start = row
                darwin_start = table_start if sys.platform == "darwin" else None
                self._descendants[pid] = _ProcessIdentity(table_start, process_start, darwin_start)
                verified[pid] = (pgid, table_start)

        parent = os.getpid()
        for pgid in tuple(self._registered_groups):
            if time.monotonic() >= deadline:
                break
            members = [] if table is None else [
                pid for pid, row in table.items() if row[1] == pgid and pid > 1 and pid != parent
            ]
            if not members:
                if not supervisor._target_exists(os.killpg, pgid):
                    self._registered_groups.discard(pgid)
                    self._descendants.pop(pgid, None)
            elif pgid not in table or pgid in verified:
                for pid in members:
                    discover(pid)

        if table is not None:
            roots = [proc.pid for proc in self._active if proc.returncode is None
                     and table.get(proc.pid, (None,))[0] == parent]
            for root in (*roots, *verified):
                if time.monotonic() >= deadline:
                    break
                for pid in supervisor._snapshot_descendants(root, table):
                    if time.monotonic() >= deadline:
                        break
                    discover(pid)
        return verified

    @staticmethod
    def _matches_snapshot(pid, row, deadline):
        remaining = deadline - time.monotonic()
        return remaining > 0 and _read_single_process(pid, timeout_s=min(0.1, remaining)) == row

    def _signal(self, targets, sig):
        groups = {proc.pid for proc in self._active if proc.returncode is None}
        for pgid in groups:
            with suppress(OSError):
                os.killpg(pgid, sig)
        supervisor._signal_targets(None, {pid: target for pid, target in targets.items()
                                          if target[0] not in groups}, sig)

    def _forward_term(self):
        # The caller holds the lock so neither spawning nor reaping can race with signaling.
        if self._term_deadline is not None:
            return
        self._term_deadline = time.monotonic() + self._grace
        self._cleanup_deadline = self._term_deadline + self._escalation
        targets = {}
        if self._active or self._descendants or self._registries or self._registered_groups:
            targets = self._refresh_descendants(self._cleanup_deadline, for_signaling=True)
        self._signal(targets, signal.SIGTERM)

    def watch(self):
        with self._lock:
            if self._active and self.signum is None:
                self._refresh_descendants(time.monotonic() + 0.2)
        # There is only one write, and the coordinator stops watching on cancellation.
        select.select([self._read_fd], [], [], 0.05)

    def terminate(self):
        with self._lock:
            if self._cleanup_finished:
                return
            self._forward_term()
        escalated = False
        while True:
            with self._lock:
                deadline = self._cleanup_deadline
                if not escalated:
                    deadline = max(deadline, time.monotonic() + 0.2)
                # Read any final registrations from a wrapper that exited after the TERM snapshot.
                if not (any(proc.returncode is None for proc in self._active)
                        or self._descendants or self._registered_groups):
                    self._read_registries(deadline)
                    if not self._descendants:
                        break
                targets = self._refresh_descendants(deadline, for_signaling=True)
                now = time.monotonic()
                if now >= self._term_deadline:
                    self._signal(targets, signal.SIGKILL)
                    if not escalated:
                        escalated = True
                        self._cleanup_deadline = max(self._cleanup_deadline, time.monotonic() + 0.2)
                    for proc in self._active:
                        if proc.returncode is None:
                            proc.poll()
                if now >= self._cleanup_deadline:
                    active = {proc.pid for proc in self._active if proc.returncode is None}
                    self.uncleaned_descendants = sorted(active | self._descendants.keys() | self._registered_groups)
                    if self.uncleaned_descendants:
                        print(f"Warning: parallel cancellation could not confirm cleanup of PIDs or process groups "
                              f"{self.uncleaned_descendants}.", file=sys.stderr)
                    break
            time.sleep(min(0.02, max(0, self._cleanup_deadline - time.monotonic())))
        with self._lock:
            self._cleanup_finished = True


def cancelled_task(task, signum, *, started=False, wall=0):
    return {
        "task": task["name"],
        "isolation": task["isolation"],
        "mode": task["mode"],
        "status": "cancelled",
        "signal": signum,
        "started": started,
        "exit_code": 128 + signum,
        "duration_s": wall,
        "speed": task["overrides"]["speed"],
        "commands": 0,
        "changed_files": [],
        "patch_file": None,
        "last_message": str(task["out_dir"] / "last_message.md") if started else None,
        "worktree_dir": str(task["worktree"]) if task["worktree"] is not None else None,
    }


def run_one(task, run_codex, options, table, cancellation):
    if cancellation.signum is not None:
        return cancelled_task(task, cancellation.signum)
    task_out = task["out_dir"]
    start = time.monotonic()
    returncode = 1
    errors = []
    data = {}
    worktree = task["worktree"]
    invocation_id = uuid.uuid4().hex
    task_out_ready = False
    proc = None
    try:
        ensure_private_dir(task_out)
        task_out_ready = True
        stdout_log = task_out / "wrapper.stdout.log"
        stderr_log = task_out / "wrapper.stderr.log"
        summary_file = task_out / "summary.json"
        previous_summary = fingerprint(summary_file)
        with stdout_log.open("wb") as stdout, stderr_log.open("wb") as stderr:
            if "effective_spec" in task:
                atomic_write(task["effective_spec"], task["spec"].read_bytes() + table)
            if task["setup_error"]:
                raise ValueError(task["setup_error"])
            cmd = worker_command(run_codex, task, invocation_id)
            proc = cancellation.start_wrapper(cmd, stdout, stderr, task_out)
            if proc is None:
                return cancelled_task(task, cancellation.signum)
            returncode = cancellation.wait_wrapper(proc)
        if cancellation.signum is not None:
            return cancelled_task(task, cancellation.signum, started=True,
                                  wall=round(time.monotonic() - start, 3))
        data = read_worker_summary(summary_file, previous_summary, invocation_id)
        if data.get("status") != "ok" or data.get("exit_code") != 0:
            raise ValueError(f"worker summary.json reported status={data.get('status')!r}, "
                             f"exit_code={data.get('exit_code')!r}")
        if returncode != 0:
            raise ValueError(f"worker exited with code {returncode} despite a successful summary.json")
        requires_structured = task["flags"]["structured"] or task["schema"] is not None
        if requires_structured and data.get("structured_valid") is not True:
            raise ValueError("worker summary.json must report structured_valid=true for structured output")
    except (ValueError, OSError, RuntimeError) as exc:
        errors.append(error_text(exc))

    worker_error_count = len(errors)
    wall = round(time.monotonic() - start, 3)
    if cancellation.signum is not None:
        return cancelled_task(task, cancellation.signum, started=proc is not None, wall=wall)
    changed_files = (data.get("modified_files") or []) if worktree is None else []
    patch_file = None
    patch_bytes = 0
    base_oid = task["base_oid"]
    final_tree_oid = reconstructed_tree_oid = None
    custody_verified = False
    if task["isolation"] == "none" and isinstance(data.get("patch"), dict):
        changed_files = data["patch"].get("changed_files", [])
        patch_file = data["patch"].get("patch_file")
        patch_bytes = data["patch"].get("patch_bytes", 0)
    policies = {}
    violation_status = None
    if task["worktree_registered"] and task_out_ready:
        try:
            custody = verify.export_and_verify_patch(worktree, base_oid, task_out / "changes.patch")
            final_tree_oid = custody["final_tree_oid"]
            reconstructed_tree_oid = custody["reconstructed_tree_oid"]
            custody_verified = custody["custody_verified"]
            changed_files = custody["changed_files"]
            patch_file = custody["patch_file"]
            patch_bytes = custody["patch_bytes"]
            if not custody_verified:
                errors.append(f"patch custody mismatch: reconstructed tree {reconstructed_tree_oid} "
                              f"differs from final tree {final_tree_oid}")
                returncode = 1
            plan = task["verification_plan"]
            policies = verify.check_scoped_path_policies(
                changed_files, contract_allowed=plan.contract_allowed, extra_allowed=plan.extra_allowed,
                protected_paths=plan.protected_paths,
            )
            if not policies["ok"]:
                violation_status = ("protected_path_violation" if policies["protected_violations"]
                                    else "scope_violation")
                errors.append(f"{violation_status}: "
                              f"protected={policies['protected_violations']!r}, "
                              f"outside allowed paths={policies['allowed_violations']!r}")
                returncode = 5

            if (returncode == 0 and not errors and custody_verified and not options.keep_worktrees
                    and cancellation.signum is None):
                remove_worktree(task["git_root"], worktree, task["lock"], registered=True)
                worktree = None
        except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            errors.append(f"Worktree patch custody or cleanup: {error_text(exc)}")

    if errors and returncode == 0:
        returncode = 1
    status = data.get("status")
    if errors and (len(errors) != worker_error_count or status not in (
        "paused_quota", "timeout", "stall_timeout", "schema_error", "cancelled",
        "verification_failed", "tdd_red_failed", "protected_path_violation", "scope_violation",
    )):
        status = "error"
    data.update({
        "task": task["name"],
        "isolation": task["isolation"],
        "mode": task["mode"],
        "invocation_id": invocation_id,
        "model": data.get("model", task["overrides"]["model"]),
        "effort": data.get("effort", task["overrides"]["effort"]),
        "speed": data.get("speed", task["overrides"]["speed"]),
        "verbosity": data.get("verbosity", task["overrides"]["verbosity"]),
        "status": violation_status or status or ("ok" if returncode == 0 else "error"),
        "exit_code": returncode,
        "duration_s": data.get("duration_s", wall),
        "wrapper_wall_s": wall,
        "commands": data.get("commands", 0),
        "cmd_output_kb": data.get("cmd_output_kb", 0.0),
        "tokens": data.get("tokens", {"input": 0, "cached": 0, "uncached_input": 0, "output": 0, "reasoning": 0}),
        "stderr_errors": data.get("stderr_errors", 0),
        "thread_id": data.get("thread_id", "unknown"),
        "last_message": data.get("last_message", str(task_out / "last_message.md")),
        "git_root": str(task["git_root"]) if task["git_root"] is not None else None,
        "git_common_dir": str(task["git_common_dir"]) if task["git_common_dir"] is not None else None,
        "base_oid": base_oid,
        "final_tree_oid": final_tree_oid,
        "reconstructed_tree_oid": reconstructed_tree_oid,
        "custody_verified": custody_verified,
        "external_add_dirs": task["external_add_dirs"],
        "changed_files": changed_files,
        "patch_file": patch_file,
        "patch_bytes": patch_bytes,
        "worktree_dir": str(worktree) if worktree is not None else None,
        "base_dirty_warning": task["base_dirty_warning"],
    })
    if policies:
        data.update(protected_violations=policies["protected_violations"],
                    allowed_violations=policies["allowed_violations"])
    if errors:
        data["error"] = "\n".join(errors)
    if cancellation.signum is not None:
        return cancelled_task(task, cancellation.signum, started=proc is not None, wall=wall)
    return data


def check_base_reconstruction(root, base_oid, lock, patches, worktrees, errors, *, snapshot):
    created = False
    try:
        verify_parent = Path(tempfile.mkdtemp(prefix="merge_check_", dir=worktrees))
        worktree = verify_parent / "wt"
        add_worktree(root, worktree, base_oid, lock)
        created = True
        # Staging the patches retains additions that were force-staged in a worker.
        apply = ["apply", "--binary", "--index"] if snapshot else ["apply", "--binary"]
        for patch in patches:
            try:
                git(worktree, *apply, patch)
            except (OSError, subprocess.CalledProcessError) as exc:
                errors.append(f"Sequential apply failed for {patch}: {error_text(exc)}")
                return False, None
        return True, verify.snapshot_worktree_tree(worktree) if snapshot else None
    except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        errors.append(f"Verify worktree {'snapshot' if created else 'setup'}: {error_text(exc)}")
        return False, None
    finally:
        if created:
            try:
                remove_worktree(root, worktree, lock, registered=True)
                verify_parent.rmdir()
            except (OSError, subprocess.CalledProcessError) as exc:
                errors.append(f"Verify worktree cleanup: {error_text(exc)}")


def patch_groups(tasks, results, *, include_empty):
    groups = {}
    for task, result in zip(tasks, results):
        if task["isolation"] == "managed-worktree" and (include_empty or result["patch_bytes"] > 0):
            groups.setdefault((task["git_root"], task["base_oid"]), []).append((task, result))
    return groups


def check_merges(groups, worktrees, *, snapshot=False):
    checks = []
    trees = {}
    for (root, base_oid), group in groups.items():
        lock = group[0][0]["lock"]
        patches = [result["patch_file"] for _, result in group if result["patch_bytes"] > 0]
        counts = Counter(path for _, result in group for path in set(result["changed_files"]))
        apply = ["git", "-C", str(root), "apply", *patches]
        errors = []
        target_apply_ok = True
        if patches:
            try:
                git(root, "apply", "--check", *patches)
            except (OSError, subprocess.CalledProcessError) as exc:
                errors.append(f"Working tree apply check: {error_text(exc)}")
                target_apply_ok = False
        base_reconstruct_ok, tree = check_base_reconstruction(
            root, base_oid, lock, patches, worktrees, errors, snapshot=snapshot,
        )
        trees[root, base_oid] = tree

        checks.append({
            "git_root": str(root),
            "base_oid": base_oid,
            "base_reconstruct_ok": base_reconstruct_ok,
            "target_apply_ok": target_apply_ok,
            "ok": base_reconstruct_ok and target_apply_ok,
            "overlapping_files": sorted(path for path, count in counts.items() if count >= 2),
            "patches": patches,
            "apply_command": " ".join(shlex.quote(arg) for arg in apply) if patches else "",
            "error": "\n".join(errors),
        })
    return checks, trees


def run_verifications(groups, checks, trees, failed_groups, commands, worktrees, cancellation):
    runs = []
    multiple = len(groups) > 1
    for idx, ((root, base_oid), check) in enumerate(zip(groups, checks), start=1):
        if cancellation.signum is not None:
            break
        key = (root, base_oid)
        if not check["base_reconstruct_ok"] or key in failed_groups:
            continue
        plan = commands[key]
        out_path = worktrees.parent / (f"verification-{idx}.json" if multiple else "verification.json")
        record = verify.run_host_verification(
            root, base_oid=base_oid, patches=check["patches"], expected_tree_oid=trees[key],
            verify_argv=plan.verify_argv, out_path=out_path, worktrees_parent=worktrees,
            lock=groups[key][0][0]["lock"], timeout_s=plan.verify_timeout_s,
            policy_source=plan.verify_source, isolate_home=plan.isolate_home,
            should_cancel=lambda: cancellation.signum is not None,
        )
        runs.append({**record, "git_root": str(root), "verification_file": str(out_path)})
    ok = None
    if any(not run["ok"] for run in runs):
        ok = False
    elif len(runs) == len(groups):
        ok = True
    return ok, runs if multiple else next(iter(runs), None)


def print_summary(summary, path):
    print(f"status: {summary['status']}")
    print(f"tasks: {summary['task_count']} (max_parallel={summary['max_parallel']})")
    print(f"wall_duration_s: {summary['wall_duration_s']} "
          f"(sum_workers_s={summary['sum_worker_duration_s']})")
    print(f"parallel_summary: {path}")
    print(f"merge_ok: {json.dumps(summary['merge_ok'])}")
    for check in summary["merge_check"]:
        status = "ok" if check["ok"] else "error"
        print(f"merge_check: {status} {check['git_root']} "
              f"({len(check['patches'])} patches, {len(check['overlapping_files'])} overlapping files)")
        if check["apply_command"]:
            print(check["apply_command"])
        if check["error"]:
            print(check["error"])

    print("\n| task | isolation | status | exit_code | duration_s | speed | commands | changed_files | patch_or_msg |")
    print("|---|---|---|---:|---:|---|---:|---:|---|")
    for result in summary["tasks"]:
        values = [result[key] for key in ("task", "isolation", "status", "exit_code",
                                          "duration_s", "speed", "commands")]
        values.extend([len(result["changed_files"]), result["patch_file"] or result["last_message"]])
        cells = [str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")
                 for value in values]
        print("| " + " | ".join(cells) + " |")


def main():
    run_codex = sys.argv[1]
    parser = usage()
    options = parser.parse_args(sys.argv[2:])
    with ExitStack() as stack:
        return run_parallel(run_codex, options, parser, ParallelCancellation(stack))


def run_workers(tasks, run_codex, options, table, cancellation):
    futures = []
    with ThreadPoolExecutor(max_workers=min(options.max_parallel, len(tasks))) as pool:
        for task in tasks:
            if cancellation.signum is not None:
                break
            futures.append(pool.submit(run_one, task, run_codex, options, table, cancellation))
        while cancellation.signum is None and any(not future.done() for future in futures):
            cancellation.watch()
        if cancellation.signum is not None:
            pool.shutdown(wait=False, cancel_futures=True)
            cancellation.terminate()
    return [
        futures[index].result() if index < len(futures) and not futures[index].cancelled()
        else cancelled_task(task, cancellation.signum)
        for index, task in enumerate(tasks)
    ]


def run_parallel(run_codex, options, parser, cancellation):
    verify_requested = options.verify_cmd is not None or options.verify_preset is not None
    try:
        if not options.out_dir:
            raise ValueError("--out-dir requires a non-empty path")
        out_dir = Path(options.out_dir).resolve()
        tasks, commands = prepare_tasks(options, out_dir, verify_requested)
        table = ownership_table(tasks, options)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(error_text(exc))
    if not os.access(run_codex, os.X_OK):
        print(f"Error: missing executable run_codex.sh at {run_codex}", file=sys.stderr)
        return 127

    start = time.monotonic()
    group_id = uuid.uuid4().hex
    for task in tasks:
        task["live_group_id"] = group_id
    ensure_private_dir(out_dir)
    worktrees = out_dir / "_worktrees"
    managed = [task for task in tasks if task["isolation"] == "managed-worktree"]
    if managed:
        # Multiple invocations can point their merge checks at a shared worktrees parent.
        ensure_private_dir(worktrees.resolve())
    for task in managed:
        if cancellation.signum is not None:
            break
        path = worktrees / task["name"]
        try:
            add_worktree(task["git_root"], path, task["base_oid"], task["lock"])
            task["worktree_registered"] = True
            task["worktree"] = path
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            task["setup_error"] = error_text(exc)

    results = run_workers(tasks, run_codex, options, table, cancellation)
    checks = []
    if cancellation.signum is None:
        groups = patch_groups(tasks, results, include_empty=verify_requested)
        if cancellation.signum is None:
            checks, trees = check_merges(groups, worktrees, snapshot=verify_requested)
    merge_ok = all(check["ok"] for check in checks) if checks else None
    failed_groups = {(task["git_root"], task["base_oid"]) for task, result in zip(tasks, results)
                     if result["exit_code"] != 0}
    all_ok = (merge_ok is not False) and all(not check["error"] for check in checks) and not failed_groups
    summary = {
        "status": "ok" if all_ok else "error",
        "mode": options.mode,
        "max_parallel": options.max_parallel,
        "task_count": len(results),
        "wall_duration_s": round(time.monotonic() - start, 3),
        "sum_worker_duration_s": round(sum(float(result["duration_s"] or 0) for result in results), 3),
        "merge_ok": merge_ok,
        "merge_check": checks,
        "out_dir": str(out_dir),
        "tasks": results,
    }
    if table is not None:
        summary["ownership_table_injected"] = True
    exit_code = 0 if all_ok else 1
    for status in ("protected_path_violation", "scope_violation"):
        if any(result["status"] == status and result["exit_code"] == 5
               and (result.get("protected_violations") or result.get("allowed_violations"))
               for result in results):
            summary["status"], exit_code = status, 5
            break
    if verify_requested and cancellation.signum is None:
        ok, records = run_verifications(groups, checks, trees, failed_groups, commands, worktrees, cancellation)
        summary.update(verification_ok=ok, verification=records)
        if ok is False:
            summary["status"], exit_code = "verification_failed", 6
    summary_path = out_dir / "parallel-summary.json"
    while True:
        signum = cancellation.signum
        if signum is not None:
            cancellation.terminate()
            summary.update(status="cancelled", signal=signum, merge_ok=None, merge_check=[])
            if cancellation.uncleaned_descendants:
                summary.update(cleanup_incomplete=True, uncleaned_descendants=cancellation.uncleaned_descendants)
            summary.pop("verification_ok", None)
            summary.pop("verification", None)
            exit_code = 128 + signum
        atomic_write(summary_path, (json.dumps(summary, indent=2) + "\n").encode("utf-8"))
        if cancellation.signum == signum:
            print_summary(summary, summary_path)
            if cancellation.signum == signum:
                return exit_code
