"""Read-only personal DLC inventory. Never persist commands, envs or credentials."""

import copy
import hashlib
import re
import json
import math
import os
import subprocess
import time
from pathlib import Path
from threading import Lock, Thread

TERMINAL = {"Succeeded", "Failed", "Stopped"}
RESERVING = {"SucceededReserving", "FailedReserving"}


def load_config(environ=None):
    variables = os.environ if environ is None else environ
    path = Path(
        variables.get("CODEX_MONITOR_DLC_CONFIG")
        or "~/.config/codex-orchestrator/dlc-monitor.json"
    ).expanduser()
    try:
        if not path.exists():
            return {"enabled": False}
        if path.stat().st_size > 65536:
            raise ValueError("oversized configuration")
        config = json.loads(path.read_text())
        if not isinstance(config, dict):
            raise ValueError("invalid configuration")
        if config.get("enabled") is not True:
            return {"enabled": False}
        required = ("config_path", "profile", "expected_user_id", "expected_account_id")
        if any(
            not isinstance(config.get(k), str) or not config[k].strip()
            for k in required
        ):
            raise ValueError("identity-bound profile required")
        regions = config.get("regions")
        if (
            not isinstance(regions, list)
            or not regions
            or len(regions) > 16
            or any(
                not isinstance(r, str) or not re.fullmatch(r"[a-z]+(?:-[a-z0-9]+)+", r)
                for r in regions
            )
            or len(set(regions)) != len(regions)
        ):
            raise ValueError("invalid regions")
        if (
            not isinstance(config.get("cli", "aliyun"), str)
            or not config.get("cli", "aliyun").strip()
        ):
            raise ValueError("invalid CLI")
        start_time = config.get("start_time", "2000-01-01T00:00:00Z")
        if not isinstance(start_time, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", start_time
        ):
            raise ValueError("invalid query start time")
        labels = config.get("accelerator_labels", {})
        if not isinstance(labels, dict) or any(
            not isinstance(k, str) or v not in ("GPU", "PPU", "CPU")
            for k, v in labels.items()
        ):
            raise ValueError("invalid accelerator labels")
        return {**config, "start_time": start_time, "accelerator_labels": labels}
    except (OSError, ValueError, TypeError):
        return {"enabled": False, "configuration_error": True}


class PersonalCLI:
    def __init__(self, config):
        self.command = [str(Path(config.get("cli", "aliyun")).expanduser())]
        self.auth = [
            "--config-path",
            str(Path(config["config_path"]).expanduser()),
            "--profile",
            config["profile"],
        ]

    def __call__(self, product, action, args=(), *, deadline=None):
        if (product, action) not in {
            ("sts", "GetCallerIdentity"),
            ("pai-dlc", "ListJobs"),
            ("pai-dlc", "GetJob"),
        }:
            raise ValueError("Monitor CLI is read-only")
        for attempt in range(3):
            remaining = deadline - time.monotonic() if deadline is not None else 15
            if remaining <= 0:
                raise TimeoutError("个人 CLI 查询超时；保留上次数据")
            try:
                result = subprocess.run(
                    [*self.command, product, action, *args, *self.auth],
                    capture_output=True,
                    text=True,
                    timeout=min(15, remaining),
                )
                if result.returncode == 0:
                    return json.loads(result.stdout)
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
            if attempt < 2:
                remaining = deadline - time.monotonic() if deadline is not None else attempt + 1
                time.sleep(max(0, min(attempt + 1, remaining)))
        raise RuntimeError("个人 CLI 查询失败（认证、权限或网络）；未使用默认身份")


def text(value, limit=512):
    return str(value or "")[:limit]


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (ValueError, TypeError):
        return None


def load_model_labels():
    """Optional display aliases; never infer physical hardware from a task name."""
    path = Path(os.environ.get("CODEX_MONITOR_DLC_MODELS") or
                "~/.config/codex-orchestrator/dlc-monitor-models.json").expanduser()
    try:
        if path.stat().st_size > 65536:
            return {}
        labels = json.loads(path.read_text())
        if not isinstance(labels, dict):
            return {}
        return {key: value for key, value in labels.items()
                if isinstance(key, str) and isinstance(value, str) and
                0 < len(key) <= 128 and 0 < len(value.strip()) <= 128}
    except (OSError, ValueError, TypeError):
        return {}


