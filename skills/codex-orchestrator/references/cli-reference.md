# Codex Orchestrator CLI Reference

## Short Entrypoint and Workspace Modes

* Run `bin/codex-orch` from the plugin root. Its `run`, `parallel`, `dispatch`, `handoff`, `analytics`, and `doctor` subcommands forward arguments to `scripts/run_codex.sh`, `scripts/run_codex_parallel.sh`, `scripts/remote_dispatch.sh`, `scripts/handoff.sh`, `scripts/analytics.sh`, and `scripts/doctor.sh` in the orchestrator skill, respectively.
* To use the optional `co` alias, run `mkdir -p ~/.local/bin` and `ln -sf "$PWD/bin/codex-orch" ~/.local/bin/co` from the plugin root with `~/.local/bin` on `PATH`.
* `codex-orch run --mode <M>` is an alias for `codex-orch run <M>`. In a Git run with `--worktree`, pass `--keep-worktree` to retain the temporary worktree for post-run inspection.
* For structured review of a non-Git directory, use `codex-orch run review --dir <DIR> --structured --prompt "<scope>"`. Use `review --tree` to review the whole repository in a Git or non-Git directory. It uses read-only exec and records `review_target: "tree"` in the summary. Non-Git Proof-of-Work uses a filesystem baseline instead of Git commit/tree identifiers.
* Use `--allow-shared-non-git` on `parallel` only when explicitly opting into shared-directory execution for non-Git jobs. Shared execution requires coordination between writers.

## Local Attempt Analytics

`codex-orch analytics [--runs-dir DIR] [--format table|json]` groups terminal attempts by their recorded `mode`, `model`, and `effort`. Missing group values appear as `unknown`. The runs directory defaults to `/tmp/codex-orchestrator`, and output defaults to an ASCII table. JSON includes `routing_basis: recorded_request` because model and effort describe the recorded request.

Analytics reads only local summaries. It never creates, modifies, or locks files. It scans to a maximum directory depth of 8 below the root and reads at most 2 MiB of JSON per summary, with a one-byte overflow check. It skips symlinks and the `_worktrees`, `.git`, `__pycache__`, and `node_modules` directories. It prefers immutable `attempts/attempt-NNN/summary.json` files and uses a run's top-level `summary.json` only when that run has no readable canonical summary. Aliases matching a known canonical attempt's `invocation_id` or `attempt_dir` are excluded. The report counts unreadable, oversized, and invalid summary files separately from encountered symlinks.

Completion uses all terminal attempts. Verification and TDD pass rates use their respective attempt counts. Duration and uncached input averages include only records that supply a usable sample. Resumed attempts appear under `resumes`. Missing rates and averages appear as `-` in the table and `null` in JSON.

Exit `0` means the scan succeeded, including when the root is empty or absent. Exit `2` means an argument was invalid or the root could not be scanned, including a symlinked runs root.

## Local Installation Diagnostics

`codex-orch doctor [--profiles-file PATH] [--codex-bin PATH] [--models-cache PATH] [--json]` checks Python 3.9 or newer, the Git and Codex executables, the profiles JSON, the root `hooks.json` interpreters and relative targets, and the directory selected by the plugin data configuration. `--profiles-file` defaults to the bundled configuration. `--codex-bin` defaults to the Codex executable found on `PATH`. `--json` emits a report with `ok` and a `checks` object.

Doctor performs local inspection without creating files or directories, setting permissions, launching executables, or accessing the network. An absent plugin data directory is healthy and stays absent. A symlink, a non-directory, an owner mismatch, or any group or other permission bits produce an error.

`--models-cache PATH` explicitly enables a read of that local Codex `models_cache.json`, bounded to 2 MiB with a one-byte overflow check. The comparison checks configured model names and the model and effort pairs used by mode defaults and the fast preset. It lists `matched_models`, `missing_models`, and `missing_efforts` in JSON. Cache problems and mismatches are advisory. The comparison has no effect on execution routing or subprocess arguments.

Exit `0` means all checks were `ok` or `advisory`. Exit `1` means a required check reported `error`. Exit `2` means an argument was invalid.

