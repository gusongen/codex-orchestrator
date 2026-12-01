"""Private live attempt publication and descriptor-verified monitor reads."""

from __future__ import annotations

import base64
import binascii
import errno
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import unquote, urlparse

from . import env, process_identity

RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_PHASES = {"preparing", "tdd_red", "running", "validating", "verifying", "done"}
_ATTEMPT_FILES = {"live.json", "events.jsonl", "summary.json", "verification.json", "changes.patch", "stderr.log"}
ARTIFACT_JSON_LIMIT = 262144
_RETENTION_S = 7 * 24 * 60 * 60
_MAX_RETAINED = 256
_MAX_INDEX = 1024
_LIVENESS_CACHE_LOCK = Lock()
_CONFIG_KEY = re.compile(r"""^\s*(?:"(model(?:_reasoning_effort)?)"|'(model(?:_reasoning_effort)?)'|(model(?:_reasoning_effort)?))[ \t]*=(.*)\Z""", re.DOTALL)
_SCALAR_TAIL = re.compile(r"[ \t]*(?:#[^\r\n]*)?\Z")
_BARE_SCALAR = re.compile(r"""[^\s"'\\\[\]{}=#,\x00-\x1f\x7f\ud800-\udfff]+""")
_RAW_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")
_TOML_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
_LINE_TRIM = re.compile(r"[ \t]*\n[ \t\n]*")
_HEX = re.compile(r"[0-9a-fA-F]+")
_TITLE_MARKERS = re.compile(r"^(?:[\s#>*+`]|-(?!-))+")
_TITLE_CONTROL = re.compile(r"[\s\x00-\x1f\x7f-\x9f\ud800-\udfff]+")
_MARKDOWN_HEADING = re.compile(r"^#{1,6}(?:\s|$)")


class RunNotFoundError(LookupError):
    """The run is unavailable or outside the requested scope."""


class RunInvalidIdError(ValueError):
    """The run ID is not a lowercase UUID hex string."""


def utc_timestamp(epoch=None):
    value = datetime.now(timezone.utc) if epoch is None else datetime.fromtimestamp(epoch, timezone.utc)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def reject_json_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def _parse_config_scalar(text):
    """Decode a TOML string or an unquoted wrapper value with an optional comment."""
    text = text.lstrip(" \t")
    if not text or text[0] not in "\"'":
        bare = _BARE_SCALAR.match(text)
        return bare[0] if bare and _SCALAR_TAIL.match(text, bare.end()) else None

    quote = text[0]
    multiline = text.startswith(quote * 3)
    if multiline:
        text = text.replace("\r\n", "\n")[3:]
        if text.startswith("\n"):
            text = text[1:]
    else:
        text = text[1:]

    parts = []
    i = 0
    while i < len(text):
        char = text[i]
        i += 1
        if char == quote:
            if not multiline:
                return "".join(parts) if _SCALAR_TAIL.match(text, i) else None
            start = i - 1
            while i < len(text) and text[i] == quote:
                i += 1
            count = i - start
            if count >= 3:
                if count > 5 or not _SCALAR_TAIL.match(text, i):
                    return None
                return "".join(parts) + quote * (count - 3)
            parts.append(quote * count)
        elif _RAW_CONTROL.match(char) or (char == "\n" and not multiline):
            return None
        elif char == "\\" and quote == '"':
            trim = _LINE_TRIM.match(text, i) if multiline else None
            if trim:
                i = trim.end()
                continue
            escape = text[i:i + 1]
            i += 1
            if escape in _TOML_ESCAPES:
                parts.append(_TOML_ESCAPES[escape])
            elif escape in ("u", "U"):
                width = 4 if escape == "u" else 8
                digits = text[i:i + width]
                if len(digits) != width or not _HEX.fullmatch(digits):
                    return None
                codepoint = int(digits, 16)
                if 0xD800 <= codepoint <= 0xDFFF or codepoint > 0x10FFFF:
                    return None
                parts.append(chr(codepoint))
                i += width
            else:
                return None
        else:
            parts.append(char)
    return None


