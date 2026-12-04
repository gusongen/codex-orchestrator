"""Read transcript context usage and persist per-conversation handoff state."""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shlex
import stat
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from itertools import islice
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlsplit

from .env import ensure_private_dir, plugin_data_dir

T = TypeVar("T")
_STATE_RETENTION_SECONDS = 7 * 24 * 60 * 60
_LOCK_REFRESH_SECONDS = 24 * 60 * 60
_SUBAGENT_BOOTSTRAP_RE = re.compile(r"\[Message\]\s+timestamp=\S+\s+sender=([A-Za-z0-9_.-]+)\b")


@dataclass(frozen=True)
class TranscriptTelemetry:
    transcript_path: str
    exists: bool
    active_tokens: int
    input_tokens: int
    cache_read_tokens: int
    output_tokens: int
    active_model: str
    recent_models: tuple[str, ...]
    checkpoint_count: int
    checkpoint_epoch: int
    last_step_index: int | None
    last_planner_step_index: int | None
    malformed_lines: int
    remote_cmd_count: int = 0
    remote_turn_streak: int = 0
    read_file_count: int = 0
    invoked_subagents: tuple[str, ...] = ()
    is_subagent: bool = False
    read_file_unbounded_count: int = 0
    read_file_duplicate_count: int = 0
    read_file_est_bytes: int = 0
    plugin_doc_read_count: int = 0
    last_turn_delta_tokens: int = 0
    last_turn_had_read_file: bool = False
    reads_since_last_research: int = 0
    read_file_distinct_count: int = 0
    read_file_over_200_count: int = 0
    telemetry_quality: str = "missing"
    degraded_reason: str = ""


@dataclass(frozen=True)
class ContextAssessment:
    active_tokens: int
    context_limit: int
    utilization_ratio: float
    soft_threshold: int
    hard_threshold: int
    emergency_threshold: int
    band: str
    checkpoint_count: int
    checkpoint_epoch: int
    checkpoint_fatigue: bool
    headroom_to_auto_compact: int
    active_model: str
    recent_models: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _parse_transcript_row(line: bytes) -> dict | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return row if isinstance(row, dict) else None


def _planner_tokens(row: dict) -> tuple[int, int, int]:
    usage = row.get("usage", row.get("token_usage", row.get("tokenUsage", {})))
    if not isinstance(usage, dict):
        usage = {}
    tokens = []
    for key, camel, short in (
        ("input_tokens", "inputTokens", "input"),
        ("cache_read_tokens", "cacheReadTokens", "cache_read"),
        ("output_tokens", "outputTokens", "output"),
    ):
        value = row.get(key, row.get(camel, usage.get(key, usage.get(camel, usage.get(short)))))
        tokens.append(value if type(value) is int and value >= 0 else 0)
    return tuple(tokens)


def _unquote_tool_arg(value: object) -> str:
    if not isinstance(value, str):
        return ""
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        if isinstance(parsed, str):
            return parsed
    return value


_SHELL_SEPARATORS = ";&|\n"
_SHELL_PREFIXES = frozenset(("if", "then", "elif", "else", "do", "time", "!",
                             "command", "builtin", "exec", "nohup"))
_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPER_VALUE_OPTIONS = {
    "env": frozenset(("-u", "-C", "-S")),
    "sudo": frozenset(("-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U")),
    "timeout": frozenset(("-k", "-s", "--kill-after", "--signal")),
    "nice": frozenset(("-n",)),
    "stdbuf": frozenset(("-i", "-o", "-e")),
}
_CONTAINER_VALUE_OPTIONS = {
    "kubectl": frozenset((
        "-n", "--namespace", "--context", "--cluster", "--user", "--kubeconfig", "--server", "-s",
        "--token", "--as", "--as-group", "--as-uid", "--certificate-authority",
        "--client-certificate", "--client-key", "--request-timeout", "-v", "--v", "--cache-dir",
        "-o", "--output",
    )),
    "docker": frozenset((
        "-H", "--host", "-c", "--context", "--config", "-l", "--log-level", "--tlscacert",
        "--tlscert", "--tlskey",
    )),
}

