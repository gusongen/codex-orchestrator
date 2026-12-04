---
name: dispatch
description: >-
  Use remote_dispatch.sh for centralized dynamic multi-server GPU scheduling with
  work-stealing across heterogeneous clusters, DAG failure isolation, co-tenancy
  safety, Launch-Verify-Return, and lightweight result pull-back.
---

# /dispatch
Use `scripts/remote_dispatch.sh` (or `codex-orch dispatch`) from the installed `codex-orchestrator` skill directory.
- **Quick Sweep (`submit` / `sweep`):** `codex-orch dispatch sweep --name eval --tags dsw,8ppu --cwd /srv/project --item seed1 --item seed2 --cmd 'python -B eval.py --seed "$DISPATCH_ITEM" --output-dir "$DISPATCH_ITEM_OUT"'` (injects `DISPATCH_ITEM`, `DISPATCH_ITEM_INDEX`, `DISPATCH_ITEM_OUT`; set `"off_limits": true` in `clusters.json` to reserve hosts unless `--allow-off-limits` is passed).
**Short-Eval Matrix.** Save as `short-eval.json` and adapt to your project (`python` and `repo_dir` in host `vars`; keep `preflight` fast and read-only):
```json
{"version": "1", "run_id": "short-eval", "defaults": {"gpus": 1, "requires_tags": ["8ppu", "dsw"], "allowed_hosts": ["hangzhou-8ppu", "hangzhou-8ppu-b"]},
 "preflight": {"cmd": "{python} -B -c 'import torch' && test -d \"{repo_dir}\"", "timeout_s": 30},
 "tasks": [{"id": "eval-seed-1", "cmd": "{python} \"{repo_dir}/eval.py\" --seed 1 --output-dir \"{out_dir}\""},
           {"id": "eval-seed-2", "cmd": "{python} \"{repo_dir}/eval.py\" --seed 2 --output-dir \"{out_dir}\""}]}
```
```sh
scripts/remote_dispatch.sh plan --manifest ./short-eval.json --live-probe --format table
scripts/remote_dispatch.sh start --manifest ./short-eval.json --run-dir ./runs/short-eval
```

1. **Prepare inventory and manifest.** Keep `clusters.json` outside the plugin repo.
   Resolve it with `--cluster`, then `$CODEX_ORCH_CLUSTER_CONFIG`, then `~/.config/codex-orchestrator/clusters.json`. Use [the inventory example](../codex-orchestrator/references/cluster-inventory-example.json).
   Use `backend: "ssh_host"` for SSH workers. For batch workers, set `backend: "batch_cli"` and `backend_config.adapter_argv` to an external [Protocol v1 adapter](../codex-orchestrator/references/batch-cli-adapter-contract.md).
   Set `external_gpu_policy: "yield_gpu"` to yield busy GPUs while continuing to use eligible GPUs on the host. Use `yield_max_busy_gpus` to cap the tolerated busy GPU count.
   Write host-agnostic `jobs.json` with `{python}`, `{repo_dir}`, `{cache_dir}`, `{out_dir}`, and optional `{inputs_dir}`. Set `requires_tags`, `depends_on`, `done_markers`, `stall_timeout_s`, and `relay_inputs` as needed. Use `pull_to_local` for automatic retrieval and `pull_excludes` to omit bulky files.
2. **Validate and dry-run.** Run `scripts/remote_dispatch.sh validate --manifest ./jobs.json` to check the schema, DAG, and host variables. Run `plan --live-probe` with the manifest as above to check GPU availability and disk headroom on eligible hosts.
3. **Launch-Verify-Return.** Run `scripts/remote_dispatch.sh start --cluster <clusters.json> --manifest <jobs.json> --run-dir <dir> [--sync] [--caffeinate]`.
   Confirm Wave 1 placements from the compact JSON receipt. Return a concise Chinese brief with `run_dir`, the active host-to-GPU map, and the status command. Report blocked or empty placements as shown in the receipt.
4. **Monitor, inject, and control.** Use `scripts/remote_dispatch.sh ps --format table` to list active runs and runs updated in the last 24 hours. Add `--all` for all registered runs. `overview [--cluster <path>] [--workspace <dir>] --format table` probes the entire inventory and shows active tasks and leases. When hosts such as online-serving nodes must stay untouched, use manifest-scoped `plan --live-probe` and local `status` in place of `overview`. Both list commands accept `--format json`.
   Use `status --run-dir <dir> --format table` to read a local run summary without SSH calls. Per-run commands also accept `--run <id-or-prefix>` or `--queue <name>`. Use `tick` for one scheduling cycle from `/schedule`. Prefer `status` when the detached controller owns the loop.
   Use `logs --run-dir <dir> --task <id> [--lines 60] [--format text|json]` to tail logs and `wait --run-dir <dir> --until change|terminal` to wait for a state change or a terminal run.
   Hosts in `preflight_failed` retry automatically with backoff. Use `host-set --run-dir <dir> --host <id> --ssh-target <target> [--ssh-port <port>]` to update a run's SSH endpoint.
   Use `add-tasks --run-dir <dir> --tasks <file.json> [--auto-resume]` to inject DAG tasks and optionally resume the controller. Multi-GPU tasks reserve and drain the fastest eligible host (`draining_for`) while other hosts keep running 1-GPU sweeps.
   Use `cordon [--preempt]`, `uncordon`, `requeue`, `cancel`, `pull`, and `stop [--kill-remote]` as needed. See the [CLI reference](../codex-orchestrator/references/cli-reference.md#remote-multi-server-gpu-master-scheduler-remote_dispatchsh) for selectors.
   Remote jobs survive local sleep or disconnect. If the controller has exited, reconnect with `scripts/remote_dispatch.sh start --resume --run-dir <dir>`.
5. **Analyze and hand off.** Lightweight results pulled to `<run_dir>/results/<task_id>/` feed directly into `/analyze`. Detached controllers never block the `/handoff` Quiescence Gate and are auto-recorded in `/handoff` Section 9 (`dispatch_runs`, or pass `--dispatch-run-dir <dir>`).
   Use `receipt --run-dir <dir> --task <id> [--artifact <REL>...]` for task evidence and `codex-rsi` v2 transfer-manifest interop.

Use `submit --host <id> --name <task> --cmd '<command>'` for single or queued host-specific jobs, including DLC. It pins `allowed_hosts=(host_id,)`. Use `start --manifest` for sweeps with task-specific settings or DAG dependencies. Use `adopt --host <id> --name <task> --job-id <id>` to track an existing `batch_cli` job. Pass `--queue <name>` to reuse a workspace-scoped queue and `--keep-alive-s <seconds>` to keep its controller available during idle periods. Pass `--workspace <dir>` when launching outside the project. Use `triage --run <id-or-prefix> --task <id>` for bounded event and log evidence.

Set `nodes` for multi-node `batch_cli` tasks and `gpus` for GPUs per node. Task-level `backend_overrides` customize the host adapter configuration for submission. For SSH hosts, `ssh_target: "auto"` resolves the endpoint from the workspace's `AGENTS.md`.
