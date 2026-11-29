# Codex Orchestrator — Backlog & TODO

## Architecture Hardening & Transaction Safety (v4.4.0 — Shipped)

- [x] Add whole-repository review and harden Git and non-Git custody, host verification, TDD GREEN, and guard payload handling.
- [x] Make handoff creation recoverable across checkpoint epochs and scope dispatch discovery to the owning conversation or workspace.
- [x] Reconcile interrupted dispatch submissions, retry unconfirmed cancellations, and coordinate controller liveness with lock and ownership metadata.

## Full-Power Routing & Budget Telemetry (v4.3.0 — Shipped)

- [x] Declare per-mode model, effort, speed, command budgets, and wall timeouts in the bundled profile.
- [x] Report uncached input tokens, use them for resume warnings, and raise the soft and hard context watermark ceilings to 240K and 340K.

## Batch Execution (`v4.2.0` — Shipped)

- [x] Implement the generic `batch_cli` Protocol v1 for submission, status, logs, cancellation, cross-backend relays, and artifact receipts.
- [ ] Validate the protocol against a production installation of an external adapter.

## Lightweight Cross-Hop Control and CLI Integration (`v4.1.0` — Shipped)

- [x] Add the three-hop research overview reminder and handoff blocks for glossary, milestone baseline, and complexity review.
- [x] Ship GPU yielding, automatic preflight backoff, task logs, wait, host endpoint updates, queue auto-resume, and v2 transfer-manifest receipts.
- [x] Ship `bin/codex-orch`, non-Git Proof-of-Work and review, and the `ExecutionBackend` contract with a Phase 2 reservation.

## Isolation and Transport Hardening (`v4.0.1` — Shipped)

- [x] Isolate `plugin_data`, fix ossfs2/FUSE and shell transport handling, and harden handoff validation and guards.

## Remote Multi-Server Master Scheduler (`v4.0.0` — Completed)

- [x] Ship the external inventory and host-agnostic DAG manifest, SSH preflight, and dynamic GPU scheduling with co-tenancy controls.
- [x] Ship detached Launch-Verify-Return, reconnect and adoption, local status and live controls, and lightweight result pull-back through `/dispatch`.
- [x] Add multi-GPU gang reservation and drain (`draining_for`).
- [x] Add live queue injection through `add-tasks`.
- [x] Add the `stall_timeout_s` watchdog (log size/mtime + GPU utilization).
- [x] Add resumable SHA256 cross-host relay through `relay_inputs`.
- [x] Record active runs in the `/handoff` Section 9 snapshot (`--dispatch-run-dir` + `$PLUGIN_DATA/dispatch_runs.json`).
- [x] Run real multi-cluster smoke tests and harden DSW container PID-namespace external GPU detection, cross-host `done_markers` pre-check, `stop --kill-remote` state transitions, and readable `--format table` views.

## Context Hygiene (`v3.9.0`)

- [x] Slim the cold-start policy and skills, move advanced CLI guidance to `cli-reference.md`, add two-tier `read_noise` and `codex-read-guard`, and exclude errored reads from telemetry.

## Historical release v3.8.0 — Dispatch Clarity and Synthesis Verification

- [x] Route verbosity declaratively and add the per-dispatch Output Clarity Contract.
- [x] Add structured review receipts and facts-only implementation previews.
- [x] Adopt objective-first verification and the Synthesis Firewall in Communication Charter v3.2.

## Horizontal Subagent Denoising & Chain-Inherited Auto-Handoff (`v3.7.0`)

- [x] Add `remote-runner` and built-in `research` routing, plus configurable checkpoint-scoped noise nudges.
- [x] Propagate auto-handoff to successor conversations and support a parallel subagent track in the Handoff Packet.

## Context Compaction & Session Handoff Automation (`v3.6.0`)

**Status**: Option 1 & Option 3 Implemented in `v3.6.0`; Option 2 Backlog  
**Motivation**: Prevent late-stage context rot in long Antigravity sessions before hitting the platform's automatic `CHECKPOINT` ceiling.

### Verified Platform Constraint

* Antigravity does **not** expose a model-callable `/compact` tool, a `ConversationService/Compact` RPC method, or a user-configurable auto-compaction threshold.
* In interactive sessions, `/compact` (or `/compact <next instruction>`) only triggers on a leading user message.

### Implementation Status

- [x] **Option 1 (Implemented in `v3.6.0`) — Context Watermark Hook (`PreInvocation` + `Stop`)**
  * Reads latest `input_tokens + cache_read_tokens` after the last `CHECKPOINT` from `transcriptPath` via zero-dependency `context_telemetry.py` + `hook_context_guard.py` (`timeout: 5s`, fail-open), sharing `$ANTIGRAVITY_APP_DATA_DIR/plugin_data/codex-orchestrator/handoff_state` with `handoff.sh`.
  * In `v3.6.0`, model-family `cpLimit` thresholds were `Soft = min(200K, 45%)`, `Hard = min(300K, 65%)`, and `Emergency = 80%`. `v4.3.0` raised the soft and hard token ceilings to 240K and 340K. The hook supports `CODEX_HANDOFF_*` overrides, fires once per band per epoch, and checks `continuationActive` and `fullyIdle` in the `Stop` hook in `auto` mode. It omits `systemMessage.metadata` by default to work around Antigravity `v2.35.1`'s `ScrubInternalFields` Go panic on `map<string, string>` metadata (`CODEX_HANDOFF_HOOK_METADATA=1` opt-in on compatible hosts).
- [ ] **Option 2 (Backlog — Headless CLI / unattended pipelines) — External `agy` Auto-Compact Wrapper**
  * Wrap multi-stage headless pipelines to inspect transcript token usage between stages and run `agy --conversation <ID> -p "/compact <next stage instruction>"` automatically when over threshold.
- [x] **Option 3 (Implemented in `v3.6.0`) — Automated Session Handoff (`/handoff` + `handoff.sh`)**
  * Validates a 9-section Handoff Packet (ignoring single-segment slash commands in Sections 6–7), appends deterministic Git & Codex artifact snapshots, preserves `projectId`/`environmentId`/`conversationGroupId`/model via `product.v1.ConversationService`, and prevents split-brain edits with terminal-action & idempotency guards.

### Verification Status (`v3.6.0`)

- [x] Verified live Antigravity `v2.35.1` hook behavior: discovered `ScrubInternalFields` (`proto_utils.go:34`) panics when `systemMessage.metadata` is populated, so default injection embeds the Chinese token summary in `systemMessage` without `metadata` (`CODEX_HANDOFF_HOOK_METADATA=1` opt-in retained for future host releases).
- [x] Confirmed zero external dependencies, zero `__pycache__`, zero personal paths, and fail-open behavior on malformed/missing transcript entries.
- [x] Passed `PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v` and `agy plugin validate --strict`.
