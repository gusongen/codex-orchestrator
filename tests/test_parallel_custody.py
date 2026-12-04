"""Exercise parallel worker evidence, Git custody, and merge verification."""

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from unittest import mock

if __package__:
    from ._support import PROFILES, REFERENCES, SCRIPTS, CodexTestCase, CodexGitTestCase, run_cli
else:
    from _support import PROFILES, REFERENCES, SCRIPTS, CodexTestCase, CodexGitTestCase, run_cli


from codex_orch import parallel_runner


class CodexParallelGitTests(CodexGitTestCase):
    def _run_custody_batch(self, entries, *flags, edit=None, child_exit=0, exit_code=0, error=None):
        """Run the real coordinator with a controlled worker receipt and real Git worktrees."""
        manifest = self._manifest(entries)
        argv = ["parallel", str(SCRIPTS / "run_codex.sh"), "--dir", str(self.repo),
                "--manifest", str(manifest), "--out-dir", str(self.out), *map(str, flags)]

        def worker(command, stdout, stderr, task_out):
            target = Path(command[command.index("--dir") + 1])
            invocation = command[command.index("--invocation-id") + 1]
            edit(target, task_out)
            (task_out / "summary.json").write_text(json.dumps({
                "status": "error" if child_exit else "ok", "exit_code": child_exit, "invocation_id": invocation,
            }), encoding="utf-8")
            return subprocess.CompletedProcess(command, child_exit)

        cancellation = parallel_runner.ParallelCancellation
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(sys, "argv", argv), \
             mock.patch.object(cancellation, "start_wrapper", side_effect=worker) as start, \
             mock.patch.object(cancellation, "wait_wrapper", side_effect=lambda result: result.returncode):
            result = run_cli(lambda _: parallel_runner.main(), argv)
        self._assert_cli_result(result, exit_code, error)
        if error is not None:
            start.assert_not_called()
        else:
            self.assertEqual(start.call_count, len(entries))
            return self._read_json(self.out / "parallel-summary.json")

    def test_shared_contract_timeout_dirty_policy_and_parallel_verification_home(self):
        argv = [sys.executable, "-B", "-c", 'import os; print(os.environ["HOME"])']
        contract = self.repo / ".codex-orchestrator.json"
        contract.write_text(json.dumps({
            "dirty_policy": "head", "max_timeout_s": 17, "verify_commands": {"home": argv},
        }))
        self._git(self.repo, "add", contract)
        self._git(self.repo, "commit", "--quiet", "-m", "Add trusted verification contract")
        args = ("implement", "--dir", self.repo, "--prompt", "Check host policy.")
        self._run_single(*args, "--timeout", "18", real_git=True,
                         exit_code=2, error="exceeds contract max_timeout_s 17")
        entry = {"name": "checked", "mode": "implement"}
        manifest = self._manifest([{**entry, "timeout": 18}])
        self._run_parallel_preflight("--dir", self.repo, "--manifest", manifest, real_git=True,
                                     error="exceeds contract max_timeout_s 17")
        self.env["CODEX_ORCH_VERIFY_ISOLATE_HOME"] = "true"
        self._run_single(*args, "--verify-preset", "home", "--worktree", real_git=True)
        self.assertEqual(self._read_json(self.out / "summary.json")["timeout_s"], 17)
        record = self._read_json(self.out / "verification.json")
        self.assertEqual(record["trust_mode"], "local_host_user_isolated_home")
        self.assertFalse(Path(record["stdout_tail"].strip()).exists())

        self.out = self.temp / "parallel-verified"
        (self.repo / "A.txt").write_text("Dirty caller checkout.\n")
        self.env.pop("CODEX_ORCH_VERIFY_ISOLATE_HOME")
        summary = self._run_batch([entry], "--verify-preset", "home", "--verify-isolate-home")
        self.assertEqual(summary["tasks"][0]["timeout_s"], 17)
        self.assertTrue(summary["tasks"][0]["base_dirty_warning"])
        self.assertTrue(summary["verification_ok"])
        record = self._read_json(self.out / "verification.json")
        self.assertIs(record["home_isolated"], True)
        self.assertEqual(record["trust_mode"], "local_host_user_isolated_home")
        self.assertFalse(Path(record["stdout_tail"].strip()).exists())

    def test_dirty_initialized_submodule_is_rejected_in_custody_and_preflight(self):
        from codex_orch.verify import snapshot_worktree_tree

        submodule = self.repo / "vendor with space"
        self._git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", self.repo, submodule.name)
        (self.repo / ".codex-orchestrator.json").write_text('{"dirty_policy": "fail"}')
        self._git(self.repo, "add", ".codex-orchestrator.json")
        self._git(self.repo, "commit", "--quiet", "-m", "Add submodule and clean policy")
        self._git(self.repo, "config", "submodule.vendor with space.ignore", "all")
        self.assertEqual(snapshot_worktree_tree(self.repo), self._git(self.repo, "rev-parse", "HEAD^{tree}").decode().strip())
        (submodule / "untracked.txt").touch()
        self.assertEqual(self._git(self.repo, "status", "--porcelain"), b"")
        index = (self.repo / ".git" / "index").read_bytes()
        with self.assertRaisesRegex(ValueError, "dirty initialized submodule\\(s\\): vendor with space"):
            snapshot_worktree_tree(self.repo)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)
        self._run_single("implement", "--dir", self.repo, "--prompt", "Check custody.", real_git=True,
                         exit_code=2, error="requires a clean checkout")
        manifest = self._manifest([{"name": "checked", "mode": "implement"}])
        self._run_parallel_preflight("--dir", self.repo, "--manifest", manifest, real_git=True,
                                     error="Git checkout has uncommitted changes")
        self._git(self.repo, "submodule", "deinit", "--force", "--", submodule.name)
        self.assertFalse((submodule / ".git").exists())
        self.assertEqual(snapshot_worktree_tree(self.repo), self._git(self.repo, "rev-parse", "HEAD^{tree}").decode().strip())

    def _assert_custody(self, task, changed_files, base_oid=None):
        self.assertEqual(task["isolation"], "managed-worktree")
        self.assertEqual(task["base_oid"], base_oid or self.base_oid)
        self.assertIs(task["custody_verified"], True)
        self.assertTrue(task["final_tree_oid"])
        self.assertEqual(task["reconstructed_tree_oid"], task["final_tree_oid"])
        self.assertCountEqual(task["changed_files"], changed_files)
        patch = Path(task["patch_file"])
        self.assertEqual(patch, self.out / task["task"] / "changes.patch")
        self.assertGreater(task["patch_bytes"], 0)
        self.assertEqual(task["patch_bytes"], patch.stat().st_size)
        return patch

    def test_patch_custody_combines_commit_unstaged_edit_delete_and_untracked_file(self):
        self._stub_action(r'''
            import subprocess

            (target / 'A.txt').write_text('committed A\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'A.txt'], cwd=target, check=True)
            subprocess.run(['git', 'commit', '--quiet', '-m', 'Worker commit'], cwd=target, check=True)
            (target / 'B.txt').write_text('unstaged B\n', encoding='utf-8')
            (target / 'C.txt').unlink()
            (target / 'D.bin').write_bytes(bytes([0, 1, 255]))
            (target / '__pycache__').mkdir()
            (target / '__pycache__' / 'noise.pyc').write_bytes(b'ignored')
        ''')
        summary = self._run_batch([{"name": "changes", "mode": "implement"}])
        self.assertEqual(summary["status"], "ok")
        self.assertIs(summary["merge_ok"], True)
        task, = summary["tasks"]
        self.assertEqual(task["status"], "ok")
        patch = self._assert_custody(task, ["A.txt", "B.txt", "C.txt", "D.bin"])
        self.assertIsNone(task["worktree_dir"])
        self.assertEqual(list((self.out / "_worktrees").iterdir()), [])
        self.assertNotIn(b"__pycache__/noise.pyc", patch.read_bytes())
        self.assertEqual(self._git(self.repo, "status", "--porcelain"), b"")

        clean = self.temp / "replay"
        self._git(self.repo, "clone", "--quiet", "--no-local", self.repo, clean)
        self.assertEqual(self._git(clean, "rev-parse", "HEAD").decode().strip(), self.base_oid)
        self._git(clean, "apply", patch)
        self.assertEqual((clean / "A.txt").read_text(encoding="utf-8"), "committed A\n")
        self.assertEqual((clean / "B.txt").read_text(encoding="utf-8"), "unstaged B\n")
        self.assertFalse((clean / "C.txt").exists())
        self.assertEqual((clean / "D.bin").read_bytes(), bytes([0, 1, 255]))
        self._git(clean, "add", "-A")
        self.assertEqual(self._git(clean, "write-tree").decode().strip(), task["final_tree_oid"])

    def test_patch_custody_preserves_force_staged_ignored_file(self):
        def edit(target, _artifacts):
            ignored = target / "__pycache__"
            ignored.mkdir()
            forced = ignored / "forced.txt"
            forced.write_text("staged ignored file\n")
            self._git(target, "add", "-f", "--", "__pycache__/forced.txt")
            forced.write_text("final ignored file\n")
            (ignored / "untracked.txt").touch()

        summary = self._run_custody_batch([{"name": "forced", "mode": "implement"}], "--keep-worktrees", edit=edit)
        self.assertEqual(summary["status"], "ok")
        task, = summary["tasks"]
        filename = "__pycache__/forced.txt"
        patch = self._assert_custody(task, [filename]).read_bytes()
        self.assertIn(f"+++ b/{filename}\n".encode(), patch)
        self.assertIn(b"+final ignored file\n", patch)
        worktree = Path(task["worktree_dir"])
        self.assertEqual(self._git(worktree, "show", f":{filename}"), b"staged ignored file\n")

    def test_patch_custody_rejects_unmerged_index_and_preserves_worktree(self):
        def edit(target, artifacts):
            mode, oid, _ = self._git(target, "ls-files", "-s", "A.txt").split(maxsplit=2)
            entries = b"0 " + b"0" * len(oid) + b"\tA.txt\n"
            entries += mode + b" " + oid + b" 1\tA.txt\n"
            entries += mode + b" " + oid + b" 2\tA.txt\n"
            subprocess.run(["git", "update-index", "--index-info"], cwd=target, input=entries, check=True)
            unmerged = self._git(target, "ls-files", "-u")
            self.assertTrue(unmerged)
            (artifacts / "unmerged-index").write_bytes(unmerged)

        summary = self._run_custody_batch([{"name": "conflict", "mode": "implement"}], edit=edit, exit_code=1)
        task, = summary["tasks"]
        self.assertEqual(task["status"], "error")
        self.assertIn("worker index contains unmerged entries", task["error"])
        self.assertIs(task["custody_verified"], False)
        self.assertIsNone(task["patch_file"])
        task_out = self.out / "conflict"
        self.assertFalse((task_out / "changes.patch").exists())
        worktree = Path(task["worktree_dir"])
        self.assertIn(os.fsencode(worktree), self._git(self.repo, "worktree", "list", "--porcelain"))
        self.assertEqual(self._git(worktree, "ls-files", "-u"), (task_out / "unmerged-index").read_bytes())

    def test_patch_custody_exports_clean_after_commit_and_keeps_requested_worktree(self):
        def edit(target, _artifacts):
            (target / "A.txt").write_text("committed A\n")
            self._git(target, "commit", "--quiet", "-am", "Worker commit")
            self.assertEqual(self._git(target, "status", "--porcelain"), b"")

        summary = self._run_custody_batch([{"name": "committed", "mode": "implement"}], "--keep-worktrees", edit=edit)
        self.assertIs(summary["merge_ok"], True)
        task, = summary["tasks"]
        patch = self._assert_custody(task, ["A.txt"])
        self.assertIn(b"+committed A", patch.read_bytes())
        worktree = Path(task["worktree_dir"])
        self.assertEqual(self._git(worktree, "status", "--porcelain"), b"")
        self.assertEqual(self._git(worktree, "rev-parse", "HEAD^{tree}").decode().strip(), task["final_tree_oid"])
        self.assertIn(os.fsencode(worktree), self._git(self.repo, "worktree", "list", "--porcelain"))

    def test_failed_worker_preserves_worktree_and_its_index(self):
        def edit(target, _artifacts):
            (target / "A.txt").write_text("staged\n")
            self._git(target, "add", "A.txt")
            (target / "B.txt").write_text("unstaged\n")

        summary = self._run_custody_batch([{"name": "failed", "mode": "implement"}], edit=edit, child_exit=17, exit_code=1)
        self.assertEqual(summary["status"], "error")
        task, = summary["tasks"]
        self.assertEqual(task["exit_code"], 17)
        self._assert_custody(task, ["A.txt", "B.txt"])
        worktree = Path(task["worktree_dir"])
        self.assertEqual(self._git(worktree, "diff", "--cached", "--name-only"), b"A.txt\n")
        self.assertEqual(self._git(worktree, "diff", "--name-only"), b"B.txt\n")
        self.assertIn(os.fsencode(worktree), self._git(self.repo, "worktree", "list", "--porcelain"))

    def test_registered_worktree_survives_custody_or_git_cleanup_failure(self):
        def edit(target, _artifacts):
            (target / "A.txt").write_text("worker change\n")

        self._install_git_shim('''
            case = os.environ['TEST_CODEX_GIT_FAILURE']
            if args[:1] == ['-C']:
                if (case == 'custody' and os.environ.get('GIT_INDEX_FILE')
                        and args[4:6] == ['apply', '--cached']):
                    sys.exit('fixture: private-index replay rejected')
                if case == 'cleanup' and args[2:5] == ['worktree', 'remove', '--force']:
                    if Path(args[5]).name == 'worker':
                        sys.exit('fixture: Git worktree removal rejected')
        ''', match='*"apply --cached"*|*"worktree remove --force"*')
        for case, reason in (("custody", "private-index replay rejected"),
                             ("cleanup", "Git worktree removal rejected")):
            with self.subTest(case=case):
                self.out = self.temp / case
                self.env["TEST_CODEX_GIT_FAILURE"] = case
                summary = self._run_custody_batch([{"name": "worker", "mode": "implement"}], edit=edit, exit_code=1)
                task, = summary["tasks"]
                self.assertEqual(task["status"], "error")
                self.assertIn(reason, task["error"])
                self.assertIs(task["custody_verified"], case == "cleanup")
                worktree = Path(task["worktree_dir"])
                self.assertEqual((worktree / "A.txt").read_text(encoding="utf-8"), "worker change\n")
                self.assertIn(os.fsencode(worktree), self._git(self.repo, "worktree", "list", "--porcelain"))

    def test_parallel_fails_closed_for_missing_stale_or_mismatched_worker_evidence(self):
        # The coordinator must authenticate each receipt even when a worker exits successfully.
        launcher = self._install_worker_shim('''\
            output = Path(sys.argv[sys.argv.index("--out-dir") + 1])
            case = output.name
            if case in ("wrong-id", "invalid-structured"):
                invocation = sys.argv[sys.argv.index("--invocation-id") + 1]
                (output / "summary.json").write_text(json.dumps({
                    "status": "ok", "exit_code": 0, "structured_valid": case != "invalid-structured",
                    "invocation_id": "other-invocation" if case == "wrong-id" else invocation,
                }), encoding="utf-8")
            ''')
        expected = {
            "missing": "summary.json is missing",
            "stale": "summary.json was not refreshed",
            "wrong-id": "invocation_id does not match",
            "invalid-structured": "must report structured_valid=true",
        }
        stale = self.out / "stale" / "summary.json"
        stale.parent.mkdir(parents=True)
        stale.write_text('{"status":"ok","exit_code":0,"structured_valid":true}', encoding="utf-8")
        summary = self._run_batch([{"name": name, "structured": True} for name in expected],
                                  script=launcher, exit_code=1)
        self.assertEqual(summary["status"], "error")
        self.assertEqual([task["task"] for task in summary["tasks"]], list(expected))
        for task in summary["tasks"]:
            name = task["task"]
            with self.subTest(task=name):
                self.assert_fields(task, status="error", exit_code=1)
                self.assertIn(expected[name], task["error"])

    def test_dirty_policy_distinguishes_base_reconstruction_from_target_apply(self):
        (self.repo / "A.txt").write_text("conflicting local A\n", encoding="utf-8")
        entries = [{"name": "dirty", "mode": "implement"}]
        self._run_custody_batch(entries, exit_code=2, error="Git checkout has uncommitted changes")
        def edit(target, _artifacts):
            self.assertEqual(self._git(target, "status", "--porcelain"), b"")
            self.assertEqual(self._git(target, "rev-parse", "HEAD").decode().strip(), self.base_oid)
            self.assertEqual((target / "A.txt").read_text(), "base A.txt\n")
            (target / "A.txt").write_text("worker A\n")

        summary = self._run_custody_batch(entries, "--dirty-policy", "head", edit=edit, exit_code=1)
        self.assertEqual(summary["status"], "error")
        self.assertIs(summary["merge_ok"], False)
        task, = summary["tasks"]
        self.assertEqual(task["status"], "ok")
        self.assertIs(task["base_dirty_warning"], True)
        self._assert_custody(task, ["A.txt"])
        check, = summary["merge_check"]
        self.assertEqual(check["base_oid"], self.base_oid)
        self.assertIs(check["base_reconstruct_ok"], True)
        self.assertIs(check["target_apply_ok"], False)
        self.assertEqual((self.repo / "A.txt").read_text(encoding="utf-8"), "conflicting local A\n")

    def test_linked_checkouts_use_their_own_base_oids(self):
        linked = self.temp / "linked"
        self._git(self.repo, "worktree", "add", "--quiet", "--detach", linked, self.base_oid)
        (self.repo / "A.txt").write_text("advanced A\n", encoding="utf-8")
        self._git(self.repo, "commit", "--quiet", "-am", "Advance main checkout")
        new_base = self._git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.assertNotEqual(new_base, self.base_oid)
        def edit(target, _artifacts):
            (target / "B.txt").write_bytes((target / "A.txt").read_bytes())

        summary = self._run_custody_batch([
            {"name": "main", "mode": "implement"},
            {"name": "linked", "mode": "implement", "dir": str(linked)},
        ], edit=edit)
        self.assertIs(summary["merge_ok"], True)
        main, other = summary["tasks"]
        self.assertEqual(main["git_common_dir"], other["git_common_dir"])
        for task, repo, oid, patch_line in (
            (main, self.repo, new_base, b"+advanced A"), (other, linked, self.base_oid, b"+base A.txt"),
        ):
            with self.subTest(checkout=task["task"]):
                self.assertEqual(task["git_root"], str(repo))
                self.assertIn(patch_line, self._assert_custody(task, ["B.txt"], oid).read_bytes())
        self.assertEqual({check["base_oid"] for check in summary["merge_check"]}, {new_base, self.base_oid})

    def test_concurrent_merge_checks_share_worktrees_without_colliding(self):
        shared = self.temp / "_worktrees"
        shared.mkdir()
        barrier = self.temp / "merge-barrier"
        barrier.mkdir()
        self.env["TEST_CODEX_MERGE_BARRIER"] = str(barrier)
        self._install_git_shim('''
            import time

            if args[:1] == ['-C'] and args[2:4] == ['apply', '--binary']:
                verify = Path(args[1]).resolve()
                barrier = Path(os.environ['TEST_CODEX_MERGE_BARRIER'])
                (barrier / verify.parent.name).write_text(str(verify), encoding='utf-8')
                deadline = time.monotonic() + 12
                while len(list(barrier.iterdir())) < 2:
                    assert time.monotonic() < deadline, 'verify worktrees did not coexist'
                    time.sleep(0.02)
        ''', match='*"apply --binary"*')
        self._stub_action(r'''
            (target / 'A.txt').write_text(f'worker {artifacts.name}\n', encoding='utf-8')
        ''')
        spec = self.corpus / "spec.md"
        spec.write_text("Change A.\n", encoding="utf-8")
        batches = []
        try:
            for task_name in ("first", "second"):
                self.out = self.temp / task_name
                self.out.mkdir()
                (self.out / "_worktrees").symlink_to(shared, target_is_directory=True)
                command = self._wrapper_command(
                    "run_codex_parallel.sh", "--dir", self.repo, "--mode", "implement",
                    "--task", f"{task_name}:{spec}",
                )
                proc = subprocess.Popen(command, cwd=self.temp, env=self.env, text=True,
                                        encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                batches.append((self.out, proc))
            for self.out, proc in batches:
                stdout, stderr = proc.communicate(timeout=25)
                summary_path = self.out / "parallel-summary.json"
                if not summary_path.is_file():
                    self.fail(stdout + stderr)
                summary = self._read_json(summary_path)
                diagnostics = [task.get("error") for task in summary["tasks"]]
                diagnostics += [check["error"] for check in summary["merge_check"]]
                self.assertEqual(proc.returncode, 0, f"{stdout}{stderr}\n{diagnostics}")
                self.assertEqual(summary["status"], "ok")
                self.assertIs(summary["merge_ok"], True)
                check, = summary["merge_check"]
                self.assertIs(check["base_reconstruct_ok"], True)
                self.assertIs(check["target_apply_ok"], True)
                task, = summary["tasks"]
                patch = self._assert_custody(task, ["A.txt"])
                self.assertIn(f"+worker {self.out.name}".encode(), patch.read_bytes())
        finally:
            for _, proc in batches:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
        verify_paths = {Path(marker.read_text(encoding="utf-8")) for marker in barrier.iterdir()}
        self.assertEqual(len(verify_paths), 2)
        self.assertTrue(all(path.parent.parent == shared for path in verify_paths))
        self.assertEqual(list(shared.iterdir()), [])
        registered = self._git(self.repo, "worktree", "list", "--porcelain")
        self.assertEqual(registered.count(b"worktree "), 1)

    def test_parallel_ownership_and_combined_verification(self):
        argv = ["python3", "-c", dedent('''\
            from pathlib import Path
            assert Path('A.txt').read_text() == 'alpha\\n'
            assert Path('B.txt').read_text() == 'beta\\n'
            print('both worker patches applied')
        ''')]
        (self.repo / ".codex-orchestrator.json").write_text(
            json.dumps({"verify_commands": {"combined": argv}}), encoding="utf-8",
        )
        self._commit_fixture()
        self._stub_action('''\
            name = artifacts.name
            filename = {'alpha': 'A.txt', 'beta': 'B.txt'}[name]
            (target / filename).write_text(name + '\\n')
        ''')
        entries = [{"name": "alpha", "allowed_paths": ["A.txt"]}, {"name": "beta", "allowed_paths": ["B.txt"]}]
        failing = [argv[0], argv[1], argv[2] + "raise SystemExit(23)\n"]
        for flag, value, command, command_exit in (
            ("--verify-preset", "combined", argv, 0),
            ("--verify-cmd", json.dumps(failing), failing, 23),
        ):
            with self.subTest(flag=flag):
                self.out = self.temp / flag.removeprefix("--")
                summary = self._run_batch(entries, "--mode", "implement", flag, value,
                                          exit_code=6 if command_exit else 0)
                self.assertEqual(summary["status"], "verification_failed" if command_exit else "ok")
                self.assertIs(summary["ownership_table_injected"], True)
                self.assertIs(summary["verification_ok"], command_exit == 0)
                self.assertEqual((self.corpus / "spec.md").read_text(encoding="utf-8"), "Inspect the corpus.\n")
                for entry in entries:
                    effective = self.out / entry["name"] / "effective_spec.md"
                    text = effective.read_text(encoding="utf-8")
                    self.assertIn("## Parallel Ownership Table", text)
                    self.assertIn("| alpha | A.txt |", text)
                    self.assertIn("| beta | B.txt |", text)
                    self.assertIn(text, (effective.parent / "effective_prompt.md").read_text(encoding="utf-8"))
                proof = self._read_json(self.out / "verification.json")
                self._assert_proof(proof, command, command_exit)
                self.assertIn("both worker patches applied", proof["stdout_tail"])
                self.assertEqual(len(summary["merge_check"][0]["patches"]), 2)
                self.assertEqual(self._git(self.repo, "status", "--porcelain"), b"")

    def test_parallel_out_of_scope_edit_fails_and_preserves_worktree(self):
        self._stub_action("(target / 'B.txt').write_text('outside scope\\n')\n")
        entries = [{"name": "scoped", "mode": "implement", "allowed_paths": ["A.txt"]}]
        self._run_parallel_preflight("--dir", self.repo, "--manifest", self._manifest(entries),
                                     "--shared-dir", real_git=True, error="require a managed Git worktree")
        summary = self._run_batch(entries, exit_code=5)
        task = summary["tasks"][0]
        self.assertEqual(summary["status"], "scope_violation")
        self.assertEqual((task["status"], task["exit_code"]), ("scope_violation", 5))
        self.assertEqual(task["allowed_violations"], ["B.txt"])
        worktree = Path(task["worktree_dir"])
        self.assertEqual((worktree / "B.txt").read_text(encoding="utf-8"), "outside scope\n")
        self.assertIn(os.fsencode(worktree), self._git(self.repo, "worktree", "list", "--porcelain"))
        self.assertEqual((self.repo / "B.txt").read_text(encoding="utf-8"), "base B.txt\n")


class ParallelNonGitTests(CodexTestCase):
    def test_non_git_parallel_requires_concurrency_opt_in(self):
        manifest = self._manifest([{"name": name, "mode": "implement"} for name in ("one", "two")])
        args = ("run_codex_parallel.sh", "--dir", self.corpus, "--manifest", manifest)
        for options in (("--allow-shared-non-git", "--max-parallel", "2"), ("--max-parallel", "1")):
            with self.subTest(options=options):
                self.out = self.temp / options[-1]
                result = self._run_wrapper(*args, *options)
                summary = self._read_json(self.out / "parallel-summary.json")
                self.assertIsNone(summary["merge_ok"])
                self.assertIn("merge_ok: null", result.stdout)
                self.assertEqual([task["isolation"] for task in summary["tasks"]], ["none", "none"])

    def test_parallel_preserves_worker_terminal_statuses(self):
        codes = {"paused_quota": 75, "timeout": 124, "stall_timeout": 125, "schema_error": 3}
        launcher = self._install_worker_shim(f'''\
            output = Path(sys.argv[sys.argv.index("--out-dir") + 1])
            invocation = sys.argv[sys.argv.index("--invocation-id") + 1]
            code = {codes!r}[output.name]
            (output / "summary.json").write_text(json.dumps({{
                "status": output.name, "exit_code": code, "invocation_id": invocation,
            }}))
            sys.exit(code)
        ''')
        manifest = self._manifest([{"name": name, "mode": "consult"} for name in codes])
        self._run_wrapper(launcher, "--dir", self.corpus, "--manifest", manifest, exit_code=1)
        summary = self._read_json(self.out / "parallel-summary.json")
        self.assertEqual(summary["status"], "error")
        self.assertEqual([task["task"] for task in summary["tasks"]], list(codes))
        for task in summary["tasks"]:
            name = task["task"]
            with self.subTest(task=name):
                self.assert_fields(task, status=name, exit_code=codes[name])
                self.assertIn(name, task["error"])

    def test_parallel_manifest_forwards_per_task_options(self):
        image = self._image()
        custom_schema = self._custom_schema()
        manifest = self._manifest([
            {
                "name": "task-a", "mode": "research", "structured": True,
                "web_search": True, "images": [image.name],
            },
            {
                "name": "task-b", "mode": "critique", "structured": False,
                "schema": custom_schema.name,
            },
            {"name": "task-c", "mode": "analyze", "structured": True},
        ])
        self._run_wrapper(
            "run_codex_parallel.sh", "--dir", self.corpus, "--manifest", manifest
        )
        summary = self._read_json(self.out / "parallel-summary.json")
        self.assertEqual(summary["status"], "ok")
        expected = [
            ("task-a", "research", REFERENCES / "research-output-schema.json", image.resolve()),
            ("task-b", "critique", custom_schema, None),
            ("task-c", "analyze", REFERENCES / "analysis-output-schema.json", None),
        ]
        self.assertEqual([task["task"] for task in summary["tasks"]], [row[0] for row in expected])
        for task, (name, mode, schema, attachment) in zip(summary["tasks"], expected):
            with self.subTest(task=name):
                self.assert_fields(task, status="ok", exit_code=0, isolation="shared-dir", mode=mode)
                self.assertIs(task["structured"], name != "task-b")
                self._assert_exec_argv(
                    self.out / name, schema=schema.resolve(), search=name == "task-a", image=attachment
                )

    def test_parallel_forwards_verbosity_clarity_and_stdout_mode(self):
        config = self._read_json(PROFILES)
        config["defaults"]["stdout_mode_by_mode"]["consult"] = "full"
        custom = self.temp / "profiles.json"
        custom.write_text(json.dumps(config), encoding="utf-8")
        manifest = self._manifest([
            {"name": "inherits"},
            {"name": "overrides", "verbosity": "low", "no_clarity_footer": False, "stdout_mode": "compact"},
        ])

        # Record the flags at the worker-wrapper boundary, then run the real wrapper.
        parallel = self._install_worker_shim(f'''\
            args = sys.argv[1:]
            out = Path(args[args.index("--out-dir") + 1])
            (out / "worker-argv.json").write_text(json.dumps(args), encoding="utf-8")
            os.execv("/bin/bash", ["bash", {str(SCRIPTS / "run_codex.sh")!r}, *args])
            ''')
        self._run_wrapper(
            parallel, "--dir", self.corpus, "--manifest", manifest, "--profiles-file", custom,
            "--verbosity", "high", "--no-clarity-footer",
        )

        summary = self._read_json(self.out / "parallel-summary.json")
        self.assertEqual(summary["status"], "ok")
        self.assertEqual([(task["task"], task["verbosity"]) for task in summary["tasks"]], [
            ("inherits", "high"), ("overrides", "low"),
        ])
        for name, verbosity, footer, stdout_mode in (
            ("inherits", "high", False, "full"),
            ("overrides", "low", True, "compact"),
        ):
            with self.subTest(task=name):
                argv = self._read_json(self.out / name / "worker-argv.json")
                self.assertEqual(argv[argv.index("--profiles-file") + 1], str(custom))
                self.assertEqual(argv[argv.index("--verbosity") + 1], verbosity)
                self.assertEqual("--no-clarity-footer" in argv, not footer)
                if name == "inherits":
                    self.assertNotIn("--stdout-mode", argv)
                else:
                    self.assertEqual(argv[argv.index("--stdout-mode") + 1], "compact")
                worker_summary = self._read_json(self.out / name / "summary.json")
                self.assertIs(worker_summary["clarity_footer"], footer)
                self.assertEqual(worker_summary["stdout_mode"], stdout_mode)

    def _plan_workers(self, entries, *flags):
        manifest = self._manifest(entries)
        options = parallel_runner.usage().parse_args([
            "--manifest", str(manifest), "--dir", str(self.corpus), "--out-dir", str(self.out), *map(str, flags),
        ])
        with mock.patch.object(parallel_runner, "repo_for", return_value=None):
            tasks, _ = parallel_runner.prepare_tasks(options, self.out, False)
        return tasks

    def _execute_worker_plan(self, task):
        command = parallel_runner.worker_command(str(SCRIPTS / "run_codex.sh"), task, "fixture")
        out_index = command.index("--out-dir")
        self.out = Path(command[out_index + 1])
        self._run_single(*command[1:out_index], *command[out_index + 2:])
        return self._read_json(self.out / "summary.json")

    def test_parallel_forwards_reasoning_summary_overrides_in_global_then_task_order(self):
        global_config = 'model_reasoning_summary="none"'
        task_config = 'model_reasoning_summary="concise"'
        tasks = self._plan_workers([
            {"name": "global"}, {"name": "task-override", "extra_configs": [task_config]},
        ], "-c", global_config)
        for task, expected in zip(tasks, ([global_config], [global_config, task_config])):
            with self.subTest(expected=expected):
                command = parallel_runner.worker_command(str(SCRIPTS / "run_codex.sh"), task, "fixture")
                self.assertEqual([value for flag, value in zip(command, command[1:]) if flag == "-c"], expected)
                self._execute_worker_plan(task)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual([value for value in argv if value.startswith("model_reasoning_summary=")], expected)

    def test_parallel_manifest_can_disable_cli_web_search_per_task(self):
        tasks = self._plan_workers([
            {"name": "offline", "mode": "research", "web_search": False},
            {"name": "online", "mode": "research"},
        ], "--web-search")
        for task, search in zip(tasks, (False, True)):
            with self.subTest(task=task["name"]):
                self._execute_worker_plan(task)
                self._assert_exec_argv(self.out, search=search)

    def test_parallel_timeout_zero_uses_worker_mode_default(self):
        tasks = self._plan_workers([{"name": "inherited"}, {"name": "zero", "timeout": 0},
                                    {"name": "positive", "timeout": 30}], "--timeout", "0")
        for task, seconds in zip(tasks, (300, 300, 30)):
            with self.subTest(task=task["name"]):
                summary = self._execute_worker_plan(task)
                self.assertEqual(summary["timeout_s"], seconds)

    def test_declarative_profiles_single_and_parallel(self):
        config = self._read_json(PROFILES)
        config["defaults"]["model_by_mode"]["consult"] = "fixture-model"
        config["defaults"]["max_cmds_by_mode"]["consult"] = 3
        config["defaults"]["speed_by_mode"]["consult"] = "ultrafast"
        config["defaults"]["schema_by_mode"]["consult"] = "research-output-schema.json"
        custom = self.temp / "profiles.json"
        custom.write_text(json.dumps(config), encoding="utf-8")
        flags = ("--structured", "--profiles-file", custom)
        task, = self._plan_workers([{"name": "profiled"}], *flags)
        for parallel in (False, True):
            with self.subTest(parallel=parallel):
                if parallel:
                    summary = self._execute_worker_plan(task)
                else:
                    self._consult_in_process(*flags)
                    summary = self._read_json(self.out / "summary.json")
                self.assertEqual((summary["model"], summary["speed"], summary["max_cmds"]),
                                 ("fixture-model", "ultrafast", 3))
                self.assertIs(summary["structured_valid"], True)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv[argv.index("-m") + 1], "fixture-model")
                self.assertIn('service_tier="ultrafast"', argv)
                self.assertEqual(Path(argv[argv.index("--output-schema") + 1]).name, "research-output-schema.json")

    def test_mixed_manifest_preserves_raw_and_structured_worker_evidence(self):
        for invalid in (False, True):
            with self.subTest(invalid=invalid):
                self.out = self.temp / ("invalid" if invalid else "valid")
                if invalid:
                    self.env["TEST_CODEX_BAD_TASK"] = "structured"
                self._run_wrapper(
                    "run_codex_parallel.sh", "--dir", self.corpus,
                    "--manifest", self._manifest([
                        {"name": "raw", "structured": False}, {"name": "structured", "structured": True},
                    ]),
                    exit_code=int(invalid),
                )
                summary = self._read_json(self.out / "parallel-summary.json")
                self.assertEqual(summary["status"], "error" if invalid else "ok")
                raw, structured = summary["tasks"]
                self.assertEqual([raw["task"], structured["task"]], ["raw", "structured"])
                for task, validity in ((raw, None), (structured, not invalid)):
                    with self.subTest(task=task["task"]):
                        failed = invalid and task is structured
                        self.assertEqual(task["status"], "schema_error" if failed else "ok")
                        self.assertEqual(task["exit_code"], 3 if failed else 0)
                        self.assertIs(task["structured_valid"], validity)
                        self.assertTrue(task["invocation_id"])
                        worker = self._read_json(self.out / task["task"] / "summary.json")
                        self.assertEqual(task["invocation_id"], worker["invocation_id"])
                        if failed:
                            self.assertIn("schema_error", task["error"])
                self.assertNotEqual(raw["invocation_id"], structured["invocation_id"])
