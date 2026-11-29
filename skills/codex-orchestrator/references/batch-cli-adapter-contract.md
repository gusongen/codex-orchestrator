# Batch CLI adapter protocol v1

Set `backend: "batch_cli"` on an inventory host. Set `backend_config.adapter_argv` to a non-empty array containing the external adapter executable and any fixed arguments. Optional settings include a positive subprocess `timeout_s` (60 seconds by default), a positive integer `max_concurrent_jobs`, a string-to-string process `env` map, and an opaque `config` object. Validation and planning can load an inventory without an adapter command. Preflight then fails with exit code 6 and identifies the missing option.

## Process and message format

The controller expands a leading `~` on each argument and invokes `<adapter_argv...> <action>` directly without a shell. It merges the configured process environment into its filtered child environment. The adapter reads one UTF-8 JSON object from stdin and writes one UTF-8 JSON object to stdout. Keep diagnostics on stderr, avoid emitting credentials on either stream, and return exit code zero to deliver a protocol response. The controller redacts recognized secrets in diagnostics and treats process failures, timeouts, and malformed replies as adapter failures.

Every request contains `protocol_version` (the string `"1"`), `action`, `host_id`, `work_root`, `accelerator`, `gpu_ids`, `env`, `vars`, `setup_cmd`, and `config`. The controller passes `config` through unchanged. All replies contain a boolean `ok` and can include a string or null `error`.

| Action | Additional request fields | Additional response fields and behavior |
| --- | --- | --- |
| `preflight` | `rendered_cmd`, `timeout_s` | Verify adapter connectivity, configuration, and storage. Run the provided preflight command when it is non-empty. |
| `probe` | `active_attempts`, `marker_checks`, `timeout_s` | Return optional `disk_free_gb`, `mount_error`, `warning`, `gpus`, `attempts`, and `existing_done_tasks` (task ID array). |
| `submit` | `task_id`, `task_name`, `run_id`, `out_dir`, `attempt_dir`, `gpus` (requested count), `gpu_ids` (assigned indices), `rendered_cmd`, `task_env`, `done_markers`, `timeout_s` (task wall-clock limit or null), `allow_shell_errors`, optional `attempt` (integer) and `submission_key` (string) | Return a non-empty string `job_id` on success. Persist the association with `submission_key` if the adapter supports `lookup`. |
| `lookup` (optional) | `task_id`, `attempt`, `attempt_dir`, `submission_key`, `timeout_s` | Return `{"ok": true, "found": true, "job_id": "<job-id>"}` if the submission exists or `{"ok": true, "found": false, "job_id": null}` if it is known to be absent. |
| `cancel` | `job_id`, `timeout_s` | Cancel the job identified by the exact string returned by submit. |
| `pull` | `remote_out_dir`, `local_dest_dir`, `excludes`, `max_mb`, `timeout_s` | Populate the existing local staging directory with regular output files within the requested limit. The controller hashes and publishes them for immutable v2 receipts. |
| `sync` | `local_dir`, `remote_dir`, `excludes`, `timeout_s` | Copy the local tree to the execution environment. |
| `mirror` | `remote_out_dir`, `remote_mirror_dir`, `timeout_s`, `excludes` | Mirror the output directory in the execution environment while honoring the exclusion list. |
| `relay_pull` | `remote_src_path`, `local_cache_path`, `max_bytes` | Write one regular file to the local path within the byte limit. |
| `relay_push` | `local_cache_path`, `remote_dst_path`, `stage_dst_path` | Upload the cached file and stage it at the additional path when that path is non-null. |

The submission and mirror fields are additive in Protocol v1. Adapters without `lookup` support may return exit code `2` or reply with `{"ok": false, "unsupported": true}`. For unimplemented relay actions, reply with `{"ok": false, "unsupported": true}`. The controller treats that relay failure as non-retryable. Configure adapters only from trusted inventory. Adapters run with the controller account's local permissions and own all provider-specific operations and credentials.

## Probe observations

`active_attempts` contains objects with `task_id`, `attempt`, `external_job_id`, `pgid`, `out_dir`, `attempt_dir`, `gpu_ids`, and `done_markers`. Batch attempts have a null `pgid`. Entries in `marker_checks` contain `task_id`, `out_dir`, and `done_markers` for existing-output detection.

Return `attempts` as an object keyed by task ID. Each observation has a `job_state` and may include `attempt`, `exit_code`, `done_markers_present`, `log_tail`, `log_size`, and `log_mtime`. Omit attempts whose state is unknown. The controller normalizes `pending` to `queued`. Queued and running jobs remain active. Queued jobs refresh the stall timer. A succeeded job maps to exit code 0 and defaults to having its markers present. A failed job uses its reported nonzero integer exit code or 1. A cancelled job maps to 143. Both failed and cancelled jobs default to having their markers absent.

Each GPU slot object has an integer `index` and can include `memory_total_mb`, `memory_used_mb`, `utilization_pct`, `external_pids`, and `external_busy`. Omitted or null `gpus` gives CPU hosts an empty slot list and other hosts the configured `gpu_ids` or contiguous virtual indices sized by `max_concurrent_jobs` (default one).
