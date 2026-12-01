from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from collections.abc import Iterable
from contextlib import ExitStack, suppress
from pathlib import Path

from . import process_identity
from .env import build_child_env

PROCESS_REGISTRY_ENV = "CODEX_ORCH_PROCESS_REGISTRY"

_REGISTRATION_GATE = """\
import os
import sys

fd = int(sys.argv[1])
release = os.read(fd, 1)
os.close(fd)
if release != b"1":
    os._exit(125)
os.execvp(sys.argv[2], sys.argv[2:])
"""


_QUOTA_MARKERS = (
    "usage_limit_reached", "rate_limit_exceeded", "insufficient_quota",
    "quota exceeded", "too many requests", "status 429", "http 429",
)


def _has_quota_marker(text: str) -> bool:
    text = text.lower()
    return any(marker in text for marker in _QUOTA_MARKERS)


def _classify_quota_lines(events: Iterable[str], stderr: Iterable[str]) -> bool:
    if any(_has_quota_marker(line) for line in stderr):
        return True
    for line in events:
        try:
            event = json.loads(line)
            if isinstance(event, dict) and event.get("type") in ("error", "turn.failed"):
                if _has_quota_marker(json.dumps(event)):
                    return True
        except (ValueError, RecursionError):
            continue
    return False


def classify_quota_error(events_text: str, stderr_text: str) -> bool:
    return _classify_quota_lines(events_text.split("\n"), (stderr_text,))


class _DarwinProcessInfo(ctypes.Structure):
    # The proc_bsdinfo layout from Darwin's <sys/proc_info.h>.
    _fields_ = [
        ("flags", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
        ("exit_status", ctypes.c_uint32),
        ("pid", ctypes.c_uint32),
        ("ppid", ctypes.c_uint32),
        ("credentials_and_reserved", ctypes.c_uint32 * 7),
        ("comm", ctypes.c_char * 16),
        ("name", ctypes.c_char * 32),
        ("open_files", ctypes.c_uint32),
        ("pgid", ctypes.c_uint32),
        ("job_control_and_terminal", ctypes.c_uint32 * 3),
        ("nice", ctypes.c_int32),
        ("start_seconds", ctypes.c_uint64),
        ("start_microseconds", ctypes.c_uint64),
    ]


def _load_libproc():
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    except OSError:
        return None
    libproc.proc_pidinfo.argtypes = (
        ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int,
    )
    return libproc


def _read_darwin_process_info(pid: int, *, libproc=None) -> tuple[int, int, tuple[int, int]] | None:
    if libproc is None:
        libproc = _load_libproc()
        if libproc is None:
            return None
    info = _DarwinProcessInfo()
    size = ctypes.sizeof(info)
    # PROC_PIDTBSDINFO = 3, SZOMB = 5.
    read = libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size)
    if read == size and info.pid == pid and info.status != 5:
        return info.ppid, info.pgid, (info.start_seconds, info.start_microseconds)
    return None


def _darwin_start_token(start):
    return f"{start[0]}.{start[1]:06}"


def _read_darwin_process_table(*, timeout_s=2.0):
    deadline = time.monotonic() + timeout_s
    libproc = _load_libproc()
    if libproc is None:
        return None
    libproc.proc_listallpids.argtypes = (ctypes.c_void_p, ctypes.c_int)
    count = libproc.proc_listallpids(None, 0)
    if count <= 0:
        return None
    buffer = (ctypes.c_int * (count + 32))()
    count = libproc.proc_listallpids(buffer, ctypes.sizeof(buffer))
    if not 0 < count < len(buffer):
        return None

    table = {}
    for pid in buffer[:count]:
        if time.monotonic() >= deadline:
            return None
        row = _read_darwin_process_info(pid, libproc=libproc)
        if row is not None:
            ppid, pgid, start = row
            table[pid] = (ppid, pgid, _darwin_start_token(start))
    return table


