"""Adapt host tool payloads to the Codex delegation policy."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from difflib import SequenceMatcher
from pathlib import Path

from .context_telemetry import _unquote_tool_arg, is_child_payload

HOST_ANTIGRAVITY = "antigravity"
HOST_GEMINI_CLI = "gemini-cli"

CODE_EXTS = {
    ".py", ".pyi", ".sh", ".bash", ".zsh",
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp",
    ".rs", ".go", ".java", ".kt", ".swift",
    ".cu", ".cuh", ".rb", ".php", ".scala",
    ".sql", ".lua", ".r",
}
CODE_BASENAMES = {"Makefile", "Dockerfile"}
STRICT_EDIT_LIMIT = 10
PRAGMATIC_EDIT_LIMIT = 30
STATIC_UI_EDIT_LIMIT = 80
STATIC_UI_EXTS = {".js", ".mjs", ".jsx", ".ts", ".tsx"}
DELEGATION_COMMAND_RE = re.compile(r"(?:^|\s)/(?:impl|dag)(?:\s|$)")
DELEGATION_GUIDANCE = (
    "Write a task Spec under /tmp/codex-orchestrator/<task-id>/spec.md and use "
    "1-hop `run_codex.sh implement` first. "
    "Use `remote-runner` or `/dispatch` for remote SSH/GPU checks."
)
SKIP_CODEX_RE = re.compile(
    r"(?:不用\s*codex|别用\s*codex|不要用\s*codex|跳过\s*codex|不走\s*codex|"
    r"skip\s+codex|without\s+codex|no\s+codex|direct\s+edit|你直接改|你直接写)",
    re.IGNORECASE,
)
_WRITE_TOOLS = {"write_file", "write_to_file"}
_EDIT_TOOLS = {"edit_file", "replace", "replace_file_content", "multi_replace_file_content"}
_DELEGATE_TOOLS = _WRITE_TOOLS | _EDIT_TOOLS
READ_TOOLS = {"read_file", "view_file"}


class MalformedToolPayload(ValueError):
    pass


def normalize_tool_payload(payload, *, guarded_tools=_DELEGATE_TOOLS | READ_TOOLS):
    if not isinstance(payload, dict):
        raise MalformedToolPayload
    if "toolCall" in payload:
        call = payload["toolCall"]
        if not isinstance(call, dict):
            raise MalformedToolPayload
        name = call.get("name")
        args = call.get("args", call.get("arguments"))
    else:
        name = payload.get("tool_name")
        args = payload.get("tool_input")
    if not isinstance(name, str) or not (name := name.strip().lower()):
        raise MalformedToolPayload
    if name in guarded_tools and not isinstance(args, dict):
        raise MalformedToolPayload
    return name, args


def guard_payload_error(guard_name: str, *, environ=None, internal: bool = False) -> dict[str, str]:
    source = os.environ if environ is None else environ
    # Never include payload fields or exception text, which can contain credentials.
    detail = "internal error while evaluating tool payload" if internal else "malformed tool payload"
    reason = f"{guard_name}: {detail}"
    print(f"Warning: {reason}", file=sys.stderr)
    if source.get("CODEX_GUARD_STRICT_PAYLOAD", "").strip().lower() in {"1", "true", "on", "yes"}:
        return {"decision": "deny", "reason": reason}
    return {"decision": "allow"}


def _deny(reason: str) -> dict[str, str]:
    return {"decision": "deny", "reason": reason + DELEGATION_GUIDANCE}


def is_safe_temp_or_config_path(
    path_str: str, *, environ: Mapping[str, str] | None = None,
) -> bool:
    env = os.environ if environ is None else environ
    # realpath resolves symlinks in the existing prefix, even for a new file.
    path = Path(os.path.realpath(os.path.expanduser(path_str)))
    gemini_dir = Path(env.get("HOME") or Path.home()).expanduser() / ".gemini"
    brain_roots = [gemini_dir / host / "brain" for host in (
        "antigravity", "antigravity-cli", "antigravity-ide",
    )]
    app_data_dir = env.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data_dir:
        brain_roots.append(Path(app_data_dir).expanduser() / "brain")
    safe_roots = ["/tmp/codex-orchestrator", "/private/tmp/codex-orchestrator", *brain_roots]
    if env.get("CODEX_GUARD_ALLOW_TMP_SCRIPTS", "1").strip().lower() not in {"0", "off", "false", "no"}:
        safe_roots.extend(("/tmp", "/private/tmp"))
    return any(path.is_relative_to(os.path.realpath(root)) for root in safe_roots)


def is_code_file(path_str: str) -> bool:
    p = Path(path_str)
    if p.name in CODE_BASENAMES:
        return True
    return p.suffix.lower() in CODE_EXTS


def count_changed_lines(old_text: str, new_text: str) -> int:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    sm = SequenceMatcher(None, old_lines, new_lines)
    return sum(
        max(i2 - i1, j2 - j1)
        for tag, i1, i2, j1, j2 in sm.get_opcodes()
        if tag != "equal"
    )


def evaluate_guard_payload(
    payload: object,
    *,
    environ: Mapping[str, str] | None = None,
    host: str = HOST_ANTIGRAVITY,
) -> dict[str, str]:
    env = os.environ if environ is None else environ
    try:
        tool_name, args = normalize_tool_payload(payload, guarded_tools=_DELEGATE_TOOLS)
        if tool_name not in _DELEGATE_TOOLS:
            return {"decision": "allow"}
        raw_path = next((
            args[key].strip() for key in ("Path", "TargetFile", "path", "file_path", "AbsolutePath")
            if isinstance(args.get(key), str) and args[key].strip()
        ), "")
        target_path = _unquote_tool_arg(raw_path).strip()
        if not target_path or "\0" in target_path:
            raise MalformedToolPayload
        last_user = str(payload.get("lastUserInput") or payload.get("last_user_input") or "")
        if SKIP_CODEX_RE.search(last_user) or is_child_payload(payload):
            return {"decision": "allow"}

        if is_safe_temp_or_config_path(target_path, environ=env) or not is_code_file(target_path):
            return {"decision": "allow"}

        profile = env.get("CODEX_GUARD_PROFILE", "").strip().lower() or "pragmatic"
        limit = STRICT_EDIT_LIMIT
        if profile == "pragmatic" and not DELEGATION_COMMAND_RE.search(last_user):
            limit = PRAGMATIC_EDIT_LIMIT
            path = Path(os.path.abspath(os.path.expanduser(target_path)))
            if (path.suffix.lower() in STATIC_UI_EXTS
                    and any(part in {"site", "static"} for part in path.parts[:-1])
                    and path.is_file()):
                limit = STATIC_UI_EDIT_LIMIT

        if tool_name in _WRITE_TOOLS:
            content = str(args.get("Content") or args.get("CodeContent") or args.get("content") or "")
            if args.get("Append") is True:
                line_count = len(content.splitlines())
                if line_count > limit:
                    return _deny(
                        f"codex-delegate-guard: Appending {line_count} lines to code file "
                        f"'{target_path}' exceeds the {limit}-line direct-edit limit. "
                    )
                return {"decision": "allow"}

            return _deny(
                f"codex-delegate-guard: Creating or overwriting code file '{target_path}' must be "
                "delegated to Codex. "
            )

        if tool_name in _EDIT_TOOLS:
            chunks = args.get("ReplacementChunks") if tool_name == "multi_replace_file_content" else args.get("Edits")
            if not isinstance(chunks, list):
                chunks = [] if tool_name == "multi_replace_file_content" else [args]
            changed = sum(
                count_changed_lines(
                    str(chunk.get("Target") or chunk.get("TargetContent") or chunk.get("old_string") or ""),
                    str(chunk.get("Replacement") or chunk.get("ReplacementContent") or chunk.get("new_string") or ""),
                )
                for chunk in chunks if isinstance(chunk, dict)
            )

            if changed > limit:
                return _deny(
                    f"codex-delegate-guard: Editing {changed} lines in code file '{target_path}' "
                    f"exceeds the {limit}-line direct-edit limit. "
                )

        return {"decision": "allow"}
    except MalformedToolPayload:
        return guard_payload_error("codex-delegate-guard", environ=env)
    except Exception:
        return guard_payload_error("codex-delegate-guard", environ=env, internal=True)


def run_guard_cli(host: str = HOST_ANTIGRAVITY) -> int:
    try:
        payload = json.load(sys.stdin)
    except (ValueError, RecursionError):
        decision = guard_payload_error("codex-delegate-guard")
    except Exception:
        decision = guard_payload_error("codex-delegate-guard", internal=True)
    else:
        decision = evaluate_guard_payload(payload, host=host)
    print(json.dumps(decision, ensure_ascii=False))
    return 0
