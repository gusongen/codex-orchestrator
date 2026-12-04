"""Bounded, read-only projections of Codex events and attempt artifacts."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from threading import Lock

from . import env, live_state
from .live_state import reject_json_constant, utc_timestamp

_REDACTED = "[REDACTED]"
# Match shell word fragments, including adjacent quoted segments and escaped whitespace.
_WORD = r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*"| '[^'\r\n]*' | \\[^\r\n] | [^\s"'\\;&|<>])+"""
_VALUE = rf"""(?:{_WORD}(?:"[^\r\n]*|'[^\r\n]*)?|"[^\r\n]*|'[^\r\n]*)"""
_ARG_SPACE = r"(?:[ \t]|\\\r?\n)"
_ARG_SEPARATOR = rf"(?:{_ARG_SPACE}*={_ARG_SPACE}*|{_ARG_SPACE}+)"
_ESCAPED_QUOTE = r"""(?P<quote>\\["'])(?:(?!(?P=quote))[^\r\n])*(?P=quote)"""
_CREDENTIAL_WORD = rf"""(?:{_ESCAPED_QUOTE} | "(?:\\[\s\S]|[^"\\])*" | '[^']*' |
    \\(?:\r\n|[\s\S]) | [^\s"'\\;&|<>])+"""
_CREDENTIAL_VALUE = rf"""(?:{_CREDENTIAL_WORD}(?:"[^\r\n]*|'[^\r\n]*)?|"[^\r\n]*|'[^\r\n]*)"""
_CURL_CREDENTIAL = re.compile(
    rf"""(?<![\w-])(?P<prefix>(?P<flag_quote>\\?["'])?(?:
        --(?:proxy-)?user(?:(?P=flag_quote))?{_ARG_SEPARATOR}
        |(?P<short>-[uU])(?P<separator>(?:(?P=flag_quote))?{_ARG_SEPARATOR})?
    ))(?P<value>{_CREDENTIAL_VALUE})""", re.VERBOSE,
)
_COMMAND_TOKEN = re.compile(
    rf"{_ARG_SPACE}+|(?P<boundary>&&|\|\||[;|\n])|(?P<word>{_CREDENTIAL_VALUE})", re.VERBOSE,
)
_SENSITIVE_FLAG = re.compile(
    rf"""(?P<prefix>(?<![\w-])--(?:token|api-key|apikey|password|passwd|secret|auth|bearer)
        ["']?{_ARG_SEPARATOR})(?P<value>{_VALUE})""", re.IGNORECASE | re.VERBOSE,
)
_HEADER = re.compile(
    rf"""(?P<prefix>(?<![\w-])(?:--header["']?{_ARG_SEPARATOR}|-H(?:["']?{_ARG_SEPARATOR})?))
        (?P<value>{_VALUE})""", re.VERBOSE,
)
_SENSITIVE_HEADER = re.compile(r"""^[\s"'\\$]*(?:authorization|cookie|x-api-key|x-auth(?:-[\w-]+)?)[\s"'\\]*:""", re.I)
_UNQUOTED_HEADER_TAIL = re.compile(r"[^;|&<>\r\n]*")
_ASSIGNMENT = re.compile(
    rf"""(?<![\w-])(?:(?P<double>")|(?P<single>'))?(?P<key>[A-Za-z_][A-Za-z0-9_]*)=
        (?(double)(?:\\[^\r\n]|[^"\\\r\n])*"|(?(single)[^'\r\n]*'|{_VALUE}))""", re.VERBOSE,
)
_SENSITIVE_KEY = re.compile(r"token|secret|password|passwd|api_?key|auth|cookie|credential", re.I)
_USAGE_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
               "reasoning_output_tokens")
_CACHE_LIMIT = 64
_CACHE_TTL_S = 300
_CACHE_LOCK = Lock()
_ARTIFACT_LIMIT = 262144
_STDERR_LIMIT = 16384
_SUMMARY_FIELDS = (
    "status", "exit_code", "codex_exit_code", "duration_s", "failure_category", "commands", "cmd_output_kb",
    "budget_exceeded", "budget_utilization", "structured", "structured_valid", "worktree", "review_engine",
    "review_target", "resume_bloat_warning",
)
_VERIFICATION_FIELDS = ("ok", "exit_code", "timed_out", "cancelled", "duration_s")
_VIOLATION_FIELDS = ("protected_violations", "allowed_violations")