def extract_wrapper_provenance(run, profiles_data):
    declarations = {}
    for config in run.options.config:
        match = _CONFIG_KEY.match(config)
        if match:
            key = next(value for value in match.groups()[:3] if value is not None)
            declarations[key] = _parse_config_scalar(match[4])

    result = {"scope": "wrapper_arguments"}
    for field, key, routed, allowed in (
        ("model", "model", run.model, profiles_data["models"]),
        ("reasoning_effort", "model_reasoning_effort", run.effort, profiles_data["valid_efforts"]),
    ):
        if key in declarations:
            source, value = "user_config_override", declarations[key]
        elif routed != "inherit":
            source, value = "routed_flag", routed
        elif run.options.profile:
            source, value = "profile_inherited", None
        else:
            source, value = "cli_inherited", None
        result[field] = {"source": source, "value": value if value in allowed else None}
    return result


def _sanitize_title(candidate):
    from . import live_events

    candidate = _TITLE_MARKERS.sub("", candidate).rstrip().rstrip("#")
    candidate = live_events.redact_untrusted_text(candidate, mask_cli_args=True)
    candidate = _TITLE_CONTROL.sub(" ", candidate).lstrip("- ").strip()
    return (candidate[:95] + "…" if len(candidate) > 96 else candidate) or None


def extract_run_title(run):
    options = run.options
    spec = getattr(options, "spec", "")
    if spec:
        try:
            path = Path(spec)
        except (ValueError, TypeError):
            return None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="utf-8-sig") as stream:
                contents = stream.read(4096) if stat.S_ISREG(os.fstat(stream.fileno()).st_mode) else ""
        except (OSError, ValueError, TypeError):
            contents = ""
        lines = contents.splitlines()
        if lines and lines[0].strip() == "---":
            end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), len(lines))
            lines = lines[end + 1:]
        nonempty = [line.strip() for line in lines if line.strip()]
        if nonempty:
            candidate = next((line for line in nonempty[:20] if _MARKDOWN_HEADING.match(line)
                              and _TITLE_MARKERS.sub("", line).rstrip("#").strip()), nonempty[0])
            title = _sanitize_title(candidate)
            if title is not None:
                return title
        return _sanitize_title(path.stem)

    prompt = getattr(options, "prompt", "")
    if isinstance(prompt, str):
        return _sanitize_title(next((line for line in prompt.splitlines() if line.strip()), ""))
    return None


def _atomic_json(directory_fd, filename, record):
    if filename in ("", ".", "..") or "/" in filename or os.sep in filename or "\0" in filename:
        raise ValueError("Invalid JSON filename")
    while True:
        temporary = f".{filename}.{uuid.uuid4().hex}.tmp"
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                         dir_fd=directory_fd)
            break
        except FileExistsError:
            continue
    try:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(record, stream)
                stream.write("\n")
        finally:
            os.close(fd)
        os.replace(temporary, filename, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory_fd)
        raise


