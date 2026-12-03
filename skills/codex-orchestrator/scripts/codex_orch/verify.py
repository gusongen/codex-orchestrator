"""Host-side policy, Git custody, and verification for orchestrated changes."""

from __future__ import annotations

import json
import os
import re
import selectors
import shlex
import signal
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from .env import build_child_env, redact_secrets
from .supervisor import PROCESS_REGISTRY_ENV, _process_needs_cleanup, _terminate_group, terminate_process_group

CONTRACT_FILENAME = ".codex-orchestrator.json"
OBSERVATION_DEFAULT_TIMEOUT_S = 15.0
OBSERVATION_DEFAULT_MAX_PATCH_BYTES = 8 * 1024 * 1024
ALLOWED_CONTRACT_KEYS = frozenset({
    "version", "allowed_paths", "protected_paths", "dirty_policy", "max_timeout_s",
    "verify_commands",
})

_GIT_REPO_ENV = frozenset({
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    "GIT_QUARANTINE_PATH",
})
_CREDENTIAL_KEY = re.compile(r"(?:^|_)(?:API_KEY|TOKEN|SECRET|PASSWORD|CREDENTIALS?)(?:_|$)", re.IGNORECASE)
_TAIL_BYTES = 32768
_TAIL_CHARS = 8000

_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_COLLECTION_ERROR = re.compile(
    r"\b(?:ModuleNotFoundError|ImportError|SyntaxError|ERROR collecting|unittest\.loader\._FailedTest)\b"
    r"|Failed to import test module:", re.IGNORECASE
)
_UNITTEST_COLLECTED = re.compile(r"(?m)^\s*Ran (\d+) tests?\b")
_UNITTEST_SUMMARY = re.compile(r"(?m)^\s*(OK|FAILED)(?: \(([^()\n]*)\))?\s*$")
_PYTEST_COLLECTED = re.compile(r"\bcollected (\d+) items?\b")
_PYTEST_COUNTS = re.compile(
    r"\b(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|deselected)\b"
)
_PYTEST_SUMMARY = re.compile(
    r"^(?:\d+ (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected)\b|no tests ran\b)"
)


def _git_env(index: Path | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_REPO_ENV}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


def _git(repo: Path, *args: str, index: Path | None = None, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        env=_git_env(index), capture_output=True, check=True, **kwargs,
    )


def _oid(repo: Path, *args: str, index: Path | None = None) -> str:
    return _git(repo, *args, index=index).stdout.decode("ascii").strip()


def _paths(nul_delimited: bytes) -> list[str]:
    return [os.fsdecode(value) for value in nul_delimited.split(b"\0") if value]


def _changed_paths(repo: Path, base_oid: str, tree_oid: str, *, timeout: float | None = None) -> list[str]:
    names = _git(
        repo, "diff", "--no-renames", "--no-relative", "--name-only", "-z", base_oid, tree_oid, "--",
        timeout=timeout,
    ).stdout
    return sorted(_paths(names))