class InvalidOffsetError(ValueError):
    status_code = 400
    code = "invalid_offset"


class ResetRequiredError(ValueError):
    status_code = 409
    code = "reset_required"

    def __init__(self, generation):
        super().__init__("Events generation or size changed")
        self.generation = generation


def _mask_headers(text):
    parts = []
    previous = 0
    for match in _HEADER.finditer(text):
        if match.start() < previous:
            continue
        value = match["value"]
        if _SENSITIVE_HEADER.match(value):
            end = match.end()
            if not value.startswith(('"', "'", "\\'", '\\"', "$'", '$"')):
                end = _UNQUOTED_HEADER_TAIL.match(text, end).end()
            parts.extend((text[previous:match.start()], match["prefix"], _REDACTED))
            previous = end
    parts.append(text[previous:])
    return "".join(parts)


def _mask_assignment(match):
    if not _SENSITIVE_KEY.search(match["key"]):
        return match[0]
    quote = match["double"] or match["single"] or ""
    return f"{quote}{match['key']}={_REDACTED}{quote}"


def _mask_curl_segment(text, words, offset):
    command_start = None
    name = ""
    for word in words:
        candidate = word[0].strip("\"'").rsplit("/", 1)[-1]
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", word[0]) or candidate in ("command", "env", "exec", "sudo"):
            continue
        command_start, name = word.start(), candidate
        break
    invokes_curl = name.lower() in ("curl", "curl.exe")

    def mask(match):
        value = match["value"]
        separator = match["separator"]
        if (not match["short"] or invokes_curl or ":" in value
                or separator and "=" in separator
                or not separator and value.startswith(('"', "'", '\\"', "\\'"))):
            return match["prefix"] + _REDACTED
        return match[0]

    if name in ("bash", "dash", "ksh", "sh", "zsh"):
        # A shell's -c argument has its own command boundaries.
        for option, script in zip(words, words[1:]):
            if option.start() > command_start and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", option[0]):
                value = script[0]
                if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                    start, end = script.start() - offset + 1, script.end() - offset - 1
                    return (_CURL_CREDENTIAL.sub(mask, text[:start])
                            + _mask_curl_credentials(text[start:end])
                            + _CURL_CREDENTIAL.sub(mask, text[end:]))
                break
    return _CURL_CREDENTIAL.sub(mask, text)


def _mask_curl_credentials(text):
    if not any(flag in text for flag in ("--proxy-user", "-u", "-U")):
        return text
    parts = []
    start = 0
    words = []
    for token in _COMMAND_TOKEN.finditer(text):
        if token["boundary"]:
            parts.extend((_mask_curl_segment(text[start:token.start()], words, start), token[0]))
            start = token.end()
            words.clear()
        elif token["word"]:
            words.append(token)
    parts.append(_mask_curl_segment(text[start:], words, start))
    return "".join(parts)


def redact_untrusted_text(text, *, mask_cli_args=False):
    if mask_cli_args:
        text = _mask_curl_credentials(text)
        text = _mask_headers(text)
        text = _SENSITIVE_FLAG.sub(lambda match: match["prefix"] + _REDACTED, text)
        text = _ASSIGNMENT.sub(_mask_assignment, text)
    return env.redact_secrets(text)


def truncate_utf8(text, max_bytes):
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        return encoded[:max_bytes].decode("utf-8", errors="ignore"), True
    return encoded.decode("utf-8"), False


def _text(value):
    return value if isinstance(value, str) else ""


def _integer(value):
    return value if type(value) is int else None


def _preview(value, max_bytes):
    return truncate_utf8(redact_untrusted_text(_text(value), mask_cli_args=True), max_bytes)


def _short(value):
    return _preview(value, 256)[0]


