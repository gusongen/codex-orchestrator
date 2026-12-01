from __future__ import annotations

import errno
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path


_PRESERVED_KEYS = frozenset("""
    PATH HOME USER LOGNAME SHELL TERM COLORTERM TMPDIR TEMP TMP LANG TZ PWD
    SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE
    HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy
    GIT_CEILING_DIRECTORIES GIT_TERMINAL_PROMPT
    CONDA_PREFIX CONDA_DEFAULT_ENV CONDA_EXE VIRTUAL_ENV
    CUDA_VISIBLE_DEVICES PPU_VISIBLE_DEVICES OMP_NUM_THREADS OPENBLAS_NUM_THREADS MKL_NUM_THREADS
    HF_HOME TORCH_HOME
    OPENAI_API_KEY OPENAI_BASE_URL OPENAI_ORG_ID OPENAI_PROJECT OPENAI_API_BASE
""".split())
_PRESERVED_PREFIXES = ("LC_", "XDG_", "PYTHON", "CODEX_", "TEST_CODEX_")

_URL_CREDENTIALS = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_SECRET_RULES = (
    ("CSRF token assignment",
     r"""(?i:(?<![\w-])(?:["']?x-antigravity-csrf-token["']?[ \t]*:|"""
     r"""["']?ANTIGRAVITY_CSRF_TOKEN["']?[ \t]*[:=])[ \t]*"""
     r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'[^'\r\n]*'|[^\s,;}]+))"""),
    ("Authorization/API-Key header", r"(?i:Authorization|X-API-Key|x-codeium-csrf-token)\s*:\s*"
     r"(?:(?i:Bearer|Basic)\s+[^\s,;]+|\S+)"),
    ("Bearer token", r"(?i:Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
    ("GitHub token", r"gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+"),
    ("OpenAI-style key", r"sk-[A-Za-z0-9_-]{12,}"),
    ("Linear API key", r"lin_api_[A-Za-z0-9_-]+"),
    ("Google API key", r"AIza[0-9A-Za-z_-]{20,}"),
    ("Slack token", r"xox[baprs]-[0-9A-Za-z-]+"),
    ("AWS access key", r"AKIA[0-9A-Z]{16}"),
)
_SECRET = re.compile("|".join(f"({pattern})" for _, pattern in _SECRET_RULES))
_SK_PROSE = re.compile(r"sk-[a-z]+(?:-[a-z]+)+")
_SK_PROVIDER_PREFIXES = ("sk-proj-", "sk-svcacct-", "sk-admin-", "sk-live-", "sk-test-", "sk-ant-")


def plugin_data_dir(
    environ: Mapping[str, str] | None = None, *, fallback_subdir: str = "plugin-data",
) -> Path:
    env = os.environ if environ is None else environ
    override = env.get("CODEX_ORCH_PLUGIN_DATA", "").strip()
    if override:
        return Path(override).expanduser()
    plugin_data = env.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        candidate = Path(plugin_data).expanduser()
        if candidate.name == "codex-orchestrator":
            return candidate
    app_data = env.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        return Path(app_data).expanduser() / "plugin_data" / "codex-orchestrator"
    explicit_home = env.get("HOME", "").strip()
    home = Path.home() if environ is None else (Path(explicit_home).expanduser() if explicit_home else None)
    if home is not None:
        antigravity = home / ".gemini" / "antigravity"
        if antigravity.is_dir():
            return antigravity / "plugin_data" / "codex-orchestrator"
    return Path("/tmp/codex-orchestrator") / fallback_subdir


def ensure_private_dir(path: str | Path) -> Path:
    directory = Path(path)
    if directory.is_symlink():
        raise PermissionError(f"Artifact directory must not be a symlink: {directory}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise PermissionError(f"Artifact directory must not be a symlink: {directory}")
    try:
        directory.chmod(0o700)
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
    if os.name == "posix":
        st = directory.stat()
        if st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise PermissionError(f"Artifact directory must be owned by the current user and private: {directory}")
    return directory


def build_child_env(
    base_env: Mapping[str, str] | None = None, *, inherit_all: bool = False
) -> dict[str, str]:
    source = os.environ if base_env is None or (inherit_all and not base_env) else base_env
    return {
        key: value
        for key, value in source.items()
        if not key.startswith("ANTIGRAVITY_")
        and (inherit_all or key in _PRESERVED_KEYS or key.startswith(_PRESERVED_PREFIXES))
    }


def redact_secrets(text: str) -> str:
    return _SECRET.sub("[REDACTED]", _URL_CREDENTIALS.sub("://[REDACTED]@", text))



def secret_pattern_offsets(text: str) -> Iterator[int]:
    """Yield only the starting offsets of credential patterns, without exposing their values."""
    for pattern in (_SECRET, _URL_CREDENTIALS):
        for match in pattern.finditer(text):
            yield match.start()


def _packet_secret_matches(text: str) -> Iterator[tuple[re.Match[str], str]]:
    position = 0
    while match := _SECRET.search(text, position):
        rule = _SECRET_RULES[match.lastindex - 1][0]
        start = match.start()
        candidate = match[0]
        if (rule == "OpenAI-style key" and start > 0
                and text[start - 1].isascii() and text[start - 1].isalnum()
                and _SK_PROSE.fullmatch(candidate) and not candidate.startswith(_SK_PROVIDER_PREFIXES)):
            # A second credential can start inside the skipped candidate.
            position = start + 1
            continue
        yield match, rule
        position = match.end()


def packet_secret_findings(text: str) -> list[tuple[int, str]]:
    """Return sorted credential locations and rule names for a handoff packet."""
    findings = [(match.start(), rule) for match, rule in _packet_secret_matches(text)]
    findings.extend((match.start(), "URL credentials") for match in _URL_CREDENTIALS.finditer(text))
    return sorted(findings)


def redact_packet_secrets(text: str) -> str:
    """Redact packet findings while preserving permitted identifiers and URL delimiters."""
    spans = [match.span() for match, _ in _packet_secret_matches(text)]
    spans.extend((match.start() + 3, match.end() - 1) for match in _URL_CREDENTIALS.finditer(text))
    parts = []
    end = 0
    for start, stop in sorted(spans):
        if start >= end:
            parts.extend((text[end:start], "[REDACTED]"))
        end = max(end, stop)
    parts.append(text[end:])
    return "".join(parts)
