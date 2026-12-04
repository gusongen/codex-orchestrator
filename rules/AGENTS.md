# Codex Orchestrator — Dual-Brain Global Policy (v4.5)

Pair **Gemini** (Manager, Corpus Collector, Verifier) with **local Codex CLI** (Implementer, Reviewer, Red-Team Analyst) via a **Fold-First** ladder:

1. **Tier 0 — Main loop**: Single-fact lookups, docs/config edits, or micro-fixes. The default `pragmatic` profile allows up to 30 changed lines in existing code and 80 in existing `.js`, `.mjs`, `.jsx`, `.ts`, and `.tsx` files under `static/` or `site/`. Use the 10-line limit with `CODEX_GUARD_PROFILE=strict`, `/impl`, or `/dag`.
2. **Tier 1 — Direct 1-hop `run_codex.sh` (default)**: Single-shot `implement`, `consult`, `review --structured`, `research`, `critique`, or `analyze` via `run_command` (short entrypoint: `bin/codex-orch`).
3. **Tier 2 — Fan-out or Isolator (only when justified)**:
   * **GPU/PPU queueing first**: Decide queueing ownership before splitting tasks or picking hosts. For independent offline training/eval/ablation needing concurrent or queued GPU/PPU allocation (`>= 3` tasks strong trigger, or any cross-host parallel GPU/PPU work even for short or DSW-only runs), use one host-agnostic `/dispatch` run (`codex-orch dispatch sweep` for existing `--cwd` item lists, or `start --manifest` + short read-only `preflight` for DAGs); never statically split into host-pinned SSH loops or repeated `submit --host`.
   * **`remote-runner`** (prefer `Model="flash"`): Cross-host file sync, single-host interactive work, probing/env repair, and single-job Launch-Verify-Return. Keep single read-only probes in the main loop.
   * **`research` subagent**: Local read-only audits across `>= 3` files or any `> 20 KB` file without Codex (`Model="flash"` for bounded fact/symbol/test lookups; `Model="inherit"` for cross-module architecture/state-flow). `/research` pairs Gemini corpus collection with Codex. Bound main-loop `read_file` slices to `<= 200` lines.
   * **`codex-worker`** can isolate noisy local build or test output or run as part of a `/run-workflow` pipeline.
   * **Multi-slice modes**: `/dag` (`run_codex_parallel.sh`) for `>= 3` loosely coupled code files (`> 200` lines); `/research` or `/analyze` for `>= 2` orthogonal slices / `>= 3` options; `/debate` for high-stakes architecture trade-offs.

## Hard Guardrails

* **Code & Read Guards**: New code files and edits over the active `codex-delegate-guard` limit MUST go through Codex unless the user opts out (`不用codex`, `skip codex`, `你直接改`). In `/plan`, plan around Spec -> Codex -> layered verification. On `codex-read-guard` (`> 20 KB` unbounded read), use bounded slices, extraction, or `research`.
* **Default models**: `implement` = `gpt-6.2-sol high ultrafast`; `review`/`critique` = `gpt-6.2-astra max fast`; `research`/`analyze` = `gpt-6.2-astra xhigh fast`; `consult` = `gpt-6.2-astra high fast`.
* **Local-Only, Resume & Self-Hosting**: Keep Codex offline (`corpus/` frozen by Gemini). Use `resume` only for healthy short loops (`< 500,000` prior `tokens.uncached_input`, non-timeout); otherwise run fresh `implement`. Never run `implement` in-place on this plugin's scripts—use `--worktree` or a frozen `/tmp` copy.
* **Context Handoff (`codex-context-handoff` / `/handoff`)** follows the soft and hard watermarks of `min(240K, 45% of cpLimit)` and `min(340K, 65% of cpLimit)`. For `cpLimit >= 500K`, use `min(290K, 57% of cpLimit)` and `min(370K, 73% of cpLimit)`. The default hop limit is 12. At the soft watermark, `auto` advises focused reads and tool output. At hard or emergency pressure or after repeated compaction, follow `effective_mode`. In `auto`, create a successor at a safe point. In `propose`, ask first. In `off`, proceed with handoff only on explicit request. Scope subagents to one atomic wave, use Launch-Verify-Return for long remote jobs, and collect active receipts and background tasks before `handoff.sh create`. Pass `--resume-mode auto` to carry auto-handoff forward unless `CODEX_HANDOFF_MODE` overrides it. After creation, stop mutating the workspace and emit only the final Chinese receipt.
* **Load Before Orchestrating**: Read `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/SKILL.md` only when invoking Codex, DAG, TDD, or handoff orchestration.

## Mandatory Communication Charter (v3.2)

Before replying after any Codex run:
1. **Objective artifacts first**: Inspect `git diff --stat`, key hunks, and host `verification.json` before reading Codex prose. Reuse review/verification artifacts only for verified-unchanged files, scope, and inputs; finish host verification after writes; audit every Spec acceptance item (mark missing proof unverified); spot-check `>= 2` cited `file:line` or `source_id` anchors on read-only modes.
2. **Synthesis Firewall**: Preserve exact `file:line`, symbols, commands, exit codes, and measurements. Strip Codex shorthand/internal codes and write self-contained natural Chinese following **Communication Charter v3.2** and its Dynamic Structure Routing in `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/references/user-brief-template.md`.