def _require_private_directory(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Directory must be private and owned by the current user")
    return info


def open_dir_nofollow(path):
    """Return an owned descriptor for a private directory, rejecting symlink components."""
    path = os.fspath(path)
    if "\0" in path or ".." in path.split(os.sep):
        raise ValueError("Invalid directory path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    absolute = os.path.abspath(path)
    fd = os.open(os.sep, flags)
    try:
        for component in absolute.split(os.sep):
            if component:
                child = os.open(component, flags, dir_fd=fd)
                os.close(fd)
                fd = child
        _require_private_directory(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _directory(path):
    fd = open_dir_nofollow(path)
    try:
        yield fd
    finally:
        os.close(fd)


def _open_regular(directory_fd, filename, flags=os.O_RDONLY):
    fd = os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode):
            raise PermissionError("File must be regular and owned by the current user")
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_attempt_file(index_entry, filename):
    """Return a read-only descriptor for an allowlisted file in the registered attempt."""
    if filename not in _ATTEMPT_FILES:
        raise ValueError("Invalid attempt filename")
    with _directory(index_entry["attempt_dir"]) as directory_fd:
        info = os.fstat(directory_fd)
        if (str(info.st_dev), str(info.st_ino)) != (index_entry["attempt_dev"], index_entry["attempt_ino"]):
            raise PermissionError("Attempt directory identity changed")
        return _open_regular(directory_fd, filename)


def _read_json(fd):
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        value = json.load(stream, parse_constant=reject_json_constant)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def read_artifact_json(stream, size):
    if size > ARTIFACT_JSON_LIMIT:
        raise ValueError("Attempt JSON exceeds the read limit")
    raw = stream.read(ARTIFACT_JSON_LIMIT)
    if len(raw) == ARTIFACT_JSON_LIMIT and os.fstat(stream.fileno()).st_size > ARTIFACT_JSON_LIMIT:
        raise ValueError("Attempt JSON exceeds the read limit")
    value = json.loads(raw.decode("utf-8"), parse_constant=reject_json_constant)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _read_bundle(registry_fd, run_id):
    index = _read_json(_open_regular(registry_fd, f"{run_id}.json"))
    if (index.get("v") != 1 or index.get("run_id") != run_id
            or not isinstance(index.get("attempt_dir"), str) or not os.path.isabs(index["attempt_dir"])):
        raise ValueError("Invalid live index entry")
    live = _read_json(open_attempt_file(index, "live.json"))
    if (live.get("v") != 1 or live.get("run_id") != run_id or live.get("phase") not in _PHASES
            or type(live.get("attempt_num")) is not int
            or not isinstance(live.get("started_at"), str)
            or not isinstance(live.get("workspace_dir"), str)):
        raise ValueError("Invalid live record")
    return index, live


_READ_ERRORS = (OSError, ValueError, TypeError, KeyError, RecursionError)


def _process_status(pid, token):
    try:
        observed = process_identity.read_process_start(pid, timeout_s=0.1)
        if observed:
            return "alive" if observed == token else "interrupted"
        # The shared reader returns None for several lookup failures.
        os.kill(pid, 0)
    except ProcessLookupError:
        return "interrupted"
    except subprocess.TimeoutExpired:
        pass
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return "interrupted"
    return "unknown"


def evaluate_liveness(record, *, cache=None):
    if record.get("phase") == "done":
        return "unknown"
    identity = record.get("codex") if record.get("phase") == "running" else None
    identity = identity or record.get("owner")
    if not isinstance(identity, dict):
        return "unknown"
    pid, token = identity.get("pid"), identity.get("start_token")
    if type(pid) is not int or not 0 < pid <= 2**31 - 1 or not isinstance(token, str) or not token:
        return "unknown"
    if cache is None:
        return _process_status(pid, token)
    now = time.monotonic()
    key = (pid, token)
    with _LIVENESS_CACHE_LOCK:
        cached = cache.get(key)
    if cached is not None and now - cached[0] < 1.0:
        return cached[1]
    result = _process_status(pid, token)
    with _LIVENESS_CACHE_LOCK:
        cached = cache.get(key)
        if cached is None or cached[0] <= now:
            cache.pop(key, None)
            if len(cache) >= _MAX_INDEX:
                cache.pop(next(iter(cache)))
            cache[key] = (now, result)
    return result


def _context(record):
    value = record.get("context")
    return value if isinstance(value, dict) else {}


def _recover_terminal(index, live, liveness):
    if live["phase"] == "done" or liveness != "interrupted":
        return live
    try:
        with os.fdopen(open_attempt_file(index, "summary.json"), "rb", buffering=0) as stream:
            info = os.fstat(stream.fileno())
            finished_at = utc_timestamp(info.st_mtime)
            summary = read_artifact_json(stream, info.st_size)
        invocation = _context(live).get("invocation_id")
        if (type(summary.get("attempt_num")) is int and summary["attempt_num"] == live["attempt_num"]
                and (not invocation or summary.get("invocation_id") == invocation)
                and isinstance(summary.get("status"), str) and type(summary.get("exit_code")) is int):
            return dict(live, phase="done", finished_at=finished_at, recovered=True,
                        result={"status": summary["status"], "exit_code": summary["exit_code"]})
    except _READ_ERRORS:
        pass
    return live


def _workspace_roots(workspace_uris):
    for uri in workspace_uris:
        if not isinstance(uri, str):
            continue
        try:
            parts = urlparse(uri)
            if parts.scheme == "file" and parts.netloc.lower() in ("", "localhost") and not (
                parts.params or parts.query or parts.fragment
            ):
                path = unquote(parts.path, errors="strict")
                if os.path.isabs(path) and "\0" not in path:
                    yield os.path.realpath(path)
        except (TypeError, ValueError):
            continue


def _workspace_relative(workspace, roots):
    if isinstance(workspace, str) and "\0" not in workspace and os.path.isabs(workspace):
        workspace = os.path.realpath(workspace)
        for root in roots:
            if os.path.commonpath((workspace, root)) == root:
                return os.path.relpath(workspace, root)
    return None


def matches_scope(record, *, scope, conversation_id, workspace_uris):
    if scope == "all":
        return True
    if scope != "current":
        return False
    workspace_uris = tuple(workspace_uris)
    if conversation_id is None and not workspace_uris:
        return False
    return (
        (conversation_id not in (None, "") and _context(record).get("conversation_id") == conversation_id)
        or (bool(workspace_uris) and
            _workspace_relative(record.get("workspace_dir"), _workspace_roots(workspace_uris)) is not None)
    )


def resolve_run_for_read(registry_dir, run_id, *, scope="current", conversation_id=None, workspace_uris=()):
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise RunInvalidIdError("Invalid run ID")
    try:
        with _directory(registry_dir) as registry_fd:
            index, live = _read_bundle(registry_fd, run_id)
        if matches_scope(live, scope=scope, conversation_id=conversation_id, workspace_uris=workspace_uris):
            return index, _recover_terminal(index, live, evaluate_liveness(live))
    except _READ_ERRORS:
        pass
    raise RunNotFoundError("Live run not found")


def _index_ids(directory_fd):
    for filename in os.listdir(directory_fd):
        if filename.endswith(".json") and RUN_ID_RE.fullmatch(filename[:-5]):
            yield filename[:-5]


def _cursor_key(cursor):
    try:
        key = json.loads(base64.urlsafe_b64decode(cursor).decode("utf-8"))
        if (isinstance(key, list) and len(key) == 2 and isinstance(key[0], str)
                and isinstance(key[1], str) and RUN_ID_RE.fullmatch(key[1])):
            return tuple(key)
    except (ValueError, TypeError, binascii.Error, RecursionError):
        pass
    raise ValueError("Invalid live runs cursor")


def _public_run(index, record, roots, liveness):
    from . import live_events

    fields = (
        "run_id", "revision", "attempt_num", "mode", "model", "effort", "phase",
        "started_at", "phase_started_at", "updated_at", "finished_at", "max_cmds", "timeout_s", "stall_timeout_s",
    )
    public = dict.fromkeys(fields)
    public.update(live_events._project_scalars(record, fields))
    title = record.get("title")
    public["title"] = _sanitize_title(title) if isinstance(title, str) and title else None
    provenance, result = record.get("provenance"), record.get("result")
    public["provenance"] = live_events._project_provenance(provenance) if isinstance(provenance, dict) else None
    public["result"] = live_events._project_scalars(result, ("status", "exit_code")) if isinstance(result, dict) else None
    workspace = record["workspace_dir"]
    name = os.path.basename(workspace) or os.sep
    relative = _workspace_relative(workspace, roots)
    public.update(group_id=None, task_key=None, liveness=liveness,
                  workspace_name=live_events.redact_untrusted_text(name, mask_cli_args=True),
                  workspace_rel=live_events.redact_untrusted_text(relative, mask_cli_args=True)
                  if relative is not None else None,
                  has_events=False, events_size=0, events_mtime=None)
    public.update(live_events._project_scalars(_context(record), ("group_id", "task_key")))
    if record.get("recovered") is True:
        public["recovered"] = True
    try:
        fd = open_attempt_file(index, "events.jsonl")
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        public.update(has_events=True, events_size=info.st_size, events_mtime=info.st_mtime)
    except _READ_ERRORS:
        pass
    return public


def list_runs(registry_dir, *, scope="current", conversation_id=None, workspace_uris=(), limit=100,
              cursor=None, liveness_cache=None):
    if type(limit) is not int or limit < 1:
        raise ValueError("Live runs limit must be a positive integer")
    after = _cursor_key(cursor) if cursor is not None else None
    workspace_uris = tuple(workspace_uris)
    entries = []
    try:
        with _directory(registry_dir) as registry_fd:
            for run_id in _index_ids(registry_fd):
                try:
                    index, live = _read_bundle(registry_fd, run_id)
                except _READ_ERRORS:
                    continue
                if not matches_scope(live, scope=scope, conversation_id=conversation_id, workspace_uris=workspace_uris):
                    continue
                started = live["started_at"]
                if after is None or started < after[0] or (started == after[0] and run_id > after[1]):
                    entries.append((index, live))
    except _READ_ERRORS:
        pass
    entries.sort(key=lambda entry: entry[1]["run_id"])
    entries.sort(key=lambda entry: entry[1]["started_at"], reverse=True)
    roots = tuple(_workspace_roots(workspace_uris))
    runs = []
    for index, live in entries[:limit]:
        liveness = evaluate_liveness(live, cache=liveness_cache)
        runs.append(_public_run(index, _recover_terminal(index, live, liveness), roots, liveness))
    next_cursor = None
    if len(entries) > limit:
        last = runs[-1]
        next_cursor = base64.urlsafe_b64encode(json.dumps([last["started_at"], last["run_id"]]).encode()).decode()
    return {"v": 1, "as_of": utc_timestamp(), "runs": runs, "next_cursor": next_cursor}


@contextmanager
def _index_lock(directory_fd, name, flags):
    try:
        fd = _open_regular(directory_fd, name, os.O_CREAT | os.O_EXCL | os.O_RDWR)
    except (FileExistsError, FileNotFoundError):
        # A competing creator can make Darwin's openat return ENOENT.
        fd = _open_regular(directory_fd, name, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | flags)
        yield
    finally:
        os.close(fd)


def _gc_locked(directory_fd, now):
    retained = []
    liveness_cache = {}
    for run_id in _index_ids(directory_fd):
        try:
            index, live = _read_bundle(directory_fd, run_id)
            if live["phase"] != "done" and evaluate_liveness(live, cache=liveness_cache) != "interrupted":
                continue
            timestamp = live.get("finished_at") or live.get("updated_at") or index["registered_at"]
            if not isinstance(timestamp, str):
                continue
            epoch = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
            retained.append((epoch, run_id))
        except _READ_ERRORS:
            continue
    retained.sort(reverse=True)
    for position, (epoch, run_id) in enumerate(retained):
        if position >= _MAX_RETAINED or now - epoch > _RETENTION_S:
            with suppress(OSError):
                os.unlink(f"{run_id}.json", dir_fd=directory_fd)
    for name in os.listdir(directory_fd):
        if name.startswith(".") and name.endswith(".tmp"):
            with suppress(OSError):
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and now - info.st_mtime > _RETENTION_S:
                    os.unlink(name, dir_fd=directory_fd)


def gc_index(registry_dir, *, now=None):
    """Best-effort producer collection. The lock and deletions stay inside the registry."""
    with suppress(OSError, ValueError), _directory(registry_dir) as directory_fd:
        with _index_lock(directory_fd, ".gc.lock", fcntl.LOCK_NB):
            _gc_locked(directory_fd, time.time() if now is None else now)


class LiveAttemptTracker:
    def __init__(self, directory, record):
        self.directory = directory
        self.record = record
        self._dir_fd = None
        self.registry = None
        self.warned = False

    @classmethod
    def start(cls, run, attempt, provenance):
        opts = run.options
        started = utc_timestamp()
        attempt_path = Path(attempt.directory).absolute()
        directory = (Path(os.path.realpath(attempt_path.parent)) / attempt_path.name
                     if attempt_path.name else attempt_path)
        pid = os.getpid()
        token = None
        with suppress(OSError, subprocess.TimeoutExpired):
            token = process_identity.read_process_start(pid, timeout_s=0.1)
        tracker = cls(directory, {
            "v": 1, "run_id": uuid.uuid4().hex, "revision": 1, "attempt_num": attempt.number,
            "started_at": started, "phase_started_at": started, "updated_at": started, "finished_at": None,
            "phase": "preparing", "result": None, "owner": {"pid": pid, "start_token": token}, "codex": None,
            "mode": opts.mode, "model": run.model, "effort": run.effort, "provenance": provenance,
            "title": extract_run_title(run),
            "max_cmds": opts.max_cmds, "timeout_s": opts.timeout, "stall_timeout_s": opts.stall_timeout,
            "workspace_dir": os.path.realpath(opts.live_workspace_dir or run.target),
            "execution_dir": os.path.realpath(run.target),
            "context": {"conversation_id": os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or None,
                        "invocation_id": opts.invocation_id or None,
                        "group_id": opts.live_group_id, "task_key": opts.live_task_key},
        })
        try:
            tracker._dir_fd = open_dir_nofollow(directory)
        except (OSError, ValueError, RuntimeError):
            tracker._warn()
            return tracker
        if tracker._write():
            try:
                tracker._register()
            except (OSError, ValueError, RuntimeError):
                tracker._warn()
        return tracker

    def _warn(self):
        if not self.warned:
            self.warned = True
            with suppress(OSError, ValueError):
                print("Warning: unable to publish live attempt metadata.", file=sys.stderr)

    def _write(self):
        if self._dir_fd is None:
            self._warn()
            return False
        try:
            _atomic_json(self._dir_fd, "live.json", self.record)
            return True
        except OSError:
            self._warn()
            return False

    def _register(self):
        plugin_data = env.plugin_data_dir()
        root = env.ensure_private_dir(Path(os.path.realpath(plugin_data.parent)) / plugin_data.name)
        parent = env.ensure_private_dir(root / "live_runs")
        self.registry = env.ensure_private_dir(parent / "v1")
        run_id = self.record["run_id"]
        info = os.fstat(self._dir_fd)
        index = {
            "v": 1, "run_id": run_id, "registered_at": utc_timestamp(), "attempt_dir": str(self.directory),
            "attempt_dev": str(info.st_dev), "attempt_ino": str(info.st_ino),
        }
        gc_index(self.registry)
        with _directory(self.registry) as registry_fd, _index_lock(registry_fd, ".admit.lock", 0):
            if sum(1 for _ in _index_ids(registry_fd)) < _MAX_INDEX:
                _atomic_json(registry_fd, f"{run_id}.json", index)

    def _update(self, **changes):
        now = utc_timestamp()
        phase = changes.get("phase")
        if phase is not None and phase != self.record["phase"]:
            changes["phase_started_at"] = now
        if phase == "done":
            changes["finished_at"] = now
        self.record.update(changes, updated_at=now, revision=self.record["revision"] + 1)
        self._write()

    def transition(self, phase, *, execution_dir=None):
        fields = {"phase": phase}
        if execution_dir is not None:
            fields["execution_dir"] = os.path.realpath(execution_dir)
        self._update(**fields)

    def set_codex_process(self, pid, start_token):
        self._update(codex={"pid": pid, "start_token": start_token})

    def clear_codex_process(self):
        if self.record["codex"] is not None:
            self._update(codex=None)

    def finish(self, status, exit_code):
        try:
            if self.record["phase"] != "done":
                self._update(phase="done", result={"status": status, "exit_code": exit_code}, codex=None)
                if self.registry is not None:
                    gc_index(self.registry)
        finally:
            self.close()

    def close(self):
        fd = self._dir_fd
        self._dir_fd = None
        if fd is not None:
            with suppress(OSError):
                os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def __del__(self):
        # Finalization may run after failed initialization or during interpreter shutdown.
        try:
            self.close()
        except Exception:
            pass
