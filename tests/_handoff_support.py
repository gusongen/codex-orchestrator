"""Shared fixtures for the handoff CLI, transcripts, and ConversationService."""

import errno
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "codex-orchestrator" / "scripts"
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))
try:
    from codex_orch import context_telemetry as telemetry
    from codex_orch import handoff
    from codex_orch.context_hook import evaluate_context_hook
finally:
    sys.path.remove(str(SCRIPTS))

SERVICE = "/product.v1.ConversationService/"
MODEL = "claude-opus-5-5-high"
MOCK_CSRF = "fixture-secret-for-conversation-rpc"
SECTION_NAMES = (
    "Goal & Constraints", "Immediate Next Atomic Action", "Progress",
    "Decisions", "Verification", "Active Working Set", "Artifacts", "Pending Decisions",
)


def planner(tokens, *, index=1, model=MODEL, cache=0, output=0, calls=None):
    row = {
        "type": "PLANNER_RESPONSE", "stepIndex": index, "model": model,
        "usage": {"inputTokens": tokens, "cacheReadTokens": cache, "outputTokens": output},
    }
    if calls is not None:
        row["tool_calls"] = calls
    return row


def tool_call(name, **args):
    return {"name": name, "args": args}


def tool_result(status, *, index=None, **fields):
    row = {"type": "GENERIC", "source": "MODEL", "status": status, **fields}
    if index is not None:
        row["step_index"] = index
    return row


def checkpoint(index):
    return {"type": "CHECKPOINT", "stepIndex": index}


def subagent_bootstrap():
    return {
        "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "step_index": 0,
        "content": "[Message] timestamp=2026-01-01T00:00:00Z sender=123e4567-e89b-12d3-a456-426614174000",
    }


class ServiceHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers, body))
        status, result = self.server.dispatch(self.path, body)
        data = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if status == 302:
            self.send_header("Location", result["location"])
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.server.calls.append((self.path, self.headers, {}))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_args):
        pass


class ConversationServer(ThreadingHTTPServer):
    def __init__(self, dispatch):
        super().__init__(("127.0.0.1", 0), ServiceHandler, bind_and_activate=False)
        self.dispatch = dispatch
        self.calls = []
        self.uses_socketpair = False

    def open(self, test):
        test.addCleanup(self.server_close)
        try:
            self.server_bind()
            self.server_activate()
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES):
                raise
            # Restricted runners can still run the HTTP client and server over a socket pair.
            self.uses_socketpair = True
            self.server_address = ("127.0.0.1", 43123)
            original_connect = http.client.HTTPConnection.connect

            def connect(connection):
                if (connection.host, connection.port) != self.server_address:
                    return original_connect(connection)
                client, server = socket.socketpair()
                client.settimeout(connection.timeout)
                connection.sock = client
                self.process_request(server, self.server_address)

            patch = mock.patch.object(http.client.HTTPConnection, "connect", connect)
            patch.start()
            test.addCleanup(patch.stop)
        else:
            thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            test.addCleanup(thread.join, 2)
            test.addCleanup(self.shutdown)
        return "http://%s:%d" % self.server_address


class HandoffFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="codex-handoff-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cid = "test" + uuid.uuid4().hex
        self.chain = "chain-" + self.cid
        self.pointer = Path("/tmp/codex-orchestrator/handoffs") / self.chain / "latest.json"
        self.addCleanup(shutil.rmtree, self.pointer.parent, ignore_errors=True)
        self.app = self.root / "app"
        self.transcript = self.app / "brain" / self.cid / "transcript.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.packet = self.root / "draft.md"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.environ = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("ANTIGRAVITY_", "CODEX_HANDOFF_"))
            and key not in ("CODEX_ORCH_PROFILES_FILE", "CODEX_NOISE_NUDGE", "CODEX_ORCH_PLUGIN_DATA")
        }
        self.environ.update({
            "PLUGIN_DATA": str(self.root / "codex-orchestrator"),
            "ANTIGRAVITY_APP_DATA_DIR": str(self.app),
            "ANTIGRAVITY_CONVERSATION_ID": self.cid,
            "ANTIGRAVITY_CSRF_TOKEN": MOCK_CSRF,
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        })

    def write_transcript(self, *rows):
        self.transcript.write_text(
            "".join(row + "\n" if isinstance(row, str) else json.dumps(row) + "\n" for row in rows),
            encoding="utf-8",
        )

    def packet_text(self, *, omit=None, **replacements):
        return "# Session Handoff Packet\n\n" + "\n\n".join(
            f"## {n}. {name}\n\n" + replacements.get(
                f"section{n}", f"Record the verified implementation state and deterministic evidence for section {n}."
            )
            for n, name in enumerate(SECTION_NAMES, 1) if n != omit
        )

    def invoke(self, command, *args, exit_code=0, shim=False, extra_env=None):
        environ = {**self.environ, **(extra_env or {})}
        argv = [command, *map(str, args)]
        if shim:
            stdout, stderr = self.run_cli(["bash", str(SCRIPTS / "handoff.sh"), *argv], exit_code, environ)
        else:
            with mock.patch.dict(os.environ, environ, clear=True), \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                code = handoff.main(argv)
            stdout, stderr = out.getvalue(), err.getvalue()
            self.assertNotIn(MOCK_CSRF, stdout + stderr)
            self.assertEqual(code, exit_code, stdout + stderr)
        result = json.loads(stdout)
        self.assertEqual(result["exit_code"], exit_code)
        return result

    def run_cli(self, argv, exit_code=0, environ=None, stdin=None):
        result = subprocess.run(
            argv, capture_output=True, input=stdin, text=True, encoding="utf-8",
            env=self.environ if environ is None else environ, cwd=self.root, timeout=10,
        )
        self.assertNotIn(MOCK_CSRF, result.stdout + result.stderr)
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        return result.stdout, result.stderr

    def write_packet(self, content):
        self.packet.write_text(content, encoding="utf-8")
        return self.packet

    def create(self, *args, **kwargs):
        return self.invoke("create", "--packet", self.write_packet(self.packet_text()), *args, **kwargs)

    def git(self, *args, input_data=None):
        result = subprocess.run(
            ["git", "-C", str(self.workspace), *args], input=input_data,
            capture_output=True, text=True, encoding="utf-8", env=self.environ, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip("\n")

    def init_git(self):
        self.git("init", "-q")
        file = self.workspace / "tracked.txt"
        file.write_text("baseline\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Test Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "baseline")
        return file

    def read_telemetry(self, **kwargs):
        return telemetry.read_transcript_telemetry(self.transcript, **kwargs)

    def validate_packet(self, content, *, workspaces=(), environ=None):
        env = self.environ if environ is None else environ
        return handoff.validate_handoff_packet(self.write_packet(content), workspaces=workspaces, environ=env)

    @staticmethod
    def read_json(path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    @property
    def state_dir(self):
        return Path(self.environ["PLUGIN_DATA"]) / "handoff_state"

    def assert_fields(self, data, **expected):
        self.assertEqual({name: data[name] for name in expected}, expected)

    def state_path(self, cid=None):
        return telemetry.state_file_path(self.cid if cid is None else cid, environ=self.environ)

    def state(self, cid=None):
        return telemetry.load_conversation_state(self.cid if cid is None else cid, environ=self.environ)

    def save_state(self, **values):
        telemetry.save_conversation_state(self.cid, values, environ=self.environ)

    def start_service(self, dispatch):
        server = ConversationServer(dispatch)
        self.environ["ANTIGRAVITY_LS_ADDRESS"] = server.open(self)
        self.service_uses_socketpair = server.uses_socketpair
        # Requests would hit an unusable proxy if either RPC client honored proxy settings.
        self.environ.update(http_proxy="http://127.0.0.1:1", no_proxy="")
        return server.calls

    def start_conversation_stub(self, status=200, *, tags=None, root=None, body=None):
        if body is None:
            metadata = {}
            if tags is not None:
                metadata["tags"] = tags
            if root is not None:
                metadata["rootConversationId"] = root
            conversation = {"id": self.cid, "metadata": metadata}
            body = {"conversation": conversation} if tags is not None else conversation
        return self.start_service(lambda _path, _body: (status, body))

    def assert_rpc_methods(self, calls, *names):
        self.assertEqual([path for path, _, _ in calls], [SERVICE + name for name in names])

    def assert_rpc_headers(self, calls):
        self.assertTrue(calls)
        for path, headers, _ in calls:
            with self.subTest(path=path):
                self.assertEqual(headers.get("Content-Type"), "application/json")
                self.assertEqual(headers.get("Connect-Protocol-Version"), "1")
                self.assertEqual(headers.get("x-antigravity-csrf-token"), MOCK_CSRF)

    def hook(self, event="PreInvocation", **fields):
        payload = {
            "hookEventName": event, "conversationId": self.cid,
            "transcriptPath": str(self.transcript), "modelName": MODEL,
        }
        if event == "PreInvocation":
            payload.update(lastUserInput="继续当前任务")
        else:
            payload.update(terminationReason="NO_TOOL_CALL", fullyIdle=True, continuationActive=False)
        payload.update(fields)
        with mock.patch.dict(os.environ, self.environ, clear=True):
            return evaluate_context_hook(payload, environ=self.environ)

    def native_hook(self, stdin):
        argv = [sys.executable, "-B", str(SCRIPTS / "hook_context_guard.py")]
        stdout, stderr = self.run_cli(argv, stdin=stdin)
        self.assertEqual(stderr, "")
        return stdout

    def source(self, *, metadata=None, annotations=None, **legacy_fields):
        return {
            "id": self.cid, "state": {"summary": "fixture summary", "runState": "idle"},
            "metadata": {
                "createTime": "2026-01-01T00:00:00Z", "projectId": "project-nested",
                "environmentId": "environment-nested", "rootConversationId": self.cid,
                "parentConversationId": "", "tags": [f"chain:{self.chain}", "hop:1"], **(metadata or {}),
            },
            "annotations": {
                "title": "研究任务", "tags": ["existing"], "archived": False, "conversationGroupId": "group-1",
                **(annotations or {}),
            },
            **legacy_fields,
        }

    def service(self, source=None, *, reject_model=None):
        conversations = {self.cid: self.source() if source is None else source}

        def dispatch(path, payload):
            if path == SERVICE + "GetConversation":
                return 200, conversations[payload["conversationId"]]
            if path == SERVICE + "CreateConversation":
                if payload["model"] == reject_model:
                    return 400, {"message": "unsupported model"}
                cid = f"successor-{len(conversations)}"
                conversations[cid] = {
                    "id": cid,
                    "metadata": {
                        "rootConversationId": cid, "tags": payload["tags"],
                        **{key: payload[key] for key in ("projectId", "environmentId") if key in payload},
                    },
                    "annotations": {"title": payload["title"], "tags": ["existing"]},
                }
                return 200, {"conversation": conversations[cid]}
            if path == SERVICE + "UpdateConversation":
                conversations[payload["conversationId"]]["annotations"].update(payload["annotations"])
                return 200, {}
            return 404, {"message": "unexpected RPC"}

        return self.start_service(dispatch)

    def dispatch_summary(self, run_id, *, terminal=False, updated_at=12):
        run_dir = self.root / run_id
        run_dir.mkdir()
        (run_dir / "summary.json").write_text(json.dumps({
            "run_id": run_id, "controller_pid": os.getpid(), "terminal": terminal, "updated_at": updated_at,
            "task_counts": {"completed" if terminal else "running": 1},
            "host_gpu_summary": {"worker": {"state": "ready", "free_gpu_ids": [1], "leased_gpu_ids": [0],
                                            "draining_for": f"job-{MOCK_CSRF}", "credentials": MOCK_CSRF}},
            "tasks": {"job": {"command": f"Authorization: Bearer {MOCK_CSRF}"}},
        }))
        return run_dir

    def write_controller_metadata(self, run_dir, **metadata):
        (run_dir / "controller.meta.json").write_text(json.dumps(metadata), encoding="utf-8")

    @staticmethod
    def forbid_subprocesses():
        return mock.patch.object(handoff.subprocess, "run", side_effect=AssertionError("Unexpected subprocess"))