_RSYNC_VALUE_OPTIONS = frozenset("""
    --address --backup-dir --block-size --bwlimit --checksum-choice --chmod --chown
    --compare-dest --compress-choice --compress-level --contimeout --copy-as --copy-dest
    --debug --exclude --exclude-from --files-from --filter --groupmap --iconv --include
    --include-from --info --link-dest --log-file --log-file-format --max-alloc --max-delete
    --max-size --min-size --modify-window --out-format --outbuf --partial-dir
    --password-file --port --protocol --read-batch --remote-option --rsync-path --skip-compress
    --sockopts --stderr --stop-after --stop-at --suffix --temp-dir --timeout --usermap
    --write-batch --only-write-batch
""".split())
_RSYNC_SHORT_VALUE_OPTION = re.compile(r"^-[A-Za-z]*?([BefMT@])(.*)$")
_RSYNC_REMOTE_PATH = re.compile(r"^(?:[^/@:\s]+@)?(?:[\w.-]+|\[[0-9a-fA-F:]+\]):")
_RSYNC_SSH = re.compile(r"(?:^|[ /])ssh(?:\s|$)")


def _shell_segments(cmd: str) -> Iterator[list[str]]:
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=_SHELL_SEPARATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        for segment in re.split(r"[;&|\n]+", cmd):
            yield segment.split()
        return

    segment = []
    for token in tokens:
        if token and all(char in _SHELL_SEPARATORS for char in token):
            if segment:
                yield segment
                segment = []
        else:
            segment.append(token)
    if segment:
        yield segment


def _skip_options(
    words: list[str], index: int, value_options: frozenset[str], *, assignments: bool = False
) -> int:
    while index < len(words):
        word = words[index]
        if assignments and _ENV_ASSIGNMENT.match(word):
            index += 1
        elif word.startswith("-") and word not in ("-", "--"):
            index += 2 if word in value_options else 1
        else:
            break
    return index


def _is_remote_segment(words: list[str]) -> bool:
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word in _SHELL_PREFIXES or _ENV_ASSIGNMENT.match(word):
            continue

        head = os.path.basename(word)
        if head in _WRAPPER_VALUE_OPTIONS:
            index = _skip_options(words, index, _WRAPPER_VALUE_OPTIONS[head],
                                  assignments=head in ("env", "sudo"))
            if words[index:index + 1] == ["--"]:
                index += 1
            if head == "timeout":
                index += 1  # Duration
            continue

        if head in ("pai_ctl.py", "pai_dlc_adapter.py", "remote_dispatch.sh"):
            return True
        if head in ("codex-orch", "co"):
            return words[index:index + 1] == ["dispatch"]
        if re.fullmatch(r"python(?:3(?:\.\d+)?)?", head) or head in ("sh", "bash", "zsh"):
            while words[index:index + 1] and words[index] in ("-B", "-u", "-I", "-s", "-S", "-E",
                                                              "-O", "-OO", "-x", "-e", "-ex"):
                index += 1
            if words[index:index + 1] == ["--"]:
                index += 1
            return index < len(words) and os.path.basename(words[index]) in (
                ("pai_ctl.py", "pai_dlc_adapter.py") if head.startswith("python") else ("remote_dispatch.sh",)
            )
        if head in ("ssh", "scp", "sbatch", "squeue", "ossutil", "hz_dlc", "dlc", "srun", "scancel"):
            return True
        if head == "rsync":
            return _is_remote_rsync(words[index:])
        if head in _CONTAINER_VALUE_OPTIONS:
            index = _skip_options(words, index, _CONTAINER_VALUE_OPTIONS[head])
            return index < len(words) and words[index] == "exec"
        return False
    return False


def _is_remote_rsync(args: list[str]) -> bool:
    options = True
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if options and arg == "--":
            options = False
        elif options and arg.startswith("-"):
            option, _, value = arg.partition("=")
            short_option = _RSYNC_SHORT_VALUE_OPTION.match(arg)
            if short_option:
                option, value = short_option.groups()
            if option in ("e", "--rsh") or short_option or option in _RSYNC_VALUE_OPTIONS:
                if not value and "=" not in arg and index < len(args):
                    value = args[index]
                    index += 1
                if option in ("e", "--rsh") and _RSYNC_SSH.search(value):
                    return True
        elif arg.startswith("rsync://") or _RSYNC_REMOTE_PATH.match(arg):
            return True
    return False


def _is_remote_tool_call(name: str, args: Mapping[str, object]) -> bool:
    if name == "run_command":
        cmd = _unquote_tool_arg(args.get("CommandLine", args.get("command", "")))
        return any(_is_remote_segment(segment) for segment in _shell_segments(cmd))
    return False


def _is_plugin_doc_path(norm_path: str) -> bool:
    for root in ("/.gemini/config/plugins/", "/.gemini/antigravity/builtin/skills/",
                 "/codex-orchestrator/skills/"):
        if root in norm_path:
            relative = "/" + norm_path.split(root, 1)[1]
            return (relative.endswith(("/SKILL.md", "/rules/AGENTS.md"))
                    or re.search(r"/references/[^/]+\.md$", relative) is not None)
    return False