def _text_bytes(value):
    return len(_text(value).encode("utf-8", errors="replace"))


def _reasoning_text(item):
    text = _text(item.get("text"))
    if text.strip():
        return text
    summary = item.get("summary")
    if isinstance(summary, list):
        parts = []
        for part in summary:
            value = part.get("text") if isinstance(part, dict) else part
            if isinstance(value, str):
                parts.append(value)
        return "\n".join(parts)
    return _text(summary)


def _item_event(event_type, item):
    completed = event_type == "item.completed"
    suffix = "completed" if completed else "started"
    item_id = _short(item.get("id"))
    item_type = item.get("type")
    if item_type == "command_execution":
        command, truncated = _preview(item.get("command"), 512)
        event = {
            "kind": f"command_{suffix}", "item_id": item_id, "status": _short(item.get("status")),
            "exit_code": _integer(item.get("exit_code")), "command": command, "command_truncated": truncated,
        }
        if completed:
            output = item.get("aggregated_output", item.get("output"))
            preview, truncated = _preview(output, 4096)
            event.update(output_preview=preview, output_bytes=_text_bytes(output), output_truncated=truncated)
        return event
    if item_type == "file_change":
        raw = item.get("changes")
        raw = raw if isinstance(raw, list) else []
        changes = [{"kind": _short(change.get("kind")), "path": _preview(change.get("path"), 1024)[0]}
                   for change in raw[:100] if isinstance(change, dict)]
        return {"kind": f"file_change_{suffix}", "item_id": item_id, "status": _short(item.get("status")),
                "changes": changes, "total_changes": len(raw), "truncated": len(raw) > 100}
    if completed and item_type == "agent_message":
        value = item.get("text")
        text, truncated = _preview(value, 32768)
        return {"kind": "agent_message", "item_id": item_id, "text": text,
                "text_bytes": _text_bytes(value), "truncated": truncated}
    if completed and item_type == "reasoning":
        value = _reasoning_text(item)
        if not value.strip():
            return None
        text, truncated = _preview(value, 4096)
        return {"kind": "reasoning", "item_id": item_id, "text": text,
                "text_bytes": _text_bytes(value), "truncated": truncated}
    if completed and item_type == "error":
        error = item.get("error")
        nested = error.get("message") if isinstance(error, dict) else error
        value = _text(item.get("message")) or _text(nested) or item.get("text")
        message, truncated = _preview(value, 1024)
        return {"kind": "error", "item_id": item_id, "message": message, "truncated": truncated}
    return None


def _project(event):
    event_type = event.get("type")
    if event_type == "thread.started":
        thread_id = event.get("thread_id")
        return {"kind": "thread_started", "thread_id": _short(thread_id) if isinstance(thread_id, str) else None}
    if event_type == "turn.started":
        return {"kind": "turn_started"}
    if event_type == "turn.completed":
        usage = event.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        return {"kind": "turn_completed", "usage": {key: _integer(usage.get(key)) for key in _USAGE_KEYS}}
    if event_type == "error" or event_type == "turn.failed":
        error = event.get("error")
        value = error.get("message") if isinstance(error, dict) else error
        message, truncated = _preview(event.get("message", value), 1024)
        return {"kind": "error", "message": message, "truncated": truncated}
    if event_type == "item.started" or event_type == "item.completed":
        item = event.get("item")
        if isinstance(item, dict):
            projected = _item_event(event_type, item)
            if projected is not None:
                return projected
    return {"kind": "other", "event_type": _short(event_type)}


def _scalar(value):
    return value is None or type(value) in (bool, int) or (type(value) is float and math.isfinite(value))


def _project_scalars(record, keys, max_bytes=256):
    projected = {}
    for key in keys:
        if key in record:
            value = record[key]
            if isinstance(value, str):
                projected[key] = _preview(value, max_bytes)[0]
            elif _scalar(value):
                projected[key] = value
    return projected


def _project_provenance(record):
    projected = _project_scalars(record, ("scope",))
    for key in ("model", "reasoning_effort"):
        value = record.get(key)
        if isinstance(value, dict):
            projected[key] = _project_scalars(value, ("source", "value"))
    return projected


