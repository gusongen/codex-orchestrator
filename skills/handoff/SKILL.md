---
name: handoff
description: Inspect Antigravity context, write a verified handoff packet, and launch a successor.
---

# Session Handoff (`/handoff`)

1. **Quiescence Gate**. Await tasks and collect subagent and Launch-Verify-Return receipts. Finish the milestone or leave a conflict-free workspace.
2. Run `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts/handoff.sh inspect`. Check context, band, checkpoints, model, activity, and `effective_mode`. Use `/compact` for light trimming. Caps are `240K/340K`. At a completed milestone near `200K` or higher with `>= 10` substantial turns left (`~107s` handoff + cold start vs. `11–14s/turn`), follow `effective_mode`. `auto` creates, `propose` suggests, `off` skips. Explicit `/handoff` proceeds.
3. Draft eight sections in `<artifactDirectoryPath>/handoff/draft-handoff.md` or `/tmp/codex-orchestrator/handoff-draft.md` (400–24,576 bytes). Compress history and omit placeholders, comments, and secrets.

- **`## 1. Objective & Immutable Constraints`**. State goals, completion criteria, constraints, and approvals.
- **`## 2. Current Phase & Remaining Checklist`**. List progress, remaining work, the next atomic action, and any parallel assignments.
- **`## 3. Verified Facts & Evidence Anchors`**. Cite file lines, commits, command exits, and measurements. Label hypotheses.
- **`## 4. Architecture & Decisions Locked`**. Record decisions and rationale.
  At >= 3 research hops, consider Concept Glossary and Current Milestone Stack (Section 3) and Occam Check (Section 4).
- **`## 5. Dead Ends & Do-Not-Repeat Pitfalls`**. Record failed approaches, causes, and environment quirks.
- **`## 6. Active Working Set`**. Give Immediate Touch (1–2 paths with line ranges) and a Reference Map for bounded reads.
- **`## 7. Codex Orchestrator & Artifact State`**. Link specs, receipts, checks, and thread IDs with resume status.
  For Sections 6–7, host-qualify remote paths outside `/mnt/`, `/root/`, `/home/`, `/data/`, `/opt/conda/`, and `/workspace/` (e.g. `ARX3:/tmp/run.json`). Use backticked globs for suffixes (e.g. `*/plots/keyframes`). Pass `--workspace <subdir>` or qualify relative paths from the declared root.
- **`## 8. Open Risks, Unverified Boundaries & Pending User Decisions`**. Record gaps and pending decisions.

4. Run `handoff.sh create --packet "<draft>" --workspace "<repo>" --artifact-dir "<artifacts>" --resume-mode auto`. Use `pause` for pending decisions. Require user authorization for `--archive-old`. Explicit `CODEX_HANDOFF_MODE` overrides inheritance. Pin runs with `--dispatch-run-dir <dir>`.
   - Turn 1 opens `handoff-hop-NN.md`, checks Git, then reads Section 6 evidence anchors. Dispatch `research` for named unresolved questions only. Use `Model="flash"` for bounded lookups. Give `Model="inherit"` cross-module audits a scope and stopping condition.
   - On exit 7, check `receipt.status`. For `ls_api_unreachable`, give `fallback_prompt_path` for manual startup. For `create_outcome_unknown`, give `attempt_tag` for operator reconciliation before retry.
5. **Terminal-Action Receipt**. On exit 0, stop mutations. In natural Chinese, give successor and packet links, context usage/limit, model, hop count/limit, and next action.
   - Follow **Communication Charter v3.2** (`../codex-orchestrator/references/user-brief-template.md`). Disclose verification gaps.