def quota_model_inventory(path, now=None):
    """Reuse fresh /api/gpu probe data instead of adding cloud calls per job."""
    now = time.time() if now is None else now
    try:
        rows = json.loads(Path(path).read_text()).get("hosts", {})
        models = {}
        for row in rows.values():
            if not isinstance(row, dict):
                continue
            stamp = number(row.get("probed_at"))
            qid, model = row.get("quota_id"), row.get("gpu_type")
            if stamp is not None and 0 <= now - stamp <= 300 and isinstance(qid, str) and isinstance(model, str) and model.strip():
                models.setdefault(qid, set()).add(model.strip()[:128])
        return {qid: next(iter(types)) for qid, types in models.items() if len(types) == 1}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def job_hardware(job, quota_models=None, labels=None):
    types = []
    direct = job.get("GPUType")
    if isinstance(direct, str) and direct.strip():
        types.append(direct.strip()[:128])
    for spec in job.get("JobSpecs") or []:
        model = (spec.get("ResourceConfig") or {}).get("GPUType")
        if isinstance(model, str) and model.strip() and model.strip()[:128] not in types:
            types.append(model.strip()[:128])
    source = "job_spec" if types else None
    fallback = (quota_models or {}).get(str(job.get("ResourceId")))
    if not types and fallback:
        types.append(fallback)
        source = "quota_inventory"
    labels = labels or {}
    display = [f"{labels[t]}（{t}）" if labels.get(t) and labels[t] != t else t for t in types]
    return {"gpu_type": " / ".join(types) or None,
            "gpu_model": " / ".join(display) or None, "gpu_model_source": source}


def project(job, region, detail=None, accelerator_labels=None, quota_models=None, model_labels=None):
    specs = job.get("JobSpecs") or []
    requested = sum(number(s.get("PodCount")) or 0 for s in specs)
    requested = (
        number(job.get("PodCount")) if job.get("PodCount") is not None else requested
    )
    requested_gpu = number(job.get("RequestGPU"))
    if requested_gpu is None:
        requested_gpu = sum(
            (number(s.get("PodCount")) or 0)
            * (number((s.get("ResourceConfig") or {}).get("GPU")) or 0)
            for s in specs
        )
    status = text(job.get("Status"))
    pods = None if detail is None else detail.get("Pods")
    pod_rows = []
    bindings = set()
    for pod in pods or []:
        # Ip identifies the physical host when PPU NodeName is hidden. Never expose IPs.
        bound = text(pod.get("NodeName")) or text(pod.get("Ip"))
        active = status in RESERVING or pod.get("Status") not in TERMINAL
        if bound and active and status not in TERMINAL:
            bindings.add(bound)
        pod_rows.append(
            {
                "id": text(pod.get("PodId")),
                "status": text(pod.get("Status")),
                "node": text(pod.get("NodeName")) or None,
            }
        )
    allocated = (
        0 if status in TERMINAL else (len(bindings) if pods is not None else None)
    )
    # A running Pod without an exposed host binding does not prove a node count.
    if (
        status not in TERMINAL
        and pods
        and not bindings
        and any(p.get("Status") == "Running" for p in pods)
    ):
        allocated = None
    return {
        **job_hardware(job, quota_models, model_labels),
        "id": text(job.get("JobId")),
        "name": text(job.get("DisplayName")),
        "status": status,
        "region": region,
        "workspace": text(job.get("WorkspaceId")),
        "quota": text(
            job.get("ResourceQuotaName")
            or job.get("ResourceName")
            or job.get("ResourceId")
        ),
        "quota_id": text(job.get("ResourceId")),
        "priority": number(job.get("Priority")),
        "requested_nodes": requested,
        "allocated_nodes": allocated,
        "requested_accelerators": requested_gpu,
        "accelerator": (accelerator_labels or {}).get(
            str(job.get("ResourceId")), "GPU/PPU"
        ),
        "created_at": text(job.get("GmtCreateTime")),
        "started_at": text(job.get("GmtRunningTime")),
        "finished_at": text(
            job.get("GmtFinishTime")
            or job.get("GmtSuccessedTime")
            or job.get("GmtFailedTime")
            or job.get("GmtStoppedTime")
        ),
        "pods": pod_rows,
        "pods_known": pods is not None,
        "training_progress": None,
    }