def _error_text(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        return exc.stderr.decode("utf-8", errors="replace").strip()
    return str(exc)


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _is_argv(value: object) -> bool:
    return (isinstance(value, list) and bool(value) and bool(value[0])
            and all(isinstance(arg, str) and "\0" not in arg for arg in value))


def validate_path_globs(patterns: Sequence[str], label: str) -> None:
    for pattern in patterns:
        if not pattern.strip() or pattern.startswith("/") or ".." in pattern.split("/"):
            raise ValueError(f"{label} requires a non-empty repository-relative glob, got {pattern!r}")


def _validate_contract(contract: object) -> None:
    if not isinstance(contract, dict):
        raise ValueError("repository contract must be a JSON object")
    unknown = contract.keys() - ALLOWED_CONTRACT_KEYS
    if unknown:
        raise ValueError(f"unknown repository contract keys: {', '.join(sorted(unknown))}")
    for key in ("allowed_paths", "protected_paths"):
        if key in contract:
            patterns = contract[key]
            if not isinstance(patterns, list) or any(
                not isinstance(pattern, str) or not pattern.strip() for pattern in patterns
            ):
                raise ValueError(f"{key} must be a list of non-empty strings")
            validate_path_globs(patterns, key)
    if "dirty_policy" in contract and contract["dirty_policy"] not in ("fail", "head"):
        raise ValueError("dirty_policy must be 'fail' or 'head'")
    if "max_timeout_s" in contract:
        timeout = contract["max_timeout_s"]
        if type(timeout) is not int or timeout <= 0:
            raise ValueError("max_timeout_s must be a positive integer")
    if "verify_commands" in contract:
        commands = contract["verify_commands"]
        if not isinstance(commands, dict) or any(
            not isinstance(name, str) or not _is_argv(argv) for name, argv in commands.items()
        ):
            raise ValueError("verify_commands must map preset names to non-empty argv lists of strings")


def load_trusted_contract(
    repo_root: Path, base_oid: str | None, *, contract_path: str | Path | None = None
) -> tuple[dict, str]:
    source = f"git:{base_oid}:{CONTRACT_FILENAME}"
    try:
        if contract_path is not None:
            path = Path(contract_path).resolve()
            source = f"file:{path}"
            raw = path.read_bytes()
        else:
            base = _oid(repo_root, "rev-parse", "--verify", "--end-of-options", f"{base_oid}^{{object}}")
            entry = _git(repo_root, "ls-tree", "-z", base, "--", CONTRACT_FILENAME).stdout
            if not entry:
                return {}, "none"
            if entry.split(b" ", 2)[:2] not in ([b"100644", b"blob"], [b"100755", b"blob"]):
                raise ValueError("repository contract must be a regular file at the base commit")
            raw = _git(repo_root, "show", f"{base}:{CONTRACT_FILENAME}").stdout
        contract = json.loads(raw.decode("utf-8"))
        _validate_contract(contract)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"invalid repository contract at {source}: {_error_text(exc)}") from exc
    return contract, source


def match_repo_glob(rel_path: str, pattern: str) -> bool:
    path = PurePosixPath(rel_path)
    glob = PurePosixPath(pattern)
    if path.is_absolute() or glob.is_absolute() or not path.parts or not glob.parts:
        return False
    positions = {0}
    for segment in glob.parts:
        if segment == "**":
            positions = set(range(min(positions), len(path.parts) + 1))
        else:
            positions = {
                index + 1 for index in positions
                if index < len(path.parts) and fnmatchcase(path.parts[index], segment)
            }
        if not positions:
            return False
    return len(path.parts) in positions


def check_path_policies(
    changed_files: Sequence[str],
    *,
    allowed_paths: Sequence[str] = (),
    protected_paths: Sequence[str] = (),
    exact_protected_paths: Sequence[str] = (),
) -> dict:
    exact_set = {PurePosixPath(path).as_posix() for path in exact_protected_paths}
    protected = [
        path for path in changed_files
        if PurePosixPath(path).as_posix() in exact_set
        or any(match_repo_glob(path, pat) for pat in protected_paths)
    ]
    outside_scope = [
        path for path in changed_files
        if allowed_paths and not any(match_repo_glob(path, pat) for pat in allowed_paths)
    ]
    return {
        "ok": not (protected or outside_scope),
        "protected_violations": protected,
        "allowed_violations": outside_scope,
    }


def check_scoped_path_policies(
    changed_files: Sequence[str],
    *,
    contract_allowed: Sequence[str] = (),
    extra_allowed: Sequence[str] = (),
    protected_paths: Sequence[str] = (),
    exact_protected_paths: Sequence[str] = (),
) -> dict:
    policy = check_path_policies(
        changed_files, allowed_paths=contract_allowed or extra_allowed,
        protected_paths=protected_paths, exact_protected_paths=exact_protected_paths,
    )
    if contract_allowed and extra_allowed and contract_allowed != extra_allowed:
        extra = check_path_policies(changed_files, allowed_paths=extra_allowed)
        policy["allowed_violations"] = sorted(set(policy["allowed_violations"] + extra["allowed_violations"]))
        policy["ok"] = policy["ok"] and extra["ok"]
    return policy


def _check_dirty_submodules(worktree: Path, *, index: Path, deadline: float | None = None) -> None:
    dirty = []
    timeout = _observation_remaining(deadline) if deadline is not None else None
    entries = _git(worktree, "ls-files", "-s", "-z", index=index, timeout=timeout).stdout
    status_args = ("--no-optional-locks", "status") if deadline is not None else ("status",)
    for entry in entries.split(b"\0"):
        if not entry.startswith(b"160000 "):
            continue
        rel_path = os.fsdecode(entry.partition(b"\t")[2])
        submodule = worktree / rel_path
        if (submodule / ".git").exists() and _git(
            submodule, *status_args, "--porcelain", "--untracked-files=all", "--ignore-submodules=none",
            timeout=_observation_remaining(deadline) if deadline is not None else None,
        ).stdout:
            dirty.append(rel_path)
    if dirty:
        raise ValueError(f"worker worktree contains dirty initialized submodule(s): {', '.join(dirty)}")


