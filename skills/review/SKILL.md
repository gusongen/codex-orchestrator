---
name: review
description: Run a single-pass structured Codex CLI review on Git changes or a non-Git directory and summarize risks in plain Chinese.
---

# Single-Pass Structured Review (`/review`)

Run an independent structured QA review via `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts/run_codex.sh`.

Execute strictly in order:

1. **Snapshot Target Repo**:
   * For Git diff review, run `git -C "<repo>" status --short` and `git -C "<repo>" diff --stat HEAD` via `run_command` to confirm scope. These commands alone cannot establish file content equality.
   * Check whether a prior structured review used the same baseline commit and scope and prompt. Verify actual file contents by comparing the full diff or patch, staged index state (`git diff --cached` / `git ls-files --stage`), and in-scope untracked file contents for `--uncommitted`, or by comparing a tree content digest for `--tree`.
2. **Run Single-Pass Structured Review**:
   * Reuse a valid structured review only when the baseline, scope, prompt, and file contents are all verified identical. Run a new review when any of these checks fails or cannot be completed.
   * Invoke directly via `run_command` (no wrapper subagent needed for single-turn review):
     `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts/run_codex.sh review --dir "<repo>" --uncommitted --structured --timeout 1800 --out-dir /tmp/codex-orchestrator/review-$(date +%Y%m%d-%H%M%S) --prompt "Review all uncommitted changes thoroughly for correctness bugs, edge cases, backward-compatibility breaks, numerical/concurrency issues, and missing test coverage. Focus on any user-specified concerns."` `review` defaults to `gpt-6.2-astra max fast`.
   * For an architectural review of the whole repository, including a clean checkout, use `--tree` in place of `--uncommitted` and ask for whole-repository findings in the prompt.
   * `--structured` and `--prompt` route the review through read-only exec. Git diff reviews include a bounded status and diff snapshot.
   * For non-Git review, use `review --dir "<directory>" --structured --prompt "<scope>"`. Add `--tree` when the scope is the whole directory.
3. **Spot-Check & Fact-Check**:
   * Confirm `structured_valid: true` in `summary.json`. Read the receipt defined by `review-output-schema.json` in `last_message.md`, including P0–P3 `findings[]` and `unverified_areas[]`. Spot-check at least two cited `file:line` anchors directly with `read_file` when available.
4. **Chinese Risk Brief**:
   * Present findings prioritized by severity (`P0/P1/P2/P3`) in calm, precise natural Chinese following the **heavyweight engineering / independent `review` route** of the Communication Charter v3.2 in `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/references/user-brief-template.md` (lead with verdict & verification watermark, state root cause without repeating the issue table, preserve exact `file:line` anchors, and never paste raw Codex output or internal metadata).