## Declarative Profiles, Proof-of-Work & Opt-In Independent TDD

The v4.5.0 defaults come from [`config/profiles.json`](../config/profiles.json). Override them with `--profiles-file` or `CODEX_ORCH_PROFILES_FILE`. The `max_cmds_by_mode` map distinguishes native and exec review.

| Mode | Model | Effort | Speed | Verbosity | Wall timeout | Command budget |
| --- | --- | --- | --- | --- | --- | --- |
| `implement` | `gpt-6.2-sol` | `high` | `ultrafast` | `low` | 1200 s | 24 |
| `consult` | `gpt-6.2-astra` | `high` | `fast` | `medium` | 300 s | 12 |
| `review` | `gpt-6.2-astra` | `max` | `fast` | `high` | 1800 s | 16 for exec, 0 for native |
| `critique` | `gpt-6.2-astra` | `max` | `fast` | `high` | 1800 s | 16 |
| `research`, `analyze` | `gpt-6.2-astra` | `xhigh` | `fast` | `high` | 1800 s | 18 |
| `resume` | Prior model, or `gpt-6.2-astra` | Prior effort, or high | Model capability | `medium` | 600 s | 16 |

`effort_by_mode` falls back to `defaults.effort`. For `resume`, `prior_effort` comes from the prior summary. Missing, empty, `inherit`, or invalid values use the bundled `resume` default of `high`. Explicit `--effort` overrides the recovered effort. `--fast` and an explicit Codex `--profile` take precedence over prior model and effort. With no other overrides, `--fast` selects `gpt-6.2-sol medium ultrafast` and `--profile` inherits routing.

Under the default isolated config, the bundled profiles request `model_reasoning_summary="detailed"` for `gpt-6.2-sol` and `gpt-6.2-astra`, as verified with `codex-cli 0.172.0`. Use `-c 'model_reasoning_summary="none"'` to disable the request or pass `"auto"`, `"concise"`, or `"detailed"` explicitly. The wrapper also omits the default with `--use-user-config`, `--profile`, `--with-mcp`, or `-c` overrides of `model` or `model_provider`. Resume requires an explicit `--model` or a model recovered from verified prior metadata. `codex_monitor` shows completed, non-empty reasoning summaries under `思考` in the live stream.

`speed_by_mode` applies in normal routing when the caller leaves both model and effort implicit and the mode has an entry. The bundled profile has no `resume` speed entry. With implicit speed, an explicit `--model` or `--effort`, or a mode without a speed entry, routes through the resolved model's `low_medium_speed`, `high_speed`, or `max_speed` for the resolved effort. An implicit `max_speed` of `default`, including when `max_speed` is omitted, leaves out `service_tier`. Explicit `--speed default` emits `-c service_tier="default"`.

`timeout_by_mode` falls back to its `default` entry, then to 0 when the map or entry is absent. In the single runner, `--timeout 0` disables the wall timeout unless a trusted repository contract sets `max_timeout_s`, which still applies. In the parallel runner, an omitted timeout or a value of 0 delegates to each worker's single-runner timeout policy.

Worker summaries report `tokens.uncached_input` as `max(0, input - cached)` when both counts are integers. Facts output includes `uncached=<N>` when measurable. Resume warns at 500,000 uncached input tokens or after a wall or stall timeout. Older summaries use input minus cached when available, with raw input as the fallback.

`CODEX_ORCH_TRANSPORT=auto` (the default) selects the HTTPS-only `openai_http` provider for new runs when the effective proxy is loopback and `NO_PROXY` or `no_proxy` does not bypass both `chatgpt.com` and `api.openai.com`. Set `https` to select it without a loopback proxy or `default` to keep Codex's default transport selection. The proxy and certificate environment pass through unchanged. An explicit Codex profile or provider takes precedence. Resume reuses `openai_http` when the prior summary or, for an external thread ID, the local rollout records that provider.