def snapshot_worktree_tree(worktree: Path) -> str:
    if _git(worktree, "ls-files", "-u").stdout:
        raise ValueError("worker index contains unmerged entries")
    index_path = _git(worktree, "rev-parse", "--git-path", "index").stdout
    real_index = worktree / os.fsdecode(index_path.removesuffix(b"\n"))
    with tempfile.TemporaryDirectory() as private_dir:
        index = Path(private_dir) / "snapshot.index"
        try:
            shutil.copyfile(real_index, index)
        except FileNotFoundError:
            _git(worktree, "read-tree", "HEAD", index=index)
        else:
            _git(worktree, "add", "-A", "--", ".", index=index)
            staged_tree = _oid(worktree, "write-tree", index=index)
            # Discard the cached stat data before checking the worktree again.
            index.unlink()
            _git(worktree, "read-tree", staged_tree, index=index)
        _git(worktree, "add", "-A", "--", ".", index=index)
        _check_dirty_submodules(worktree, index=index)
        return _oid(worktree, "write-tree", index=index)


def export_and_verify_patch(worktree: Path, base_ref: str, patch_path: Path) -> dict:
    final_tree = snapshot_worktree_tree(worktree)
    base_tree = _oid(worktree, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{tree}}")
    patch = _git(
        worktree, "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames",
        "--no-relative", "--src-prefix=a/", "--dst-prefix=b/", base_tree, final_tree, "--",
    ).stdout
    changed_files = _changed_paths(worktree, base_tree, final_tree)
    with tempfile.TemporaryDirectory() as private_dir:
        index = Path(private_dir) / "verify.index"
        _git(worktree, "read-tree", base_tree, index=index)
        if patch:
            _git(worktree, "apply", "--cached", "--binary", "-", index=index, input=patch)
        reconstructed = _oid(worktree, "write-tree", index=index)
    if reconstructed != final_tree:
        raise ValueError(f"patch custody mismatch: reconstructed tree {reconstructed} differs from {final_tree}")
    _atomic_write(patch_path, patch)
    return {
        "basis": "base_oid",
        "base_oid": base_ref,
        "final_tree_oid": final_tree,
        "reconstructed_tree_oid": reconstructed,
        "custody_verified": True,
        "changed_files": changed_files,
        "patch_bytes": len(patch),
        "patch_file": str(patch_path),
    }


def resolve_git_toplevel(directory: Path) -> Path | None:
    try:
        root = _git(directory, "rev-parse", "--show-toplevel", timeout=OBSERVATION_DEFAULT_TIMEOUT_S).stdout
    except subprocess.CalledProcessError:
        return None
    return Path(os.fsdecode(root.removesuffix(b"\n"))).resolve()


def _observation_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Git observation deadline exceeded")
    return remaining


def snapshot_observation_tree(
    repo: Path, *, exclude_rel: str | None = None, timeout_s: float = OBSERVATION_DEFAULT_TIMEOUT_S,
) -> str:
    deadline = time.monotonic() + timeout_s
    if exclude_rel is not None:
        path = PurePosixPath(exclude_rel)
        if path.is_absolute() or ".." in path.parts or exclude_rel in ("", ".") or path.as_posix() != exclude_rel:
            raise ValueError("observation exclusion must be a normalized repository-relative path")

    real_index = repo / os.fsdecode(
        _git(repo, "rev-parse", "--git-path", "index", timeout=_observation_remaining(deadline))
        .stdout.removesuffix(b"\n")
    )
    with tempfile.TemporaryDirectory() as private_dir:
        index = Path(private_dir) / "obs.index"

        def git(*args: str) -> bytes:
            return _git(repo, *args, index=index, timeout=_observation_remaining(deadline)).stdout

        try:
            shutil.copyfile(real_index, index)
        except FileNotFoundError:
            try:
                git("rev-parse", "--verify", "HEAD")
            except subprocess.CalledProcessError:
                git("read-tree", "--empty")
            else:
                git("read-tree", "HEAD")
        else:
            if git("ls-files", "-u"):
                raise ValueError("index contains unmerged entries")
            staged_tree = git("write-tree").decode("ascii").strip()
            # Recreate the index so Git checks file contents even if cached stat data would match.
            index.unlink()
            git("read-tree", staged_tree)

        add_paths = ["."]
        if exclude_rel is not None:
            git("rm", "--cached", "-rf", "--ignore-unmatch", "--", f":(literal){exclude_rel}")
            add_paths.append(f":(exclude,literal){exclude_rel}")
        git("add", "-A", "--", *add_paths)
        _check_dirty_submodules(repo, index=index, deadline=deadline)
        return git("write-tree").decode("ascii").strip()


