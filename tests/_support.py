"""Shared fixtures for the offline plugin conformance tests."""

import sys

sys.dont_write_bytecode = True

import atexit
import base64
import fcntl
import json
import os
import runpy
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout, suppress
from functools import cache
from io import StringIO
from pathlib import Path
from textwrap import dedent
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
CORE_SKILL = SKILLS / "codex-orchestrator"
PROFILES = CORE_SKILL / "config" / "profiles.json"
REFERENCES = CORE_SKILL / "references"
SCRIPTS = CORE_SKILL / "scripts"

sys.path.insert(0, str(SCRIPTS))
try:
    from codex_orch import parallel_runner, single_runner, supervisor
finally:
    sys.path.remove(str(SCRIPTS))


def run_cli(main, argv):
    """Capture a Python CLI call, including argparse's SystemExit."""
    with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())


def _test_env(root):
    home = root / "home"
    home.mkdir()
    return {
        **{key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_", "CODEX_", "TEST_CODEX_", "PYTHON"))
           and key not in ("BASH_ENV", "ENV", "XDG_CONFIG_HOME", "GITHUB_TOKEN", "SSH_AUTH_SOCK",
                           "PLUGIN_DATA", "ANTIGRAVITY_APP_DATA_DIR", "ANTIGRAVITY_CONVERSATION_ID",
                           "ANTIGRAVITY_EXECUTABLE_DATA_DIR", "ANTIGRAVITY_PROJECT_ID")},
        "HOME": str(home),
        "CODEX_ORCH_PLUGIN_DATA": str(root / "plugin-data"),
        "PATH": os.pathsep.join((str(root), os.environ.get("PATH", os.defpath))),
        "GIT_CEILING_DIRECTORIES": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
    }


def _run_git(repo, *args, env):
    return subprocess.run(["git", "-C", str(repo), *map(str, args)], env=env, capture_output=True, timeout=15)


def _init_git_repo(repo, env):
    repo.mkdir(exist_ok=True)
    for args in (("init", "--quiet"), ("config", "user.name", "Codex Fixture"),
                 ("config", "user.email", "codex@example.invalid"), ("config", "commit.gpgsign", "false")):
        _run_git(repo, *args, env=env).check_returncode()


@cache
def _shared_git_template():
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name).resolve()
    repo = root / "repo"
    env = _test_env(root)
    _init_git_repo(repo, env)
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    for name in ("A.txt", "B.txt", "C.txt"):
        (repo / name).write_text(f"base {name}\n", encoding="utf-8")
    for args in (("add", "-A"), ("commit", "--quiet", "-m", "Fixture base")):
        _run_git(repo, *args, env=env).check_returncode()
    result = _run_git(repo, "rev-parse", "HEAD", env=env)
    result.check_returncode()
    atexit.register(directory.cleanup)
    return repo, result.stdout.decode().strip()


def _flock_sleeper(*, name="grandchild", ignore_term=False, before_ready=""):
    """Return child code that holds a liveness lock and signals readiness."""
    signal_setup = "signal.signal(signal.SIGTERM, signal.SIG_IGN)" if ignore_term else ""
    return dedent(f'''\
        import fcntl
        import os
        import signal
        import sys
        from pathlib import Path

        directory = Path(sys.argv[1])
        {signal_setup}
        with (directory / "{name}.lock").open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            (directory / "{name}.pid").write_text(str(os.getpid()))
            {before_ready}
            (directory / "{name}-ready").touch()
            while True:
                signal.pause()
    ''')


def lock_released(path):
    # A zombie may retain its PID but cannot hold the lock.
    with path.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.temp = Path(directory.name).resolve()

    def assert_fields(self, record, **expected):
        """Check selected receipt fields while retaining strict boolean checks."""
        for key, value in expected.items():
            with self.subTest(field=key):
                if value is None or type(value) is bool:
                    self.assertIs(record[key], value)
                else:
                    self.assertEqual(record[key], value)

    def _init_git_repo(self, repo):
        _init_git_repo(repo, self.env)

    def _read_json(self, path):
        return json.loads(path.read_text(encoding="utf-8"))


class CodexTestCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.corpus = self.temp / "corpus"
        self.corpus.mkdir()
        self.out = self.temp / "output"
        self.stub = self.temp / "codex"
        self.stub.write_text(dedent("""\
            #!/usr/bin/env python3
            import json
            import os
            import runpy
            import sys
            from pathlib import Path

            argv = sys.argv
            last_message = Path(argv[argv.index("-o") + 1])
            out_dir = last_message.parents[2] if last_message.parent.parent.name == "attempts" else last_message.parent
            (out_dir / "codex-argv.json").write_text(
                json.dumps(argv), encoding="utf-8"
            )
            if keys := os.environ.get("TEST_CODEX_ENV_KEYS"):
                (out_dir / "codex-env.json").write_text(
                    json.dumps({key: os.environ[key] for key in keys.split() if key in os.environ}),
                    encoding="utf-8",
                )
            if action := os.environ.get("TEST_CODEX_ACTION"):
                runpy.run_path(action, init_globals={
                    "target": Path(argv[argv.index("-C") + 1]),
                    "artifacts": out_dir,
                })
            payload = {"summary": "Stub response"}
            if "--output-schema" in argv:
                schema_path = Path(argv[argv.index("--output-schema") + 1])
                schema = json.loads(schema_path.read_text(encoding="utf-8"))
                samples = {"string": "Stub response", "array": []}
                payload = {
                    key: field["enum"][0] if "enum" in field else samples[field["type"]]
                    for key, field in schema["properties"].items()
                }
            message = os.environ.get("TEST_CODEX_LAST_MESSAGE", json.dumps(payload))
            if out_dir.name == os.environ.get("TEST_CODEX_BAD_TASK"):
                message = "{broken"
            last_message.write_text(message, encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": "test-thread"}))
            for event in json.loads(os.environ.get("TEST_CODEX_EVENTS", "[]")):
                print(event if isinstance(event, str) else json.dumps(event))
            print(json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": int(os.environ.get("TEST_CODEX_INPUT_TOKENS", "1")),
                "cached_input_tokens": int(os.environ.get("TEST_CODEX_CACHED_INPUT_TOKENS", "0")),
                "output_tokens": 1,
            }}))
            if stderr := os.environ.get("TEST_CODEX_STDERR"):
                print(stderr, file=sys.stderr)
            sys.exit(int(os.environ.get("TEST_CODEX_EXIT", "0")))
            """), encoding="utf-8")
        self.stub.chmod(0o755)
        self.env = _test_env(self.temp)

    def _stub_action(self, source):
        action = self.temp / "codex_action.py"
        action.write_text(dedent(source), encoding="utf-8")
        self.env["TEST_CODEX_ACTION"] = str(action)

    def _separate_pgid_sleeper(self, *, root_exits=False):
        table = self.temp / "process-table.txt"
        self.addCleanup(self._kill_fixture_grandchild, table)
        try:
            subprocess.run(
                ["ps", "-Ao", "pid=,ppid=,pgid=,stat=,lstart="], env=self.env, capture_output=True,
                timeout=2, check=True,
            )
        except PermissionError:
            # Managed sandboxes can block ps. Keep the targets live and fixture its output.
            ps = self.temp / "ps"
            ps.write_text(
                "#!/bin/sh\n"
                '[ "$*" = "-Ao pid=,ppid=,pgid=,stat=,lstart=" ] || exit 1\n'
                f'exec /bin/cat {shlex.quote(str(table))} 2>/dev/null\n',
                encoding="utf-8",
            )
            ps.chmod(0o755)
        child_code = dedent("""\
            import signal
            import sys
            from pathlib import Path

            def stop(*_):
                print("detached child stopped", flush=True)
                sys.exit(0)

            signal.signal(signal.SIGTERM, stop)
            Path(sys.argv[1]).touch()
            signal.pause()
            """)
        return table, dedent(f"""\
            import os
            import signal
            import subprocess
            import sys
            import time
            from pathlib import Path

            table = Path({str(table)!r})
            ready = table.with_suffix(".ready")
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", {child_code!r}, str(ready)],
                start_new_session=True, stdout=None if {root_exits!r} else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            def reap_child(*_):
                child.wait()
                sys.exit(0)

            # Reap the grandchild after the supervisor signals it, even if PID 1 reaps slowly.
            signal.signal(signal.SIGTERM, reap_child)
            while not ready.exists():
                assert child.poll() is None
                time.sleep(0.01)
            pending = table.with_suffix(".tmp")
            lstart = "Mon Nov 23 19:43:28 2026"
            pending.write_text(
                f"{{os.getpid()}} {{os.getppid()}} {{os.getpgrp()}} S {{lstart}}\\n"
                f"{{child.pid}} {{os.getpid()}} {{os.getpgid(child.pid)}} S {{lstart}}\\n"
            )
            pending.replace(table)
            print("detached child ready", flush=True)
            time.sleep({1 if root_exits else 30})
            """)

    def _kill_fixture_grandchild(self, table):
        if table.exists():
            pid = int(table.read_text(encoding="utf-8").splitlines()[1].split()[0])
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def _assert_separate_pgid_child_reclaimed(self, table):
        root, grandchild = [list(map(int, row.split(None, 3)[:3]))
                            for row in table.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(grandchild[1], root[0])
        self.assertNotEqual(grandchild[2], root[2])
        with self.assertRaises(ProcessLookupError):
            os.kill(grandchild[0], 0)
        table.unlink()

    def _wrapper_command(self, script, *args):
        return ["bash", str(SCRIPTS / script), *map(str, args), "--out-dir", str(self.out)]

    def _run_wrapper(self, script, *args, exit_code=0, error=None, **kwargs):
        command = self._wrapper_command(script, *args)
        result = subprocess.run(command, cwd=self.temp, env=self.env, capture_output=True,
                                encoding="utf-8", timeout=30, **kwargs)
        self._assert_cli_result(result, exit_code, error)
        return result

    def _manifest(self, entries):
        (self.corpus / "spec.md").write_text("Inspect the corpus.\n", encoding="utf-8")
        path = self.corpus / "manifest.json"
        path.write_text(json.dumps({"tasks": [{"spec": "spec.md", **entry} for entry in entries]}), encoding="utf-8")
        return path

    def _image(self):
        image = self.corpus / "figure with spaces.png"
        image.write_bytes(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        ))
        alias = self.corpus / "image.png"
        alias.symlink_to(image.name)
        return alias

    def _consult(self, *options, **kwargs):
        return self._run_wrapper(
            "run_codex.sh", "consult", "--dir", self.corpus, "--prompt", "Inspect the corpus.",
            *options, **kwargs,
        )

    def _assert_exec_argv(self, out, *, target=None, schema=None, search=False, image=None):
        argv = self._read_json(out / "codex-argv.json")
        self.assertEqual(Path(argv[0]), self.stub)
        if search:
            self.assertEqual(argv[1:3], ["--search", "exec"])
        else:
            self.assertEqual(argv[1], "exec")
        self.assertEqual(argv.count("--search"), int(search))
        configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
        self.assertEqual(configs.count('web_search="disabled"'), int(not search), argv)
        self.assertEqual(configs.count("features.apps=false"), int(not search), argv)
        for flag, expected in (
            ("-s", "read-only"),
            ("-C", target or self.corpus),
            ("--output-schema", schema),
            ("-i", image),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(argv.count(flag), int(expected is not None), argv)
                if expected is not None:
                    index = argv.index(flag)
                    self.assertEqual(argv[index + 1:index + 2], [str(expected)], argv)
        self.assertEqual(argv.count("--skip-git-repo-check"), int(target is None), argv)

    def _custom_schema(self):
        path = self.corpus / "custom_schema.json"
        path.write_text(json.dumps({
            "type": "object",
            "additionalProperties": False,
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        }), encoding="utf-8")
        return path

    def _install_git_shim(self, source, *, match):
        real_git = shutil.which("git", path=self.env["PATH"])
        self.assertIsNotNone(real_git)
        self.env["TEST_CODEX_REAL_GIT"] = real_git
        interceptor = self.temp / "intercept_git.py"
        interceptor.write_text(dedent('''\
            import os
            import sys
            from pathlib import Path

            args = sys.argv[1:]
            real_git = os.environ["TEST_CODEX_REAL_GIT"]
            ''') + dedent(source) + "\nos.execv(real_git, [real_git, *args])\n", encoding="utf-8")
        shim = self.temp / "git"
        shim.write_text(dedent(f'''\
            #!/bin/sh
            case "$*" in
                {match}) exec {shlex.quote(sys.executable)} -B {shlex.quote(str(interceptor))} "$@" ;;
                *) exec "$TEST_CODEX_REAL_GIT" "$@" ;;
            esac
            '''), encoding="utf-8")
        shim.chmod(0o755)

    def _install_worker_shim(self, source):
        scripts = self.temp / "scripts"
        scripts.mkdir()
        parallel = shutil.copy2(SCRIPTS / "run_codex_parallel.sh", scripts)
        (scripts / "codex_orch").symlink_to(SCRIPTS / "codex_orch", target_is_directory=True)
        worker = scripts / "run_codex.sh"
        worker.write_text("#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
                          + dedent(source), encoding="utf-8")
        worker.chmod(0o755)
        return parallel

    def _consult_in_process(self, *options, **kwargs):
        return self._run_single("consult", "--dir", self.corpus, "--prompt", "Inspect the corpus.",
                                *options, **kwargs)

    def _run_single(self, *args, exit_code=0, error=None, git_results=None, runs_dir=None, real_git=False,
                    supervise=None):
        argv = [*map(str, args), "--out-dir", str(self.out)]
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, self.env, clear=True))
            stack.enter_context(mock.patch.object(single_runner, "RUNS_DIR", runs_dir or self.temp / "runs"))
            if not real_git:
                stack.enter_context(mock.patch.object(single_runner, "git", side_effect=git_results,
                                                     return_value=subprocess.CompletedProcess([], 1)))
            run = stack.enter_context(mock.patch.object(supervisor, "run_supervised",
                                                        side_effect=supervise or self._supervisor_fixture))
            result = run_cli(single_runner.main, argv)
        self._assert_cli_result(result, exit_code, error)
        if error is not None:
            run.assert_not_called()
        return result

    def _run_parallel_preflight(self, *args, error, real_git=False):
        argv = ["parallel", str(SCRIPTS / "run_codex.sh"), *map(str, args), "--out-dir", str(self.out)]
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, self.env, clear=True))
            stack.enter_context(mock.patch.object(sys, "argv", argv))
            if not real_git:
                stack.enter_context(mock.patch.object(parallel_runner, "repo_for", return_value=None))
            workers = stack.enter_context(mock.patch.object(parallel_runner, "run_workers"))
            result = run_cli(lambda _: parallel_runner.main(), argv)
        self._assert_cli_result(result, 2, error)
        workers.assert_not_called()

    def _assert_cli_result(self, result, exit_code, error):
        diagnostics = f"{result.args!r}\nstdout: {result.stdout}\nstderr: {result.stderr}"
        self.assertEqual(result.returncode, exit_code, diagnostics)
        if error is not None:
            self.assertIn(error, result.stderr, diagnostics)
            self.assertFalse(self.out.exists(), diagnostics)

    def _supervisor_fixture(self, argv, *, events_path, stderr_path, timeout_s, stall_timeout_s, **_):
        """Supply child output at the supervisor boundary while executing the real runner."""
        self.assertEqual(Path(argv[0]), self.stub)
        with mock.patch.object(sys, "argv", argv):
            child = run_cli(lambda _: runpy.run_path(str(self.stub), run_name="__main__"), argv)
        events_text, stderr, code = child.stdout, child.stderr, child.returncode
        events_path.write_text(events_text, encoding="utf-8")
        stderr_path.write_text(stderr, encoding="utf-8")
        paused = code != 0 and supervisor.classify_quota_error(events_text, stderr)
        metadata = {
            "codex_exit_code": code, "duration_s": 0, "timed_out": False,
            "stall_timed_out": False, "cancelled": False, "signal": None,
            "paused_quota": paused,
            "timeout_s": timeout_s, "stall_timeout_s": stall_timeout_s,
        }
        if code:
            metadata["failure_category"] = "quota_exceeded" if paused else "nonzero_exit"
        return metadata


