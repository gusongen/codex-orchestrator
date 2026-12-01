"""Keep large whole-file tool results out of the main conversation."""

import json
import os
import re
import sys

from itertools import islice
from pathlib import Path

from .context_telemetry import _read_line_arg, _read_path, is_child_payload
from .host_adapter import READ_TOOLS, MalformedToolPayload, guard_payload_error, normalize_tool_payload

RESEARCH_ROUTING = (
    '确定性事实、符号或测试查询用定向 rg 或 invoke_subagent(TypeName="research", Model="flash")。'
    "指定目标文件或符号，读取 <= 6 个片段（每段 <= 200 行），"
    "只返回 <= 8 个 path:line 锚点和未解决的问题。"
    '跨模块架构或状态流审计用 Model="inherit"，明确范围和停止条件。'
)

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


def _offset_slice_fits(path, byte_offset, start, end, max_slice):
    with open(path, "rb") as stream:
        stream.seek(byte_offset)
        scan_budget = _LINE_COUNT_MAX_BYTES
        for _ in range(start - 1):
            line = stream.readline(scan_budget + 1)
            if not line:
                return True
            scan_budget -= len(line)
            if scan_budget < 0:
                return False
        for _ in range(end - start + 1):
            line = stream.readline(max_slice + 1)
            if not line:
                return True
            max_slice -= len(line)
            if max_slice < 0:
                return False
    return True


def evaluate_read_guard(payload, *, environ=None):
    allow = {"decision": "allow"}
    source = os.environ if environ is None else environ
    try:
        if source.get("CODEX_READ_GUARD", "").strip().lower() in _DISABLED_VALUES:
            return allow
        name, args = normalize_tool_payload(payload, guarded_tools=READ_TOOLS)
        if name not in READ_TOOLS:
            return allow

        path = _read_path(args)
        if not path or "\0" in path:
            raise MalformedToolPayload
        for key in ("ByteOffset", "byte_offset", "StartLine", "start_line", "offset",
                    "EndLine", "end_line", "limit"):
            if key in args and _read_line_arg(args, key) is None:
                raise MalformedToolPayload
        user_input = payload.get("lastUserInput") or payload.get("last_user_input")
        if isinstance(user_input, str) and SKIP_READ_GUARD_RE.search(user_input):
            return allow
        if is_child_payload(payload):
            return allow
        if "/handoff/" in path or path.endswith("/handoff") or _is_exempt_path(path, source):
            return allow
        if os.path.splitext(path)[1].lower() in _BINARY_EXTENSIONS:
            return allow
        if not os.path.isfile(path):
            return allow
        size = os.path.getsize(path)
        max_span = _positive_env_int(source, "CODEX_READ_GUARD_MAX_SPAN_LINES", 450)
        max_bytes = _positive_env_int(source, "CODEX_READ_GUARD_MAX_BYTES", 20480)
        max_slice = _positive_env_int(source, "CODEX_READ_GUARD_MAX_SLICE_BYTES", _MAX_SLICE_BYTES)
        byte_offset = _read_line_arg(args, "ByteOffset", "byte_offset") or 0
        start = _read_line_arg(args, "StartLine", "start_line", "offset")
        valid_start = start is None or start >= 0
        start = max(1, start if start is not None else 1)
        end = _read_line_arg(args, "EndLine", "end_line")
        limit = _read_line_arg(args, "limit")
        if end is None and limit is not None:
            end = start + limit - 1
        bounded = end is not None and 0 < end - start + 1 <= max_span
        line_count = ""
        slice_reason = ""
        if byte_offset > 0:
            if max(0, size - byte_offset) <= max_slice:
                return allow
            if bounded and valid_start:
                if _offset_slice_fits(path, byte_offset, start, end, max_slice):
                    return allow
                slice_reason = f"无法确认所选片段不超过 {max_slice:,} 字节。"
        elif (bounded and size <= max_slice) or (not bounded and size <= max_bytes):
            return allow
        elif size <= _LINE_COUNT_MAX_BYTES:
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
            f"{RESEARCH_ROUTING}"
            "确需全文时，可设置 CODEX_READ_GUARD=off，或由用户明确要求“全文读取”。"
        )
        return {"decision": "deny", "reason": reason}
    except MalformedToolPayload:
        return guard_payload_error("codex-read-guard", environ=source)
    except Exception:
        return guard_payload_error("codex-read-guard", environ=source, internal=True)


def main():
    try:
        payload = json.load(sys.stdin)
    except (ValueError, RecursionError):
        decision = guard_payload_error("codex-read-guard")
    except Exception:
        decision = guard_payload_error("codex-read-guard", internal=True)
    else:
        decision = evaluate_read_guard(payload)
    print(json.dumps(decision))
    return 0
