"""Verify the Antigravity plugin contract and repository hygiene."""

import ast
import asyncio
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

if __package__:
    from ._support import ROOT, PROFILES, SKILLS, CORE_SKILL, REFERENCES, SCRIPTS, TempDirTestCase, run_cli
else:
    from _support import ROOT, PROFILES, SKILLS, CORE_SKILL, REFERENCES, SCRIPTS, TempDirTestCase, run_cli

from codex_orch import context_telemetry, read_guard, schema_check, single_runner
from codex_orch.host_adapter import evaluate_guard_payload, run_guard_cli
from codex_orch.read_guard import evaluate_read_guard


GUARD = SCRIPTS / "hook_delegate_guard.py"
CONTEXT_GUARD = SCRIPTS / "hook_context_guard.py"
HANDOFF_SH = SCRIPTS / "handoff.sh"
READ_GUARD = SCRIPTS / "hook_read_guard.py"
COMMAND_GUARD = SCRIPTS / "hook_command_guard.py"
RULES = ROOT / "rules" / "AGENTS.md"
AGENT = ROOT / "agents" / "codex-worker.md"
REMOTE_RUNNER = ROOT / "agents" / "remote-runner.md"
SKILL_NAMES = ("codex-orchestrator", "impl", "review", "dag", "research", "debate", "analyze", "handoff", "dispatch")