def _read_path(args: Mapping[str, object]) -> str:
    for key in ("Path", "path", "AbsolutePath", "file_path"):
        path = _unquote_tool_arg(args.get(key)).strip()
        if path:
            return os.path.normpath(os.path.expanduser(path.replace("\\", "/")))
    return ""


def _is_excluded_read_path(norm_path: str) -> bool:
    return ("/handoff/" in norm_path or norm_path.endswith("/handoff")
            or norm_path.startswith(("/tmp/codex-orchestrator/", "/private/tmp/codex-orchestrator/")))


def _read_line_arg(args: Mapping[str, object], *keys: str) -> int | None:
    for key in keys:
        if key in args:
            try:
                value = args[key]
                return value if type(value) is int else int(_unquote_tool_arg(value))
            except ValueError:
                return None
    return None


def _read_span(args: Mapping[str, object]) -> int | None:
    end = _read_line_arg(args, "EndLine", "end_line")
    if end is not None:
        start = _read_line_arg(args, "StartLine", "start_line", "offset")
        return end - (1 if start is None else start) + 1
    return _read_line_arg(args, "limit")


def _read_size_estimate(path: str, args: Mapping[str, object]) -> tuple[bool, int]:
    span = _read_span(args)
    if span is not None:
        return False, max(1, span) * 60
    try:
        if os.path.isfile(path):
            return True, os.path.getsize(path)
    except OSError:
        pass
    return True, 0


def _is_subagent_bootstrap_row(row: Mapping[str, object]) -> bool:
    kind = row.get("type", row.get("step_type", row.get("stepType", row.get("event"))))
    index = row.get("step_index", row.get("stepIndex", row.get("index")))
    content = row.get("content")
    return (
        kind == "SYSTEM_MESSAGE"
        and row.get("source") == "SYSTEM"
        and (index is None or (type(index) is int and index == 0))
        and isinstance(content, str)
        and _SUBAGENT_BOOTSTRAP_RE.search(content) is not None
    )


def _payload_marks_child(payload: Mapping[str, object], cid: str) -> bool:
    metadata = payload.get("metadata")
    for fields in (payload, metadata):
        if not isinstance(fields, Mapping):
            continue
        for key in ("parentConversationId", "parent_conversation_id", "parentSessionId", "parent_session_id"):
            value = fields.get(key)
            if isinstance(value, str) and value.strip():
                return True
        for key in ("rootConversationId", "root_conversation_id"):
            value = fields.get(key)
            if cid and isinstance(value, str) and value.strip() not in ("", cid):
                return True
        if any(fields.get(key) is True for key in ("isSubagent", "is_subagent", "subagent")):
            return True
        for key in ("subagent", "subagentName", "subagent_name"):
            value = fields.get(key)
            if isinstance(value, str) and value.strip():
                return True
    return False


def is_child_payload(payload: Mapping[str, object]) -> bool:
    cid = payload.get("conversationId") or payload.get("conversation_id") or ""
    if _payload_marks_child(payload, cid):
        return True
    transcript = payload.get("transcriptPath") or payload.get("transcript_path")
    if isinstance(transcript, str) and os.path.isfile(transcript):
        try:
            with open(transcript, "rb") as stream:
                for line in stream:
                    if line.strip():
                        return _is_subagent_bootstrap_row(_parse_transcript_row(line) or {})
        except (OSError, ValueError):
            pass
    return False


@dataclass
class _TranscriptProgress:
    checkpoints: int = 0
    malformed: int = 0
    step_index: int = -1
    step_offset: int = -1
    remote_cmd_count: int = 0
    remote_turn_streak: int = 0
    read_file_count: int = 0
    read_file_unbounded_count: int = 0
    read_file_duplicate_count: int = 0
    read_file_est_bytes: int = 0
    plugin_doc_read_count: int = 0
    reads_since_last_research: int = 0
    last_turn_delta_tokens: int = 0
    last_turn_had_read_file: bool = False
    prev_turn_had_read_file: bool = False
    prev_active_tokens: int = -1
    read_file_over_200_count: int = 0
    seen_read_paths: dict[str, bool] = field(default_factory=dict)
    invoked_subagents: dict[str, bool] = field(default_factory=dict)
    recent_models: dict[str, bool] = field(default_factory=dict)
    is_subagent: bool = False
    seen_first_line: bool = False


_CURSOR_VERSION = 2
_CURSOR_MAX_BYTES = 1024 * 1024


