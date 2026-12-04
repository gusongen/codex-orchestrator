---
name: codex-orchestrator
description: Orchestrate local OpenAI Codex CLI, isolated workers, native research and remote-runner, verified patches, and session handoff.
---

# Codex Orchestrator (v4.5)

## Fold-First Routing

1. **Tier 0 — Main loop**. Handle single-fact lookups, docs/config edits, and small fixes within the active guard limit. Use bounded `read_file` with `StartLine`/`EndLine` and at most 200 lines for edits or spot-checks.
2. **Tier 1 — Direct Codex**. Use `scripts/run_codex.sh` for a single-pass `implement`, `consult`, `review --structured`, `research`, `critique`, or `analyze`. Use `review --tree` for a whole-repository review. The unified `bin/codex-orch` entrypoint exposes `run`, `parallel`, `dispatch`, and `handoff`.
3. **Tier 2 — Subagents and parallel work**.
   - Use targeted `rg` or `invoke_subagent(TypeName="research", Model="flash")` for deterministic fact, symbol, or test lookups. Name target files or symbols, read <= 6 slices of <= 200 lines, and return <= 8 `path:line` anchors plus unresolved questions. Use `Model="inherit"` for cross-module architecture or state-flow audits with explicit scope and a stopping condition. `/research` pairs Gemini corpus collection with Codex research.
   - Use `remote-runner` (prefer `Model="flash"`) for cross-host sync, Launch-Verify-Return, and remote probing or polling expected to take >= 2 turns.
   - Use `/dispatch` (`scripts/remote_dispatch.sh`) for dynamic GPU sweeps with work-stealing across heterogeneous clusters.
   - Use `codex-worker` to isolate noisy local test or build output or as part of a `/run-workflow` pipeline.
   - Use `/dag` (`scripts/run_codex_parallel.sh`) for loosely coupled changes across >= 3 code files or > 200 lines. Use native `/swarm` when workers must coordinate mid-flight, then `/review` on the landed baseline. Read-only composition can use `/run-workflow` with the bundled workflows.

- Open [Codex Monitor](sidecar://codex-orchestrator/codex_monitor/) for the built-in read-only panel showing live Codex runs, commands, narration, and replies.
- For visible frontend or UI design changes, apply [frontend-visual-workflow.md](./references/frontend-visual-workflow.md) (Gemini visual blueprint and browser screenshot acceptance + Codex implementation).

## Guard Policy

- `codex-delegate-guard` defaults to `pragmatic` and permits up to 30 changed lines in existing code. It permits up to 80 changed lines in existing `.js`, `.mjs`, `.jsx`, `.ts`, and `.tsx` files under `static/` or `site/`. Set `CODEX_GUARD_PROFILE=strict` to use the 10-line limit that also applies to `/impl` and `/dag`. Delegate new or overwritten code files to Codex unless the user opts out.
- When `codex-command-guard` blocks a shared mount traversal, use `storage-audit quick <DIR> --depth 2 --top 20`. For recursive OSS removal, use `storage-audit purge-verified`.
- `codex-read-guard` prompts for a tighter range, extraction with `rg` or `python3`, or delegation to `research` when a main-loop read exceeds the whole-file size threshold of 20 KiB.
- Use `--worktree` for self-hosted implementation. Keep Codex offline by default and protect API keys and `~/.codex/auth.json`.
- Consult [cli-reference.md](./references/cli-reference.md) for advanced flags, profiles, trusted contracts, host `--tdd`, exit codes, and examples. Use `/handoff` for a fresh top-level conversation when context pressure requires it.

## Layered Verification and Communication Charter v3.2

1. Inspect `git diff --stat`, key hunks, and host `verification.json` when available before relying on Codex prose. Audit each Spec acceptance item and disclose gaps. For read-only modes, spot-check at least two cited `file:line` or `source_id` anchors when available.
2. Follow the Synthesis Firewall and Dynamic Structure Routing in [user-brief-template.md](./references/user-brief-template.md). Preserve exact paths, symbols, commands, exit codes, and measurements. Rewrite working shorthand and internal codes as self-contained natural Chinese. Reuse the Charter on routine hops once familiar.