class AntigravityPluginTests(TempDirTestCase):
    def _frontmatter(self, path):
        """Read the flat YAML subset used by the bundled Markdown files."""
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[:1], ["---"], path)
        self.assertIn("---", lines[1:], path)
        header = iter(lines[1:lines.index("---", 1)])
        fields = {}
        line = next(header, None)
        while line is not None:
            if not line.strip() or line.lstrip().startswith("#"):
                line = next(header, None)
                continue
            entry = re.fullmatch(r"([A-Za-z][\w-]*):(?:[ \t]+(.*))?", line)
            self.assertIsNotNone(entry, f"{path}: invalid frontmatter entry {line!r}")
            key, raw_value = entry.groups()
            self.assertNotIn(key, fields, path)
            value = (raw_value or "").strip()
            line = next(header, None)
            if re.fullmatch(r"[>|][+-]?", value):
                block = []
                indent = None
                while line is not None and (line.startswith(" ") or not line.strip()):
                    if line.strip():
                        spaces = len(line) - len(line.lstrip(" "))
                        if indent is None:
                            indent = spaces
                        self.assertGreaterEqual(spaces, indent, path)
                        block.append(line.strip())
                    line = next(header, None)
                value = " ".join(block)
            elif value in ("true", "false"):
                value = value == "true"
            elif value.startswith("["):
                self.assertRegex(value, r"^\[\s*(?:[\w-]+(?:\s*,\s*[\w-]+)*\s*,?)?\s*\]$")
                value = [item.strip() for item in value[1:-1].split(",") if item.strip()]
            else:
                self.assertNotRegex(value, r"^[][{},&*!|>'\"%@`#]|:(?:\s|$)|\s#")
            fields[key] = value
        return fields

    def _run(self, command, **kwargs):
        result = subprocess.run(
            command, cwd=ROOT, capture_output=True, encoding="utf-8", timeout=30, **kwargs
        )
        self.assertEqual(
            result.returncode,
            0,
            f"{command!r}\nstdout: {result.stdout}\nstderr: {result.stderr}",
        )
        return result.stdout

    def test_plugin_and_hooks(self):
        plugin = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertIsInstance(plugin, dict)
        self.assertEqual(plugin["name"], "codex-orchestrator")
        self.assertEqual(plugin["displayName"], "Codex Orchestrator")
        self.assertEqual(plugin["version"], "4.5.0")
        self.assertEqual(json.loads(PROFILES.read_text(encoding="utf-8"))["version"], plugin["version"])
        self.assertEqual(plugin["logo"], "assets/logo.svg")
        self.assertTrue((ROOT / plugin["logo"]).is_file())
        self.assertIsInstance(plugin["suggestedPrompts"], list)
        self.assertLessEqual(len(plugin["suggestedPrompts"]), 3)
        self.assertTrue((ROOT / "SPEC.md").read_text(encoding="utf-8").strip())

        hooks = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        pre_tool_use = hooks["codex-delegate-guard"]["PreToolUse"]
        self.assertIsInstance(pre_tool_use, list)
        self.assertTrue(pre_tool_use)
        guard_path = "./" + GUARD.relative_to(ROOT).as_posix()
        for tool in ("write_file", "edit_file"):
            with self.subTest(tool=tool):
                matches = [entry for entry in pre_tool_use
                           if entry["matcher"].strip() and re.search(entry["matcher"], tool)]
                self.assertTrue(any(guard_path in hook["command"].split()
                                    for entry in matches for hook in entry["hooks"]))
        self.assertEqual(hooks["codex-read-guard"], {
            "PreToolUse": [{
                "matcher": "^read_file$|^view_file$",
                "hooks": [{
                    "type": "command", "command": "python3 -I -B ./" + READ_GUARD.relative_to(ROOT).as_posix(),
                    "timeout": 5,
                }],
            }],
        })
        context_hooks = hooks["codex-context-handoff"]
        self.assertEqual(set(context_hooks), {"PreInvocation", "Stop"})
        context_guard_path = "./" + CONTEXT_GUARD.relative_to(ROOT).as_posix()
        for event, entries in context_hooks.items():
            with self.subTest(event=event):
                self.assertTrue(any(
                    hook["type"] == "command" and context_guard_path in hook["command"].split()
                    for hook in entries
                ))
        for shim in (
            GUARD, CONTEXT_GUARD, READ_GUARD, COMMAND_GUARD, HANDOFF_SH,
            SCRIPTS / "run_codex.sh", SCRIPTS / "run_codex_parallel.sh", SCRIPTS / "remote_dispatch.sh",
        ):
            self.assertEqual(stat.S_IMODE(shim.stat().st_mode), 0o755, shim)

    def test_dispatch_remote_telemetry_and_schema_preflight(self):
        self.assertTrue(context_telemetry._is_remote_tool_call(
            "run_command",
            {"CommandLine": f'"{SCRIPTS / "remote_dispatch.sh"}" status --run-dir /tmp/r1'},
        ))
        for filename in ("cluster-inventory-schema.json", "dispatch-manifest-schema.json"):
            with self.subTest(schema=filename):
                schema, error = schema_check.preflight_schema(REFERENCES / filename)
                self.assertIsNone(error)
                self.assertIsInstance(schema, dict)

    def test_all_output_schemas_are_strict(self):
        required_by_schema = {
            "review": {"verdict", "summary", "findings", "verification", "unverified_areas"},
            "codex": {
                "verdict", "summary", "root_cause_or_design", "changes",
                "evidence", "verification", "risks_and_decisions",
            },
            "research": {
                "verdict", "summary", "claims", "comparison_matrix", "counter_evidence",
                "knowledge_gaps", "recommended_next_checks",
            },
            "critique": {
                "verdict", "summary", "strengths", "challenges", "missing_alternatives",
                "unverified_assumptions", "decision_matrix",
            },
            "analysis": {
                "verdict", "summary", "key_metrics", "consistency_checks",
                "anomalies_and_root_causes", "verification", "next_experiments",
            },
        }

        def check_node(node, location):
            if isinstance(node, dict):
                if node.get("type") == "string" and "enum" not in node:
                    with self.subTest(node=location):
                        self.assertTrue(node.get("description", "").strip())
                if node.get("type") == "object":
                    with self.subTest(node=location):
                        self.assertIs(node.get("additionalProperties"), False)
                        self.assertIsInstance(node.get("required"), list)
                        self.assertIsInstance(node.get("properties"), dict)
                        self.assertEqual(set(node["required"]), set(node["properties"]))
                for key, value in node.items():
                    check_node(value, f"{location}.{key}")
            elif isinstance(node, list):
                for index, value in enumerate(node):
                    check_node(value, f"{location}[{index}]")

        for name, required in required_by_schema.items():
            path = REFERENCES / f"{name}-output-schema.json"
            with self.subTest(schema=path.name):
                schema = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(schema["type"], "object")
                self.assertTrue(schema.get("description", "").strip())
                self.assertEqual(set(schema["required"]), required)
                check_node(schema, "$")

    def test_rules_and_agent_frontmatter(self):
        self.assertTrue(RULES.is_file(), RULES)
        rules = RULES.read_text(encoding="utf-8")
        self.assertTrue(rules.strip(), RULES)
        self.assertLessEqual(len(rules.splitlines()), 30)
        self.assertIn("remote-runner", rules)
        self.assertIn("research", rules)

        for path, tools, forbidden in (
            (AGENT, ("run_command",), ("edit_file", "replace")),
            (REMOTE_RUNNER, ("run_command", "read_file", "manage_task"), ("edit_file", "write_file", "replace", "schedule")),
        ):
            with self.subTest(agent=path.stem):
                agent = self._frontmatter(path)
                self.assertEqual(agent["name"], path.stem)
                for key, expected in (("subagent", True), ("mainAgent", False),
                                      ("inheritMcp", False), ("inheritCustomizations", True)):
                    self.assertIs(agent[key], expected)
                self.assertIsInstance(agent["tools"], list)
                for tool in tools:
                    self.assertIn(tool, agent["tools"])
                for tool in forbidden:
                    self.assertNotIn(tool, agent["tools"])

    def test_nine_skills_valid_and_no_stale_templates(self):
        skill_files = [SKILLS / name / "SKILL.md" for name in SKILL_NAMES]
        for path in skill_files:
            with self.subTest(frontmatter=path.relative_to(ROOT)):
                self.assertTrue(path.is_file(), path)
                skill = self._frontmatter(path)
                self.assertEqual(skill["name"], path.parent.name)
                self.assertIsInstance(skill["description"], str)
                self.assertTrue(skill["description"].strip(), path)

        for path in [
            *skill_files, RULES, AGENT, REMOTE_RUNNER, ROOT / "README.md",
            REFERENCES / "user-brief-template.md",
            REFERENCES / "research-spec-template.md",
            REFERENCES / "handoff-packet-template.md",
        ]:
            with self.subTest(stale_syntax=path.relative_to(ROOT)):
                content = path.read_text(encoding="utf-8")
                for marker in ("{{args}}", "!{", "~/.gemini/extensions/"):
                    self.assertNotIn(marker, content, f"{path} contains {marker!r}")

    def test_context_hygiene_doc_budgets_and_reference(self):
        for path, lines, size in (
            (CORE_SKILL / "SKILL.md", 50, 5200),
            (SKILLS / "handoff" / "SKILL.md", 34, 3400),
        ):
            with self.subTest(path=path):
                content = path.read_bytes()
                self.assertLessEqual(len(content.splitlines()), lines)
                self.assertLessEqual(len(content), size)
        dispatch = SKILLS / "dispatch" / "SKILL.md"
        self.assertLessEqual(len(dispatch.read_bytes().splitlines()), 45, dispatch)
        reference = (REFERENCES / "cli-reference.md").read_text(encoding="utf-8")
        for marker in ("{{args}}", "!{", "~/.gemini/extensions/", "Template A", "Template B"):
            self.assertNotIn(marker, reference)

    def _child_transcript(self):
        transcript = self.temp / "transcript.jsonl"
        record = {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "stepIndex": 0,
                  "content": "[Message] timestamp=2026-01-01T00:00:00Z sender=root-conversation"}
        transcript.write_text("\n" + json.dumps(record) + "\ninvalid later row\n", encoding="utf-8")
        return transcript

    def test_read_guard_denial_routes_bounded_research(self):
        path = self.temp / "large-source.py"
        path.write_bytes(b"source line\n" * 3000)
        result = evaluate_read_guard({"toolCall": {"name": "read_file", "args": {"Path": str(path)}}}, environ={})
        self.assertEqual(set(result), {"decision", "reason"})
        self.assertEqual(result["decision"], "deny")
        for fragment in (
            "StartLine/EndLine", "CODEX_READ_GUARD=off", "全文读取", "定向 rg",
            'invoke_subagent(TypeName="research", Model="flash")',
            "目标文件或符号", "<= 6", "<= 200", "<= 8", "path:line", "未解决的问题",
            'Model="inherit"', "跨模块架构或状态流审计", "范围和停止条件",
        ):
            self.assertIn(fragment, result["reason"])

    def test_read_guard_scope_bounds_exemptions_and_fail_open(self):
        root = self.temp
        small = root / "small.txt"
        small.write_bytes(b"x" * 20480)
        large = root / "large.txt"
        large.write_bytes(b"x\n" * 11000)
        pdf = root / "artifact.PDF"
        pdf.write_bytes(large.read_bytes())
        packet = root / "handoff" / "handoff-hop-01.md"
        packet.parent.mkdir()
        packet.write_bytes(large.read_bytes())
        transcript = self._child_transcript()

        def payload(path=large, *, args=None, **fields):
            return {"toolCall": {"name": "read_file", "args": {"Path": str(path), **(args or {})}}, **fields}

        cases = [
            ("threshold", payload(small), {}, "allow"),
            ("unbounded", payload(), {}, "deny"),
            ("start-only", payload(args={"StartLine": 2}), {}, "deny"),
            ("bounded", payload(args={"StartLine": 2, "EndLine": 451}), {}, "allow"),
            ("too many lines", payload(args={"StartLine": 1, "EndLine": 1000}), {}, "deny"),
            ("byte offset", payload(args={"ByteOffset": 1}), {}, "allow"),
            ("zero byte offset", payload(args={"ByteOffset": 0}), {}, "deny"),
            ("PDF", payload(pdf), {}, "allow"),
            ("handoff packet", payload(packet), {}, "allow"),
            ("child marker", payload(metadata={"parentSessionId": "parent"}), {}, "allow"),
            ("child transcript", payload(transcriptPath=str(transcript)), {}, "allow"),
            ("opt-out", payload(lastUserInput="请全文读取"), {}, "allow"),
            ("off", payload(), {"CODEX_READ_GUARD": "OfF"}, "allow"),
            ("size override", payload(), {"CODEX_READ_GUARD_MAX_BYTES": "22000"}, "allow"),
            ("invalid size override", payload(), {"CODEX_READ_GUARD_MAX_BYTES": "-1"}, "deny"),
            ("span override", payload(args={"EndLine": 451}), {"CODEX_READ_GUARD_MAX_SPAN_LINES": "451"}, "allow"),
            ("limit", {"tool_name": "VIEW_FILE", "tool_input": {"file_path": str(large), "limit": 450}},
             {}, "allow"),
            ("Gemini CLI unbounded", {"tool_name": "view_file", "tool_input": {"file_path": str(large)}},
             {}, "deny"),
            ("Gemini CLI opt-out", {"tool_name": "view_file", "tool_input": {"file_path": str(large)},
                                    "last_user_input": "Read Full"}, {}, "allow"),
            ("unrelated tool", {"tool_name": "edit_file", "tool_input": {"path": str(large)}}, {}, "allow"),
            ("missing path", payload(root / "missing.txt"), {}, "allow"),
            ("directory", payload(root), {}, "allow"),
        ]
        for name, row, overrides, decision in cases:
            with self.subTest(case=name):
                output = evaluate_read_guard(row, environ=overrides)
                if decision == "allow":
                    self.assertEqual(output, {"decision": "allow"})
                else:
                    self.assertEqual(output["decision"], "deny")
                    for fragment in ("large.txt", "21.5 KB", "11,000 行", "StartLine/EndLine", "<= 450",
                                     "rg", "python3", 'TypeName="research"', "CODEX_READ_GUARD=off", "全文读取"):
                        self.assertIn(fragment, output["reason"])

    def test_communication_charter_consistency(self):
        charter = REFERENCES / "user-brief-template.md"
        required_markers = {
            charter: (
                "沟通宪章 v3.2",
                "合成防火墙",
                "客观产物优先",
                "反静默跳过核查",
                "表达与保真五条铁律",
                "按任务量级动态路由",
                "consult",
                "轻量代码改动",
                "重量级工程交付",
                "深度调研 / 红队辩论 / 实验核查",
            ),
            RULES: ("Communication Charter v3.2", "Dynamic Structure Routing", charter.name),
            ROOT / "README.md": ("v4.5.0", "Communication Charter v3.2", charter.name),
            SKILLS / "codex-orchestrator" / "SKILL.md": ("Communication Charter v3.2", charter.name),
            SKILLS / "impl" / "SKILL.md": ("Communication Charter v3.2", "lightweight route", charter.name),
            SKILLS / "review" / "SKILL.md": ("Communication Charter v3.2", "review", charter.name),
            SKILLS / "dag" / "SKILL.md": ("Communication Charter v3.2", "heavyweight", charter.name),
            SKILLS / "research" / "SKILL.md": ("Communication Charter v3.2", "deep research", charter.name),
            SKILLS / "debate" / "SKILL.md": ("Communication Charter v3.2", "deep research", charter.name),
            SKILLS / "analyze" / "SKILL.md": ("Communication Charter v3.2", "deep research", charter.name),
            SKILLS / "handoff" / "SKILL.md": ("Communication Charter v3.2", charter.name),
        }
        for template in (REFERENCES / "task-spec-template.md", REFERENCES / "research-spec-template.md"):
            content = template.read_text(encoding="utf-8")
            self.assertNotIn("## Execution Budget", content)
            self.assertNotIn("concise", content.lower())
        self.assertIn("主表优先使用规范中文概念名", charter.read_text(encoding="utf-8"))

        paths = list(required_markers)
        for path in paths:
            content = path.read_text(encoding="utf-8")
            for marker in required_markers.get(path, ()):
                with self.subTest(path=path.relative_to(ROOT), required=marker):
                    self.assertIn(marker, content)
            for marker in ("Template A", "Template B"):
                with self.subTest(path=path.relative_to(ROOT), stale=marker):
                    self.assertNotIn(marker, content)

    def test_short_entrypoint_resolves_relative_and_absolute_symlinks(self):
        entrypoint = ROOT / "bin/codex-orch"
        self.assertEqual(stat.S_IMODE(entrypoint.stat().st_mode), 0o755)
        (self.temp / "target").symlink_to(entrypoint)
        link = self.temp / "co"
        link.symlink_to("target")
        routes = {
            "run": "run_codex.sh", "parallel": "run_codex_parallel.sh", "dispatch": "remote_dispatch.sh",
            "handoff": "handoff.sh", "analytics": "analytics.sh", "doctor": "doctor.sh",
        }
        commands = "|".join(routes)
        self.assertIn("{" + commands + "}", self._run([str(link), "--help"]))
        self.assertEqual(self._run([str(link), "--version"]).strip(), "codex-orch 4.5.0")
        self.assertEqual(self._run([str(link), "run", "--help"]), run_cli(single_runner.main, ["--help"]).stdout)

        # Observe the shell dispatch target and forwarded argv for every subcommand.
        probe = '''
            exec() { printf "%s\\n" "$@"; }
            link="$1"
            shift
            for command in "$@"; do
                (source "$link" "$command" --help)
            done
        '''
        output = self._run(["bash", "-c", probe, "dispatch-check", str(link), *routes])
        expected = [item for script in routes.values() for item in (str(SCRIPTS / script), "--help")]
        self.assertEqual(output.splitlines(), expected)

    def test_hook_commands_ignore_hostile_pythonpath_and_write_no_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            shadow = Path(directory)
            (shadow / "codex_orch.py").write_text("raise RuntimeError('shadow module imported')\n")
            (shadow / "sitecustomize.py").write_text("raise SystemExit('hostile sitecustomize imported')\n")
            hooks = json.loads((ROOT / "hooks.json").read_text())
            commands = [entry["command"] for hook in hooks.values() for items in hook.values()
                        for item in items for entry in item.get("hooks", [item])]
            self.assertEqual(len(commands), 5)
            self.assertEqual(set(commands), {
                "python3 -I -B ./" + script.relative_to(ROOT).as_posix()
                for script in (GUARD, READ_GUARD, COMMAND_GUARD, CONTEXT_GUARD)
            })
            environ = {**os.environ, "PYTHONPATH": str(shadow), "HOME": directory}
            environ.pop("PYTHONDONTWRITEBYTECODE", None)
            for command in dict.fromkeys(commands):
                with self.subTest(command=command):
                    argv = shlex.split(command)
                    response = self._run(argv, env=environ, input="{}")
                    expected = {} if Path(argv[-1]).name == CONTEXT_GUARD.name else {"decision": "allow"}
                    self.assertEqual(json.loads(response), expected)
            self.assertEqual(list(shadow.rglob("__pycache__")), [])
            self.assertEqual(list(SCRIPTS.rglob("__pycache__")), [])

    def test_agent_headings_and_handoff_resume_threshold(self):
        worker = ROOT / "agents/codex-worker.md"
        runner = ROOT / "agents/remote-runner.md"
        for path, heading in ((worker, "# Codex Worker Subagent"), (runner, "# Remote Runner Subagent")):
            headings = [line for line in path.read_text().splitlines() if line.startswith("# ")]
            self.assertEqual(headings, [heading])
        for path in (worker, REFERENCES / "handoff-packet-template.md"):
            content = path.read_text()
            self.assertIn("tokens.uncached_input < 500,000", content)
            self.assertNotIn("1,000,000", content)

    def test_workflow_schemas_runner_and_malformed_output(self):
        for name, schema_refs, config in (
            ("research_parallel", {"RESEARCH_SCHEMA": "research", "CRITIQUE_SCHEMA": "critique"},
             {"corpus_dir": "/tmp/corpus", "slices": [{"name": "first", "question": "What is known?"}],
              "run_critique": True}),
            ("debate_multi_critic", {"CRITIC_SCHEMA": "critique"},
             {"proposal_path": "/tmp/proposal", "target_dir": "/tmp/corpus"}),
        ):
            with self.subTest(workflow=name):
                path = CORE_SKILL / "workflows" / f"{name}.py"
                code = compile(path.read_bytes(), str(path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
                prompts, results = [], []

                async def agent(*, prompt, schema, role, type_name):
                    prompts.append(prompt)
                    return ["malformed"] if len(prompts) == 1 else {
                        "verdict": "sound", "status": "ok", "summary": "Malformed list field.",
                        "challenges": None,
                    }

                async def parallel(items, worker):
                    return [await worker(item) for item in items]

                context = {
                    "__file__": str(path), "args": {**config, "out_dir": "/tmp/workflow artifacts"},
                    "agent": agent, "parallel": parallel, "phase": lambda _: None,
                    "log": lambda message: results.append(json.loads(message)),
                }
                for timeout in (None, 0, 1200, 45):
                    with self.subTest(timeout=timeout):
                        prompts.clear()
                        results.clear()
                        if timeout is not None:
                            context["args"]["timeout"] = timeout
                        asyncio.run(eval(code, context))
                        for prompt in prompts:
                            command = next(shlex.split(line) for line in prompt.splitlines()
                                           if " --out-dir " in line)
                            self.assertEqual(Path(command[0]), SCRIPTS / "run_codex.sh")
                            if timeout is None:
                                self.assertNotIn("--timeout", command)
                            else:
                                self.assertEqual(command[command.index("--timeout") + 1], str(timeout))
                for symbol, ref in schema_refs.items():
                    reference = json.loads((REFERENCES / f"{ref}-output-schema.json").read_text())
                    self.assertIn("verdict", context[symbol]["required"])
                    self.assertEqual(context[symbol]["properties"]["verdict"]["enum"],
                                     reference["properties"]["verdict"]["enum"])
                output, = results
                if name == "research_parallel":
                    self.assertEqual(output["slices"][0]["result"]["verdict"], "blocked")
                    self.assertEqual(output["critique"]["verdict"], "blocked")
                else:
                    self.assertEqual(output["prioritized_challenges"], [])
                    self.assertTrue(all(item["result"]["verdict"] == "blocked" for item in output["critics"]))

    def test_scripts_syntax_and_no_personal_paths(self):
        for script in ("run_codex.sh", "run_codex_parallel.sh", HANDOFF_SH.name, "analytics.sh", "doctor.sh"):
            with self.subTest(script=script):
                self._run(["bash", "-n", str(SCRIPTS / script)])
        modules = sorted((SCRIPTS / "codex_orch").glob("*.py"))
        self.assertTrue(modules)
        for path in (GUARD, CONTEXT_GUARD, READ_GUARD, *modules):
            compile(path.read_bytes(), path.name, "exec")
        for name in ("research_parallel.py", "debate_multi_critic.py"):
            path = CORE_SKILL / "workflows" / name
            compile(path.read_bytes(), path.name, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)

        personal_path = re.compile(rb"/Users/[A-Za-z0-9][A-Za-z0-9_.-]*(?:/|\b)")
        offending_paths = []
        bytecode_dirs = []

        def raise_walk_error(error):
            raise error

        for directory, subdirectories, filenames in os.walk(ROOT, onerror=raise_walk_error):
            if "__pycache__" in subdirectories:
                bytecode_dirs.append((Path(directory) / "__pycache__").relative_to(ROOT).as_posix())
            # Generated bytecode can contain the absolute source path.
            for excluded in (".git", "__pycache__"):
                if excluded in subdirectories:
                    subdirectories.remove(excluded)
            for filename in filenames:
                if filename == ".git":
                    continue
                path = Path(directory) / filename
                if path.is_file() and personal_path.search(path.read_bytes()):
                    offending_paths.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(sorted(offending_paths), [], "Files containing a personal path")
        self.assertEqual(sorted(bytecode_dirs), [], "Generated bytecode directories")

    def test_pre_tool_use_hook_guard_behavior(self):
        def tool_call(name, path, **args):
            return {"toolCall": {"name": name, "args": {"Path": path, **args}}}

        source = "/workspace/src/app.py"
        lines = [f"value_{index} = {index}" for index in range(40)]
        original = "\n".join(lines)

        def edit(changed, user_input=""):
            replacement = lines.copy()
            for index in range(changed):
                replacement[index] = f"updated_{index} = {index}"
            return {
                **tool_call("edit_file", source, Target=original, Replacement="\n".join(replacement)),
                "lastUserInput": user_input,
            }

        new_code = tool_call("write_file", source)
        scattered = lines.copy()
        scattered[5] = "value_5 = 100"
        scattered[18] = "value_18 = 200"
        cases = [
            ("new source file", new_code, "deny"),
            ("10 changed lines", edit(10), "allow"),
            ("11 changed lines", edit(11), "allow"),
            ("30 changed lines", edit(30), "allow"),
            ("31 changed lines", edit(31), "deny"),
            ("/impl override", edit(11, "/impl Fix the file"), "deny"),
            ("/dag override", edit(11, "/dag Fix the file"), "deny"),
            ("scattered edits", tool_call("edit_file", source, Target=original,
                                          Replacement="\n".join(scattered)), "allow"),
            *((path, tool_call("write_file", path), expected) for path, expected in (
                ("/tmp/codex-orchestrator/test/helper.py", "allow"),
                ("/tmp/outside.py", "allow"),
                ("/var/folders/xx/outside.py", "deny"),
                ("/workspace/.gemini/evil.py", "deny"),
                ("/workspace/.gemini/config/plugin.json", "allow"),
                ("/workspace/docs/README.md", "allow"),
                ("/tmp/codex-orchestrator/topic/corpus/sources_index.json", "allow"),
                ("/workspace/research/notes.md", "allow"),
                ("/workspace/research/sources_index.json", "allow"),
            )),
            (
                "explicit opt-out",
                {**tool_call("write_file", source), "lastUserInput": "不用codex，你直接改"},
                "allow",
            ),
        ]
        inputs = [(None, label, payload, decision) for label, payload, decision in cases]
        for profile, label, payload, decision in (
            ("strict", "10 changed lines", edit(10), "allow"),
            ("strict", "11 changed lines", edit(11), "deny"),
            (" ", "30 changed lines", edit(30), "allow"),
            (" ", "31 changed lines", edit(31), "deny"),
            ("pragmatic", "25 changed lines", edit(25), "allow"),
            ("pragmatic", "30 changed lines", edit(30), "allow"),
            ("pragmatic", "31 changed lines", edit(31), "deny"),
            ("pragmatic", "new source file", new_code, "deny"),
            ("pragmatic", "/impl override", edit(11, "/impl Fix the file"), "deny"),
            ("pragmatic", "/dag override", edit(11, "/dag Fix the file"), "deny"),
            ("weird", "11 changed lines", edit(11), "deny"),
        ):
            inputs.append((profile, label, payload, decision))
        for profile, label, payload, decision in inputs:
            with self.subTest(profile=profile, case=label):
                env = {"CODEX_GUARD_PROFILE": profile} if profile else {}
                response = evaluate_guard_payload(payload, environ=env)
                self.assertEqual(response["decision"], decision)
                if decision == "deny":
                    self.assertIn("run_codex.sh implement", response["reason"])
                    self.assertNotIn("codex-worker", response["reason"])

    def test_read_guard_bounds_bytes_and_exempts_only_configured_roots(self):
        def decision(path, env=None, **args):
            payload = {"toolCall": {"name": "read_file", "args": {"Path": str(path), **args}}}
            return evaluate_read_guard(payload, environ=env or {})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chinese = root / "notes.md"
            chinese.write_text(("中" * 63 + "\n") * 150, encoding="utf-8")
            self.assertEqual(chinese.stat().st_size, 28500)
            self.assertEqual(decision(chinese)["decision"], "allow")

            jsonl = root / "data.jsonl"
            jsonl.write_bytes((b'{"text":"' + b"x" * 1988 + b'"}\n') * 20)
            self.assertEqual(jsonl.stat().st_size, 40000)
            self.assertEqual(decision(jsonl)["decision"], "deny")
            bounded = decision(jsonl, StartLine=1, EndLine=20)
            self.assertEqual(bounded["decision"], "deny")
            self.assertIn("32,768", bounded["reason"])
            self.assertIn("rg", bounded["reason"])
            self.assertEqual(decision(jsonl, StartLine=5, EndLine=10)["decision"], "allow")
            self.assertEqual(decision(jsonl, {"CODEX_READ_GUARD_MAX_SLICE_BYTES": "41000"},
                                      limit=20)["decision"], "allow")

            huge = root / "huge.txt"
            with huge.open("wb") as stream:
                stream.truncate(2 * 1024 * 1024 + 1)
            with mock.patch("codex_orch.read_guard.open", create=True) as open_guard:
                self.assertEqual(decision(huge)["decision"], "deny")
                self.assertEqual(decision(huge, EndLine=20)["decision"], "deny")
                open_guard.assert_not_called()

            env = {"HOME": str(root), "ANTIGRAVITY_APP_DATA_DIR": str(root / "app")}
            for parent, expected in (
                (root / "app" / "brain", "allow"),
                (root / "app" / "brain-other", "deny"),
                (root / ".gemini" / "antigravity-cli" / "brain", "allow"),
                (root / ".gemini" / "antigravity-cli" / "brain-other", "deny"),
            ):
                with self.subTest(parent=parent):
                    parent.mkdir(parents=True)
                    target = parent / "data.jsonl"
                    target.write_bytes(jsonl.read_bytes())
                    self.assertEqual(decision(target, env)["decision"], expected)

            orchestrator = root.resolve() / "codex-orchestrator"
            orchestrator.mkdir()
            target = orchestrator / "last_message.md"
            target.write_bytes(chinese.read_bytes())
            alias = root / "alias"
            alias.symlink_to(target)
            realpath = os.path.realpath

            def resolve(path):
                if path in ("/tmp/codex-orchestrator", "/private/tmp/codex-orchestrator"):
                    return str(orchestrator)
                return realpath(path)

            with mock.patch.object(read_guard.os.path, "realpath", side_effect=resolve), \
                 mock.patch.object(read_guard, "open", create=True) as open_guard:
                for spelling in (target, alias):
                    self.assertEqual(decision(spelling)["decision"], "allow")
                open_guard.assert_not_called()

    def test_delegate_guard_child_aliases_and_temp_override(self):
        def decision(payload, env=None, host="antigravity"):
            return evaluate_guard_payload(payload, environ=env or {}, host=host)["decision"]

        def write(path, **fields):
            return {"toolCall": {"name": "write_file", "args": {"AbsolutePath": path}}, **fields}

        disabled = {"CODEX_GUARD_ALLOW_TMP_SCRIPTS": " 0 "}
        self.assertEqual(decision(write("/tmp/run_test.sh")), "allow")
        self.assertEqual(decision(write("/tmp/run_test.sh"), disabled), "deny")
        self.assertEqual(decision(write("/tmp/codex-orchestrator/run_test.sh"), disabled), "allow")
        self.assertEqual(decision(write("/var/folders/xx/run_test.sh")), "deny")
        self.assertEqual(decision(write("/project/run_test.sh", lastUserInput="/swarm",
                                        metadata={"isSubagent": True})), "allow")
        self.assertEqual(decision(write("/project/run_test.sh", last_user_input="skip codex")), "allow")

        transcript = str(self._child_transcript())
        self.assertEqual(decision(write("/project/run_test.sh", transcript_path=transcript)), "allow")

        env = {**disabled, "ANTIGRAVITY_APP_DATA_DIR": "/tmp/app-config"}
        self.assertEqual(decision(write("/tmp/app-config/brain/run_test.sh"), env), "allow")
        self.assertEqual(decision(write("/tmp/app-config/brain-other/run_test.sh"), env), "deny")
        lines = "\n".join(f"line {index}" for index in range(31))
        for host in ("antigravity", "gemini-cli"):
            for name, args, expected in (
                ("replace", {"old_string": lines, "new_string": lines}, "allow"),
                ("replace", {"old_string": lines, "new_string": "replacement"}, "deny"),
                ("write_file", {"Append": True, "content": lines}, "deny"),
            ):
                with self.subTest(host=host, name=name, expected=expected):
                    args = {"file_path": "/project/run_test.sh", **args}
                    self.assertEqual(decision({"tool_name": name, "tool_input": args}, host=host), expected)
                    self.assertEqual(decision({"toolCall": {"name": name, "args": args}}, host=host), expected)

    def test_cross_host_guard_adapter(self):
        target = "/project/app.py"
        for tool, args, gemini_tool, gemini_args, decision in (
            ("write_file", {"Content": "print(1)"}, "write_file", {"content": "print(1)"}, "deny"),
            ("edit_file", {"Target": "old", "Replacement": "new"},
             "replace", {"old_string": "old", "new_string": "new"}, "allow"),
            ("edit_file", {"Replacement": "new\n" * 31},
             "replace", {"new_string": "new\n" * 31}, "deny"),
        ):
            antigravity = {"toolCall": {"name": tool, "args": {"Path": target, **args}}}
            gemini = {"tool_name": gemini_tool, "tool_input": {"file_path": target, **gemini_args}}
            with self.subTest(tool=gemini_tool, decision=decision):
                expected = evaluate_guard_payload(antigravity, host="antigravity", environ={})
                self.assertEqual(expected["decision"], decision)
                self.assertEqual(evaluate_guard_payload(gemini, host="gemini-cli", environ={}), expected)

    def test_guards_normalize_envelopes_and_report_malformed_payloads(self):
        strict = {"CODEX_GUARD_STRICT_PAYLOAD": " YeS "}
        secret = "fixture-secret-never-log"
        quoted = {"toolCall": {"name": " WRITE_FILE ", "arguments": {"Path": json.dumps("/project/app.py")}}}
        self.assertEqual(evaluate_guard_payload(quoted, environ=strict)["decision"], "deny")
        for guard, name, script in (
            (evaluate_guard_payload, "write_file", GUARD),
            (evaluate_read_guard, "read_file", READ_GUARD),
        ):
            unrelated = {"tool_name": " List_Files ", "tool_input": {"opaque": secret}}
            with redirect_stderr(StringIO()) as warning:
                self.assertEqual(guard(unrelated, environ=strict), {"decision": "allow"})
            self.assertEqual(warning.getvalue(), "")
            for bad in ([secret], {"toolCall": secret, **unrelated},
                        {"toolCall": {"name": name, "arguments": [secret]}},
                        {"tool_name": name, "tool_input": secret},
                        {"tool_name": name, "tool_input": {"Path": [secret]}}):
                for env, expected in (({}, "allow"), (strict, "deny")):
                    with self.subTest(name=name, bad=bad, expected=expected):
                        with redirect_stderr(StringIO()) as warning:
                            result = guard(bad, environ=env)
                        self.assertEqual(result["decision"], expected)
                        if expected == "allow":
                            self.assertEqual(result, {"decision": "allow"})
                        self.assertEqual(len(warning.getvalue().splitlines()), 1)
                        self.assertIn("malformed tool payload", warning.getvalue())
                        self.assertNotIn(secret, warning.getvalue())
            cli = read_guard.main if script == READ_GUARD else run_guard_cli
            malformed = '{"secret": "' + secret + '"'
            for flag, expected in (("0", "allow"), ("ON", "deny")):
                with mock.patch.dict(os.environ, {"CODEX_GUARD_STRICT_PAYLOAD": flag}, clear=True), \
                     mock.patch.object(sys, "stdin", StringIO(malformed)), \
                     redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
                    self.assertEqual(cli(), 0)
                self.assertEqual(json.loads(stdout.getvalue())["decision"], expected)
                self.assertEqual(len(stderr.getvalue().splitlines()), 1)
                self.assertNotIn(secret, stderr.getvalue())

        for guard, module in ((evaluate_guard_payload, "host_adapter"), (evaluate_read_guard, "read_guard")):
            with mock.patch(f"codex_orch.{module}.normalize_tool_payload", side_effect=RuntimeError(secret)):
                with redirect_stderr(StringIO()) as warning:
                    self.assertEqual(guard({}, environ=strict)["decision"], "deny")
                self.assertEqual(len(warning.getvalue().splitlines()), 1)
                self.assertIn("internal error", warning.getvalue())
                self.assertNotIn(secret, warning.getvalue())

    def test_read_guard_bounds_positive_byte_offsets_from_the_offset(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.txt"
            long_line = b"x" * 40_000 + b"\n"
            content = long_line + b"short\n" + long_line
            path.write_bytes(content)

            def decision(**args):
                payload = {"toolCall": {"name": " View_File ", "arguments": {"Path": str(path), **args}}}
                return evaluate_read_guard(payload, environ={})["decision"]

            self.assertEqual(decision(ByteOffset=1), "deny")
            self.assertEqual(decision(ByteOffset=1, StartLine=1, EndLine=1), "deny")
            self.assertEqual(decision(ByteOffset=len(long_line), StartLine=1, EndLine=1), "allow")
            self.assertEqual(decision(ByteOffset=len(long_line), StartLine=1, EndLine=2), "deny")
            self.assertEqual(decision(ByteOffset=len(content) - 32_768), "allow")
            self.assertEqual(decision(ByteOffset=len(content) - 32_769), "deny")
