"""Multiplexed SSH transport and remote task lifecycle operations."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import re
import selectors
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ..env import ensure_private_dir, redact_secrets
from .models import HostConfig, TaskSpec


_SSH_ENV_KEYS = frozenset("""
    PATH HOME USER LOGNAME SHELL TERM TMPDIR TEMP TMP LANG TZ
    SSH_AUTH_SOCK SSH_AGENT_PID KRB5CCNAME
""".split())
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MUX_ERRORS = (
    "ControlSocket", "mux_client", "Broken pipe",
    "Connection closed by", "Connection reset by peer", "kex_exchange_identification",
)
_HOST_KEY_ERROR = re.compile(
    r"REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification failed|"
    r"^Offending [^\r\n]+ key in |WARNING: POSSIBLE DNS SPOOFING DETECTED",
    re.MULTILINE,
)
_MIB = 1024 * 1024
_CHUNK_SIZE = 64 * 1024
DEFAULT_RELAY_MAX_BYTES = 2 * 1024 * 1024 * 1024


def host_key_diagnostic(host: HostConfig, *messages: str | None) -> str | None:
    """Append host-specific guidance to the first OpenSSH host-key error."""
    if host.backend == "ssh_host":
        for message in messages:
            if message and _HOST_KEY_ERROR.search(message):
                return redact_secrets(
                    f"{message}\nSSH host-key verification failed for inventory host {host.id} "
                    f"(ssh_target={host.ssh_target}, ssh_port={host.ssh_port}). "
                    "Verify the instance's host key fingerprint through a trusted channel "
                    "before updating the corresponding known_hosts record."
                )
    return None


class RelayError(RuntimeError):
    def __init__(self, message: str, *, reason: str, retryable: bool) -> None:
        super().__init__(message)
        self.reason = reason
        self.retryable = retryable


def compute_file_sha256(path: Path, limit: int | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        remaining = limit
        while remaining is None or remaining > 0:
            data = handle.read(_CHUNK_SIZE if remaining is None else min(_CHUNK_SIZE, remaining))
            if not data:
                break
            digest.update(data)
            if remaining is not None:
                remaining -= len(data)
    return digest.hexdigest()


_REMOTE_WRITE = """
import errno
import os
import secrets

def optional_fd_operation(operation, *args):
    try:
        operation(*args)
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL):
            raise

def exclusive_writer(path, mode=0o600):
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)

def temporary_writer(directory):
    while True:
        path = os.path.join(directory, ".dispatch-" + secrets.token_hex(8))
        try:
            return exclusive_writer(path), path
        except FileExistsError:
            continue
"""

_RELAY_REMOTE = _REMOTE_WRITE + r"""
import hashlib, json, shutil, stat, sys
from pathlib import Path

CHUNK = 64 * 1024

def sha256(handle, remaining):
    digest = hashlib.sha256()
    while remaining:
        chunk = handle.read(min(CHUNK, remaining))
        if not chunk:
            break
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()

def metadata(path, cap, *, expected=None, prefix=None):
    result = dict(exists=path.exists(), is_file=path.is_file(), size=0, sha256="")
    if result["is_file"]:
        with regular_reader(path) as handle:
            size = os.fstat(handle.fileno()).st_size
            result["size"] = size
            if size <= cap and (expected is None or expected == size):
                result["sha256"] = sha256(handle, size if prefix is None else prefix)
    return result

def regular_reader(path, *, nofollow=False):
    flags = os.O_RDONLY | os.O_NONBLOCK
    if nofollow:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("Expected a regular input file")
    return os.fdopen(fd, "rb")

def copy_exact(source, target, remaining, digest):
    while remaining > 0:
        data = source.read(min(CHUNK, remaining))
        if not data:
            raise ValueError("Incomplete relay upload")
        target.write(data)
        digest.update(data)
        remaining -= len(data)

def receive(handle, remaining, digest):
    copy_exact(sys.stdin.buffer, handle, remaining, digest)
    if sys.stdin.buffer.read(1):
        raise ValueError("Relay upload exceeds expected size")

def finish(handle):
    optional_fd_operation(os.fchmod, handle.fileno(), 0o600)
    handle.flush()
    optional_fd_operation(os.fsync, handle.fileno())

def verify_hash(digest, expected_hash):
    if digest.hexdigest() != expected_hash:
        raise ValueError("Relay upload hash mismatch")

def publish(path, part, write, verify=None):
    if path.is_symlink() or part.is_symlink():
        raise ValueError("Relay destination must not be a symlink")
    part.unlink(missing_ok=True)
    fd = exclusive_writer(part)
    try:
        with os.fdopen(fd, "wb") as handle:
            write(handle)
            finish(handle)
        if verify is not None:
            verify()
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise

def upload(path, offset, size, expected_hash):
    if not 0 <= offset <= size:
        raise ValueError("Invalid relay upload offset")
    part = path.with_name(path.name + ".part")
    if path.is_symlink() or part.is_symlink():
        raise ValueError("Relay destination must not be a symlink")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256()
    if offset == 0:
        publish(path, part, lambda handle: receive(handle, size, digest),
                lambda: verify_hash(digest, expected_hash))
        return

    directory = Path(f"/tmp/codex-dispatch-relay-{os.geteuid()}")
    directory.mkdir(mode=0o700, exist_ok=True)
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(dir_fd).st_uid != os.geteuid():
            raise PermissionError("Relay staging directory is owned by another user")
        os.fchmod(dir_fd, 0o700)
    finally:
        os.close(dir_fd)
    fd, temporary = temporary_writer(directory)
    try:
        with os.fdopen(fd, "wb") as staging, regular_reader(part, nofollow=True) as source:
            copy_exact(source, staging, offset, digest)
            receive(staging, size - offset, digest)
            verify_hash(digest, expected_hash)
        with regular_reader(temporary, nofollow=True) as staging:
            publish(path, part, lambda handle: shutil.copyfileobj(staging, handle, CHUNK))
    finally:
        os.unlink(temporary)

