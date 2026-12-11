# Codex Monitor sidebar and DLC jobs

The Monitor is available both in Antigravity's right-hand auxiliary panel and as a
**Codex Monitor** shortcut in the left Plugins section. Both entry points use the
same sidecar. Task details start collapsed, remember the user's choice, and open
when a Codex task or Dispatch run is selected. The default palette is Rosé Pine.

## Optional personal DLC inventory

DLC monitoring is disabled until explicitly configured. It runs on the same host
as the sidecar, so an Antigravity SSH window queries with that remote host's CLI
and credentials. No credentials are copied to the desktop. The DLC panel is
independent of the Codex task scope selector.

1. Install the Aliyun CLI on the sidecar host and authenticate a **personal**
   profile, including OAuth profiles. The Aliyun Python SDK is not required.
2. Run `aliyun sts GetCallerIdentity --config-path <personal-config> --profile
   <personal-profile>` privately to confirm the expected user and account IDs.
   Do not put the CLI's credential configuration, OAuth tokens, or query output
   in this repository.
3. Copy [the example](examples/dlc-monitor.example.json) to
   `~/.config/codex-orchestrator/dlc-monitor.json` on that host and replace its
   placeholders. Alternatively set `CODEX_MONITOR_DLC_CONFIG` in the sidecar
   environment to point to a private JSON file. Protect that file with `chmod 600`.
4. Reload the sidecar after changing configuration. Missing, disabled or invalid
   configuration never invokes the CLI. Both expected identity fields, the
   explicit CLI configuration path, profile, and regions are required.

`cli` may be an absolute executable path or a command on `PATH`. List only the
regions you want to query. `start_time` controls the historical query window; the
default includes all API-visible history since 2000 rather than only the API's
last-seven-days default. It cannot recover deleted or inaccessible jobs.
`accelerator_labels` optionally maps quota IDs to `GPU`, `PPU` or `CPU`; unknown
hardware is displayed as `GPU/PPU`, never guessed from its region.

The worker validates `sts GetCallerIdentity` before each refresh and calls only
`pai-dlc ListJobs` and `GetJob`, with `ShowOwn=true`, `FromAllWorkspaces=true`, an
explicit submitter filter, and pagination. Returned submitter IDs are checked
again. There is no fallback to a server's default identity and no submit, stop,
or restart action.

## Display and refresh

The **My DLC jobs / 我的 DLC 任务** section defaults to active jobs and supports
all visible history, running/queued/finished filters, and name or Job ID search.
Expand a row for quota, priority, timestamps and Pod details. Requested instances
come from job specifications. Assigned physical hosts are deduplicated from
current Pod bindings; an API list row's `NodeCount=0` is not treated as proof that
a running job owns no nodes. Hidden PPU node names may be deduplicated by host IP
inside the worker, but those IPs are never exposed or cached.

Training-step percentages and actual compute utilization remain **unknown** when
the API does not supply them. Allocated nodes and requested accelerators are not
compute-utilization measurements. Resource-reserving success/failure states
remain active until released.

An ordinary sidecar worker refreshes every 60 seconds without LLM calls. The UI
polls the projected cache every five seconds. The section's refresh icon and the
main refresh button both request a refresh; the section icon spins and disables
repeat clicks while work is in progress. A ten-second minimum request interval
and a single in-flight worker coalesce repeated requests. CLI failures retry the
same configured identity up to three times. Failed regions retain their last
good snapshot with a stale/error marker; restarting also marks cached data stale
until revalidated. Closing the sidecar stops future automatic refreshes.

The private cache is `personal_dlc_jobs.json` under the resolved plugin-data
directory, mode `0600`. It contains only projected display fields, never job
commands, environments, credential configurations, Pod IPs or OAuth tokens.
Changing the account, profile or query scope invalidates the old cache.

## GPU model labels

Job cards show the GPU model from the job's `GPUType` / `JobSpecs.ResourceConfig.GPUType`.
When the job API leaves those fields empty, the worker matches `ResourceId` to
fresh quota metadata in `cluster_gpu_cache.json` (at most five minutes old).
It does not infer hardware from the region or job name. Missing or conflicting
metadata is displayed as unknown, and details identify whether the source is
the job specification or quota inventory.

For provider SKU codes, optionally place a private JSON map such as
`{"EXAMPLE-SKU": "Friendly GPU name"}` in
`~/.config/codex-orchestrator/dlc-monitor-models.json`, or set
`CODEX_MONITOR_DLC_MODELS` to another private file. Display aliases keep the
original API code visible in parentheses. This does not change resource requests.

## Resource adapters

Existing `/api/gpu` probes can pass optional `quota_name`, `quota_id`, `gpu_type`,
`capacity_source`, `nodes_known`, and `node_details` through their capacity data.
Each node detail contains `name`, `state`, `gpu_type`, `total`, `allocated`, and
`free`. Text goes through Monitor's existing redaction. For overlapping parent
and child quotas, set `monitor_summary_exclude: true` inside the child's batch
adapter configuration to show its detail without adding it to the aggregate
again. This is an explicit adapter configuration choice, not automatic hierarchy
detection. PPU node sizing uses the adapter's `pod_gpu` setting.

## Offline checks

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_monitor_http.py'
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_personal_dlc_jobs.py'
```

Tests use synthetic identities, quota names and job fixtures; no real cloud
account or live credentials are required.