def _read_process_table(*, timeout_s=2.0, pid=None) -> dict[int, tuple[int, int, str]] | None:
    selection = ["-Ao"] if pid is None else ["-p", str(pid), "-o"]
    try:
        result = subprocess.run(
            ["ps", *selection, "pid=,ppid=,pgid=,stat=,lstart="], env={**os.environ, "LC_ALL": "C"},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, timeout=timeout_s, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None

    table = {}
    for line in result.stdout.splitlines():
        try:
            pid, ppid, pgid, state, lstart = line.split(None, 4)
            if state.startswith("Z"):
                continue
            table[int(pid)] = (int(ppid), int(pgid), lstart.strip())
        except ValueError:
            continue
    return table


def _snapshot_descendants(root_pid: int, table=None) -> dict[int, tuple[int, str]]:
    if table is None:
        table = _read_process_table()
    if table is None:
        return {}

    children = defaultdict(list)
    for pid, (ppid, _, _) in table.items():
        children[ppid].append(pid)

    pending = deque([root_pid])
    descendants = {}
    own_pid = os.getpid()
    while pending:
        for pid in children[pending.popleft()]:
            if pid > 1 and pid not in (root_pid, own_pid) and pid not in descendants:
                _, pgid, lstart = table[pid]
                descendants[pid] = (pgid, lstart)
                pending.append(pid)
    return descendants


def _signal_targets(root_pgid: int | None, descendants: dict[int, tuple[int, str]], sig):
    own_pgid = os.getpgrp()
    pgids = {pgid for pgid, _ in descendants.values() if pgid > 1 and pgid != own_pgid}
    if root_pgid is not None and root_pgid > 1 and root_pgid != own_pgid:
        pgids.add(root_pgid)
    signaled_pgids = set()
    for pgid in pgids:
        try:
            os.killpg(pgid, sig)
            signaled_pgids.add(pgid)
        except (ProcessLookupError, PermissionError):
            pass
    own_pid = os.getpid()
    signaled_pids = set()
    for pid, (pgid, lstart) in descendants.items():
        if pgid not in signaled_pgids and pid > 1 and pid != own_pid:
            try:
                os.kill(pid, sig)
                signaled_pids.add((pid, lstart))
            except (ProcessLookupError, PermissionError):
                pass
    return signaled_pgids, signaled_pids


def _target_exists(send_signal, target):
    try:
        send_signal(target, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _process_needs_cleanup(proc):
    return proc.poll() is None or _target_exists(os.killpg, proc.pid)


def _matching_descendants(descendants, table):
    return {
        pid: (table[pid][1], lstart) for pid, (_, lstart) in descendants.items()
        if pid in table and table[pid][2] == lstart
    }


def _terminate_group(root_pid, grace_s, initial_signal, reap=None, prior_descendants=None):
    # Capture separate groups before signaling their parent and losing the PPID links.
    table = _read_process_table()
    root_alive = reap is None or reap() is None
    root_pgid = root_pid if root_pid > 1 and root_pid != os.getpgrp() else None
    if root_pgid is not None and not root_alive and not _target_exists(os.killpg, root_pgid):
        root_pgid = None
    tracked: dict[int, tuple[int, str]] = {}
    if table is not None:
        tracked = _matching_descendants(prior_descendants or {}, table)
        if root_alive:
            tracked.update(_snapshot_descendants(root_pid, table))
    signaled_pgids, signaled_pids = _signal_targets(root_pgid, tracked, initial_signal)

    last_snapshot = time.monotonic()
    deadline = last_snapshot + grace_s
    kill_deadline = None
    while True:
        root_alive = reap is None or reap() is None
        tracked = {pid: identity for pid, identity in tracked.items() if _target_exists(os.kill, pid)}
        if root_pgid is not None and not _target_exists(os.killpg, root_pgid):
            root_pgid = None
        if root_pgid is None and not tracked:
            return
        now = time.monotonic()
        if kill_deadline is not None:
            # A zombie grandchild can keep its group visible until its own parent reaps it.
            if now >= kill_deadline:
                return
        elif now >= deadline or ((root_alive or tracked) and now - last_snapshot >= 0.2):
            table = _read_process_table()
            new = {}
            if table is not None:
                tracked = _matching_descendants(tracked, table)
                seeds = ([root_pid] if root_alive else []) + list(tracked)
                for seed in seeds:
                    for pid, identity in _snapshot_descendants(seed, table).items():
                        if pid not in tracked:
                            new[pid] = identity
                tracked.update(new)
            if now >= deadline:
                if table is None:
                    tracked.clear()
                _signal_targets(root_pgid, tracked, signal.SIGKILL)
                kill_deadline = time.monotonic() + 0.25
                continue
            unsignaled = {
                pid: (pgid, lstart) for pid, (pgid, lstart) in new.items()
                if pgid not in signaled_pgids and (pid, lstart) not in signaled_pids
            }
            if unsignaled:
                new_groups, new_pids = _signal_targets(None, unsignaled, initial_signal)
                signaled_pgids.update(new_groups)
                signaled_pids.update(new_pids)
            last_snapshot = time.monotonic()
        time.sleep(0.02)


def terminate_process_group(pgid, grace_s=2.0, *, reap=None):
    _terminate_group(pgid, grace_s, signal.SIGTERM, reap)


def _drain_pipe(pipe, output, on_chunk, stop_reading, errors):
    try:
        fd = pipe.fileno()
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        while True:
            if not poller.poll(100):
                if stop_reading.is_set():
                    return
                continue
            chunk = os.read(fd, 4096)
            if not chunk:
                return
            if on_chunk is not None:
                on_chunk()
            output.write(chunk)
            output.flush()
    except Exception as exc:
        errors.put(exc)


def _register_child(registry, pid, pgid):
    darwin_start = None
    if sys.platform == "darwin":
        row = _read_darwin_process_info(pid)
        if row is not None and row[1] == pgid:
            darwin_start = _darwin_start_token(row[2])
    start = process_identity.read_process_start(pid, timeout_s=0.1)
    if start is None and darwin_start is None:
        return False
    record = (json.dumps({"pid": pid, "pgid": pgid, "start": start, "darwin_start": darwin_start}) + "\n")
    data = record.encode("utf-8")
    try:
        # A single unbuffered O_APPEND write publishes the whole registration.
        with open(registry, "ab", buffering=0, opener=lambda path, flags: os.open(
            path, flags | os.O_NONBLOCK, 0o600,
        )) as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return False
            written = file.write(data)
        return written == len(data)
    except (OSError, ValueError):
        return False


def _launch_registered_child(cmd, registry, **kwargs):
    with ExitStack() as gate:
        gate_r, gate_w = os.pipe()
        gate.callback(os.close, gate_w)
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", _REGISTRATION_GATE, str(gate_r), *cmd],
                pass_fds=(gate_r,), **kwargs,
            )
        finally:
            os.close(gate_r)
        try:
            if not _register_child(registry, proc.pid, proc.pid):
                raise OSError(f"unable to register supervised process {proc.pid} in {registry}")
            if os.write(gate_w, b"1") != 1:
                raise OSError(f"unable to release supervised process {proc.pid}")
        except BaseException:
            gate.close()
            with proc:
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        proc.kill()
            raise
    return proc


def run_supervised(
    cmd: list[str], *, prompt_path: str | None, events_path: str | Path,
    stderr_path: str | Path, timeout_s: int = 0, stall_timeout_s: int = 0,
    inherit_env: bool = False, process_registry: str | None = None, on_child_started=None,
) -> dict:
    received_signal = None
    timed_out = stall_timed_out = False
    activity_lock = threading.Lock()
    stop_reading = threading.Event()
    errors = queue.SimpleQueue()

    def receive_signal(signum, _frame):
        nonlocal received_signal
        received_signal = signum

    def mark_activity():
        nonlocal last_activity_mono
        with activity_lock:
            last_activity_mono = time.monotonic()

    with ExitStack() as stack:
        prompt = stack.enter_context(open(prompt_path, "rb")) if prompt_path else subprocess.DEVNULL
        events = stack.enter_context(open(events_path, "wb"))
        stderr = stack.enter_context(open(stderr_path, "wb"))
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous_handler = signal.signal(signum, receive_signal)
                stack.callback(signal.signal, signum, previous_handler)

        child_env = build_child_env(inherit_all=inherit_env)
        child_env.pop(PROCESS_REGISTRY_ENV, None)
        start_mono = last_activity_mono = time.monotonic()
        registry = process_registry if process_registry is not None else os.environ.get(PROCESS_REGISTRY_ENV)
        launch_options = dict(stdin=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=child_env, start_new_session=True)
        try:
            if registry is not None:
                proc = _launch_registered_child(cmd, registry, **launch_options)
            else:
                proc = subprocess.Popen(cmd, **launch_options)
            stack.enter_context(proc)
        except (OSError, ValueError) as error:
            print(f"Error: unable to launch supervised process: {error}", file=sys.stderr)
            return {
                "codex_exit_code": 1, "duration_s": round(time.monotonic() - start_mono, 3),
                "timed_out": False, "stall_timed_out": False, "cancelled": False, "signal": None,
                "paused_quota": False, "timeout_s": timeout_s, "stall_timeout_s": stall_timeout_s,
                "failure_category": "launch_error",
            }
        readers = []
        observed_descendants = {}
        last_snapshot = start_mono
        try:
            if on_child_started is not None:
                with suppress(Exception):
                    on_child_started(proc.pid, process_identity.read_process_start(proc.pid, timeout_s=0.1))
            for pipe, output, on_chunk in (
                (proc.stdout, events, mark_activity), (proc.stderr, stderr, None),
            ):
                reader = threading.Thread(
                    target=_drain_pipe,
                    args=(pipe, output, on_chunk, stop_reading, errors),
                    daemon=True,
                )
                reader.start()
                readers.append(reader)

            root_was_alive = True
            while True:
                if received_signal is not None or not errors.empty():
                    break
                root_alive = proc.poll() is None
                with activity_lock:
                    now = time.monotonic()
                    idle_s = now - last_activity_mono
                if now - last_snapshot >= 0.5 or (root_was_alive and not root_alive):
                    table = _read_process_table()
                    if table is None:
                        observed_descendants = {
                            pid: identity for pid, identity in observed_descendants.items()
                            if _target_exists(os.kill, pid)
                        }
                    else:
                        observed_descendants = _matching_descendants(observed_descendants, table)
                        for pid in (proc.pid, *observed_descendants):
                            observed_descendants.update(_snapshot_descendants(pid, table))
                    last_snapshot = time.monotonic()
                root_was_alive = root_alive
                # Wait for EOF from a clean exit unless a live descendant is holding the pipes.
                if not root_alive and (observed_descendants or not any(reader.is_alive() for reader in readers)
                                       or _target_exists(os.killpg, proc.pid)):
                    break
                if timeout_s > 0 and now - start_mono >= timeout_s:
                    timed_out = True
                    break
                if stall_timeout_s > 0 and idle_s >= stall_timeout_s:
                    timed_out = stall_timed_out = True
                    break
                time.sleep(0.02)
        finally:
            if _process_needs_cleanup(proc) or observed_descendants:
                _terminate_group(proc.pid, 2.0, received_signal or signal.SIGTERM, proc.poll,
                                 prior_descendants=observed_descendants)
            stop_reading.set()
            for reader in readers:
                reader.join()
            codex_exit_code = proc.wait()
        if not errors.empty():
            raise errors.get()

    paused_quota = False
    if codex_exit_code != 0:
        with (open(events_path, encoding="utf-8", errors="replace") as events,
              open(stderr_path, encoding="utf-8", errors="replace") as stderr):
            paused_quota = _classify_quota_lines(events, stderr)

    metadata = {
        "codex_exit_code": codex_exit_code,
        "duration_s": round(time.monotonic() - start_mono, 3),
        "timed_out": timed_out,
        "stall_timed_out": stall_timed_out,
        "cancelled": received_signal is not None,
        "signal": int(received_signal) if received_signal is not None else None,
        "paused_quota": paused_quota,
        "timeout_s": timeout_s,
        "stall_timeout_s": stall_timeout_s,
    }
    for failed, category in (
        (received_signal is not None, "cancelled"), (stall_timed_out, "stall_timeout"),
        (timed_out, "wall_timeout"), (paused_quota, "quota_exceeded"),
        (codex_exit_code != 0, "nonzero_exit"),
    ):
        if failed:
            metadata["failure_category"] = category
            break
    return metadata


def _write_metadata(path: Path, metadata: dict) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
        suffix=".tmp", delete=False,
    ) as temp:
        temp_path = Path(temp.name)
        try:
            json.dump(metadata, temp)
            temp.write("\n")
            temp.close()
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=int, default=0)
    parser.add_argument("--stall-timeout", type=int, default=0)
    parser.add_argument("--prompt-file", default="")
    parser.add_argument("--events", required=True)
    parser.add_argument("--stderr", required=True)
    parser.add_argument("--meta-out", type=Path, required=True)
    parser.add_argument("--inherit-env", action="store_true")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        parser.error("a child command is required")
    metadata = run_supervised(
        cmd, prompt_path=args.prompt_file or None, events_path=args.events,
        stderr_path=args.stderr, timeout_s=args.timeout,
        stall_timeout_s=args.stall_timeout, inherit_env=args.inherit_env,
    )
    _write_metadata(args.meta_out, metadata)
    if metadata["cancelled"]:
        return 128 + metadata["signal"]
    if metadata["stall_timed_out"]:
        return 125
    if metadata["timed_out"]:
        return 124
    code = metadata["codex_exit_code"]
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    sys.exit(_main())
