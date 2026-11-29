---
name: handoff
description: Inspect Antigravity context, write a verified handoff packet, and launch a successor with a terminal receipt.
---

# Session Handoff (`/handoff`)

1. **Quiescence Gate**. Collect active subagent receipts and wait for in-session background tasks. For long remote jobs, collect the Launch-Verify-Return receipt. Finish the atomic milestone or leave the workspace conflict-free.
2. Run `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts/handoff.sh inspect`. Check context, band, checkpoints, model, tool activity, and mode. Consider `/compact` for light trimming.
3. Write the eight headings below into `<artifactDirectoryPath>/handoff/draft-handoff.md` or `/tmp/codex-orchestrator/handoff-draft.md`. Keep the draft within 400–24,576 bytes (<= 24 KB). Compress history, cite existing paths in Sections 6–7, and omit placeholders, comments, and secrets.

- **`## 1. Objective & Immutable Constraints`**. State the goal, definition of done, constraints, and user approvals.
- **`## 2. Current Phase & Remaining Checklist`**. Record completed and pending items, the next atomic action, and any parallel `remote-runner` or `research` assignment for Turn 1.
- **`## 3. Verified Facts & Evidence Anchors`**. Cite exact files and lines, commit IDs, command exits, and measurements. Label hypotheses.
- **`## 4. Architecture & Decisions Locked`**. Record settled decisions and their rationale.
  For research chains of >= 3 hops, use optional Concept Glossary and Current Milestone Stack blocks in Section 3 and Occam Check in Section 4.
- **`## 5. Dead Ends & Do-Not-Repeat Pitfalls`**. Preserve failed approaches, root causes, and environment quirks.
- **`## 6. Active Working Set`**. Give Immediate Touch (1–2 files with exact paths and line ranges) and a Reference Map for on-demand bounded reads or `research`.
- **`## 7. Codex Orchestrator & Artifact State`**. Link relevant specs, receipts, verification files, and thread IDs. Say which threads can resume.
- **`## 8. Open Risks, Unverified Boundaries & Pending User Decisions`**. Record unverified items and decisions that need the user.

4. Run `handoff.sh create --packet "<draft>" --workspace "<repo>" --artifact-dir "<artifacts>" --resume-mode auto` with the same script. Use `pause` when a user decision is pending. Add `--archive-old` only with user authorization. Explicit `CODEX_HANDOFF_MODE` takes precedence over chain inheritance. Pass `--dispatch-run-dir <dir>` to pin a dispatch run alongside auto-discovered active runs.
   - The CLI appends Section 9 and writes the manifest and receipt. At cold start the successor reads only `handoff-hop-NN.md`, checks Git, and opens Section 6 fragments on demand or invokes `research` on Turn 1 for >= 3 files.
   - On exit 7, check `receipt.status`. For `ls_api_unreachable`, report `fallback_prompt_path` for manual startup. For `create_outcome_unknown`, report `attempt_tag` and have the operator reconcile existing conversations before retrying.
5. **Terminal-Action Receipt**. After exit 0, stop all workspace mutations. Report the clickable successor conversation and packet, context usage and limit, model, hop count and limit, and the next atomic action in natural Chinese.
   - Follow **Communication Charter v3.2** at `../codex-orchestrator/references/user-brief-template.md`. Disclose verification gaps.