def _cursor_identity(stream, offset, info):
    stream.seek(0)
    digest = hashlib.sha256()
    remaining = offset
    chunk = b""
    while remaining > 0:
        chunk = stream.read(min(remaining, 65536))
        if not chunk:
            return {}
        digest.update(chunk)
        remaining -= len(chunk)
    if not chunk.endswith(b"\n"):
        return {}
    return dict(st_dev=info.st_dev, st_ino=info.st_ino, offset=offset,
                content_sha256=digest.hexdigest())


def _resume_transcript(stream, cursor, info, tail_bytes):
    offset = cursor.get("offset")
    if (cursor.get("version") != _CURSOR_VERSION or cursor.get("tail_bytes") != tail_bytes
            or type(offset) is not int or not 0 < offset < info.st_size
            or cursor.get("st_dev") != info.st_dev or cursor.get("st_ino") != info.st_ino):
        return 0, _TranscriptProgress()
    identity = _cursor_identity(stream, offset, info)
    saved = cursor.get("progress")
    defaults = vars(_TranscriptProgress())
    if (not identity or any(cursor.get(key) != val for key, val in identity.items())
            or not isinstance(saved, dict) or saved.keys() != defaults.keys()
            or any(type(saved[key]) is not type(val) for key, val in defaults.items())
            or not -1 <= saved["step_offset"] < offset
            or any(value < 0 for key, value in saved.items()
                   if type(value) is int and key not in ("step_index", "step_offset", "prev_active_tokens"))
            or any(not isinstance(key, str) or value is not True
                   for mapping in saved.values() if isinstance(mapping, dict) for key, value in mapping.items())):
        return 0, _TranscriptProgress()
    return offset, _TranscriptProgress(**saved)


