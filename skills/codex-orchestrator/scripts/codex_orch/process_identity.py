"""Read an OS-specific process start value for PID identity checks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def read_process_start(pid: int, *, timeout_s: float = 2.0) -> str | None:
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            return stat.rsplit(") ", 1)[1].split()[19]
        except (OSError, IndexError):
            pass
    try:
        result = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                                text=True, timeout=timeout_s, check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return (result.stdout.strip() or None) if result.returncode == 0 else None