def list_region(region, query, config, quota_models=None, model_labels=None):
    rows = []
    for page in range(1, 101):
        body = query(
            "pai-dlc",
            "ListJobs",
            [
                "--region",
                region,
                "--ShowOwn",
                "true",
                "--FromAllWorkspaces",
                "true",
                "--UserIdForFilter",
                config["expected_user_id"],
                "--StartTime",
                config["start_time"],
                "--SortBy",
                "GmtCreateTime",
                "--Order",
                "desc",
                "--PageSize",
                "100",
                "--PageNumber",
                str(page),
            ],
        )
        batch = body.get("Jobs") or []
        if any(str(j.get("UserId")) != config["expected_user_id"] for j in batch):
            raise RuntimeError("任务提交人校验失败")
        rows.extend(batch)
        if len(rows) >= int(body["TotalCount"]):
            break
        if not batch:
            raise RuntimeError("任务分页不完整")
    else:
        raise RuntimeError("任务分页超过安全上限，结果未标记为完整")

    def enrich(job):
        detail = None
        if job.get("Status") not in TERMINAL:
            try:
                candidate = query(
                    "pai-dlc", "GetJob", ["--region", region, "--JobId", job["JobId"]]
                )
                if str(candidate.get("UserId")) == config[
                    "expected_user_id"
                ] and candidate.get("JobId") == job.get("JobId"):
                    detail = candidate
                    job = candidate
            except Exception:
                pass  # Keep list data, explicitly mark node/Pod details unknown.
        return project(job, region, detail, config.get("accelerator_labels"), quota_models, model_labels)

    # Keep cloud reads in the sidecar's daemon worker so shutdown never waits
    # for a ThreadPoolExecutor global exit hook during an unreachable-host retry.
    return [enrich(job) for job in rows]


class JobInventory:
    def __init__(self, path, query=None, config=None):
        self.path = Path(path)
        self.config = load_config() if config is None else config
        self.enabled = self.config.get("enabled") is True
        self.query = query or (PersonalCLI(self.config) if self.enabled else None)
        self.scope_key = hashlib.sha256(
            json.dumps(
                [
                    self.config.get(key)
                    for key in (
                        "expected_user_id",
                        "expected_account_id",
                        "profile",
                        "config_path",
                        "regions",
                        "start_time",
                        "accelerator_labels",
                    )
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        self.lock = Lock()
        self.running = False
        self.last_attempt = 0
        self.payload = {"regions": {}, "jobs": [], "updated_at": None}
        try:
            cached = json.loads(self.path.read_text())
            if (
                self.enabled
                and cached.get("scope_key") == self.scope_key
                and cached.get("schema") == 2
            ):
                self.payload = cached
                for state in self.payload["regions"].values():
                    state["stale"] = True
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def snapshot(self):
        with self.lock:
            result = copy.deepcopy(self.payload)
            result["refreshing"] = self.running
        now = time.time()
        for state in result["regions"].values():
            if now - (state.get("updated_at") or 0) > 150:
                state["stale"] = True
        result["enabled"] = self.enabled
        result["configuration_error"] = self.config.get("configuration_error", False)
        result["scope"] = "个人身份 · 已配置地域 · 全工作空间 · API 可见历史"
        return result

    def trigger(self):
        with self.lock:
            if (
                not self.enabled
                or self.running
                or time.monotonic() - self.last_attempt < 10
            ):
                return False
            self.running = True
            self.last_attempt = time.monotonic()
        Thread(target=self._refresh, daemon=True).start()
        return True

    def _refresh(self):
        deadline = time.monotonic() + 30
        query = (lambda product, action, args=(): self.query(product, action, args, deadline=deadline)) if isinstance(self.query, PersonalCLI) else self.query
        try:
            if not self.enabled:
                return
            identity = query("sts", "GetCallerIdentity")
            if (
                str(identity.get("UserId")) != self.config["expected_user_id"]
                or str(identity.get("AccountId")) != self.config["expected_account_id"]
            ):
                raise RuntimeError("个人身份不匹配，拒绝默认身份")
            with self.lock:
                payload = copy.deepcopy(self.payload)
            quota_models = quota_model_inventory(self.path.parent / "cluster_gpu_cache.json")
            model_labels = load_model_labels()
            for region in self.config.get("regions", []):
                try:
                    jobs = list_region(region, query, self.config, quota_models, model_labels)
                    payload["jobs"] = [
                        j for j in payload["jobs"] if j["region"] != region
                    ] + jobs
                    payload["regions"][region] = {
                        "updated_at": time.time(),
                        "stale": False,
                        "error": None,
                        "total": len(jobs),
                    }
                except Exception:
                    old = payload["regions"].get(region, {})
                    payload["regions"][region] = {
                        **old,
                        "stale": True,
                        "error": "个人任务查询失败或无权限；保留上次数据",
                    }
            payload["jobs"].sort(key=lambda j: j["created_at"], reverse=True)
            payload.update(schema=2, scope_key=self.scope_key, updated_at=time.time())
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            # Only the explicitly projected fields ever reach disk or HTTP.
            fd = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
            )
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(payload, stream, ensure_ascii=False, allow_nan=False)
            os.replace(temporary, self.path)
            with self.lock:
                self.payload = payload
        except Exception:
            with self.lock:
                for region in self.config.get("regions", []):
                    old = self.payload["regions"].get(region, {})
                    self.payload["regions"][region] = {
                        **old,
                        "stale": True,
                        "error": "个人身份认证失败或查询不可用；未回退默认身份",
                    }
        finally:
            with self.lock:
                self.running = False