def _tool_call_id(row: dict) -> str:
    for key in ("id", "tool_call_id", "toolCallId", "call_id"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def read_transcript_telemetry(
    transcript_path: str | Path | None, *, tail_bytes: int = 262144, cursor: dict | None = None,
) -> TranscriptTelemetry:
    path = str(transcript_path) if transcript_path is not None else ""
    exists = False
    read_error = ""
    tail_start = 0
    progress = _TranscriptProgress()
    planner_index = None
    planner = None
    last_model = ""
    pending_calls: list[object] = []
    pending_ids: dict[str, int] = {}
    pending_has_read = False
    errored_indices: set[int] = set()
    matched_ids: set[int] = set()
    next_pos = 0
    cursor_offset = 0
    cursor_progress = None

    def commit_pending_calls() -> None:
        turn_has_tools = turn_has_remote = False
        for pos, call in enumerate(pending_calls):
            if not isinstance(call, dict):
                continue
            turn_has_tools = True
            call_name = call.get("name")
            args = call.get("args", call.get("arguments", {}))
            if not isinstance(args, dict):
                args = {}
            if _is_remote_tool_call(call_name, args):
                progress.remote_cmd_count += 1
                turn_has_remote = True
            elif call_name in ("read_file", "view_file") and pos not in errored_indices:
                read_path = _read_path(args)
                if _is_plugin_doc_path(read_path):
                    progress.plugin_doc_read_count += 1
                elif not _is_excluded_read_path(read_path):
                    progress.read_file_count += 1
                    progress.reads_since_last_research += 1
                    progress.prev_turn_had_read_file = True
                    if read_path:
                        progress.read_file_duplicate_count += read_path in progress.seen_read_paths
                        progress.seen_read_paths[read_path] = True
                    unbounded, estimated_bytes = _read_size_estimate(read_path, args)
                    progress.read_file_over_200_count += (_read_span(args) or 0) > 200
                    progress.read_file_unbounded_count += unbounded
                    progress.read_file_est_bytes += estimated_bytes
            elif call_name == "invoke_subagent":
                type_name = args.get("TypeName", args.get("type_name", args.get("typeName", "")))
                subagent = _unquote_tool_arg(type_name).strip().lower()
                if subagent:
                    progress.invoked_subagents[subagent] = True
                if subagent == "research":
                    progress.reads_since_last_research = 0
        if turn_has_tools:
            progress.remote_turn_streak = progress.remote_turn_streak + 1 if turn_has_remote else 0

    try:
        if path:
            with Path(path).open("rb") as stream:
                exists = True
                info = os.fstat(stream.fileno())
                end = info.st_size
                tail_start = max(0, end - tail_bytes)
                offset, progress = _resume_transcript(stream, cursor or {}, info, tail_bytes)
                resume_offset = offset
                stream.seek(offset)
                planner_markers = (b"CHECKPOINT", b"PLANNER_RESPONSE", b"\\u")
                # A missing result index can make even a successful result relevant
                # to the position of a subsequent error.
                result_markers = planner_markers + (b"GENERIC", b"ERROR")
                while offset < end:
                    line = stream.readline(end - offset)
                    if not line:
                        raise OSError("Transcript was truncated during read")
                    row_offset = offset
                    offset += len(line)
                    complete_line = line.endswith(b"\n")
                    replaying_planner = resume_offset > 0 and row_offset == resume_offset
                    if not replaying_planner and not line.strip():
                        continue
                    is_first_line = not progress.seen_first_line
                    if (len(line) > tail_bytes and row_offset < tail_start
                            and complete_line and not is_first_line and not replaying_planner):
                        markers = result_markers if pending_has_read else planner_markers
                        if (not (pending_has_read and planner_index is None)
                                and not any(marker in line for marker in markers)):
                            continue
                    row = _parse_transcript_row(line)
                    kind = (row.get("type", row.get("step_type", row.get("stepType", row.get("event"))))
                            if row is not None else None)
                    if replaying_planner and kind != "PLANNER_RESPONSE":
                        # A rewrite at the cursor may leave the earlier planner as the latest.
                        cursor.clear()
                        return read_transcript_telemetry(path, tail_bytes=tail_bytes, cursor=cursor)
                    if row is None:
                        progress.malformed += 1
                        progress.seen_first_line = True
                        continue
                    if kind in ("CHECKPOINT", "PLANNER_RESPONSE"):
                        if kind == "PLANNER_RESPONSE":
                            commit_pending_calls()
                            # Prior results are committed, but replay this planner and its results.
                            if cursor is not None and row_offset and complete_line:
                                cursor_offset, cursor_progress = row_offset, vars(progress).copy()
                                # These maps only add keys until the next checkpoint replaces them.
                                cursor_lengths = {key: len(cursor_progress[key]) for key in
                                                  ("seen_read_paths", "invoked_subagents", "recent_models")}
                        pending_calls = []
                        pending_ids = {}
                        pending_has_read = False
                        errored_indices.clear()
                        matched_ids.clear()
                        next_pos = 0
                    if kind == "CHECKPOINT":
                        progress.checkpoints += 1
                        planner = planner_index = None
                        last_model = ""
                        progress.recent_models = {}
                        progress.remote_cmd_count = progress.remote_turn_streak = progress.read_file_count = 0
                        progress.read_file_unbounded_count = progress.read_file_duplicate_count = progress.read_file_est_bytes = 0
                        progress.plugin_doc_read_count = progress.reads_since_last_research = progress.last_turn_delta_tokens = 0
                        progress.last_turn_had_read_file = progress.prev_turn_had_read_file = False
                        progress.prev_active_tokens = -1
                        progress.seen_read_paths = {}
                        progress.read_file_over_200_count = 0
                        progress.invoked_subagents = {}
                    index = row.get("step_index", row.get("stepIndex", row.get("index")))
                    progress.seen_first_line = True
                    if is_first_line:
                        progress.is_subagent = _is_subagent_bootstrap_row(row)
                    if type(index) is int:
                        progress.step_index, progress.step_offset = index, row_offset
                    if kind == "PLANNER_RESPONSE":
                        planner = row
                        planner_index = index if type(index) is int else None
                        model = row.get("model")
                        last_model = model if isinstance(model, str) else ""
                        if last_model.strip():
                            progress.recent_models[last_model] = True
                        input_tokens, cache_read_tokens, _ = _planner_tokens(row)
                        active_tokens = input_tokens + cache_read_tokens
                        if progress.prev_active_tokens >= 0:
                            progress.last_turn_delta_tokens = max(0, active_tokens - progress.prev_active_tokens)
                            progress.last_turn_had_read_file = progress.prev_turn_had_read_file
                        progress.prev_active_tokens = active_tokens
                        progress.prev_turn_had_read_file = False
                        tool_calls = row.get("tool_calls", row.get("toolCalls"))
                        if not isinstance(tool_calls, list):
                            continue
                        pending_calls = tool_calls
                        pending_ids = {
                            call_id: pos for pos, call in enumerate(tool_calls)
                            if isinstance(call, dict) and (call_id := _tool_call_id(call))
                        }
                        pending_has_read = any(
                            isinstance(call, dict) and call.get("name") in ("read_file", "view_file")
                            for call in pending_calls
                        )
                    elif (pending_has_read and kind == "GENERIC"
                          and row.get("source") not in ("SYSTEM", "SYSTEM_SDK", "USER_EXPLICIT")):
                        call_id = _tool_call_id(row)
                        if call_id in pending_ids:
                            pos = pending_ids[call_id]
                            matched_ids.add(pos)
                        elif planner_index is not None and type(index) is int:
                            pos = index - (planner_index + 1)
                            if not 0 <= pos < len(pending_calls):
                                continue
                            next_pos = max(next_pos, pos + 1)
                        else:
                            while next_pos in matched_ids:
                                next_pos += 1
                            if next_pos >= len(pending_calls):
                                continue
                            pos = next_pos
                            next_pos += 1
                        if str(row.get("status", "")).upper() == "ERROR":
                            errored_indices.add(pos)
                if cursor is not None:
                    cursor.clear()
                    if cursor_progress is not None:
                        identity = _cursor_identity(stream, cursor_offset, info)
                        final_info = os.fstat(stream.fileno())
                        if identity and (final_info.st_size, final_info.st_mtime_ns, final_info.st_ctime_ns) == (
                            info.st_size, info.st_mtime_ns, info.st_ctime_ns
                        ):
                            for key, length in cursor_lengths.items():
                                cursor_progress[key] = dict.fromkeys(islice(cursor_progress[key], length), True)
                            cursor.update(identity, version=_CURSOR_VERSION, tail_bytes=tail_bytes,
                                          progress=cursor_progress)
                commit_pending_calls()
    except FileNotFoundError:
        if exists:
            read_error = "Transcript disappeared during read"
    except (OSError, ValueError) as exc:
        read_error = f"Transcript read failed ({type(exc).__name__})"

    degraded_reason = read_error or ("Malformed transcript rows" if progress.malformed else "")
    if read_error and cursor is not None:
        cursor.clear()
    if degraded_reason:
        quality = "degraded"
    elif not exists:
        quality = "missing"
    else:
        quality = "ok" if planner is not None else "no_planner"

    input_tokens, cache_read_tokens, output_tokens = _planner_tokens(planner) if planner is not None else (0, 0, 0)
    return TranscriptTelemetry(
        transcript_path=path,
        exists=exists,
        active_tokens=input_tokens + cache_read_tokens,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read_tokens,
        output_tokens=output_tokens,
        active_model=last_model,
        recent_models=tuple(progress.recent_models),
        checkpoint_count=progress.checkpoints,
        checkpoint_epoch=progress.checkpoints,
        last_step_index=progress.step_index if progress.step_offset >= tail_start else None,
        last_planner_step_index=planner_index,
        malformed_lines=progress.malformed,
        remote_cmd_count=progress.remote_cmd_count,
        remote_turn_streak=progress.remote_turn_streak,
        read_file_count=progress.read_file_count,
        invoked_subagents=tuple(progress.invoked_subagents),
        is_subagent=progress.is_subagent,
        read_file_unbounded_count=progress.read_file_unbounded_count,
        read_file_duplicate_count=progress.read_file_duplicate_count,
        read_file_est_bytes=progress.read_file_est_bytes,
        plugin_doc_read_count=progress.plugin_doc_read_count,
        last_turn_delta_tokens=progress.last_turn_delta_tokens,
        last_turn_had_read_file=progress.last_turn_had_read_file,
        reads_since_last_research=progress.reads_since_last_research,
        read_file_distinct_count=len(progress.seen_read_paths),
        read_file_over_200_count=progress.read_file_over_200_count,
        telemetry_quality=quality,
        degraded_reason=degraded_reason,
    )


def resolve_model_context_limit(models: Iterable[str], cfg: Mapping[str, object]) -> int:
    rules = cfg["context_limit_rules"]
    limits = []
    for model in models:
        if not model.strip():
            continue
        for rule in rules:
            if re.search(rule["pattern"], model, re.IGNORECASE):
                limits.append(int(rule["limit"]))
                break
        else:
            limits.append(int(cfg["default_context_limit"]))
    return min(limits, default=int(cfg["default_context_limit"]))


def resolve_model_tier_fallback(model_id: str, cfg: Mapping[str, object]) -> str:
    for rule in cfg["model_tier_fallbacks"]:
        if re.search(rule["pattern"], model_id, re.IGNORECASE):
            return rule["tier"]
    return "flash"


def evaluate_context_band(
    telemetry: TranscriptTelemetry, cfg: Mapping[str, object], *, model_hint: str = ""
) -> ContextAssessment:
    models = telemetry.recent_models
    if not models and model_hint and model_hint.lower() != "auto":
        models = (model_hint,)
    limit = resolve_model_context_limit(models, cfg)
    prefix = "large_window_" if limit >= int(cfg["large_window_min_tokens"]) else ""
    soft = cfg.get("soft_tokens_override") or min(
        int(cfg[f"{prefix}soft_cap_tokens"]), int(limit * float(cfg[f"{prefix}soft_ratio"]))
    )
    hard = cfg.get("hard_tokens_override") or min(
        int(cfg[f"{prefix}hard_cap_tokens"]), int(limit * float(cfg[f"{prefix}hard_ratio"]))
    )
    soft = max(1, int(soft))
    hard = max(soft, int(hard))
    emergency = max(hard, int(limit * float(cfg["emergency_ratio"])))
    active = telemetry.active_tokens

    band = "ok"
    for threshold, name in ((emergency, "emergency"), (hard, "hard"), (soft, "soft")):
        if active >= threshold:
            band = name
            break
    return ContextAssessment(
        active_tokens=active,
        context_limit=limit,
        utilization_ratio=active / limit,
        soft_threshold=soft,
        hard_threshold=hard,
        emergency_threshold=emergency,
        band=band,
        checkpoint_count=telemetry.checkpoint_count,
        checkpoint_epoch=telemetry.checkpoint_epoch,
        checkpoint_fatigue=telemetry.checkpoint_count >= int(cfg["checkpoint_fatigue_count"]),
        headroom_to_auto_compact=max(0, int(limit * 0.85) - active),
        active_model=telemetry.active_model,
        recent_models=telemetry.recent_models,
    )


def handoff_state_dir(environ: Mapping[str, str] | None = None, *, create: bool = True) -> Path:
    fallback = Path("/tmp/codex-orchestrator/handoff-state")
    plugin_data = plugin_data_dir(environ, fallback_subdir=fallback.name)
    path = fallback if plugin_data == fallback else plugin_data / "handoff_state"
    if create:
        return ensure_private_dir(path)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Handoff state directory must be owned by the current user and private")
    return path


def state_file_path(
    conversation_id: str, *, environ: Mapping[str, str] | None = None, create: bool = True
) -> Path:
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", conversation_id.strip())
    if name in ("", ".", ".."):
        raise ValueError("invalid conversation ID")
    return handoff_state_dir(environ, create=create) / f"{name}.json"


def hash_user_input(text: str) -> str:
    if isinstance(text, str) and text.strip():
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
    return ""


def chain_position_from_tags(tags: object) -> dict[str, str | int]:
    position = {}
    if isinstance(tags, list):
        for tag in tags:
            if not isinstance(tag, str):
                continue
            key, _, value = tag.partition(":")
            if key == "chain" and re.fullmatch(r"[A-Za-z0-9_.-]+", value) and value not in (".", ".."):
                position["chain_id"] = value
            elif key == "hop" and re.fullmatch(r"[0-9]{1,18}", value) and int(value) > 0:
                position["hop_index"] = int(value)
            elif key == "handoff-mode" and value in ("auto", "propose"):
                position["chain_handoff_mode"] = value
    return position


@contextmanager
def conversation_state_lock(
    conversation_id: str, *, environ: Mapping[str, str] | None = None
) -> Iterator[None]:
    path = state_file_path(conversation_id, environ=environ)
    lock_path = path.with_name(path.name + ".lock")
    while True:
        fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            info = os.fstat(fd)
            if not _lock_is_current(lock_path, info):
                continue
            if info.st_mtime < time.time() - _LOCK_REFRESH_SECONDS:
                try:
                    os.utime(fd, None)
                except OSError:
                    pass
            yield
            return
        finally:
            os.close(fd)


def _lock_is_current(path: Path, info: os.stat_result) -> bool:
    # A waiter can open the old inode just before GC unlinks it.
    try:
        return os.path.samestat(info, path.lstat())
    except FileNotFoundError:
        return False


def _stale_regular_file(path: Path, cutoff: float) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff


def prune_stale_conversation_state(
    *, environ: Mapping[str, str] | None = None, exclude: str = "",
) -> None:
    """Prune seven-day-old state during handoff creation without waiting on active sessions."""
    try:
        directory = handoff_state_dir(environ, create=False)
        excluded = state_file_path(exclude, environ=environ, create=False) if exclude else None
        candidates = list(directory.glob("*.json"))
    except (OSError, ValueError):
        return
    cutoff = time.time() - _STATE_RETENTION_SECONDS
    for path in candidates:
        try:
            if path == excluded or not _stale_regular_file(path, cutoff):
                continue
            lock_path = path.with_name(path.name + ".lock")
            flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(lock_path, flags | os.O_CREAT | os.O_EXCL, 0o600)
                created = True
            except FileExistsError:
                fd = os.open(lock_path, flags)
                created = False
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = os.fstat(fd)
                if (stat.S_ISREG(info.st_mode) and (created or info.st_mtime < cutoff)
                        and _lock_is_current(lock_path, info) and _stale_regular_file(path, cutoff)):
                    path.unlink()
                    lock_path.unlink()
            finally:
                os.close(fd)
        except OSError:
            continue


class ConversationStateError(ValueError):
    pass


def load_conversation_state(
    conversation_id: str, *, environ: Mapping[str, str] | None = None, create: bool = True,
    strict: bool = False,
) -> dict:
    return _migrate_conversation_state(
        _read_conversation_state(conversation_id, environ=environ, create=create, strict=strict) or {}
    )


def _read_conversation_state(conversation_id, *, environ, create, strict) -> dict | None:
    try:
        path = state_file_path(conversation_id, environ=environ, create=create)
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("Conversation state must be a JSON object")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        if strict:
            raise ConversationStateError(f"Cannot read conversation state ({type(exc).__name__})") from exc
        return None
    return state


def _migrate_conversation_state(state: dict) -> dict:
    for prefix in ("last_seen_user", "handed_off_turn"):
        key = f"{prefix}_input"
        if key in state:
            state.setdefault(f"{prefix}_hash", hash_user_input(state.pop(key)))
            if prefix == "handed_off_turn" and state.get("handed_off") is True:
                state.setdefault("post_handoff_turn_active", True)
    return state


def save_conversation_state(
    conversation_id: str, state: Mapping[str, object], *, environ: Mapping[str, str] | None = None
) -> Path:
    path = state_file_path(conversation_id, environ=environ)
    _save_private_json(path, state)
    return path


def _save_private_json(path: Path, state: Mapping[str, object]) -> None:
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
    )
    temporary = Path(stream.name)
    try:
        with stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(dict(state), stream, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def update_conversation_state(
    conversation_id: str, updater: Callable[[dict], T], *, environ: Mapping[str, str] | None = None
) -> tuple[dict, T]:
    with conversation_state_lock(conversation_id, environ=environ):
        persisted = _read_conversation_state(conversation_id, environ=environ, create=True, strict=True)
        state = _migrate_conversation_state(deepcopy(persisted) if persisted is not None else {})
        result = updater(state)
        if state != persisted:
            save_conversation_state(conversation_id, state, environ=environ)
        return state, result


def read_conversation_telemetry(
    transcript_path: str | Path | None, conversation_id: str, *,
    environ: Mapping[str, str], write_cursor: bool = True,
) -> TranscriptTelemetry:
    if not transcript_path or not conversation_id:
        return read_transcript_telemetry(transcript_path)
    cursor_path = None
    cursor = {}
    try:
        state_path = state_file_path(conversation_id, environ=environ, create=False)
        cursor_path = state_path.with_suffix(".json.cursor")
        with cursor_path.open("rb") as handle:
            data = handle.read(_CURSOR_MAX_BYTES + 1)
        if len(data) <= _CURSOR_MAX_BYTES:
            saved = json.loads(data)
            if isinstance(saved, dict):
                cursor = saved
    except (OSError, ValueError, RecursionError):
        pass
    result = read_transcript_telemetry(transcript_path, cursor=cursor)
    if write_cursor and cursor:
        try:
            if cursor_path is None:
                state_path = state_file_path(conversation_id, environ=environ)
                cursor_path = state_path.with_suffix(".json.cursor")
            if len(json.dumps(cursor, ensure_ascii=False).encode("utf-8")) <= _CURSOR_MAX_BYTES:
                _save_private_json(cursor_path, cursor)
        except (OSError, ValueError, RecursionError):
            pass
    return result


def language_server_url(environ: Mapping[str, str]) -> str:
    address = environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    if "://" not in address:
        address = "http://" + address
    try:
        target = urlsplit(address)
        host = target.hostname
        port = target.port
        authority = re.fullmatch(r"(\[[^\[\]]+\]|[^:\[\]]+)(?::[0-9]+)?", target.netloc)
        if (target.scheme not in ("http", "https") or not host or target.username is not None
                or not authority or authority[1].strip("[]").lower() != host.lower()
                or port == 0 or "?" in address or "#" in address
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in address)):
            raise ValueError
    except ValueError:
        raise ValueError("Invalid Language Server address") from None
    if environ.get("CODEX_HANDOFF_ALLOW_NONLOCAL_LS", "").strip().lower() not in ("1", "true", "yes", "on"):
        if host != "localhost":
            try:
                is_loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                is_loopback = False
            if not is_loopback:
                raise ValueError("Language Server address must use a loopback host")
    return address.rstrip("/")
