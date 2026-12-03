---
name: impl
description: >-
  Plan and delegate implementation to Codex CLI via run_codex.sh, verify with optional host Proof-of-Work or TDD,
  and report in Chinese. Route remote SSH and GPU operations through remote-runner or /dispatch.
---

# Single-Task Structured Implementation (`/impl`)

Consult `../codex-orchestrator/references/cli-reference.md` only when using advanced `--tdd`, `--contract`, or `--verify-cmd` options.

Execute strictly in order:

1. **Fold-First Check & Targeted Exploration**:
   * Use bounded `read_file` slices of <= 200 lines and compact read-only checks. Delegate read-only exploration across >= 3 files or any > 20 KB file to built-in `research`.
   * Clarify any major architecture or scope tradeoff with the user before implementing.
   * For changes to visible layout, theme, hierarchy, responsive behavior, or interaction states, apply ../codex-orchestrator/references/frontend-visual-workflow.md before choosing single-task or DAG implementation.
   * If the task modifies `>= 3` loosely coupled files or `> 200` lines, switch to `/dag` (or native `/swarm` followed by `/review` if mid-flight negotiation is required).
2. **Author GPT-6.2 Spec (Optional Cross-Model TDD)**:
   * Write `/tmp/codex-orchestrator/<task-id>/spec.md` using `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/references/task-spec-template.md`.
   * For bug fixes or strict algorithmic contracts, use host `--tdd` to verify RED and GREEN and protect the staged tests. See `cli-reference.md` for flags.
3. **Delegate Implementation (1-Hop First)**:
   * **Default (1-hop)**: Invoke `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts/run_codex.sh implement --dir "<repo>" --structured --stdout-mode facts --timeout 1200 --spec /tmp/codex-orchestrator/<task-id>/spec.md --out-dir /tmp/codex-orchestrator/<task-id>/implement` (add `--verify-cmd` / `--verify-preset` and `--protected-path` when host-side Proof-of-Work is desired). `implement` defaults to `gpt-6.2-sol high ultrafast`.
   * For edits exceeding 100 lines or spanning multiple modules, use `run_codex.sh review --dir "<edited checkout>" --uncommitted --structured` after implementation. Reuse a valid review only after verifying identical baseline, scope, inputs, and actual file contents. Summary statistics alone cannot establish file content equality. Run a new review after edits or if any of these conditions cannot be verified. The review defaults to `gpt-6.2-astra max fast`.
   * Use `codex-worker` for local repair loops (`<= 2` rounds) or noisy local build logs. Route remote SSH/GPU operations to `remote-runner` or `/dispatch`.
   * Never run `implement` in-place against this plugin's own script directory; pass `--worktree` or run from a frozen `/tmp` script copy.
4. **Layered Independent Verification**:
   * Always complete final host verification after writes. Reuse valid verification only after verifying identical baseline, scope, inputs, and actual file contents. Rerun checks after edits or if any of these conditions cannot be verified.
   * Confirm `status == "ok"`, `exit_code == 0`, `structured_valid == true`, and (when enabled) `verification.json["ok"] == true` in `summary.json`.
   * Before reading `last_message.md`, inspect `git diff --stat`, key hunks and host `verification.json` when present. Audit every Spec `Done When` item for diff or test proof and explicitly report skipped or unverified items. The `facts` preview keeps Codex prose off stdout.
5. **Chinese Executive Brief**:
   * Rewrite findings from scratch in calm, precise natural Chinese following the **Communication Charter v3.2** in `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/references/user-brief-template.md` (use the compact lightweight route for 1–2 file targeted changes, or the heavyweight engineering route for multi-module/cross-host deliveries; never paste raw Codex prose or internal metadata).