mode, name, *args = sys.argv[1:]
path = Path(name)
if mode == "source":
    print(json.dumps(metadata(path, int(args[0]))))
elif mode == "prefix":
    with regular_reader(path) as handle:
        print(json.dumps({"sha256": sha256(handle, int(args[0]))}))
elif mode == "target":
    size, expected_hash = int(args[0]), args[1]
    target = metadata(path, size, expected=size)
    if target["sha256"] != expected_hash:
        target["part"] = metadata(Path(name + ".part"), size)
    print(json.dumps(target))
elif mode == "download":
    offset, limit = map(int, args)
    with regular_reader(path) as source:
        source.seek(offset)
        while True:
            data = source.read(min(CHUNK, limit - offset + 1))
            if not data:
                break
            offset += len(data)
            if offset > limit:
                sys.exit(42)
            sys.stdout.buffer.write(data)
elif mode == "upload":
    offset, size, expected_hash = int(args[0]), int(args[1]), args[2]
    upload(path, offset, size, expected_hash)
elif mode == "stage":
    target = Path(args[0])
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with regular_reader(path) as source:
        fd, temporary = temporary_writer(target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                shutil.copyfileobj(source, handle, CHUNK)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
"""


@dataclass
class SshResult:
    ok: bool
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    error: str | None = None
    members: list[dict[str, Any]] = field(default_factory=list)
    unsupported: bool = False


def build_ssh_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    return {
        key: value for key, value in source.items()
        if key in _SSH_ENV_KEYS or key.startswith(("XDG_", "LC_"))
    }


class ControlSocketManager:
    def __init__(self, socket_dir: Path | None = None):
        directory = Path(socket_dir) if socket_dir is not None else Path(f"/tmp/co-ssh-{os.geteuid()}")
        self.sock_dir = directory.absolute()
        self.control_path()
        try:
            ensure_private_dir(self.sock_dir)
        except OSError as exc:
            raise type(exc)(redact_secrets(str(exc))) from None

    def control_path(self) -> str:
        # OpenSSH expands percent tokens within ControlPath itself.
        if "%" in os.fspath(self.sock_dir):
            raise ValueError("The SSH control socket directory must not contain percent signs.")
        if len(os.fsencode(self.sock_dir / ("0" * 40))) >= 104:
            raise ValueError("The expanded SSH control socket path must be shorter than 104 bytes.")
        return f"{self.sock_dir}/%C"

    def build_ssh_argv(
        self, host: HostConfig, *, control_persist: str = "10m", extra_args: Sequence[str] = (),
    ) -> list[str]:
        argv = [
            "ssh", "-p", str(host.ssh_port), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            "-o", "ControlMaster=auto", "-o", f"ControlPersist={control_persist}",
            "-o", f"ControlPath={self.control_path()}",
        ]
        for option in host.ssh_options:
            argv.extend(("-o", option))
        return [*argv, *extra_args, "--", host.ssh_target]


def _decode(output: bytes | str | None) -> str:
    return output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output or ""


def _read_capture(capture: io.BufferedIOBase) -> bytes:
    capture.seek(0)
    return capture.read()


def _result(
    started: float, code: int, stdout: bytes | str | None = None, stderr: bytes | str | None = None,
    *, error: str | None = None, timed_out: bool = False,
) -> SshResult:
    diagnostic = redact_secrets(_decode(stderr))
    if code and error is None:
        error = diagnostic.strip() or f"SSH exited with status {code}."
    return SshResult(
        code == 0, code, _decode(stdout), diagnostic, time.monotonic() - started,
        timed_out=timed_out, error=redact_secrets(error) if error else None,
    )


def _timeout_result(started: float, exc: subprocess.TimeoutExpired) -> SshResult:
    return _result(
        started, 124, exc.output, exc.stderr,
        timed_out=True, error=f"SSH operation timed out after {exc.timeout:g} seconds.",
    )


def _exports(env: Mapping[str, str]) -> str:
    exports = []
    for name, value in env.items():
        if not _ENV_NAME.fullmatch(name):
            raise ValueError("Remote environment variable names must be shell identifiers.")
        exports.append(f"export {name}={shlex.quote(value)}\n")
    return "".join(exports)


def _python_command(script: str, *args: str) -> str:
    return shlex.join(("python3", "-c", script, *args))


_DONE_FUNCTION = """write_done() {
    finished_at=$(command -p date +%s) || return 1
    duration_s=$((finished_at - started_at))
    if [ "$2" = true ] || [ "$duration_s" -lt 0 ]; then
        duration_s=0
    fi
    printf '{"exit_code":%s,"started_at":%s,"finished_at":%s,"duration_s":%s,"pid":%s,"pgid":%s,"gpu_ids":%s,"skipped_existing":%s%s}\\n' \\
        "$1" "$started_at" "$finished_at" "$duration_s" "$$" "$$" "$gpu_ids_json" "$2" "$submission_field" \\
        > "$ATTEMPT_DIR/done.json.tmp" &&
        command -p mv -f "$ATTEMPT_DIR/done.json.tmp" "$ATTEMPT_DIR/done.json"
}
"""

_SUBMISSION_RECORDS = """
import fcntl
import json
import os
import sys

def lock_submission(attempt_dir):
    fd = os.open(os.path.join(attempt_dir, ".launch.lock"),
                 os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd

def submission_record(attempt_dir, submission_key):
    for name in ("done.json", "launch.json"):
        try:
            with open(os.path.join(attempt_dir, name), encoding="utf-8") as handle:
                record = json.load(handle)
        except FileNotFoundError:
            continue
        if not isinstance(record, dict) or record.get("submission_key") != submission_key:
            continue
        pgid = record.get("pgid")
        if type(pgid) is int and pgid > 1:
            return pgid, record if name == "done.json" else None
    return None, None
"""

_LOOKUP_SUBMISSION = _SUBMISSION_RECORDS + """
attempt_dir, submission_key = sys.argv[1:]
pgid, done_payload = None, None
if os.path.isdir(attempt_dir):
    lock = lock_submission(attempt_dir)
    pgid, done_payload = submission_record(attempt_dir, submission_key)
    if pgid is not None and done_payload is None:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            pgid, done_payload = submission_record(attempt_dir, submission_key)
            if done_payload is None:
                pgid = None
        except PermissionError:
            pass
print(json.dumps(dict(ok=True, found=pgid is not None, pgid=pgid, done_payload=done_payload)))
"""

_LAUNCH = _REMOTE_WRITE + _SUBMISSION_RECORDS + """
import base64
import shutil
import subprocess
import sys

out_dir, attempt_dir, submission_key = sys.argv[1:]
os.makedirs(out_dir, exist_ok=True)
os.makedirs(attempt_dir, exist_ok=True)
if submission_key:
    lock = lock_submission(attempt_dir)
    pgid, _ = submission_record(attempt_dir, submission_key)
    if pgid is not None:
        print(pgid)
        sys.exit(0)
for name, mode in (("env.sh", 0o600), ("run.sh", 0o700)):
    content = base64.b64decode(sys.stdin.buffer.readline().rstrip(b"\\n"), validate=True)
    fd, temporary = temporary_writer(attempt_dir)
    try:
        with os.fdopen(fd, "wb") as script:
            optional_fd_operation(os.fchmod, script.fileno(), mode)
            script.write(content)
        os.replace(temporary, os.path.join(attempt_dir, name))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
shell_bin = shutil.which("bash") or "/bin/sh"
command = [shell_bin, os.path.join(attempt_dir, "run.sh")]
if submission_key:
    # The detached process cannot run the task before its handle is published.
    gate = "import os, sys; sys.stdin.buffer.read(1) == b'1' and os.execv(sys.argv[1], sys.argv[1:])"
    command = [sys.executable, "-c", gate, *command]
process = subprocess.Popen(
    command, stdin=subprocess.PIPE if submission_key else subprocess.DEVNULL,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    shell=False, start_new_session=True,
)
if submission_key:
    with process.stdin:
        fd, temporary = temporary_writer(attempt_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(dict(submission_key=submission_key, pgid=process.pid), handle, separators=(",", ":"))
                handle.flush()
                optional_fd_operation(os.fsync, handle.fileno())
            os.replace(temporary, os.path.join(attempt_dir, "launch.json"))
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        process.stdin.write(b"1")
print(process.pid)
"""

_LAUNCH_FALLBACK = """
set -e
command -v setsid >/dev/null
command -v nohup >/dev/null
umask 077
mkdir -p -- "$out_dir" "$attempt_dir"
if [ -n "$submission_key_json" ]; then
    launch_lock="$attempt_dir/.launching"
    mkdir -- "$launch_lock"
    trap 'rmdir -- "$launch_lock"' EXIT
    for record in "$attempt_dir/done.json" "$attempt_dir/launch.json"; do
        if [ -f "$record" ] &&
           { grep -Fq -- '"submission_key":'"$submission_key_json"'}' "$record" ||
             grep -Fq -- '"submission_key":'"$submission_key_json"',' "$record"; }; then
            pgid=$(sed -n 's/.*"pgid":\\([0-9][0-9]*\\)[,}].*/\\1/p' "$record")
            if [ -n "$pgid" ] && [ "$pgid" -gt 1 ]; then
                printf '%s\\n' "$pgid"
                exit 0
            fi
        fi
    done
fi
IFS= read -r env_data
IFS= read -r run_data
write_script() {
    temporary=$(mktemp "$attempt_dir/.script.XXXXXXXX")
    if { printf '%s' "$1" | base64 -d > "$temporary" 2>/dev/null; } ||
       { printf '%s' "$1" | base64 -D > "$temporary"; }; then
        chmod "$2" "$temporary" && mv -f "$temporary" "$attempt_dir/$3" && return 0
    fi
    rm -f "$temporary"
    return 1
}
write_script "$env_data" 600 env.sh
write_script "$run_data" 700 run.sh
shell_bin=$(command -v bash 2>/dev/null || printf '/bin/sh')
if [ -n "$submission_key_json" ]; then
    nohup setsid "$shell_bin" -c '
        remaining=30
        while [ "$remaining" -gt 0 ]; do
            if grep -Fqx -- "{\\"submission_key\\":$2,\\"pgid\\":$$}" "$1/launch.json" 2>/dev/null; then
                exec "$3" "$1/run.sh"
            fi
            sleep 1
            remaining=$((remaining - 1))
        done
    ' dispatch-launch "$attempt_dir" "$submission_key_json" "$shell_bin" </dev/null >/dev/null 2>&1 &
    pgid=$!
    temporary=$(mktemp "$attempt_dir/.launch.XXXXXXXX")
    printf '{"submission_key":%s,"pgid":%s}\\n' "$submission_key_json" "$pgid" > "$temporary"
    mv -f -- "$temporary" "$attempt_dir/launch.json"
    printf '%s\\n' "$pgid"
    exit 0
fi
nohup setsid "$shell_bin" "$attempt_dir/run.sh" </dev/null >/dev/null 2>&1 &
printf '%s\\n' "$!"
"""

_KILL_GROUP = """
import os
import signal
import sys
import time

pgid = int(sys.argv[1])
deadline = time.monotonic() + float(sys.argv[2])
try:
    os.killpg(pgid, signal.SIGTERM)
    while True:
        os.killpg(pgid, 0)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            os.killpg(pgid, signal.SIGKILL)
            break
        time.sleep(min(0.5, remaining))
except ProcessLookupError:
    pass
"""

# Use the same rules for both output copy operations. Match relative paths and basenames.
_REMOTE_COPY = _REMOTE_WRITE + """
import fnmatch
import json
import os
import shutil
import stat
import sys
import tarfile

mode, source, target, rules_json = sys.argv[1:]
rules = json.loads(rules_json)
source = os.path.realpath(source)

def excluded(name):
    if name.startswith("./"):
        name = name[2:]
    return any(fnmatch.fnmatchcase(value, rule)
               for rule in rules for value in (name, os.path.basename(name)))

class BoundedOutput:
    def __init__(self, limit):
        self.remaining = limit

    def write(self, data):
        if len(data) > self.remaining:
            raise ValueError("Tar stream exceeds the byte limit.")
        self.remaining -= len(data)
        return sys.stdout.buffer.write(data)

if not os.path.isdir(source):
    raise ValueError("Remote output directory does not exist.")
if mode == "pull":
    def archive_filter(member):
        if member.name != "." and excluded(member.name):
            return None
        if not (member.isdir() or member.isfile()):
            raise ValueError("Remote output contains an unsupported tar member type.")
        return member

    with tarfile.open(fileobj=BoundedOutput(int(target)), mode="w|", dereference=False) as archive:
        archive.add(source, arcname=".", filter=archive_filter)
else:
    target = os.path.abspath(target)
    resolved_target = os.path.realpath(target)
    if os.path.commonpath((source, resolved_target)) in (source, resolved_target):
        raise ValueError("Remote output and mirror directories overlap.")
    if os.path.islink(target):
        raise ValueError("Remote mirror directory must not be a symlink.")
    os.makedirs(target, exist_ok=True)
    for directory, dirs, files in os.walk(source):
        relative = os.path.relpath(directory, source)
        destination = os.path.join(target, relative)
        dirs[:] = sorted(name for name in dirs if not excluded(os.path.join(relative, name)))
        for name in dirs:
            src = os.path.join(directory, name)
            dst = os.path.join(destination, name)
            if os.path.islink(src) or os.path.islink(dst):
                raise ValueError("Remote mirror encountered a symlink directory.")
            os.makedirs(dst, exist_ok=True)
        for name in sorted(files):
            if excluded(os.path.join(relative, name)):
                continue
            src = os.path.join(directory, name)
            dst = os.path.join(destination, name)
            if not stat.S_ISREG(os.lstat(src).st_mode) or (
                os.path.lexists(dst) and not stat.S_ISREG(os.lstat(dst).st_mode)
            ):
                raise ValueError("Remote mirror encountered an unsupported file type.")
            # Replace the directory entry rather than writing through existing hard links.
            fd, temporary = temporary_writer(destination)
            try:
                with os.fdopen(fd, "wb") as handle, open(src, "rb") as original:
                    shutil.copyfileobj(original, handle)
                shutil.copystat(src, temporary)
                os.replace(temporary, dst)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
"""


def _extract_tar(archive_file: io.BufferedIOBase, dest_dir: Path, limit: int) -> list[Path]:
    root = dest_dir.resolve()
    with tarfile.open(fileobj=archive_file, mode="r:") as archive:
        entries = {}
        total_size = 0
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not (member.isdir() or member.isfile()):
                raise ValueError("Unsafe tar member path or type.")
            target = root.joinpath(*path.parts)
            if not target.resolve().is_relative_to(root) or any(
                part.is_symlink() for part in (target, *target.parents) if part.is_relative_to(root)
            ):
                raise ValueError("Tar member resolves through an unsafe destination path.")
            if member.isfile():
                if target == root or member.size < 0:
                    raise ValueError("Invalid tar file member.")
                total_size += member.size
                if total_size > limit:
                    raise ValueError("Extracted files exceed the byte limit.")
            if target in entries and not (member.isdir() and entries[target].isdir()):
                raise ValueError("Duplicate tar member path.")
            entries[target] = member

        for target, member in entries.items():
            if any(parent in entries and not entries[parent].isdir() for parent in target.parents):
                raise ValueError("A tar member would be extracted below a file.")
            if target.exists() and (
                (member.isdir() and not target.is_dir())
                or (member.isfile() and not target.is_file())
            ):
                raise ValueError("A tar member conflicts with a destination entry.")

        root.mkdir(parents=True, exist_ok=True)
        for target, member in entries.items():
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
                try:
                    with archive.extractfile(member) as source:
                        shutil.copyfileobj(source, temporary, length=_CHUNK_SIZE)
                    temporary.close()
                    os.replace(temporary.name, target)
                finally:
                    Path(temporary.name).unlink(missing_ok=True)

    return sorted(target for target, member in entries.items() if member.isfile())


def _byte_limit(max_mb: int) -> int:
    if type(max_mb) is not int or max_mb < 0:
        raise ValueError("The tar size limit must be a nonnegative integer in MiB.")
    return max_mb * _MIB


def safe_extract_tar_bytes(data: bytes, dest_dir: Path, max_mb: int = 1024) -> None:
    """Extract an uncompressed tar after validating its paths, types, and byte budget."""
    limit = _byte_limit(max_mb)
    if len(data) > limit:
        raise ValueError("Tar stream exceeds the byte limit.")
    _extract_tar(io.BytesIO(data), dest_dir, limit)


class SshTransport:
    def __init__(
        self, *, socket_dir: Path | None = None, control_persist: str = "10m",
        runner: Callable | None = None,
    ):
        self._sockets = ControlSocketManager(socket_dir)
        self._control_persist = control_persist
        self._runner = subprocess.run if runner is None else runner
        self._lock = threading.Lock()
        self._semaphores: dict[str, threading.Semaphore] = {}

    def _slot(self, host: HostConfig) -> threading.Semaphore:
        with self._lock:
            if host.id not in self._semaphores:
                self._semaphores[host.id] = threading.Semaphore(host.max_ssh_concurrency)
            return self._semaphores[host.id]

    def _argv(self, host: HostConfig, *extra_args: str) -> list[str]:
        return self._sockets.build_ssh_argv(
            host, control_persist=self._control_persist, extra_args=extra_args,
        )

    def _close_host(self, host: HostConfig) -> None:
        try:
            self._runner(
                self._argv(host, "-O", "exit"), shell=False, capture_output=True,
                timeout=5.0, env=build_ssh_env(),
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    def run_remote(
        self, host: HostConfig, command: str, *, stdin_data: bytes | None = None,
        timeout_s: float = 30.0, retry_mux: bool = True,
    ) -> SshResult:
        with self._slot(host):
            started = time.monotonic()
            argv = [*self._argv(host), command]
            options = dict(shell=False, capture_output=True, timeout=timeout_s, env=build_ssh_env())
            if stdin_data is None:
                options["stdin"] = subprocess.DEVNULL
            else:
                options["input"] = stdin_data

            try:
                result = self._runner(argv, **options)
                if retry_mux and result.returncode == 255 and any(
                    error in _decode(result.stderr) for error in _MUX_ERRORS
                ):
                    self._close_host(host)
                    result = self._runner(argv, **options)
            except subprocess.TimeoutExpired as exc:
                return _timeout_result(started, exc)
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                return _result(started, 1, error=str(exc))
            return _result(started, result.returncode, result.stdout, result.stderr)

    def _relay_rpc(self, host, mode, path, *args, timeout_s, reason):
        try:
            result = self.run_remote(
                host, _python_command(_RELAY_REMOTE, mode, path, *map(str, args)),
                timeout_s=timeout_s,
            )
            if result.ok:
                response = json.loads(result.stdout)
                if isinstance(response, dict):
                    return response
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise RelayError(f"Relay {mode} request failed.", reason=reason, retryable=True) from exc
        raise RelayError(f"Relay {mode} request failed.", reason=reason, retryable=True)

    def _relay_stream(self, host, command, *, timeout_s, **streams):
        with self._slot(host):
            return self._runner(
                [*self._argv(host), command], shell=False, stderr=subprocess.PIPE,
                timeout=timeout_s, env=build_ssh_env(), **streams,
            )

    def relay_file(
        self, src_host: HostConfig, src_path: str, dst_host: HostConfig, dst_path: str, *,
        local_cache_path: Path, max_bytes: int | None = None, timeout_s: float = 300.0,
    ) -> dict[str, Any]:
        limit = DEFAULT_RELAY_MAX_BYTES if max_bytes is None else max_bytes
        started = time.monotonic()
        size, digest = self._relay_source(src_host, src_path, limit, timeout_s)
        upload_error = "relay_upload_failed"
        target = self._relay_rpc(
            dst_host, "target", dst_path, size, digest,
            timeout_s=self._remaining(started, timeout_s), reason=upload_error,
        )
        receipt = {"ok": True, "size": size, "sha256": digest, "downloaded_bytes": 0, "uploaded_bytes": 0}
        if target.get("size") == size and target.get("sha256") == digest:
            return {**receipt, "cache_hit": True}

        receipt["downloaded_bytes"] = self._cache_relay(
            src_host, src_path, local_cache_path, size, digest, limit, started, timeout_s,
        )
        offset = self._upload_relay(dst_host, dst_path, local_cache_path, size, digest, target, started, timeout_s)
        return {**receipt, "cache_hit": False, "uploaded_bytes": size - offset}

    def _relay_source(self, host, src_path, limit, timeout_s):
        source_error = "relay_source_unreachable"
        size_error = "relay_exceeds_max_bytes"
        source = self._relay_rpc(
            host, "source", src_path, limit,
            timeout_s=timeout_s, reason=source_error,
        )
        if source.get("exists") is False or source.get("is_file") is False:
            raise RelayError("Relay source is missing or is not a regular file.",
                             reason="relay_missing_source", retryable=False)
        size, digest = source.get("size"), source.get("sha256")
        if type(size) is not int or size < 0:
            raise RelayError("Relay source returned an invalid size.", reason=source_error, retryable=True)
        if size > limit:
            raise RelayError("Relay source exceeds the byte limit.", reason=size_error, retryable=False)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RelayError("Relay source returned an invalid hash.", reason=source_error, retryable=True)
        return size, digest

    def _cache_relay(self, host, src_path, local_cache_path, size, digest, limit, started, timeout_s):
        try:
            ensure_private_dir(local_cache_path.parent)
            if (local_cache_path.is_symlink() or not local_cache_path.is_file()
                    or local_cache_path.stat().st_size != size
                    or compute_file_sha256(local_cache_path) != digest):
                return self._download_relay(
                    host, src_path, local_cache_path, size, digest, limit, started, timeout_s,
                )
        except OSError as exc:
            raise RelayError("Could not stage the relay locally.",
                             reason="relay_local_staging_failed", retryable=True) from exc

        return 0

    def download_relay_file(self, host, src_path, local_cache_path, max_bytes, *, timeout_s=300.0):
        limit = DEFAULT_RELAY_MAX_BYTES if max_bytes is None else max_bytes
        started = time.monotonic()
        size, digest = self._relay_source(host, src_path, limit, timeout_s)
        self._cache_relay(host, src_path, local_cache_path, size, digest, limit, started, timeout_s)

    def upload_relay_file(self, host, dst_path, local_cache_path, *, timeout_s=300.0):
        started = time.monotonic()
        size = local_cache_path.stat().st_size
        digest = compute_file_sha256(local_cache_path)
        target = self._relay_rpc(
            host, "target", dst_path, size, digest,
            timeout_s=self._remaining(started, timeout_s), reason="relay_upload_failed",
        )
        if target.get("size") != size or target.get("sha256") != digest:
            self._upload_relay(host, dst_path, local_cache_path, size, digest, target, started, timeout_s)

    def _upload_relay(self, host, dst_path, local_cache_path, size, digest, target, started, timeout_s):
        upload_error = "relay_upload_failed"
        part = target.get("part", {})
        offset = part.get("size", 0)
        try:
            if not (0 < offset <= size and part.get("sha256") == compute_file_sha256(local_cache_path, offset)):
                offset = 0
            with local_cache_path.open("rb") as handle:
                handle.seek(offset)
                sent = self._relay_stream(
                    host, _python_command(_RELAY_REMOTE, "upload", dst_path,
                                              str(offset), str(size), digest),
                    stdin=handle, stdout=subprocess.DEVNULL, timeout_s=self._remaining(started, timeout_s),
                )
            if sent.returncode:
                raise RelayError("Relay upload or target verification failed.", reason=upload_error, retryable=True)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise RelayError("Relay upload failed.", reason=upload_error, retryable=True) from exc
        return offset

    def _download_relay(self, host, src_path, cache, size, digest, limit, started, timeout_s) -> int:
        partial = cache.with_name(cache.name + ".part")
        offset = 0
        if not partial.is_symlink() and partial.is_file():
            length = partial.stat().st_size
            if length == size and compute_file_sha256(partial) == digest:
                os.chmod(partial, 0o600)
                os.replace(partial, cache)
                return 0
            if 0 < length < size:
                prefix = self._relay_rpc(
                    host, "prefix", src_path, length, timeout_s=self._remaining(started, timeout_s),
                    reason="relay_source_unreachable",
                )
                if prefix.get("sha256") == compute_file_sha256(partial, length):
                    offset = length
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(fd, 0o600)
            handle.truncate(offset)
            handle.seek(offset)
            try:
                received = self._relay_stream(
                    host, _python_command(_RELAY_REMOTE, "download", src_path, str(offset), str(limit)),
                    stdin=subprocess.DEVNULL, stdout=handle, timeout_s=self._remaining(started, timeout_s),
                )
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                raise RelayError("Relay download failed.", reason="relay_source_unreachable", retryable=True) from exc
        length = partial.stat().st_size
        if received.returncode == 42 or length > limit:
            partial.unlink()
            raise RelayError("Relay download exceeds the byte limit.",
                             reason="relay_exceeds_max_bytes", retryable=False)
        if received.returncode:
            raise RelayError("Relay download failed.", reason="relay_source_unreachable", retryable=True)
        if length != size or compute_file_sha256(partial) != digest:
            partial.unlink()
            raise RelayError("Relay download hash mismatch.", reason="relay_hash_mismatch", retryable=True)
        os.replace(partial, cache)
        return length - offset

    def stage_local_input(
        self, host: HostConfig, src_path: str, dst_path: str, *, timeout_s: float = 30.0,
    ) -> bool:
        return self.run_remote(
            host, _python_command(_RELAY_REMOTE, "stage", src_path, dst_path),
            timeout_s=timeout_s, retry_mux=False,
        ).ok

    def close_host(self, host: HostConfig) -> None:
        with self._slot(host):
            self._close_host(host)

    def close_all(self, hosts: Iterable[HostConfig]) -> None:
        for host in hosts:
            self.close_host(host)

    def build_remote_wrapper(
        self, *, host: HostConfig, task: TaskSpec, run_id: str, out_dir: str,
        attempt_dir: str, gpu_ids: Sequence[int], rendered_cmd: str, submission_key: str | None = None,
    ) -> tuple[str, str]:
        task_env = {**host.env, **task.env}
        env_sh = _exports(task_env)
        gpu_list = ",".join(str(gpu) for gpu in gpu_ids)
        dispatch_env = {
            "DISPATCH_RUN_ID": run_id, "DISPATCH_TASK_ID": task.id,
            "DISPATCH_OUT_DIR": out_dir, "DISPATCH_ATTEMPT_DIR": attempt_dir,
            "DISPATCH_HOST_ID": host.id,
        }
        if "PYTHONUNBUFFERED" not in task_env:
            dispatch_env["PYTHONUNBUFFERED"] = "1"
        if host.accelerator in ("nvidia", "ppu"):
            dispatch_env["CUDA_VISIBLE_DEVICES"] = gpu_list
        if host.accelerator == "ppu":
            dispatch_env["PPU_VISIBLE_DEVICES"] = gpu_list

        env_file = shlex.quote(attempt_dir + "/env.sh")
        submission_field = "" if submission_key is None else ',"submission_key":' + json.dumps(submission_key)
        run_sh = (
            "#!/usr/bin/env bash\nset -u\n"
            f"if [ -f {env_file} ]; then\n    . {env_file} || exit \"$?\"\nfi\n"
            f"OUT_DIR={shlex.quote(out_dir)}\n"
            f"ATTEMPT_DIR={shlex.quote(attempt_dir)}\n"
            f"gpu_ids_json={shlex.quote(json.dumps(list(gpu_ids)))}\n"
            f"submission_field={shlex.quote(submission_field)}\n"
            'started_at=$(command -p date +%s) || exit 1\n'
            + _exports(dispatch_env)
            + _DONE_FUNCTION
        )
        if task.done_markers:
            checks = " && ".join(f'[ -f "$OUT_DIR"/{shlex.quote(marker)} ]' for marker in task.done_markers)
            run_sh += f'if {checks}; then\n    write_done 0 true\n    exit "$?"\nfi\n'

        run_sh += """trap 'rc=$?; trap - EXIT; write_done "$rc" false; exit "$rc"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
(
set +u
"""
        if host.setup_cmd:
            run_sh += f"set -e\n{host.setup_cmd}\n"
        allow_errors = (
            bool(getattr(task, "allow_shell_errors", False))
            or str(task.env.get("DISPATCH_ALLOW_SHELL_ERRORS", "")).strip().lower() in ("1", "true", "yes")
        )
        run_sh += "set +e\n" if allow_errors else "set -e\n"
        run_sh += f':\n{rendered_cmd}\n) > "$ATTEMPT_DIR/task.log" 2>&1\n'
        return env_sh, run_sh

    def launch_detached(
        self, host: HostConfig, *, task: TaskSpec, run_id: str, out_dir: str,
        attempt_dir: str, gpu_ids: Sequence[int], rendered_cmd: str, timeout_s: float = 30.0,
        submission_key: str | None = None,
    ) -> tuple[bool, int | None, str | None]:
        try:
            env_sh, run_sh = self.build_remote_wrapper(
                host=host, task=task, run_id=run_id, out_dir=out_dir,
                attempt_dir=attempt_dir, gpu_ids=gpu_ids, rendered_cmd=rendered_cmd,
                submission_key=submission_key,
            )
        except ValueError as exc:
            return False, None, redact_secrets(str(exc))
        payload = b"".join(base64.b64encode(script.encode("utf-8")) + b"\n" for script in (env_sh, run_sh))
        command = (
            "if command -v python3 >/dev/null 2>&1; then\n"
            f"    {_python_command(_LAUNCH, out_dir, attempt_dir, submission_key or '')}\n"
            "else\n"
            f"out_dir={shlex.quote(out_dir)}\nattempt_dir={shlex.quote(attempt_dir)}\n"
            f"submission_key_json={shlex.quote(json.dumps(submission_key) if submission_key else '')}\n"
            f"{_LAUNCH_FALLBACK}\nfi"
        )
        # Reissuing a launch after a connection failure can spawn a duplicate task.
        result = self.run_remote(host, command, stdin_data=payload, timeout_s=timeout_s, retry_mux=False)
        if not result.ok:
            return False, None, redact_secrets(result.error or result.stderr or "SSH launch failed.")
        try:
            pgid = int(result.stdout.strip())
            if pgid > 1:
                return True, pgid, None
        except ValueError:
            pass
        return False, None, "The remote launcher did not return a valid process group ID."

    def lookup_submission(
        self, host: HostConfig, *, attempt_dir: str, submission_key: str, timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        result = self.run_remote(
            host, _python_command(_LOOKUP_SUBMISSION, attempt_dir, submission_key),
            timeout_s=timeout_s,
        )
        if not result.ok:
            error = redact_secrets(result.error or result.stderr or "SSH lookup failed.")
            return {"ok": False, "error": error, **({"unsupported": True} if result.exit_code == 127 else {})}
        try:
            reply = json.loads(result.stdout)
            if isinstance(reply, dict) and reply.get("ok") is True and type(reply.get("found")) is bool:
                return reply
        except ValueError:
            pass
        return {"ok": False, "error": "The remote submission lookup returned an invalid response."}

    def kill_pgid(
        self, host: HostConfig, pgid: int, *, grace_s: float = 5.0, timeout_s: float = 20.0,
    ) -> SshResult:
        if not isinstance(pgid, int) or pgid <= 1:
            raise ValueError("The process group ID must be an integer greater than one.")
        if not math.isfinite(grace_s) or grace_s < 0:
            raise ValueError("The termination grace period must be finite and nonnegative.")
        return self.run_remote(
            host, _python_command(_KILL_GROUP, str(pgid), str(grace_s)), timeout_s=timeout_s,
            retry_mux=False,
        )

    def run_preflight(self, host: HostConfig, rendered_cmd: str, *, timeout_s: float = 120.0) -> SshResult:
        started = time.monotonic()
        try:
            command = _exports(host.env)
        except ValueError as exc:
            return _result(started, 1, error=str(exc))
        if host.setup_cmd:
            command += f"set +u\nset -e\n{host.setup_cmd}\nset +e\n"
        return self.run_remote(
            host, 'shell_bin=$(command -v bash 2>/dev/null || printf /bin/sh); exec "$shell_bin" -s',
            stdin_data=(command + rendered_cmd + "\n").encode("utf-8"),
            timeout_s=timeout_s,
        )

    def sync_directory_tar(
        self, host: HostConfig, *, local_dir: Path, remote_dir: str,
        excludes: Sequence[str] = (), timeout_s: float = 300.0,
    ) -> SshResult:
        target = shlex.quote(remote_dir)
        remote_command = f"mkdir -p -- {target} && tar -xf - -C {target}"
        env = build_ssh_env()
        tar_env = {**env, "COPYFILE_DISABLE": "1"}
        with self._slot(host), ExitStack() as captures:
            tar_errors = captures.enter_context(tempfile.TemporaryFile())
            ssh_output = captures.enter_context(tempfile.TemporaryFile())
            ssh_errors = captures.enter_context(tempfile.TemporaryFile())
            started = time.monotonic()
            try:
                tar_options = []
                support = subprocess.run(
                    ["tar", "--no-xattrs", "-cf", os.devnull, "-T", os.devnull],
                    shell=False, capture_output=True, timeout=timeout_s, env=tar_env,
                )
                if support.returncode == 0:
                    tar_options.append("--no-xattrs")
                tar_argv = [
                    "tar", *tar_options, *(f"--exclude={pattern}" for pattern in excludes),
                    "-cf", "-", "-C", os.fspath(local_dir), ".",
                ]
                with subprocess.Popen(
                    tar_argv, shell=False, stdout=subprocess.PIPE, stderr=tar_errors, env=tar_env,
                ) as tar:
                    try:
                        with subprocess.Popen(
                            [*self._argv(host), remote_command], shell=False, stdin=tar.stdout,
                            stdout=ssh_output, stderr=ssh_errors, env=env,
                        ) as ssh:
                            tar.stdout.close()
                            try:
                                ssh.wait(timeout=self._remaining(started, timeout_s))
                            finally:
                                if ssh.poll() is None:
                                    ssh.kill()
                        tar.wait(timeout=self._remaining(started, timeout_s))
                    finally:
                        if tar.poll() is None:
                            tar.kill()
                stdout, ssh_stderr, tar_stderr = map(_read_capture, (ssh_output, ssh_errors, tar_errors))
                return _result(started, ssh.returncode or tar.returncode, stdout, ssh_stderr + tar_stderr)
            except subprocess.TimeoutExpired:
                return _timeout_result(started, subprocess.TimeoutExpired(
                    "tar over ssh", timeout_s, _read_capture(ssh_output),
                    _read_capture(ssh_errors) + _read_capture(tar_errors),
                ))
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                return _result(started, 1, error=str(exc))

    @staticmethod
    def _remaining(started: float, timeout_s: float) -> float:
        return max(0.0, timeout_s - (time.monotonic() - started))

    def mirror_remote_outputs(
        self, host: HostConfig, *, out_dir: str, mirror_dir: str,
        excludes: Sequence[str] = (), timeout_s: float = 120.0,
    ) -> SshResult:
        command = _python_command(_REMOTE_COPY, "mirror", out_dir, mirror_dir, json.dumps(list(excludes)))
        return self.run_remote(host, command, timeout_s=timeout_s, retry_mux=False)

    def pull_outputs_tar(
        self, host: HostConfig, *, remote_out_dir: str, local_dest_dir: Path,
        excludes: Sequence[str] = (), max_mb: int = 1024, timeout_s: float = 180.0,
    ) -> SshResult:
        limit = _byte_limit(max_mb)
        command = _python_command(_REMOTE_COPY, "pull", remote_out_dir, str(limit), json.dumps(list(excludes)))
        started = time.monotonic()
        with tempfile.TemporaryFile() as archive, tempfile.TemporaryFile() as errors:
            try:
                with self._slot(host), selectors.DefaultSelector() as ready, subprocess.Popen(
                    [*self._argv(host), command], shell=False, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=errors, env=build_ssh_env(),
                ) as ssh:
                    try:
                        ready.register(ssh.stdout, selectors.EVENT_READ)
                        remaining = limit
                        while True:
                            wait_s = self._remaining(started, timeout_s)
                            if not wait_s or not ready.select(wait_s):
                                raise subprocess.TimeoutExpired("ssh", timeout_s)
                            data = os.read(ssh.stdout.fileno(), min(_CHUNK_SIZE, remaining + 1))
                            if not data:
                                break
                            if len(data) > remaining:
                                raise ValueError("Tar stream exceeds the byte limit.")
                            archive.write(data)
                            remaining -= len(data)
                        code = ssh.wait(timeout=self._remaining(started, timeout_s))
                    finally:
                        if ssh.poll() is None:
                            ssh.kill()
                stderr = _read_capture(errors)
                result = _result(started, code, stderr=stderr)
                if result.ok:
                    archive.seek(0)
                    root = local_dest_dir.resolve()
                    result.members = [
                        {"relative_path": path.relative_to(root).as_posix(), "size_bytes": path.stat().st_size,
                         "sha256": compute_file_sha256(path)}
                        for path in _extract_tar(archive, root, limit)
                    ]
                    result.members.sort(key=lambda item: item["relative_path"])
                return result
            except subprocess.TimeoutExpired:
                return _timeout_result(
                    started, subprocess.TimeoutExpired("ssh", timeout_s, stderr=_read_capture(errors)),
                )
            except (OSError, subprocess.SubprocessError, tarfile.TarError, ValueError, RuntimeError) as exc:
                return _result(started, 1, error=str(exc))