def _preview_list(values, count, max_bytes):
    return [_preview(value, max_bytes)[0] for value in values[:count] if isinstance(value, str)]


def _project_violations(record):
    return {key: _preview_list(record[key], 100, 512)
            for key in _VIOLATION_FIELDS if isinstance(record.get(key), list)}


def _project_failure(record):
    remaining = 128

    def visit(value, depth):
        nonlocal remaining
        remaining -= 1
        if isinstance(value, str):
            return _preview(value, 4096)[0]
        if _scalar(value):
            return value
        if depth == 0 or not isinstance(value, (list, dict)):
            return None
        if isinstance(value, list):
            values = []
            for item in value:
                if not remaining:
                    break
                values.append(visit(item, depth - 1))
            return values
        fields = {}
        for key, item in value.items():
            if not remaining:
                break
            # Preserve credential masking when the key and value came from separate JSON strings.
            if isinstance(item, str) and _SENSITIVE_KEY.search(key):
                item = _REDACTED
            fields[_short(key)] = visit(item, depth - 1)
        return fields

    return visit(record, 4)


def _project_summary(record):
    summary = _project_scalars(record, _SUMMARY_FIELDS, 512)
    modified = record.get("modified_files")
    if type(modified) is int:
        summary["modified_files"] = modified
    elif isinstance(modified, list):
        summary["modified_files"] = _preview_list(modified, 100, 512)
    patch = record.get("patch")
    if isinstance(patch, dict):
        projected = {}
        for key, limit in (("basis", 64), ("capture_status", 64), ("reason", 256)):
            if isinstance(patch.get(key), str):
                projected[key] = _preview(patch[key], limit)[0]
        for key, value_type in (("custody_verified", bool), ("partial", bool), ("patch_bytes", int)):
            if type(patch.get(key)) is value_type:
                projected[key] = patch[key]
        if isinstance(patch.get("changed_files"), list):
            projected["changed_files"] = _preview_list(patch["changed_files"], 100, 512)
        summary["patch"] = projected
    tokens = record.get("tokens")
    if isinstance(tokens, dict):
        summary["tokens"] = {key: tokens[key] for key in ("input", "cached", "uncached_input", "output", "reasoning")
                             if type(tokens.get(key)) is int}
    provenance = record.get("provenance")
    if isinstance(provenance, dict):
        summary["provenance"] = _project_provenance(provenance)
    reasons = record.get("resume_bloat_reasons")
    if isinstance(reasons, list):
        summary["resume_bloat_reasons"] = _preview_list(reasons, 16, 256)
    failure = record.get("failure_summary")
    if isinstance(failure, (str, dict)):
        summary["failure_summary"] = _project_failure(failure)
    tdd = record.get("tdd")
    if isinstance(tdd, dict):
        summary["tdd"] = _project_scalars(tdd, ("enabled", "red_ok", "green_ok", "status"))
    policy = record.get("path_policy")
    if isinstance(policy, dict):
        summary["path_policy"] = _project_violations(policy)
    return summary


def _project_argv(raw):
    values = [value for value in raw[:64] if isinstance(value, str)]
    # Redact with shell argument boundaries intact so flags can consume their following values.
    redacted = redact_untrusted_text(shlex.join(values), mask_cli_args=True)
    try:
        return _preview_list(shlex.split(redacted), 64, 512)
    except ValueError:
        return [_REDACTED]


def _project_verification_run(record, fields, tail_limit):
    projected = _project_scalars(record, fields)
    argv = record.get("argv")
    if isinstance(argv, list):
        projected["argv"] = _project_argv(argv)
    for stream in ("stdout", "stderr"):
        tail_key, flag_key = f"{stream}_tail", f"{stream}_truncated"
        if isinstance(record.get(tail_key), str):
            projected[tail_key], truncated = _preview(record[tail_key], tail_limit)
            projected[flag_key] = truncated or record.get(flag_key) is True
        elif type(record.get(flag_key)) is bool:
            projected[flag_key] = record[flag_key]
    return projected