class CodexGitTestCase(CodexTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._template_repo, cls.base_oid = _shared_git_template()

    def setUp(self):
        super().setUp()
        self.repo = self.temp / "repo"
        shutil.copytree(self._template_repo, self.repo, symlinks=True)

    def _git(self, repo, *args):
        result = _run_git(repo, *args, env=self.env)
        self.assertEqual(result.returncode, 0, f"{result.args!r}\n{result.stderr.decode(errors='replace')}")
        return result.stdout

    def _run_batch(self, entries, *options, script="run_codex_parallel.sh", **kwargs):
        self._run_wrapper(
            script, "--dir", self.repo, "--manifest", self._manifest(entries), *options, **kwargs,
        )
        if self.out.is_dir():
            summary = self._read_json(self.out / "parallel-summary.json")
            self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
            return summary

    def _commit_fixture(self):
        self._git(self.repo, "add", "-A")
        self._git(self.repo, "commit", "--quiet", "-m", "Commit verification fixture")
        self.base_oid = self._git(self.repo, "rev-parse", "HEAD").decode().strip()

    def _implement(self, *options, real_child=True, **kwargs):
        summary_path = self.out / "summary.json"
        brief = () if "--spec" in options else ("--prompt", "Fix app.py.")
        try:
            args = ("implement", "--dir", self.repo, *brief, *options)
            if real_child:
                self._run_wrapper("run_codex.sh", *args, **kwargs)
            else:
                self._run_single(*args, real_git=True, **kwargs)
        finally:
            if summary_path.is_file():
                summary = self._read_json(summary_path)
                if worker := summary.get("worktree_dir"):
                    path = Path(worker)
                    if path.is_dir():
                        self.addCleanup(self._remove_worker, path)
        return self._read_json(summary_path) if summary_path.is_file() else None

    def _remove_worker(self, path):
        self._git(self.repo, "worktree", "remove", "--force", path)
        path.parent.rmdir()

    def _assert_proof(self, record, argv, exit_code):
        self.assertEqual(record["base_oid"], self.base_oid)
        self.assertEqual(record["argv"], argv)
        self.assertEqual(record["exit_code"], exit_code)
        self.assertIs(record["ok"], exit_code == 0)
        self.assertTrue(record["candidate_tree_oid"])
        self.assertEqual(record["candidate_tree_oid"], record["reconstructed_tree_oid"])
