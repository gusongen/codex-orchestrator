# Session Handoff Packet Template (`v4.1`)

Write your draft Handoff Packet (`1.5K–3.5K` tokens; hard bounds `400 B – 24 KB`, with a `<= 24 KB` draft budget (24,576 bytes)) following all 8 sections below before invoking `handoff.sh create`. Compress prior-hop history into current facts, decisions, and pitfalls before adding current evidence. Remove every `<!-- ... -->` comment before submission (`handoff.sh` fails closed on unresolved placeholders, missing sections, nonexistent paths in Sections 6–7, or unredacted secrets). Section `## 9. Deterministic Runtime Snapshot` is collected and appended automatically by `handoff.sh`.

```markdown
## 1. Objective & Immutable Constraints
- **User Goal**: State the verbatim overarching objective and definition of done.
- **Non-Negotiable Constraints**: Record coding standards, dependency limits, language/communication rules, and remote/host safety boundaries.
- **Standing Approvals**: List explicit approvals already granted by the user (e.g., approved plan artifact path, authorized remote hosts, opt-outs).

## 2. Current Phase & Remaining Checklist
- [x] Phase 1 — Completed item (verified via `<command / artifact>`)
- [~] Phase 2 — Current milestone state
- [ ] Phase 3 — Remaining milestone
- **Immediate Next Atomic Action**. State the first actions after cold-start verification:
  - **Main Track**. Specify the primary manager decision or one-hop `run_codex.sh` action.
  - **Parallel Subagent Track (Optional)**. Specify a short atomic wave to launch in parallel on Turn 1. Use `remote-runner` for sync or Launch-Verify-Return. Name any unresolved question for `research` after checking Section 6 evidence anchors. Use `Model="flash"` for bounded lookups.

## 3. Verified Facts & Evidence Anchors
- Separate confirmed facts from hypotheses. Cite exact `file:line`, commit SHAs, command exit codes, and measured metrics.

### Concept Glossary（术语人话表）

Optional and recommended for multi-hop research. Pair each new experiment or model codename with a plain Chinese explanation of its physical meaning or structural role so every successor can interpret it.

### Current Milestone Stack（当前有效基线栈）

Optional and recommended for multi-hop research. List the active baseline components and their verified artifact or receipt pointers. Link the relevant `codex-rsi` receipt or series when available.

## 4. Architecture & Decisions Locked
- Record settled design decisions and *why* each was chosen so the successor does not re-litigate closed tradeoffs.

### Occam Check（复杂度自检）

Optional and recommended after at least 3 consecutive research hops. In 1–2 sentences, state whether added structural complexity produced a measured gain over simpler baselines and which components can be simplified or removed. Flag any comparison that still needs verification.

## 5. Dead Ends & Do-Not-Repeat Pitfalls
- List failed approaches, root causes of resolved bugs, and environment quirks (e.g., missing local packages, non-default SSH ports, API limitations) so the successor never repeats them.

## 6. Active Working Set
- **Immediate Touch**. Give at most 1–2 exact paths with target line ranges for the next atomic action (`/absolute/path/to/primary_file.py:1-120`). Read only those fragments when needed.
- **Reference Map (Do NOT Pre-Read)**. List remaining paths and their roles for on-demand bounded reads or the built-in `research` subagent.
- In Sections 6–7, use `host:/path` for remote paths outside `/mnt/`, `/root/`, `/home/`, `/data/`, `/opt/conda/`, and `/workspace/` (e.g. `ARX3:/tmp/run.json`). Use a backticked glob like `*/plots/keyframes` for suffix fragments. Pass `--workspace <subdir>` or qualify relative paths from the declared workspace root.

## 7. Codex Orchestrator & Artifact State
- Active `/tmp/codex-orchestrator/<task-id>/` paths (`spec.md`, `contract.md`, `summary.json`, `parallel-summary.json`, `verification.json`, `changes.patch`, `corpus/`).
- Active Codex `thread_id`s and whether each is healthy for `resume` (`tokens.uncached_input < 500,000`, non-timeout) or requires a fresh run.
- Approved conversation artifacts (e.g., `implementation_plan.md`).

## 8. Open Risks, Unverified Boundaries & Pending User Decisions
- Explicitly list what has NOT been verified yet (e.g., remote GPU run, live integration check) and any unresolved decisions requiring user input.
```

## Anti-Patterns to Avoid

- Keep each subagent assignment to one atomic wave. Multi-phase assignments and multi-hour waits delay the Quiescence Gate before `/handoff`.
- Do **not** paste raw build logs, long stack traces, or full source files (link exact paths and summarize verified root causes instead).
- Do **not** omit rejected dead ends or implicit user preferences stated early in the session.
- Do **not** include API keys, SSH passwords, or `ANTIGRAVITY_CSRF_TOKEN`.
