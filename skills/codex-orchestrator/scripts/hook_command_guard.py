#!/usr/bin/env python3
"""PreToolUse entry point for the shared-storage command guard."""

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from codex_orch.command_guard import main

if __name__ == "__main__":
    sys.exit(main())
