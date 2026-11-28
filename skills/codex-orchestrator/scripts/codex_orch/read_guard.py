"""Keep large whole-file tool results out of the main conversation."""

import json
import os
import re
import sys

from itertools import islice
from pathlib import Path

from .context_telemetry import _read_line_arg, _read_path, is_child_payload

SKIP_READ_GUARD_RE = re.compile(
    r"全文读取|完整读取|直接读全文|跳过读文件护栏|read\s+full|skip\s+read\s+guard|"
    r"no\s+read\s+guard|allow\s+full\s+read",
    re.IGNORECASE,
)
_BINARY_EXTENSIONS = frozenset("""
    .png .jpg .jpeg .gif .webp .bmp .ico .svg .pdf
    .mp3 .wav .m4a .ogg .flac .mp4 .mov .webm .mkv .avi
    .zip .tar .gz .tgz .bz2 .xz .7z .pt .pth .ckpt .safetensors
    .npz .npy .pkl .parquet .so .dylib .dll .exe .wasm .bin
""".split())
_DISABLED_VALUES = {"0", "off", "false", "no"}
_LINE_COUNT_MAX_BYTES = 2 * 1024 * 1024
_SHORT_FILE_MAX_BYTES = 65536
_MAX_SLICE_BYTES = 32768


def _positive_env_int(environ, name, default):
    try:
        value = int(environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _is_exempt_path(path, environ):
    real_path = Path(os.path.realpath(path))
    normalized = Path(path).absolute()
    gemini = Path(environ.get("HOME") or Path.home()).expanduser() / ".gemini"
    roots = ["/tmp/codex-orchestrator", "/private/tmp/codex-orchestrator"]
    for candidate, base in ((normalized, gemini), (real_path, gemini.resolve())):
        if candidate.is_relative_to(base):
            parts = candidate.relative_to(base).parts
            if len(parts) >= 2 and parts[1] == "brain":
                roots.append(base / parts[0] / "brain")
    app_data = environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        roots.append(Path(app_data).expanduser() / "brain")
    return any(real_path.is_relative_to(os.path.realpath(root)) for root in roots)


def evaluate_read_guard(payload, *, environ=None):
    allow = {"decision": "allow"}
    source = os.environ if environ is None else environ
    try:
        if source.get("CODEX_READ_GUARD", "").strip().lower() in _DISABLED_VALUES:
            return allow
        if not isinstance(payload, dict):
            return allow
        call = payload.get("toolCall")
        if isinstance(call, dict):
            name, args = call.get("name"), call.get("args")
        else:
            name, args = payload.get("tool_name"), payload.get("tool_input")
        if not isinstance(name, str) or name.lower() not in {"read_file", "view_file"}:
            return allow
        if not isinstance(args, dict):
            return allow

        user_input = payload.get("lastUserInput") or payload.get("last_user_input")
        if isinstance(user_input, str) and SKIP_READ_GUARD_RE.search(user_input):
            return allow
        if is_child_payload(payload):
            return allow
        path = _read_path(args)
        if "/handoff/" in path or path.endswith("/handoff") or _is_exempt_path(path, source):
            return allow
        if os.path.splitext(path)[1].lower() in _BINARY_EXTENSIONS:
            return allow
        if (_read_line_arg(args, "ByteOffset", "byte_offset") or 0) > 0:
            return allow

        if not os.path.isfile(path):
            return allow
        size = os.path.getsize(path)
        max_span = _positive_env_int(source, "CODEX_READ_GUARD_MAX_SPAN_LINES", 450)
        max_bytes = _positive_env_int(source, "CODEX_READ_GUARD_MAX_BYTES", 20480)
        max_slice = _positive_env_int(source, "CODEX_READ_GUARD_MAX_SLICE_BYTES", _MAX_SLICE_BYTES)
        start = _read_line_arg(args, "StartLine", "start_line", "offset")
        start = max(1, start if start is not None else 1)
        end = _read_line_arg(args, "EndLine", "end_line")
        limit = _read_line_arg(args, "limit")
        if end is None and limit is not None:
            end = start + limit - 1
        bounded = end is not None and 0 < end - start + 1 <= max_span
        if bounded and size <= max_slice:
            return allow
        if not bounded and size <= max_bytes:
            return allow

        line_count = ""
        slice_reason = ""
        if size <= _LINE_COUNT_MAX_BYTES:
            with open(path, "rb") as stream:
                if bounded:
                    slice_bytes = 0
                    for line in islice(stream, start - 1, end):
                        slice_bytes += len(line)
                        if slice_bytes > max_slice:
                            break
                    else:
                        return allow
                    slice_reason = f"所选片段超过 {max_slice:,} 字节。"
                else:
                    count = longest = 0
                    for line in stream:
                        count += 1
                        longest = max(longest, len(line))
                    line_count = f"，{count:,} 行"
                    if (size <= _SHORT_FILE_MAX_BYTES and count <= min(max_span, 200)
                            and longest <= 1024 and size <= max(max_bytes, count * 512)):
                        return allow
        elif bounded:
            slice_reason = f"无法确认所选片段不超过 {max_slice:,} 字节。"
        reason = (
            f"`{os.path.basename(path)}` 大小为 {size / 1024:.1f} KB{line_count}。{slice_reason}"
            f"请用 StartLine/EndLine 限定范围（单次 <= {max_span} 行），"
            "或用 rg 或简短的 python3 命令提取所需片段或统计摘要。"
            '若需系统理解多个文件或大模块，请直接委派内置 research 子代理（invoke_subagent(TypeName="research")）。'
            "确需全文时，可设置 CODEX_READ_GUARD=off，或由用户明确要求“全文读取”。"
        )
        return {"decision": "deny", "reason": reason}
    except Exception:
        return allow


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = None
    print(json.dumps(evaluate_read_guard(payload)))
    return 0
