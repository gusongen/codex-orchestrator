"""Offline tests for dispatch submission through the CLI."""

import json
import shlex
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

try:
    from .test_remote_transport import SimulatedDispatchTestBase
except ImportError:
    from test_remote_transport import SimulatedDispatchTestBase

from codex_orch.remote.models import DispatchManifest, load_cluster_config, render_task_command


class SubmitCliTests(SimulatedDispatchTestBase):
    def test_submit_and_sweep_dispatch_items_to_tagged_hosts_from_remote_cwd(self):
        self.config([self.task("unused")], {
            "a": self.host(count=1, tags=["ppu", "eval", "shared"]),
            "b": self.host("b", count=1, tags=["ppu", "eval", "shared"]),
            "reserved": self.host("reserved", off_limits=True, tags=["ppu", "eval", "shared"]),
            "other": self.host("other", tags=["ppu"]),
        })
        cwd = self.root / "checkout with 'quotes' and {braces}"
        cwd.mkdir()
        command = 'printf "%s\\n" "$PWD" "$DISPATCH_ITEM" "$DISPATCH_ITEM_INDEX" > "$DISPATCH_ITEM_OUT/data"'
        for subcommand in ("submit", "sweep"):
            with self.subTest(subcommand=subcommand), patch.object(self.controller, "_spawn", return_value=987654):
                self.run_dir = self.root / subcommand
                name = f"eval-{subcommand}"
                result = json.loads(self.cli(
                    subcommand, "--cluster", self.cluster, "--run-dir", self.run_dir,
                    "--name", name, "--tags", "ppu,eval", "--tags", "shared", "--cwd", cwd,
                    "--item", "a,b", "--items", "x,y", "--item", "x", "--cmd", command,
                ))
                self.assertEqual(result["task_ids"], [f"{name}-{index:03d}" for index in range(4)])
                self.assertIsNone(result["host_id"])
                manifest = DispatchManifest.from_dict(json.loads((self.run_dir / "manifest.json").read_text()))
                self.assertIsNone(manifest.sync)
                host = load_cluster_config(self.cluster).hosts["a"]
                for index, (task, item) in enumerate(zip(manifest.tasks, ("a,b", "x", "y", "x"), strict=True)):
                    self.assertEqual(task.requires_tags, ("ppu", "eval", "shared"))
                    self.assertEqual(task.workdir, str(cwd))
                    self.assertIsNone(task.allowed_hosts)
                    self.assertEqual(task.env, {"DISPATCH_ITEM": item, "DISPATCH_ITEM_INDEX": str(index),
                                                "DISPATCH_ITEM_OUT": task.id})
                    out = self.root / subcommand / "remote outputs" / task.id
                    rendered = render_task_command(task, host, run_id=subcommand, out_dir=str(out),
                                                   attempt_dir="/tmp/attempt", gpu_ids=[0], dep_out_dirs={})
                    self.assertIn(shlex.quote(str(cwd)), rendered)
                    subprocess.run(["bash", "-c", rendered], env=task.env, check=True)
                    data = (out / task.id / "data").read_text().splitlines()
                    self.assertEqual(Path(data[0]).resolve(), cwd.resolve())
                    self.assertEqual(data[1:], [item, str(index)])
                dispatched = self.tick()["dispatched"]
                self.assertEqual({job["host_id"] for job in dispatched}, {"a", "b"})

    def test_sweep_creates_unique_default_run_directories(self):
        self.config([self.task("unused")], {"a": self.host(count=1, tags=["eval"])})
        paths = []
        with patch.object(self.controller, "_spawn", return_value=987654):
            for _ in range(2):
                result = json.loads(self.cli("sweep", "--cluster", self.cluster,
                                             "--name", "batch", "--tags", "eval", "--item", "1", "--cmd", "true"))
                path = Path(result["run_dir"])
                self.addCleanup(shutil.rmtree, path)
                self.assertEqual(path.parent, Path("/tmp/codex-orchestrator"))
                self.assertRegex(path.name, r"^dispatch-batch-\d{8}-\d{6}-[a-f0-9]{16}$")
                self.assertTrue((path / "manifest.json").is_file())
                paths.append(path)
        self.assertNotEqual(*paths)

    def test_off_limits_pin_requires_opt_in_and_persists_for_submitted_task_only(self):
        self.config([self.task("unused")], {
            "a": self.host(count=1, off_limits=True), "b": self.host("b", count=1),
        })
        args = ("submit", "--cluster", self.cluster, "--run-dir", self.run_dir,
                "--host", "a", "--name", "pinned", "--cmd", "true")
        rejected = json.loads(self.cli(*args, expected=2))
        self.assertIn("off-limits", rejected["error"])
        self.assertIn("--allow-off-limits", rejected["error"])
        self.assertFalse(self.run_dir.exists())
        with patch.object(self.controller, "_spawn", return_value=987654):
            self.cli(*args, "--allow-off-limits")
            receipt = json.loads(self.cli("sweep", "--run-dir", self.run_dir,
                                          "--name", "dynamic", "--item", "A", "--item", "B", "--cmd", "true"))
        self.assertEqual(receipt["task_ids"], ["dynamic-000", "dynamic-001"])
        cluster = json.loads((self.run_dir / "cluster.json").read_text())
        self.assertIs(cluster["hosts"]["a"]["off_limits"], True)
        placed = {entry["task_id"]: entry["host_id"] for entry in self.tick()["dispatched"]}
        self.assertEqual(placed, {"pinned": "a", "dynamic-000": "b"})