def _project_verification(record):
    verification = _project_verification_run(
        record, _VERIFICATION_FIELDS + ("status", "trust_mode", "home_isolated", "non_git", "policy_source"),
        _STDERR_LIMIT,
    )
    verification.update(_project_violations(record))
    for key, limit in (("cwd_rel", 512), ("error", 2048)):
        if isinstance(record.get(key), str):
            verification[key] = _preview(record[key], limit)[0]
    for key in ("red", "green"):
        check = record.get(key)
        if isinstance(check, dict):
            projected = _project_verification_run(check, _VERIFICATION_FIELDS + ("outcome",), 8192)
            outcome = check.get("outcome")
            if isinstance(outcome, dict):
                projected["outcome"] = _project_scalars(
                    outcome, ("collected", "skipped", "collection_error", "failed", "errors",
                              "red_valid", "green_valid", "reason"),
                )
            verification[key] = projected
        flag = f"{key}_ok"
        if type(record.get(flag)) is bool:
            verification[flag] = record[flag]
    return verification


def _read_patch(stream, size):
    raw = stream.read(_ARTIFACT_LIMIT + 1)
    text, truncated = _preview(raw.decode("utf-8", errors="replace"), _ARTIFACT_LIMIT)
    return {"text": text, "total_bytes": size, "truncated": truncated or len(raw) > _ARTIFACT_LIMIT}


def _read_stderr(stream, size):
    tail_cut = size > _STDERR_LIMIT
    if tail_cut:
        stream.seek(size - _STDERR_LIMIT)
    raw = stream.read(_STDERR_LIMIT)
    if tail_cut:
        _, newline, rest = raw.partition(b"\n")
        if newline:
            raw = rest
    text, truncated = _preview(raw.decode("utf-8", errors="replace"), _STDERR_LIMIT)
    return {"text": text, "total_bytes": size, "truncated": tail_cut or truncated}


def read_run_artifacts(index_entry, *, run_id):
    """Return bounded public artifacts and metadata for the descriptors that supplied them."""
    payload = {"v": 1, "run_id": run_id}
    fingerprint = []
    for section, filename, project in (
        ("summary", "summary.json", _project_summary),
        ("verification", "verification.json", _project_verification),
        ("patch", "changes.patch", _read_patch),
        ("stderr", "stderr.log", _read_stderr),
    ):
        value = identity = None
        try:
            with os.fdopen(live_state.open_attempt_file(index_entry, filename), "rb", buffering=0) as stream:
                info = os.fstat(stream.fileno())
                identity = (filename, info.st_ino, info.st_size, info.st_mtime_ns)
                if filename.endswith(".json"):
                    value = project(live_state.read_artifact_json(stream, info.st_size))
                else:
                    value = project(stream, info.st_size)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            pass
        payload[section] = value
        fingerprint.append(identity)
    return payload, tuple(fingerprint)


@dataclass
class _Continuation:
    scan_pos: int
    max_line_bytes: int
    touched: float
    data: bytearray = field(default_factory=bytearray)
    oversized: bool = False

    def append(self, chunk, line_start):
        self.scan_pos += len(chunk)
        if self.scan_pos - line_start > self.max_line_bytes:
            self.oversized = True
            self.data.clear()
        elif not self.oversized:
            self.data.extend(chunk)


def _complete_event(state, line_start):
    end = state.scan_pos
    if state.oversized:
        event = {"kind": "oversized_event", "raw_bytes": end - line_start}
    else:
        try:
            raw = json.loads(state.data.decode("utf-8", errors="replace"), parse_constant=reject_json_constant)
            if not isinstance(raw, dict):
                raise ValueError("Expected an event object")
        except (ValueError, RecursionError):
            event = {"kind": "malformed_event", "raw_bytes": end - line_start}
        else:
            event = _project(raw)
    return dict(event, start_offset=line_start, end_offset=end)


