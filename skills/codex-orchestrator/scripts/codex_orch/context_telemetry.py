"""Read transcript context usage and persist per-conversation handoff state."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypeVar

from .env import ensure_private_dir, plugin_data_dir

T = TypeVar("T")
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

        # Orchestrator helpers and shells running scripts are outside this command allowlist.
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


def read_transcript_telemetry(
    transcript_path: str | Path | None, *, tail_bytes: int = 262144
) -> TranscriptTelemetry:
    path = str(transcript_path) if transcript_path is not None else ""
    exists = False
    checkpoints = malformed = 0
    step_index = planner_index = None
    planner = None
    last_model = ""
    recent_models: dict[str, None] = {}
    remote_cmd_count = remote_turn_streak = read_file_count = 0
    read_file_unbounded_count = read_file_duplicate_count = read_file_est_bytes = 0
    plugin_doc_read_count = reads_since_last_research = last_turn_delta_tokens = 0
    last_turn_had_read_file = prev_turn_had_read_file = False
    prev_active_tokens = None
    read_file_over_200_count = 0
    seen_read_paths: set[str] = set()
    invoked_subagents: dict[str, None] = {}
    is_subagent = False
    seen_first_line = False
    pending_calls: list[object] = []
    pending_has_read = False
    errored_indices: set[int] = set()
    next_pos = 0

    def commit_pending_calls() -> None:
        nonlocal remote_cmd_count, remote_turn_streak, read_file_count, reads_since_last_research
        nonlocal read_file_duplicate_count, read_file_unbounded_count, read_file_est_bytes
        nonlocal read_file_over_200_count
        nonlocal plugin_doc_read_count, prev_turn_had_read_file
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
                remote_cmd_count += 1
                turn_has_remote = True
            elif call_name in ("read_file", "view_file") and pos not in errored_indices:
                read_path = _read_path(args)
                if _is_plugin_doc_path(read_path):
                    plugin_doc_read_count += 1
                elif not _is_excluded_read_path(read_path):
                    read_file_count += 1
                    reads_since_last_research += 1
                    prev_turn_had_read_file = True
                    if read_path:
                        read_file_duplicate_count += read_path in seen_read_paths
                        seen_read_paths.add(read_path)
                    unbounded, estimated_bytes = _read_size_estimate(read_path, args)
                    read_file_over_200_count += (_read_span(args) or 0) > 200
                    read_file_unbounded_count += unbounded
                    read_file_est_bytes += estimated_bytes
            elif call_name == "invoke_subagent":
                type_name = args.get("TypeName", args.get("type_name", args.get("typeName", "")))
                subagent = _unquote_tool_arg(type_name).strip().lower()
                if subagent:
                    invoked_subagents[subagent] = None
                if subagent == "research":
                    reads_since_last_research = 0
        if turn_has_tools:
            remote_turn_streak = remote_turn_streak + 1 if turn_has_remote else 0

    try:
        if path:
            with Path(path).open("rb") as stream:
                exists = True
                end = stream.seek(0, os.SEEK_END)
                tail_start = max(0, end - tail_bytes)
                stream.seek(0)
                offset = 0
                planner_markers = (b"CHECKPOINT", b"PLANNER_RESPONSE", b"\\u")
                # A missing result index can make even a successful result relevant
                # to the position of a subsequent error.
                result_markers = planner_markers + (b"GENERIC", b"ERROR")
                while offset < end:
                    line = stream.readline(end - offset)
                    if not line:
                        break
                    in_tail = offset >= tail_start
                    offset += len(line)
                    if not line.strip():
                        continue
                    is_first_line = not seen_first_line
                    seen_first_line = True
                    if not in_tail and not is_first_line:
                        markers = result_markers if pending_has_read else planner_markers
                        if (not (pending_has_read and planner_index is None)
                                and not any(marker in line for marker in markers)):
                            continue
                    row = _parse_transcript_row(line)
                    if row is None:
                        malformed += in_tail
                        continue
                    if is_first_line:
                        is_subagent = _is_subagent_bootstrap_row(row)
                    kind = row.get("type", row.get("step_type", row.get("stepType", row.get("event"))))
                    if kind in ("CHECKPOINT", "PLANNER_RESPONSE"):
                        if kind == "PLANNER_RESPONSE":
                            commit_pending_calls()
                        pending_calls = []
                        pending_has_read = False
                        errored_indices.clear()
                        next_pos = 0
                    if kind == "CHECKPOINT":
                        checkpoints += 1
                        planner = planner_index = None
                        last_model = ""
                        recent_models.clear()
                        remote_cmd_count = remote_turn_streak = read_file_count = 0
                        read_file_unbounded_count = read_file_duplicate_count = read_file_est_bytes = 0
                        plugin_doc_read_count = reads_since_last_research = last_turn_delta_tokens = 0
                        last_turn_had_read_file = prev_turn_had_read_file = False
                        prev_active_tokens = None
                        seen_read_paths.clear()
                        read_file_over_200_count = 0
                        invoked_subagents.clear()
                    index = row.get("step_index", row.get("stepIndex", row.get("index")))
                    if in_tail and type(index) is int:
                        step_index = index
                    if kind == "PLANNER_RESPONSE":
                        planner = row
                        planner_index = index if type(index) is int else None
                        model = row.get("model")
                        last_model = model if isinstance(model, str) else ""
                        if last_model.strip():
                            recent_models[last_model] = None
                        input_tokens, cache_read_tokens, _ = _planner_tokens(row)
                        active_tokens = input_tokens + cache_read_tokens
                        if prev_active_tokens is not None:
                            last_turn_delta_tokens = max(0, active_tokens - prev_active_tokens)
                            last_turn_had_read_file = prev_turn_had_read_file
                        prev_active_tokens = active_tokens
                        prev_turn_had_read_file = False
                        tool_calls = row.get("tool_calls", row.get("toolCalls"))
                        if not isinstance(tool_calls, list):
                            continue
                        pending_calls = tool_calls
                        pending_has_read = any(
                            isinstance(call, dict) and call.get("name") in ("read_file", "view_file")
                            for call in pending_calls
                        )
                    elif (pending_has_read and kind == "GENERIC"
                          and row.get("source") not in ("SYSTEM", "SYSTEM_SDK", "USER_EXPLICIT")):
                        if planner_index is not None and type(index) is int:
                            pos = index - (planner_index + 1)
                            if not 0 <= pos < len(pending_calls):
                                continue
                            next_pos = max(next_pos, pos + 1)
                        elif next_pos < len(pending_calls):
                            pos = next_pos
                            next_pos += 1
                        else:
                            continue
                        if str(row.get("status", "")).upper() == "ERROR":
                            errored_indices.add(pos)
                commit_pending_calls()
    except (OSError, ValueError):
        pass

    input_tokens, cache_read_tokens, output_tokens = _planner_tokens(planner) if planner is not None else (0, 0, 0)
    return TranscriptTelemetry(
        transcript_path=path,
        exists=exists,
        active_tokens=input_tokens + cache_read_tokens,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read_tokens,
        output_tokens=output_tokens,
        active_model=last_model,
        recent_models=tuple(recent_models),
        checkpoint_count=checkpoints,
        checkpoint_epoch=checkpoints,
        last_step_index=step_index,
        last_planner_step_index=planner_index,
        malformed_lines=malformed,
        remote_cmd_count=remote_cmd_count,
        remote_turn_streak=remote_turn_streak,
        read_file_count=read_file_count,
        invoked_subagents=tuple(invoked_subagents),
        is_subagent=is_subagent,
        read_file_unbounded_count=read_file_unbounded_count,
        read_file_duplicate_count=read_file_duplicate_count,
        read_file_est_bytes=read_file_est_bytes,
        plugin_doc_read_count=plugin_doc_read_count,
        last_turn_delta_tokens=last_turn_delta_tokens,
        last_turn_had_read_file=last_turn_had_read_file,
        reads_since_last_research=reads_since_last_research,
        read_file_distinct_count=len(seen_read_paths),
        read_file_over_200_count=read_file_over_200_count,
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
    soft = cfg.get("soft_tokens_override") or min(int(cfg["soft_cap_tokens"]), int(limit * float(cfg["soft_ratio"])))
    hard = cfg.get("hard_tokens_override") or min(int(cfg["hard_cap_tokens"]), int(limit * float(cfg["hard_ratio"])))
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
    fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def load_conversation_state(
    conversation_id: str, *, environ: Mapping[str, str] | None = None, create: bool = True
) -> dict:
    try:
        path = state_file_path(conversation_id, environ=environ, create=create)
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(state, dict):
        return {}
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
    return path


def update_conversation_state(
    conversation_id: str, updater: Callable[[dict], T], *, environ: Mapping[str, str] | None = None
) -> tuple[dict, T]:
    with conversation_state_lock(conversation_id, environ=environ):
        state = load_conversation_state(conversation_id, environ=environ)
        result = updater(state)
        save_conversation_state(conversation_id, state, environ=environ)
        return state, result