* **Dispatch and Receipts**: `OUTPUT_CLARITY_FOOTER` asks exec workers for self-contained prose, exact anchors, and explicit verification gaps. Use `--no-clarity-footer` to omit it. `review --structured` uses `review-output-schema.json` with P0–P3 findings and unverified areas.
* **Trusted Repo Contract (`.codex-orchestrator.json`)**: Optional JSON file read strictly from pre-run `base_oid` (`git show <base_oid>:.codex-orchestrator.json`) or `--contract <FILE>` (never from the candidate tree modified by Codex; rejects arbitrary `before_run` shell hooks). Supports `allowed_paths`, `protected_paths`, `dirty_policy`, `max_timeout_s`, and `verify_commands` (argv lists run with `shell=False` under stripped `build_child_env()`).
* **Host-Side Proof-of-Work (`--verify-cmd` / `--verify-preset` / `--allowed-path` / `--protected-path`)**. Enforces path policies (exit `5` on violation) and writes host evidence to `verification.json` (exit `6` on failure). For Git, verification runs on a reconstructed candidate worktree. Pass `--verify-isolate-home` to run verification with a temporary private home. The report records `trust_mode` and `home_isolated`.
* **Opt-In Cross-Model Independent TDD (`--tdd`)**. For Git-backed bug fixes and algorithmic contracts, supply a host test command with `--verify-cmd` or select a supported `--verify-preset`.
  1. Freeze an immutable `test_snapshot` (`base_oid -> test_snapshot_commit`). Use `--tdd-test-dir <DIR>` to overlay staged repo-relative tests or use repeatable `--tdd-test-path <GLOB>` to protect existing tests. Add `--tdd-from-working-tree` with `--tdd-test-path` to freeze matching tests from the caller's working tree. This option is mutually exclusive with `--tdd-test-dir`.
  2. Verifies **true RED** before launching Codex (exit `4` if tests pass, collect 0 tests, or hit `ImportError`/`SyntaxError`).
  3. Runs fresh Codex `implement` relative to `test_snapshot_commit` with frozen tests enforced in `protected_paths` (exit `5` on any add/edit/delete/rename of protected tests).
  4. Reconstructs combined candidate tree (`base_oid -> final_tree_oid`) and verifies **true GREEN** with collected tests, no reported failures or errors, consistent zero exit status, and zero unexpected skips (exit `6` on failure). Use `--tdd-allow-skips` to permit skips.

## Supervision, Immutable Attempts & Fail-Closed Exit Codes

The runners use the exit codes below. For handoff, exit `7` means the local conversation service is unavailable and a fallback prompt was persisted.

| Wrapper `status` | Wrapper `exit_code` | Condition |
| :--- | ---: | :--- |
| `ok` | `0` | Child exited `0`, no cancellation/timeout/quota failure, requested schema valid, path policies clean, custody verified, and host verification (if requested) passed. |
| Usage / Preflight error | `2` | Invalid CLI args, unreadable/unsupported `--schema` keyword, invalid trusted `.codex-orchestrator.json` (e.g. forbidden `before_run` hook), unreadable explicit config/rules, bidirectional self-hosting guard hit, or `--dirty-policy fail` on dirty checkout. **Must exit before creating `--out-dir`.** |
| `schema_error` | `3` | Child exited `0` but `last_message.md` failed JSON or JSON Schema validation when `--structured`/`--schema` was requested. |
| `tdd_red_failed` | `4` | Opt-in `--tdd` Stage RED did not produce a genuine collected assertion failure (rejects `Ran 0 tests`, `collected 0 items`, `ImportError`, `ModuleNotFoundError`, `SyntaxError`, `ERROR collecting`, or exit `0`). |
| `protected_path_violation` / `scope_violation` | `5` | Worker added, modified, deleted, or renamed a file matching `protected_paths` (including frozen TDD tests) or outside non-empty `allowed_paths`. Worktree is preserved. |
| `verification_failed` | `6` | Host-side Proof-of-Work (`--verify-cmd`/`--verify-preset`) or TDD Stage GREEN failed (non-zero exit, tree mismatch, 0 collected tests, or unexpected skips without `--tdd-allow-skips`). |
| `ls_api_unreachable` | `7` | The Language Server was unavailable or refused the request without an ambiguous create outcome. The validated packet, manifest, and fallback prompt remain on disk. |
| `create_outcome_unknown` | `7` | A successor creation request may have reached the Language Server and reconciliation could not confirm the result. The artifacts and pending attempt are retained for reconciliation. |
| `paused_quota` | Nonzero child exit code | The wrapper preserves the child exit code when `stderr` or a JSONL `error`/`turn.failed` event indicates a quota or rate-limit failure. Callers should check `status == "paused_quota"`. |
| `timeout` | `124` | Hard monotonic wall timeout (`--timeout`) expired and triggered process-tree cleanup. |
| `stall_timeout` | `125` | Opt-in monotonic event inactivity timeout (`--stall-timeout`) expired and triggered process-tree cleanup. |
| `cancelled` | `128 + signal` | Wrapper/supervisor received `SIGTERM`/`SIGINT`, triggered process-tree cleanup, and failed closed even if the child exited `0`. |
| `error` | child exit code / `1` | Child exited non-zero, custody check failed, or fresh matching `summary.json` / `invocation_id` missing. |