def _stream_observation_diff(repo, pre_tree, post_tree, stream, deadline, max_patch_bytes):
    argv = [
        "git", "-C", str(repo), "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames",
        "--no-relative", "--src-prefix=a/", "--dst-prefix=b/", pre_tree, post_tree, "--",
    ]
    patch_bytes = 0
    _observation_remaining(deadline)
    with subprocess.Popen(argv, env=_git_env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while selector.select(_observation_remaining(deadline)):
                    chunk = os.read(proc.stdout.fileno(), min(65536, max_patch_bytes + 1 - patch_bytes))
                    if not chunk:
                        break
                    patch_bytes += len(chunk)
                    if patch_bytes > max_patch_bytes:
                        return patch_bytes
                    stream.write(chunk)
                else:
                    raise TimeoutError("Git observation deadline exceeded")
            code = proc.wait(timeout=_observation_remaining(deadline))
            if code:
                raise subprocess.CalledProcessError(code, argv)
        finally:
            if proc.poll() is None:
                proc.kill()
    return patch_bytes


def export_observation_patch(
    repo: Path, pre_tree: str, patch_path: Path, *, exclude_rel: str | None = None,
    timeout_s: float = OBSERVATION_DEFAULT_TIMEOUT_S,
    max_patch_bytes: int = OBSERVATION_DEFAULT_MAX_PATCH_BYTES, partial: bool = False,
) -> dict:
    if max_patch_bytes < 0:
        raise ValueError("patch byte limit must be non-negative")
    deadline = time.monotonic() + timeout_s
    post_tree = snapshot_observation_tree(repo, exclude_rel=exclude_rel, timeout_s=_observation_remaining(deadline))
    metadata = {
        "basis": "pre_run_tree",
        "pre_tree_oid": pre_tree,
        "post_tree_oid": post_tree,
        "changed_files": _changed_paths(repo, pre_tree, post_tree, timeout=_observation_remaining(deadline)),
    }
    if partial:
        metadata["partial"] = True
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=patch_path.parent, prefix=f".{patch_path.name}.", delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            patch_bytes = _stream_observation_diff(repo, pre_tree, post_tree, stream, deadline, max_patch_bytes)
        if patch_bytes > max_patch_bytes:
            return {**metadata, "capture_status": "skipped", "reason": f"patch exceeded {max_patch_bytes} byte limit"}
        _observation_remaining(deadline)
        os.replace(temp, patch_path)
    finally:
        temp.unlink(missing_ok=True)
    return {**metadata, "capture_status": "complete", "patch_bytes": patch_bytes, "patch_file": str(patch_path)}


def resolve_verify_argv(
    contract: dict, *, verify_cmd: str | None = None, verify_preset: str | None = None
) -> tuple[list[str], str]:
    if verify_cmd is not None and verify_preset is not None:
        raise ValueError("--verify-cmd and --verify-preset are mutually exclusive")
    if verify_preset is not None:
        argv = contract.get("verify_commands", {}).get(verify_preset)
        if not _is_argv(argv):
            raise ValueError(f"unknown or invalid verification preset: {verify_preset!r}")
        return list(argv), f"preset:{verify_preset}"
    if verify_cmd is None:
        return [], "none"
    argv = json.loads(verify_cmd) if verify_cmd.lstrip().startswith("[") else shlex.split(verify_cmd)
    if not _is_argv(argv):
        raise ValueError("--verify-cmd must specify a non-empty argv list of strings")
    return argv, "cli"


@dataclass
class HostVerificationPlan:
    contract: dict
    contract_source: str
    verify_argv: list[str]
    verify_source: str
    verify_timeout_s: int
    max_timeout_s: int | None
    contract_allowed: list[str]
    extra_allowed: list[str]
    protected_paths: list[str]
    dirty_policy: str | None
    isolate_home: bool


def verify_isolate_home_from_env() -> bool:
    return os.environ.get("CODEX_ORCH_VERIFY_ISOLATE_HOME", "").strip().lower() in {"1", "true", "yes", "on"}


def resolve_host_verification_plan(
    repo: Path,
    base_oid: str | None,
    *,
    contract_path: str | Path | None = None,
    loaded_contract: tuple[dict, str] | None = None,
    verify_cmd: str | None = None,
    verify_preset: str | None = None,
    verify_timeout_s: int = 120,
    extra_allowed: Sequence[str] = (),
    extra_protected: Sequence[str] = (),
    dirty_policy: str | None = None,
    isolate_home: bool = False,
) -> HostVerificationPlan:
    if loaded_contract is None:
        loaded_contract = ({}, "none") if base_oid is None and contract_path is None else (
            load_trusted_contract(repo, base_oid, contract_path=contract_path)
        )
    contract, source = loaded_contract
    validate_path_globs(extra_allowed, "allowed paths")
    validate_path_globs(extra_protected, "protected paths")
    argv, verify_source = resolve_verify_argv(contract, verify_cmd=verify_cmd, verify_preset=verify_preset)
    limit = contract.get("max_timeout_s")
    return HostVerificationPlan(
        contract=contract, contract_source=source, verify_argv=argv, verify_source=verify_source,
        verify_timeout_s=min(verify_timeout_s, limit) if limit is not None else verify_timeout_s,
        max_timeout_s=limit, contract_allowed=contract.get("allowed_paths", []),
        extra_allowed=list(extra_allowed),
        protected_paths=list(dict.fromkeys([*contract.get("protected_paths", []), *extra_protected])),
        dirty_policy=dirty_policy or contract.get("dirty_policy"), isolate_home=isolate_home,
    )


def clamp_worker_timeout(timeout: int | None, *, mode_timeout: int, max_timeout_s: int | None) -> int:
    if max_timeout_s is None:
        return mode_timeout if timeout is None else timeout
    if timeout is None:
        return min(mode_timeout or max_timeout_s, max_timeout_s)
    if timeout > max_timeout_s:
        raise ValueError(f"--timeout {timeout} exceeds contract max_timeout_s {max_timeout_s}")
    return timeout or max_timeout_s


@contextmanager
def _detached_worktree(
    repo: Path, base_oid: str, parent: Path, lock: threading.Lock | None, prefix: str
) -> Iterator[Path]:
    parent.mkdir(parents=True, exist_ok=True)
    worktree = Path(tempfile.mkdtemp(prefix=prefix, dir=parent.resolve()))
    try:
        with lock if lock is not None else nullcontext():
            _git(repo, "worktree", "add", "--detach", "--", str(worktree), base_oid)
    except BaseException:
        # Git rolls back a failed add. Remove the empty mkdtemp reservation if it remains.
        if worktree.is_dir() and not any(worktree.iterdir()):
            worktree.rmdir()
        raise
    try:
        yield worktree
    finally:
        with lock if lock is not None else nullcontext():
            try:
                _git(repo, "worktree", "remove", "--force", "--", str(worktree))
            finally:
                _git(repo, "worktree", "prune")


def _verify_cwd(worktree: Path, cwd_rel: str) -> Path:
    relative = Path(cwd_rel)
    cwd = (worktree / relative).resolve()
    if relative.is_absolute() or ".." in relative.parts or not cwd.is_relative_to(worktree):
        raise ValueError(f"verification cwd must be inside the worktree: {cwd_rel!r}")
    return cwd


def _read_tail(stream) -> str:
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - _TAIL_BYTES))
    tail = stream.read(_TAIL_BYTES)
    if size > _TAIL_BYTES:
        # Avoid emitting the suffix of a credential cut off by the byte limit.
        tail = tail.partition(b"\n")[2]
    return redact_secrets(tail.decode("utf-8", errors="replace"))[-_TAIL_CHARS:]