def _cached_line(cache, key, max_line_bytes, now, size):
    with _CACHE_LOCK:
        for entry, value in tuple(cache.items()):
            if now - value.touched >= _CACHE_TTL_S:
                del cache[entry]
        state = cache.pop(key, None)
    if state is None or state.max_line_bytes != max_line_bytes or state.scan_pos > size:
        return _Continuation(key[1], max_line_bytes, now)
    state.touched = now
    return state


def _remember(cache, key, state):
    if state.scan_pos == key[1]:
        return
    with _CACHE_LOCK:
        current = cache.get(key)
        if current is not None and current.max_line_bytes == state.max_line_bytes and current.scan_pos > state.scan_pos:
            return
        cache.pop(key, None)
        while len(cache) >= _CACHE_LIMIT:
            cache.pop(next(iter(cache)))
        cache[key] = state


def _json_size(value):
    return len(json.dumps(value).encode("utf-8"))


def read_events_page(events_fd, *, run_id, offset=0, expected_generation=None, max_scan_bytes=262144,
                     max_events=128, max_response_bytes=131072, max_line_bytes=1048576,
                     continuation_cache=None, terminal=False, now=None):
    """Read a page without moving the descriptor offset. Retain a cache across split-line polls."""
    if type(offset) is not int or offset < 0:
        raise InvalidOffsetError("Events offset must be a nonnegative integer")
    if min(max_scan_bytes, max_events, max_response_bytes, max_line_bytes) < 1:
        raise ValueError("Events page limits must be positive")
    info = os.fstat(events_fd)
    generation = f"{run_id}:{info.st_dev}:{info.st_ino}"
    if (expected_generation is not None and expected_generation != generation) or offset > info.st_size:
        raise ResetRequiredError(generation)
    if offset and os.pread(events_fd, 1, offset - 1) != b"\n":
        raise InvalidOffsetError("Events offset must follow a newline")

    now = time.time() if now is None else now
    page = {
        "v": 1, "run_id": run_id, "generation": generation, "offset": offset, "next_offset": offset,
        "has_more": False, "incomplete_tail": False, "as_of": utc_timestamp(now),
        "idle_s": round(max(0.0, now - info.st_mtime), 3), "events": [],
    }
    base_size = _json_size(page)
    if base_size > max_response_bytes:
        raise ValueError("Events response budget is smaller than the page envelope")

    cache = continuation_cache if continuation_cache is not None else {}
    line_start = offset
    state = _cached_line(cache, (generation, offset), max_line_bytes, now, info.st_size)
    read_size = min(max_scan_bytes, info.st_size - state.scan_pos)
    chunk = os.pread(events_fd, read_size, state.scan_pos) if read_size else b""
    if len(chunk) < read_size:
        # The file shrank after the snapshot. Retry against its current size.
        raise ResetRequiredError(generation)
    unscanned = state.scan_pos + len(chunk) < info.st_size
    last_newline = chunk.rfind(b"\n")
    pos = event_bytes = 0
    while pos < len(chunk):
        newline = chunk.find(b"\n", pos)
        if newline == -1:
            state.append(chunk[pos:], line_start)
            break
        end = newline + 1
        state.append(chunk[pos:end], line_start)
        event = _complete_event(state, line_start)
        size = event_bytes + _json_size(event) + (2 if page["events"] else 0)
        has_more = unscanned or end <= last_newline
        incomplete_tail = terminal and not has_more and end < len(chunk)
        envelope_size = base_size + len(str(state.scan_pos)) - len(str(offset))
        envelope_size -= int(has_more) + int(incomplete_tail)
        if envelope_size + size > max_response_bytes:
            page["has_more"] = True
            return page
        page["events"].append(event)
        event_bytes = size
        line_start = page["next_offset"] = state.scan_pos
        state = _Continuation(line_start, max_line_bytes, now)
        pos = end
        if len(page["events"]) == max_events:
            page.update(has_more=has_more, incomplete_tail=incomplete_tail)
            return page

    _remember(cache, (generation, line_start), state)
    page["has_more"] = state.scan_pos < info.st_size
    page["incomplete_tail"] = terminal and not page["has_more"] and state.scan_pos > line_start
    return page