* **Immutable Attempt History**: Every run records immutable files under `<out-dir>/attempts/attempt-NNN/` and atomically publishes top-level `summary.json` last (`resume` discovery ignores `attempts/*/`).
* **Bounded Stdout (`--stdout-mode auto|compact|facts|full`)**. `stdout_mode_by_mode` selects `facts` for `implement`, `compact` for `review`, `critique`, `research`, `analyze`, and `resume`, and `auto` for `consult` and the default. `facts` reports structural counts, severity and verification rollups, and artifact pointers. `auto` compacts responses larger than 4096 bytes. Bounded previews preserve full receipts in `last_message.md` and `summary.json`. Mid-flight agent messages are available in the failure summary on disk.
* **Self-Hosting Safety**: Both `.sh` shims invoke `exec python3 -I -B` and refuse in-place `implement` targeting `scripts/` without `--worktree`.

## Context Telemetry & Native Session Handoff (`/handoff`, `v4.5`)

* **Dual-Constraint Performance Thresholds (`config/profiles.json` `context_handoff`)**: Resolves Antigravity platform truncation limits (`cpLimit`: Gemini 4 / Orchestrator `512K`, Claude 5.5 / Gemini 3.8 `256K`, Claude 4.6 `160K`, Gemini 3.1 Pro `128K`, GPT-OSS `80K`; Orchestrator dual-model threads take the conservative minimum) and computes `Soft = min(240K, 45% × cpLimit)`, `Hard = min(340K, 65% × cpLimit)`, and `Emergency = 80% × cpLimit` (overridable via `CODEX_HANDOFF_*` env vars).
* **Native Lifecycle Hook (`codex-context-handoff` in `hooks.json`)**: Fail-open `PreInvocation` + `Stop` guard (`hook_context_guard.py`, `timeout: 5s`) shares `$ANTIGRAVITY_APP_DATA_DIR/plugin_data/codex-orchestrator/handoff_state` with `handoff.sh`, skips child subagents, resets on `/compact` (`checkpoint_epoch`), fires each band at most once per epoch (omitting `systemMessage.metadata` by default to avoid Antigravity `v2.35.1`'s `ScrubInternalFields` map panic; opt in via `CODEX_HANDOFF_HOOK_METADATA=1`), guards against post-handoff split-brain edits, and supports `CODEX_HANDOFF_MODE=propose|auto|off` (`Stop` nudge active only in effective `auto` mode with `fullyIdle == true` and `continuationActive == false`).
* **Lossless Handoff CLI (`scripts/handoff.sh`)**: `inspect` reads live transcript telemetry; `validate` & `create` enforce the 8-section Handoff Packet contract (`references/handoff-packet-template.md`), verify referenced paths & Git conflict-free status, redact/block secrets, append deterministic `## 9. Deterministic Runtime Snapshot`, preserve `projectId` / `environmentId` / `conversationGroupId` / active model (with tier fallback), enforce `max_hops` and per-epoch idempotency, and fall back cleanly with exit `7` (`ls_api_unreachable`) if local LS RPC is sandbox-blocked.
* **Noise nudges** use the same transcript scan and fire at most once per checkpoint epoch for each type. The default read threshold and rearm delta are both 8. Configure thresholds in `context_handoff.noise_nudge` and toggle them with `CODEX_NOISE_NUDGE`. They remain available with `CODEX_HANDOFF_MODE=off`.
* **Chain inheritance** follows explicit `CODEX_HANDOFF_MODE`, then the successor's `handoff-mode:auto|propose` tag, then the profile default. `--resume-mode auto` tags and pre-seeds the successor, which can start the packet's optional parallel subagent track on its first turn. `inspect` reports `effective_mode` and `tool_activity`.

### Antigravity context limits

| Model | cpLimit |
| --- | ---: |
| Gemini 4 / Orchestrator | 512K |
| Claude 5.5 / Gemini 3.8 | 256K |
| Claude 4.6 | 160K |
| Gemini 3.1 Pro | 128K |
| GPT-OSS | 80K |
| Unknown model | 160K |

### Environment overrides

| Variable | Effect |
| --- | --- |
| `CODEX_ORCH_PROFILES_FILE` | Load a custom profiles JSON file. |
| `CODEX_ORCH_PLUGIN_DATA` | Override the orchestrator plugin data directory. |
| `CODEX_ORCH_VERIFY_ISOLATE_HOME` | Set to `1` to run host verification with a temporary private home. |
| `CODEX_ORCH_ALLOW_INPLACE_SELF_EDIT` | Set to `1` to permit in-place implementation edits to the plugin checkout. |
| `CODEX_HANDOFF_ALLOW_NONLOCAL_LS` | Set to `1` to allow a non-loopback `ANTIGRAVITY_LS_ADDRESS`. |
| `CODEX_GUARD_PROFILE` | Select the default `strict` edit limit or opt into `pragmatic`. |
| `CODEX_GUARD_ALLOW_TMP_SCRIPTS` | Set to `0` to apply the edit guard to scripts in temporary paths that it otherwise exempts. |
| `CODEX_GUARD_STRICT_PAYLOAD` | Set to `1` to deny invalid hook payloads. Diagnostics go to stderr. |
| `CODEX_HANDOFF_MODE` | Select `propose`, `auto`, or `off`. |
| `CODEX_HANDOFF_SOFT_TOKENS`, `CODEX_HANDOFF_HARD_TOKENS` | Override the respective thresholds with positive token counts. |
| `CODEX_HANDOFF_SOFT_RATIO`, `CODEX_HANDOFF_HARD_RATIO` | Set the respective ratios to values in `(0, 1)`. |
| `CODEX_HANDOFF_MAX_HOPS` | Override the default chain limit of five hops with a positive integer. |
| `CODEX_HANDOFF_MODEL` | Set the successor model explicitly. |
| `CODEX_HANDOFF_ARCHIVE_OLD` | Set to `1` to archive the old conversation after success when the user authorized archiving. |
| `CODEX_HANDOFF_HOOK_METADATA` | Set to `1` to opt into hook metadata on compatible hosts. |
| `CODEX_NOISE_NUDGE` | Toggle remote and direct-read notices independently of the handoff mode. |
| `CODEX_READ_GUARD` | Disable with `0`, `off`, `false`, or `no`. |
| `CODEX_READ_GUARD_MAX_BYTES` | Set a positive size threshold in bytes (default 20480). |
| `CODEX_READ_GUARD_MAX_SPAN_LINES` | Set a positive maximum bounded span (default 450 lines). |
| `CODEX_READ_GUARD_MAX_SLICE_BYTES` | Set a positive maximum measured slice size in bytes (default 32768). |

The read guard allows handoff packets, media and binary files, and child subagent reads. A positive `ByteOffset` permits continuation if the remaining bytes fit the slice limit or a bounded line range from that offset can be verified to fit it. Users can explicitly request “全文读取” to allow a full read. Direct-read notices can fire after a count and model-relative token threshold or a single read-associated spike. A second notice can fire if direct reads continue beyond the rearm threshold, including after a research invocation.

For self-hosted changes, invoke the installed runner with `implement --dir "<plugin-repo>" --worktree`, keeping `--spec` and `--out-dir` outside the target checkout. Inspect the isolated candidate and its verification before applying the patch.

## Remote Multi-Server GPU Master Scheduler (remote_dispatch.sh)

For `validate`, `plan`, `overview`, and a fresh `start`, inventory resolution is `--cluster`, then `CODEX_ORCH_CLUSTER_CONFIG`, then `~/.config/codex-orchestrator/clusters.json`. Keep inventory outside the plugin. `start --resume` uses the saved run configuration. For SSH hosts, set `ssh_target: "auto"` to resolve the endpoint from `AGENTS.md` in the workspace or an ancestor. Use `--workspace <dir>` when launching or probing from outside the project.

Per-run commands accept one of `--run-dir <dir>`, `--run <id-or-prefix>`, or `--queue <name>`. An exact run ID takes precedence over a prefix. Active runs take precedence among otherwise matching entries. Queue lookup checks the workspace's deterministic queue path and can also resolve a registered queue by name.

| Subcommand | Behavior |
| --- | --- |
| `validate` | Checks the inventory, manifest, DAG, and placeholder compatibility. |
| `plan [--live-probe]` | Reports eligibility and execution order. The flag adds live GPU and disk observations. |
| `start [--sync] [--caffeinate]` | Dispatches Wave 1, prints a receipt, and detaches the controller when work remains. Use `start --resume --run-dir <dir>` to restart the controller. |
| `submit --host <id> --cmd <command>` | Queues a single task. Use `--cmd-file <path>` to provide the command from a file. |
| `adopt --host <id> --name <task> --job-id <id>` | Tracks an existing `batch_cli` job. |
| `triage --task <id>` | Reads task events and the log tail. Set `--max-events` and `--max-lines` to bound the output. |
| `ps [--all] [--format table\|json]` | Lists registered active runs and runs updated in the last 24 hours. `--all` includes older runs. |
| `overview [--cluster <path>] [--workspace <dir>] [--format table\|json]` | Probes inventory hosts in parallel and reports GPU or pod capacity, active leases, and active runs. |
| `run` | Runs the controller loop in the foreground for an existing run. |
| `tick` | Executes one scheduling cycle for an existing run. Use `--force-probe` to request a fresh probe. |
| `status [--format table]` | Reads the local summary by default. `--refresh` runs a scheduling tick with a forced probe before reading the summary. |
| `cordon --host <id> [--gpu <index>] [--preempt]` | Blocks new placements on the selected host or GPU. The preemption flag also interrupts affected scheduler attempts. |
| `uncordon --host <id> [--gpu <index>]` | Allows new placements on the selected host or GPU. |
| `requeue --task <id>\|--failed` | Requeues a selected task or failed tasks. |
| `cancel --task <id>\|--all` | Cancels a selected task or all tasks. |
| `logs --task <id> [--lines 60] [--format text\|json]` | Returns a bounded task log tail. |
| `wait [--until change\|terminal] [--timeout 1800] [--poll-interval 15]` | Waits for a state change or a terminal run. |
| `host-set --host <id> --ssh-target <target> [--ssh-port <port>]` | Updates the host SSH endpoint for the run. |
| `add-tasks --tasks <file.json> [--auto-resume]` | Validates and appends tasks under lock and can resume the controller. |
| `receipt --task <id> [--artifact <REL>...]` | Emits task evidence with `codex-rsi` v2 transfer-manifest interop. |
| `pull [--task <id>] [--dest <dir>]` | Pulls lightweight results, defaulting to `<run_dir>/results/<task_id>/`. |
| `stop [--kill-remote]` | Stops the controller. The flag stops active remote attempts and marks confirmed kills `cancelled`. |

`submit` and `adopt` accept `--queue <name>` and `--keep-alive-s <seconds>` for reusable workspace queues and idle controller retention. Use `--nodes` for the number of nodes and `--gpus` for GPUs per node. Manifest tasks use `nodes` and `gpus` for the same resource request and can set `backend_overrides` to customize the host adapter configuration for that task.

Use `--manifest` for `validate`, `plan`, and fresh `start`. Pass `--run-dir` to `start` and every command that operates on an existing run. Manifest tasks support `{inputs_dir}` alongside `{dep.<id>.out_dir}`, `stall_timeout_s`, multi-GPU `draining_for` reservation, and resumable SHA256-verified cross-host `relay_inputs` (capped by `max_bytes`). Active runs are registered in `$PLUGIN_DATA/dispatch_runs.json` and auto-included in `handoff.sh create` Section 9 (`dispatch_runs`, or pass `--dispatch-run-dir <dir>`). Exit codes are `0` for successful CLI completion, `1` for an operational error, `2` for invalid arguments or configuration, `6` for startup without a healthy host or task progress, and `128+sig` when the controller loop is interrupted by a handled signal. Check the receipt or status for individual task outcomes.

```sh
SCRIPTS=~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts
"$SCRIPTS/remote_dispatch.sh" start --cluster "$HOME/.config/codex-orchestrator/clusters.json" \
  --manifest ./jobs.json --run-dir ./runs/sweep-01
"$SCRIPTS/remote_dispatch.sh" status --run-dir ./runs/sweep-01 --format table
```

## Invocation Examples

```bash
SCRIPTS=~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts

# 1. Default 1-hop structured implementation with host-side Proof-of-Work
"$SCRIPTS/run_codex.sh" implement \
  --dir "/path/to/repo" --structured --timeout 1200 --stall-timeout 360 \
  --verify-cmd '["python3", "-m", "unittest", "discover", "-s", "tests"]' \
  --spec /tmp/codex-orchestrator/task-1/spec.md \
  --out-dir /tmp/codex-orchestrator/task-1/implement

# 2. Opt-in Cross-Model Independent TDD (staging tests in /tmp/.../tdd_tests)
"$SCRIPTS/run_codex.sh" implement \
  --dir "/path/to/repo" --structured --tdd \
  --tdd-test-dir /tmp/codex-orchestrator/bug-1/tdd_tests \
  --tdd-test-path "tests/test_bugfix.py" \
  --verify-cmd '["python3", "-m", "unittest", "tests/test_bugfix.py"]' \
  --spec /tmp/codex-orchestrator/bug-1/spec.md \
  --out-dir /tmp/codex-orchestrator/bug-1/tdd

# 3. Parallel DAG implementation with auto ownership table, custody check & combined Proof-of-Work
"$SCRIPTS/run_codex_parallel.sh" \
  --out-dir /tmp/codex-orchestrator/topic-1/stage1 \
  --mode implement --structured --max-parallel 3 --timeout 1200 \
  --verify-preset unit --dir "/path/to/repo" \
  --manifest /tmp/codex-orchestrator/topic-1/manifest.json

# 4. Inspect live context health or launch a lossless successor conversation
"$SCRIPTS/handoff.sh" inspect
"$SCRIPTS/handoff.sh" create \
  --packet /tmp/codex-orchestrator/topic-1/handoff-draft.md \
  --workspace "/path/to/repo" \
  --artifact-dir /tmp/codex-orchestrator/topic-1 \
  --resume-mode auto
```

Never print, inspect, or log `~/.codex/auth.json` or API keys.

## External batch adapters

Set `backend: "batch_cli"` and `backend_config.adapter_argv` for a batch host. Use `plan --live-probe` to inspect its reported capacity, then use the same `start`, `status`, `logs`, `cancel`, `pull`, and `receipt` commands as for SSH hosts. Dispatch output shows the external job ID in the job handle column. A queued job can wait past its log-stall limit. The task's wall-clock timeout still applies. See the [Protocol v1 adapter contract](batch-cli-adapter-contract.md).