def verification_trust_metadata(isolate_home: bool) -> dict:
    return {
        "trust_mode": "local_host_user_isolated_home" if isolate_home else "local_host_user",
        "home_isolated": bool(isolate_home),
    }


def _run_verify_command(
    argv: list[str], worktree: Path, cwd: Path, timeout_s: int, *, isolate_home: bool = False,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[int, bool, bool, str, str]:
    source = build_child_env()
    source.pop(PROCESS_REGISTRY_ENV, None)
    if isolate_home:
        source.update((key, value) for key, value in os.environ.items() if key.startswith("CONDA_"))
    env = {
        key: value for key, value in source.items()
        if not _CREDENTIAL_KEY.search(key) and redact_secrets(value) == value
    }
    for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        env.setdefault(key, "1")
    env["PWD"] = str(cwd)
    env["GIT_CEILING_DIRECTORIES"] = str(worktree.parent)
    deadline = time.monotonic() + timeout_s
    home_context = tempfile.TemporaryDirectory(prefix="codex_orch_verify_home_") if isolate_home else nullcontext()
    with home_context as home, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        if home is not None:
            env.update(HOME=home, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            for variable, relative in (
                ("XDG_CONFIG_HOME", ".config"), ("XDG_CACHE_HOME", ".cache"), ("XDG_DATA_HOME", ".local/share"),
            ):
                directory = Path(home) / relative
                directory.mkdir(parents=True)
                env[variable] = str(directory)
        if should_cancel is not None and should_cancel():
            return 125, False, True, "", ""
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, shell=False, stdin=subprocess.DEVNULL, stdout=stdout,
            stderr=stderr, start_new_session=True,
        )
        timed_out = cancelled = False
        try:
            # Output goes directly to files, so polling cannot block on a full pipe.
            while True:
                if should_cancel is not None and should_cancel():
                    cancelled = True
                    exit_code = 125
                    break
                exit_code = proc.poll()
                if exit_code is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    exit_code = 124
                    break
                time.sleep(min(0.05, remaining))
        finally:
            if cancelled:
                _terminate_group(proc.pid, 0.2, signal.SIGTERM, reap=proc.poll)
            elif _process_needs_cleanup(proc):
                terminate_process_group(proc.pid, reap=proc.poll)
            proc.wait()
        if exit_code < 0:
            exit_code = 128 - exit_code
        return exit_code, timed_out, cancelled, _read_tail(stdout), _read_tail(stderr)


def run_host_verification(
    repo_root: Path,
    *,
    base_oid: str,
    patches: Sequence[str | Path],
    expected_tree_oid: str | None,
    verify_argv: Sequence[str],
    out_path: Path,
    worktrees_parent: Path,
    lock: threading.Lock | None = None,
    cwd_rel: str = ".",
    timeout_s: int = 120,
    policy_source: str = "cli",
    protected_violations: Sequence[str] = (),
    allowed_violations: Sequence[str] = (),
    test_snapshot_tree: str | None = None,
    isolate_home: bool = False,
    should_cancel: Callable[[], bool] | None = None,
) -> dict:
    started = time.monotonic()
    result = {
        **verification_trust_metadata(isolate_home),
        "ok": False,
        "base_oid": base_oid,
        "test_snapshot_tree": test_snapshot_tree,
        "candidate_tree_oid": expected_tree_oid,
        "reconstructed_tree_oid": None,
        "argv": list(verify_argv),
        "cwd_rel": cwd_rel,
        "policy_source": policy_source,
        "protected_violations": list(protected_violations),
        "allowed_violations": list(allowed_violations),
        "exit_code": 125,
        "timed_out": False,
        "duration_s": 0.0,
        "stdout_tail": "",
        "stderr_tail": "",
    }
    try:
        if protected_violations or allowed_violations:
            result["exit_code"] = 5
            raise ValueError("verification blocked by the repository path policy")
        if not _is_argv(result["argv"]):
            raise ValueError("verification requires a non-empty argv list of strings")
        if timeout_s <= 0:
            raise ValueError("verification timeout must be positive")
        patch_paths = [Path(patch).resolve(strict=True) for patch in patches]
        with _detached_worktree(repo_root, base_oid, worktrees_parent, lock, "verify_pow_") as worktree:
            for patch in patch_paths:
                if patch.stat().st_size:
                    # Stage patch additions so ignored but intentionally tracked files survive.
                    _git(worktree, "apply", "--binary", "--index", str(patch))
            reconstructed = snapshot_worktree_tree(worktree)
            result["reconstructed_tree_oid"] = reconstructed
            if expected_tree_oid is not None and reconstructed != expected_tree_oid:
                raise ValueError(f"verification tree mismatch: expected {expected_tree_oid}, reconstructed {reconstructed}")
            cwd = _verify_cwd(worktree, cwd_rel)
            exit_code, timed_out, cancelled, stdout, stderr = _run_verify_command(
                result["argv"], worktree, cwd, timeout_s, isolate_home=isolate_home, should_cancel=should_cancel,
            )
            result.update(exit_code=exit_code, timed_out=timed_out, stdout_tail=stdout, stderr_tail=stderr)
            if cancelled:
                result["cancelled"] = True
        result["ok"] = result["exit_code"] == 0
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        result["ok"] = False
        if result["exit_code"] == 0:
            result["exit_code"] = 125
        detail = redact_secrets(_error_text(exc))
        result["stderr_tail"] = "\n".join(filter(None, (result["stderr_tail"], detail)))[-_TAIL_CHARS:]
    result["duration_s"] = round(time.monotonic() - started, 3)
    _atomic_write(out_path, (json.dumps(result, indent=2) + "\n").encode("utf-8"))
    return result


def run_non_git_verification(
    target_root: Path,
    *,
    snapshot_digest: str,
    verify_argv: Sequence[str],
    out_path: Path,
    timeout_s: int,
    policy_source: str,
    protected_violations: Sequence[str],
    allowed_violations: Sequence[str],
    isolate_home: bool = False,
    should_cancel: Callable[[], bool] | None = None,
) -> dict:
    started = time.monotonic()
    result = {
        **verification_trust_metadata(isolate_home),
        "ok": False, "non_git": True, "base_oid": None,
        "candidate_tree_oid": snapshot_digest, "reconstructed_tree_oid": snapshot_digest,
        "argv": list(verify_argv), "cwd_rel": ".", "policy_source": policy_source,
        "protected_violations": list(protected_violations), "allowed_violations": list(allowed_violations),
        "exit_code": 125, "timed_out": False, "stdout_tail": "", "stderr_tail": "",
    }
    try:
        if protected_violations or allowed_violations:
            result["exit_code"] = 5
            raise ValueError("verification blocked by the workspace path policy")
        if not _is_argv(result["argv"]) or timeout_s <= 0:
            raise ValueError("verification requires a non-empty argv list and a positive timeout")
        code, timed_out, cancelled, stdout, stderr = _run_verify_command(
            result["argv"], target_root, target_root, timeout_s, isolate_home=isolate_home, should_cancel=should_cancel,
        )
        result.update(ok=code == 0, exit_code=code, timed_out=timed_out, stdout_tail=stdout, stderr_tail=stderr)
        if cancelled:
            result["cancelled"] = True
    except (OSError, ValueError, RuntimeError) as exc:
        result["stderr_tail"] = redact_secrets(_error_text(exc))[-_TAIL_CHARS:]
    result["duration_s"] = round(time.monotonic() - started, 3)
    _atomic_write(out_path, (json.dumps(result, indent=2) + "\n").encode("utf-8"))
    return result


def analyze_test_outcome(exit_code: int, stdout: str, stderr: str, *, allow_skips: bool = False) -> dict:
    output = _ANSI_CSI.sub("", f"{stdout}\n{stderr}")
    collection_error = bool(_COLLECTION_ERROR.search(output))
    collected = None
    skipped = 0
    failed = 0
    errors = 0
    summary_failed = False
    ran = _UNITTEST_COLLECTED.findall(output)
    collected_items = _PYTEST_COLLECTED.findall(output)
    if ran:
        collected = int(ran[-1])
    elif collected_items:
        collected = int(collected_items[-1])
    for status, summary in _UNITTEST_SUMMARY.findall(output):
        counts = {key: int(count) for key, count in re.findall(r"\b([a-z_]+(?: [a-z_]+)*)=(\d+)\b", summary)}
        summary_failed |= status == "FAILED"
        skipped += counts.get("skipped", 0)
        failed += counts.get("failures", 0) + counts.get("unexpected successes", 0)
        errors += counts.get("errors", 0)
        if not collected:
            collection_error |= bool(counts.get("errors", 0))

    for line in output.splitlines():
        line = line.strip(" =")
        if not _PYTEST_SUMMARY.match(line):
            continue
        counts = {kind: int(count) for count, kind in _PYTEST_COUNTS.findall(line)}
        if collected is None:
            collected = sum(counts.values())
        skipped = max(skipped, counts.get("skipped", 0))
        failed = max(failed, counts.get("failed", 0))
        pytest_errors = counts.get("error", 0) + counts.get("errors", 0)
        errors = max(errors, pytest_errors)
        collection_error |= bool(pytest_errors)
    collection_error |= "0" in ran or "0" in collected_items or collected == 0

    reported_failure = failed > 0 or errors > 0 or summary_failed
    red_valid = exit_code != 0 and not collection_error and bool(collected) and reported_failure
    green_valid = (
        exit_code == 0 and not collection_error and bool(collected) and not reported_failure
        and (allow_skips or skipped == 0)
    )
    if exit_code == 0 and reported_failure:
        reason = "test command exited 0 despite reporting failures or errors"
    elif exit_code != 0 and not collection_error and not reported_failure:
        reason = "test command exited non-zero without reporting a test failure"
    elif collection_error:
        reason = "test collection failed or no tests ran"
    elif red_valid:
        reason = "test command reported a test failure"
    elif green_valid:
        reason = "test command passed"
    elif skipped and not allow_skips:
        reason = "test command reported unexpected skips"
    elif exit_code == 0 and collected is None:
        reason = "test command did not report a test count"
    else:
        reason = "test command did not report a test failure"
    return {
        "collected": collected, "skipped": skipped, "collection_error": collection_error,
        "failed": failed, "errors": errors,
        "red_valid": red_valid, "green_valid": green_valid, "reason": reason,
    }


def _overlay_files(directory: Path) -> Iterator[Path]:
    for entry in sorted(directory.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            yield entry
        else:
            yield from _overlay_files(entry)


def _copy_test_overlay(overlay: Path, worktree: Path) -> list[str]:
    if overlay.is_symlink() or not overlay.is_dir():
        raise ValueError("test overlay must be a directory")
    relative_paths = []
    symlinks = []
    for source in _overlay_files(overlay):
        relative = source.relative_to(overlay)
        if any(part.lower() in (".git", "..") for part in relative.parts):
            raise ValueError(f"unsafe test overlay path: {relative}")
        target = worktree / relative
        for parent in target.parents:
            if parent == worktree:
                break
            if parent.is_symlink():
                raise ValueError(f"test overlay path traverses a symlink: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        if source.is_symlink():
            target.unlink(missing_ok=True)
            target.symlink_to(os.readlink(source))
            symlinks.append(target)
        elif source.is_file():
            shutil.copy2(source, target)
        else:
            raise ValueError(f"test overlay entry is not a regular file or symlink: {relative}")
        relative_paths.append(relative.as_posix())
    for link in symlinks:
        resolved = link.resolve()
        if not resolved.is_relative_to(worktree) or any(
            part.lower() == ".git" for part in resolved.relative_to(worktree).parts
        ):
            raise ValueError(
                f"test overlay symlink escapes the worktree or targets Git metadata: {link.relative_to(worktree)}"
            )
    if relative_paths:
        _git(
            worktree, "--literal-pathspecs", "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
            input=b"\0".join(map(os.fsencode, relative_paths)) + b"\0",
        )
    return relative_paths


def create_test_snapshot(
    repo_root: Path,
    base_oid: str,
    *,
    test_overlay_dir: Path | None,
    test_paths: Sequence[str],
    worktrees_parent: Path,
    lock: threading.Lock | None = None,
) -> dict:
    """Pin tests from the base and any explicitly supplied overlay.

    A caller that opts into working-tree tests can pass the selected files as an overlay.
    """
    with _detached_worktree(repo_root, base_oid, worktrees_parent, lock, "verify_tdd_") as worktree:
        overlay_paths = []
        if test_overlay_dir is not None:
            overlay_paths = _copy_test_overlay(test_overlay_dir, worktree)
        if not overlay_paths:
            if not test_paths:
                raise ValueError("test snapshot requires at least one frozen file")
            base_paths = _paths(_git(worktree, "ls-tree", "-r", "--name-only", "-z", "HEAD").stdout)
            for pattern in test_paths:
                if not any(match_repo_glob(path, pattern) for path in base_paths):
                    raise ValueError(f"test path matches no files at the base commit: {pattern!r}")
        tree = snapshot_worktree_tree(worktree)
        commit = _oid(
            worktree, "-c", "user.name=Codex Orchestrator", "-c", "user.email=codex-orchestrator@localhost",
            "commit-tree", tree, "-p", base_oid, "-m", "codex-orchestrator tdd test snapshot",
        )
        protected_globs = set(test_paths)
        protected_exact = set(overlay_paths) | set(_changed_paths(worktree, "HEAD", tree))
    return {
        "base_oid": base_oid,
        "test_snapshot_tree": tree,
        "test_snapshot_commit": commit,
        "protected_test_globs": sorted(protected_globs),
        "protected_test_exact": sorted(protected_exact),
        "protected_test_paths": sorted(protected_globs | protected_exact),
    }
