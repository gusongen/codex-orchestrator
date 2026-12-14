import importlib.util, json, tempfile, unittest
from unittest import mock
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "dlc_jobs",
    Path(__file__).resolve().parents[1]
    / "skills/codex-orchestrator/scripts/codex_orch/dlc_jobs.py",
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
USER = "example-user"
ACCOUNT = "example-account"
CONFIG = {
    "enabled": True,
    "cli": "/example/bin/aliyun",
    "config_path": "/example/aliyun/config.json",
    "profile": "example-personal",
    "expected_user_id": USER,
    "expected_account_id": ACCOUNT,
    "regions": ["cn-shanghai", "cn-hangzhou"],
    "start_time": "2000-01-01T00:00:00Z",
    "accelerator_labels": {"quota-example": "GPU"},
}


def job(id="dlc-test", status="Running"):
    return {
        "UserId": USER,
        "JobId": id,
        "DisplayName": "<script>alert(1)</script>",
        "Status": status,
        "ResourceId": "quota-example",
        "PodCount": 2,
        "RequestGPU": 16,
        "NodeCount": 0,
        "UserCommand": "secret-command",
        "Envs": {"TOKEN": "secret-token"},
    }


class JobsTests(unittest.TestCase):
    def test_transient_cli_failure_retries_same_personal_profile(self):
        good = mock.Mock(returncode=0, stdout='{"Jobs":[]}')
        with (
            mock.patch.object(
                m.subprocess,
                "run",
                side_effect=[m.subprocess.TimeoutExpired("aliyun", 15), good],
            ) as run,
            mock.patch.object(m.time, "sleep"),
        ):
            self.assertEqual(m.PersonalCLI(CONFIG)("pai-dlc", "ListJobs"), {"Jobs": []})
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0].args, run.call_args_list[1].args)
            self.assertIn("/example/aliyun/config.json", run.call_args.args[0])

    def test_expired_refresh_deadline_starts_no_cli(self):
        with mock.patch.object(m.time, "monotonic", return_value=11), mock.patch.object(m.subprocess, "run") as run:
            with self.assertRaises(TimeoutError):
                m.PersonalCLI(CONFIG)("pai-dlc", "ListJobs", deadline=10)
            run.assert_not_called()

    def test_cli_request_is_capped_by_remaining_refresh_budget(self):
        good = mock.Mock(returncode=0, stdout='{"Jobs":[]}')
        with mock.patch.object(m.time, "monotonic", return_value=8), mock.patch.object(m.subprocess, "run", return_value=good) as run:
            m.PersonalCLI(CONFIG)("pai-dlc", "ListJobs", deadline=10)
            self.assertEqual(run.call_args.kwargs["timeout"], 2)

    def test_real_bindings_override_zero_node_count(self):
        j = job()
        d = {
            **j,
            "Pods": [
                {"PodId": "p1", "NodeName": "n1", "Status": "Running"},
                {"PodId": "p2", "NodeName": "n1", "Status": "Running"},
                {"PodId": "p3", "Ip": "host2", "Status": "Running"},
            ],
        }
        p = m.project(j, "cn-shanghai", d)
        self.assertEqual(p["allocated_nodes"], 2)
        self.assertEqual(p["requested_nodes"], 2)
        self.assertNotIn("host2", json.dumps(p))
        self.assertNotIn("secret", json.dumps(p))

    def test_queue_not_counted_as_requested_allocation(self):
        p = m.project(job(status="Queuing"), "cn-hangzhou", {"Pods": []})
        self.assertEqual(p["allocated_nodes"], 0)
        self.assertEqual(p["requested_nodes"], 2)

    def test_unknown_details_are_not_zero(self):
        self.assertIsNone(m.project(job(), "cn-shanghai")["allocated_nodes"])
        self.assertIsNone(
            m.project(job(), "cn-hangzhou", {"Pods": [{"Status": "Running"}]})[
                "allocated_nodes"
            ]
        )

    def test_reserved_success_is_active(self):
        j = job(status="SucceededReserving")
        self.assertEqual(
            m.project(
                j, "cn-shanghai", {"Pods": [{"NodeName": "n1", "Status": "Succeeded"}]}
            )["allocated_nodes"],
            1,
        )

    def test_terminal_releases_nodes(self):
        j = job(status="Stopped")
        self.assertEqual(m.project(j, "cn-shanghai")["allocated_nodes"], 0)

    def test_pagination_and_query_scope(self):
        calls = []

        def query(product, action, args):
            calls.append((action, args))
            page = int(args[args.index("--PageNumber") + 1])
            self.assertIn("--ShowOwn", args)
            self.assertIn("--FromAllWorkspaces", args)
            self.assertIn("--StartTime", args)
            return {
                "TotalCount": 101,
                "Jobs": [
                    job(str(i), "Stopped") for i in (range(100) if page == 1 else [100])
                ],
            }

        rows = m.list_region("cn-shanghai", query, CONFIG)
        self.assertEqual(len(rows), 101)
        self.assertEqual(len(calls), 2)

    def test_reject_wrong_submitter(self):
        with self.assertRaises(RuntimeError):
            m.list_region(
                "cn-shanghai",
                lambda *a: {"TotalCount": 1, "Jobs": [{**job(), "UserId": "other"}]},
                CONFIG,
            )

    def test_detail_permission_failure_preserves_list(self):
        def query(product, action, args):
            if action == "GetJob":
                raise RuntimeError()
            return {"TotalCount": 1, "Jobs": [job()]}

        rows = m.list_region("cn-shanghai", query, CONFIG)
        self.assertIsNone(rows[0]["allocated_nodes"])

    def test_identity_mismatch_never_queries_dlc(self):
        calls = []

        def query(product, action, *args):
            calls.append(action)
            return {"UserId": "other", "AccountId": ACCOUNT}

        with tempfile.TemporaryDirectory() as d:
            x = m.JobInventory(Path(d) / "cache.json", query, CONFIG)
            x.running = True
            x._refresh()
            self.assertEqual(calls, ["GetCallerIdentity"])
            self.assertTrue(x.snapshot()["regions"]["cn-shanghai"]["stale"])

    def test_stale_data_preserved_and_safe_cache(self):
        with tempfile.TemporaryDirectory() as d:

            def query(product, action, args=()):
                if action == "GetCallerIdentity":
                    return {"UserId": USER, "AccountId": ACCOUNT}
                return {"TotalCount": 1, "Jobs": [job(status="Stopped")]}

            path = Path(d) / "cache.json"
            x = m.JobInventory(path, query, CONFIG)
            x.running = True
            x._refresh()
            self.assertEqual(len(x.snapshot()["jobs"]), 2)
            self.assertNotIn("secret", path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

            def fail(product, action, args=()):
                if action == "GetCallerIdentity":
                    return {"UserId": USER, "AccountId": ACCOUNT}
                raise RuntimeError()

            x.query = fail
            x.running = True
            x._refresh()
            self.assertEqual(len(x.snapshot()["jobs"]), 2)
            self.assertTrue(x.snapshot()["regions"]["cn-shanghai"]["stale"])

    def test_gpu_model_prefers_job_spec_over_quota(self):
        j = job()
        j['JobSpecs'] = [{'ResourceConfig': {'GPUType': 'MODEL-A'}}]
        value = m.job_hardware(j, {'quota-example': 'MODEL-B'}, {'MODEL-A': 'Display A'})
        self.assertEqual(value['gpu_type'], 'MODEL-A')
        self.assertEqual(value['gpu_model'], 'Display A（MODEL-A）')
        self.assertEqual(value['gpu_model_source'], 'job_spec')

    def test_gpu_model_falls_back_to_quota_without_guessing_name(self):
        j = job()
        j['DisplayName'] = 'pretend-model-b-training'
        self.assertIsNone(m.job_hardware(j)['gpu_model'])
        value = m.job_hardware(j, {'quota-example': 'MODEL-A'})
        self.assertEqual(value['gpu_model'], 'MODEL-A')
        self.assertEqual(value['gpu_model_source'], 'quota_inventory')

    def test_gpu_model_mixed_specs_remain_visible(self):
        j = job()
        j['JobSpecs'] = [{'ResourceConfig': {'GPUType': model}} for model in ['MODEL-A', 'MODEL-B']]
        self.assertEqual(m.job_hardware(j)['gpu_type'], 'MODEL-A / MODEL-B')

    def test_quota_models_require_fresh_unambiguous_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cache.json'
            path.write_text(json.dumps({'hosts': {
                'valid': {'quota_id': 'quota-a', 'gpu_type': 'MODEL-A', 'probed_at': 990},
                'old': {'quota_id': 'quota-b', 'gpu_type': 'MODEL-B', 'probed_at': 100},
                'conflict-a': {'quota_id': 'quota-c', 'gpu_type': 'MODEL-A', 'probed_at': 990},
                'conflict-b': {'quota_id': 'quota-c', 'gpu_type': 'MODEL-B', 'probed_at': 990}}}))
            self.assertEqual(m.quota_model_inventory(path, now=1000), {'quota-a': 'MODEL-A'})

    def test_gpu_model_labels_are_optional_and_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'models.json'
            with mock.patch.dict(m.os.environ, {'CODEX_MONITOR_DLC_MODELS': str(path)}):
                self.assertEqual(m.load_model_labels(), {})
                path.write_text(json.dumps({'MODEL-A': 'Display A', 'MODEL-B': 123}))
                self.assertEqual(m.load_model_labels(), {'MODEL-A': 'Display A'})

    def test_disabled_without_config_never_calls_cli(self):
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(m.subprocess, "run") as run,
        ):
            config = m.load_config(
                {"CODEX_MONITOR_DLC_CONFIG": str(Path(d) / "missing.json")}
            )
            x = m.JobInventory(Path(d) / "cache.json", config=config)
            self.assertFalse(x.trigger())
            self.assertFalse(x.snapshot()["enabled"])
            run.assert_not_called()

    def test_requires_explicit_identity_and_profile(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            for key in [
                "expected_user_id",
                "expected_account_id",
                "config_path",
                "profile",
                "regions",
            ]:
                cfg = dict(CONFIG)
                cfg.pop(key)
                p.write_text(json.dumps(cfg))
                self.assertFalse(
                    m.load_config({"CODEX_MONITOR_DLC_CONFIG": str(p)})["enabled"]
                )

    def test_configuration_accepts_synthetic_profile(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps(CONFIG))
            config = m.load_config({"CODEX_MONITOR_DLC_CONFIG": str(p)})
            self.assertTrue(config["enabled"])
            self.assertEqual(config["profile"], "example-personal")

    def test_no_mutating_cli_action(self):
        with mock.patch.object(m.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                m.PersonalCLI(CONFIG)("pai-dlc", "StopJob")
            run.assert_not_called()

    def test_cache_does_not_cross_accounts_or_profiles(self):
        with tempfile.TemporaryDirectory() as d:

            def query(product, action, args=()):
                if action == "GetCallerIdentity":
                    return {"UserId": USER, "AccountId": ACCOUNT}
                return {"TotalCount": 1, "Jobs": [job(status="Stopped")]}

            p = Path(d) / "cache.json"
            x = m.JobInventory(p, query, CONFIG)
            x._refresh()
            for key in ["profile", "expected_account_id", "regions"]:
                cfg = dict(CONFIG)
                cfg[key] = "another" if key != "regions" else ["another-region"]
                other = m.JobInventory(p, query, cfg)
                self.assertEqual(other.snapshot()["jobs"], [])


if __name__ == "__main__":
    unittest.main()
