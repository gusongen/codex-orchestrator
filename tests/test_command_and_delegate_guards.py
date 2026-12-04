"""Regression tests for top-level shell commands and delegation limits."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/codex-orchestrator/scripts"))

from codex_orch.command_guard import evaluate_command_guard
from codex_orch.host_adapter import evaluate_guard_payload


def command_payload(command):
    return {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}


class CommandGuardTests(unittest.TestCase):
    def test_hook_invokes_guard_in_isolated_python(self):
        hooks = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(hooks["codex-command-guard"], {
            "PreToolUse": [{
                "matcher": "^run_command$",
                "hooks": [{
                    "type": "command",
                    "command": "python3 -I -B ./skills/codex-orchestrator/scripts/hook_command_guard.py",
                    "timeout": 5,
                }],
            }],
        })
        result = subprocess.run(
            [sys.executable, "-I", "-B", "./skills/codex-orchestrator/scripts/hook_command_guard.py"],
            input=json.dumps(command_payload("rm -rf /mnt/oss_data")),
            env={}, cwd=ROOT, check=True, text=True, capture_output=True,
        )
        self.assertEqual(json.loads(result.stdout)["decision"], "deny")

    def test_blocks_recursive_removal_and_shared_traversals(self):
        for command, guidance in (
            ("rm -rf /mnt/oss_data", "storage-audit purge-verified"),
            ("echo ok && nohup rm -fr -- '/mnt/oss_data/bucket/'", "storage-audit purge-verified"),
            ("echo ok || /usr/bin/rm -R /mnt/oss", "storage-audit purge-verified"),
            ("rm --recursive /mnt/oss_data/bucket", "storage-audit purge-verified"),
            ("nice -n5 rm -rf /mnt/oss_*", "storage-audit purge-verified"),
            ("find /mnt/cpfs", "storage-audit quick <DIR> --depth 2 --top 20"),
            ("du -sh /mnt/cpfs", "storage-audit quick <DIR> --depth 2 --top 20"),
            ("du -sh /mnt/cpfs/* 2>/dev/null", "storage-audit quick <DIR> --depth 2 --top 20"),
            ("echo ok; du -sh /mnt/data | wc -l", "storage-audit quick <DIR> --depth 2 --top 20"),
            ("echo ok\nVAR=x env -u OLD A=y nice -n 4 timeout -s TERM 5s find /mnt/oss_data -maxdepth 4",
             "storage-audit quick <DIR> --depth 2 --top 20"),
            (r"find /mnt/cpfs -exec printf -maxdepth 2 \;", "storage-audit quick <DIR> --depth 2 --top 20"),
        ):
            with self.subTest(command=command):
                result = evaluate_command_guard(command_payload(command), environ={})
                self.assertEqual(result["decision"], "deny")
                self.assertIn(guidance, result["reason"])

    def test_allows_non_targets_scoped_commands_and_ambiguous_shell(self):
        for command in (
            r"printf '%s\n' 'find /mnt/cpfs' | wc -l",
            "echo ';' 'find' '/mnt/cpfs'",
            "echo hello # ignore; find /mnt/cpfs",
            "rg 'find /mnt/cpfs; du -sh /mnt/data' .",
            "grep -F 'rm -rf /mnt/oss_data' commands.txt",
            """python3 -c 'import os; os.system("rm -rf /mnt/oss_data")'""",
            """python3 -c 'print("find /mnt/cpfs")\nprint("du -sh /mnt/data")'""",
            "find /mnt/cpfs/proj -maxdepth 2",
            "find /mnt/data -maxdepth 3",
            "find /mnt/cpfs/team/project",
            "du -sh /mnt/cpfs/team/project/run1",
            "du --exclude /mnt/cpfs /tmp/scratch",
            "rm -rf /mnt/oss_data/bucket/project",
            "rm -rf /mnt/cpfs",
            "rm -f /mnt/oss_data",
            "rm --help -rf /mnt/oss",
            "find /mnt/cpfs;\nprintf 'unclosed",
            "cat <<'EOF'\nfind /mnt/cpfs\nEOF",
        ):
            with self.subTest(command=command):
                self.assertEqual(evaluate_command_guard(command_payload(command), environ={}), {"decision": "allow"})

    def test_payload_aliases_opt_out_and_sanitized_failure(self):
        for tool in ("bash", "run_shell_command"):
            payload = {"tool_name": tool, "tool_input": {"command": "du -sh /mnt/cpfs"}}
            self.assertEqual(evaluate_command_guard(payload, environ={})["decision"], "deny")
        for value in ("0", "off", "false", "no"):
            self.assertEqual(evaluate_command_guard(
                command_payload("find /mnt/cpfs"), environ={"CODEX_COMMAND_GUARD": value},
            ), {"decision": "allow"})
        payload = {"tool_name": "run_command", "tool_input": {"command": {"secret": "test-secret"}}}
        result = subprocess.run(
            [sys.executable, "-I", "-B", "./skills/codex-orchestrator/scripts/hook_command_guard.py"],
            input=json.dumps(payload), env={}, cwd=ROOT, check=True, text=True, capture_output=True,
        )
        self.assertEqual(json.loads(result.stdout), {"decision": "allow"})
        self.assertIn("codex-command-guard: malformed tool payload", result.stderr)
        self.assertNotIn("test-secret", result.stdout + result.stderr)


class DelegateGuardTests(unittest.TestCase):
    def decision(self, path, *, name="edit_file", last_user="", profile="", **arguments):
        payload = {"toolCall": {"name": name, "args": {"Path": str(path), **arguments}}, "lastUserInput": last_user}
        env = {"CODEX_GUARD_ALLOW_TMP_SCRIPTS": "off", "CODEX_GUARD_PROFILE": profile}
        return evaluate_guard_payload(payload, environ=env)["decision"]

    def test_sums_changed_lines_across_chunks(self):
        for total, profile, expected in ((10, "strict", "allow"), (11, "strict", "deny"),
                                         (30, "", "allow"), (31, "", "deny")):
            with self.subTest(total=total, profile=profile):
                first, second = "first\n" * 5, "second\n" * (total - 5)
                self.assertEqual(self.decision("/workspace/src/app.js", profile=profile, Edits=[
                    {"Target": "", "Replacement": first},
                    {"Target": "", "Replacement": second},
                    {"Target": "same\n" * 80, "Replacement": "same\n" * 80},
                ]), expected)
                self.assertEqual(self.decision(
                    "/workspace/src/app.js", name="multi_replace_file_content", profile=profile,
                    ReplacementChunks=[{"ReplacementContent": first}, {"ReplacementContent": second}],
                ), expected)

    def test_static_allowance_applies_to_existing_frontend_files_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for directory in ("static", "site"):
                frontend = root / directory
                frontend.mkdir()
                for extension in (".js", ".mjs", ".jsx", ".ts", ".tsx"):
                    path = frontend / ("app" + extension)
                    path.touch()
                    with self.subTest(path=path):
                        self.assertEqual(self.decision(path, Replacement="new\n" * 80), "allow")
                        self.assertEqual(self.decision(path, Replacement="new\n" * 81), "deny")
                        self.assertEqual(self.decision(path, profile="strict", Replacement="new\n" * 11), "deny")
                        for command in ("/impl", "/dag"):
                            self.assertEqual(self.decision(path, last_user=command, Replacement="new\n" * 11), "deny")
                        self.assertEqual(self.decision(
                            path, name="write_file", Append=True, Content="new\n" * 80,
                        ), "allow")
                path = frontend / "new.js"
                self.assertEqual(self.decision(path, Replacement="new\n" * 31), "deny")
                self.assertEqual(self.decision(path, name="write_file", Content="new\n"), "deny")
                other_code = frontend / "app.py"
                other_code.touch()
                self.assertEqual(self.decision(other_code, Replacement="new\n" * 31), "deny")
            outside = root / "app.js"
            outside.touch()
            self.assertEqual(self.decision(root / "static" / ".." / "app.js", Replacement="new\n" * 31), "deny")
