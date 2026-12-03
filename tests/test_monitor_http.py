"""Exercise the monitor at its HTTP boundary with only the Python standard library."""

import http.client
import json
import os
import re
import select
import signal
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

if __package__:
    from ._support import ROOT, TempDirTestCase
    from .test_live_events import item, line
else:
    from _support import ROOT, TempDirTestCase
    from test_live_events import item, line

from sidecars.codex_monitor import server as monitor


SIDECAR = ROOT / "sidecars" / "codex_monitor"
TOKEN = "test-sidecar-token"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'")

# Run the shipped script with a small DOM model and forward fetches to the real HTTP handler.
NODE_MONITOR = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const script = fs.readFileSync(process.argv[1], "utf8");
const markup = fs.readFileSync(process.argv[2], "utf8");
const renderer = fs.readFileSync(process.argv[4], "utf8");
const settle = () => new Promise((resolve) => setImmediate(resolve));
let buffered = Buffer.alloc(0);
function bridge(message) {
  fs.writeSync(1, JSON.stringify(message) + "\n");
  const chunk = Buffer.alloc(8192);
  let newline;
  while ((newline = buffered.indexOf(10)) === -1) {
    const count = fs.readSync(0, chunk, 0, chunk.length, null);
    if (!count) throw new Error("HTTP bridge closed");
    buffered = Buffer.concat([buffered, chunk.subarray(0, count)]);
  }
  const line = buffered.subarray(0, newline).toString();
  buffered = buffered.subarray(newline + 1);
  return JSON.parse(line);
}

class Element {
  children = [];
  dataset = {};
  attributes = {};
  listeners = {};
  hidden = false;
  disabled = false;
  renders = 0;
  text = "";
  className = "";
  value = "";
  scrollTop = 0;
  scrollHeight = 0;
  clientHeight = 0;
  classList = {
    contains: (name) => this.className.split(/\s+/).includes(name),
    toggle: (name, enabled) => {
      const classes = new Set(this.className.split(/\s+/).filter(Boolean));
      if (enabled) classes.add(name);
      else classes.delete(name);
      this.className = [...classes].join(" ");
    },
  };
  constructor(tag) { this.tag = tag; }
  get open() { return Boolean(this.expanded); }
  set open(value) {
    if (this.open === Boolean(value)) return;
    this.expanded = Boolean(value);
    queueMicrotask(() => this.dispatch("toggle"));
  }
  focus() { this.ownerDocument.activeElement = this; }
  set textContent(value) { this.text = String(value); this.replaceChildren(); }
  get textContent() { return this.text + this.children.map((node) => node.textContent).join(""); }
  get childElementCount() { return this.children.length; }
  get parentNode() { return this.parent ?? null; }
  addEventListener(event, listener) { this.listeners[event] = listener; }
  dispatch(type) {
    return this.listeners[type]?.({ type, target: this, stopPropagation() {}, preventDefault() {} });
  }
  click() { if (!this.disabled) return this.dispatch("click"); }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name === "class") this.className = String(value);
    if (name.startsWith("data-")) {
      const key = name.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
      this.dataset[key] = String(value);
    }
  }
  contains(node) { return this === node || this.children.some((child) => child.contains(node)); }
  querySelectorAll(tag) {
    return this.children.flatMap((node) => [...(node.tag === tag ? [node] : []), ...node.querySelectorAll(tag)]);
  }
  insert(index, nodes) {
    for (const node of nodes.flatMap((node) => node.tag === "#fragment" ? [...node.children] : [node])) {
      node.remove();
      this.children.splice(index++, 0, node);
      node.parent = this;
    }
  }
  append(...nodes) { this.insert(this.children.length, nodes); }
  insertBefore(node, reference) {
    node.remove();
    this.insert(reference ? this.children.indexOf(reference) : this.children.length, [node]);
  }
  prepend(...nodes) { this.insert(0, nodes); }
  replaceChildren(...nodes) {
    this.renders++;
    for (const node of this.children) node.parent = null;
    this.children = [];
    this.append(...nodes);
  }
  remove() {
    if (!this.parent) return;
    if (this.contains(this.ownerDocument.activeElement)) this.ownerDocument.activeElement = this.ownerDocument.body;
    this.parent.children.splice(this.parent.children.indexOf(this), 1);
    this.parent = null;
  }
}

function boot(href, state, beforeFetch = async () => {}, computedBackground, localStorage) {
  const ids = new Map();
  const themeVariables = new Map();
  const documentListeners = {};
  const document = {
    getElementById: (id) => ids.get(id),
    styleSheets: [{
      href: new URL("/static/style.css", href).href,
      cssRules: [{ selectorText: "html:root", style: { setProperty: (key, value) => themeVariables.set(key, value) } }],
    }],
    createElement(tag) { return Object.assign(new Element(tag), { ownerDocument: this }); },
    createElementNS(namespace, tag) { return Object.assign(this.createElement(tag), { namespace }); },
    createTextNode(text) { return Object.assign(this.createElement("#text"), { text }); },
    createDocumentFragment() { return this.createElement("#fragment"); },
    addEventListener(type, listener) { documentListeners[type] = listener; },
    dispatch(type, event) { return documentListeners[type]?.(event); },
  };
  const tree = [document.createDocumentFragment()];
  const voidTags = new Set(["input", "link", "meta"]);
  for (const token of markup.match(/<[^>]+>|[^<]+/g)) {
    const current = tree[tree.length - 1];
    if (token.startsWith("</")) tree.pop();
    else if (token.startsWith("<!")) continue;
    else if (token.startsWith("<")) {
      const [, tag, attributes] = /^<(\w+)([^>]*)>$/.exec(token);
      const node = document.createElement(tag);
      for (const [, name, value] of attributes.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) {
        node.setAttribute(name, value ?? "");
        if (name === "id") ids.set(value, node);
        if (name === "hidden") node.hidden = true;
        if (name === "open") node.expanded = true;
      }
      current.append(node);
      if (!voidTags.has(tag)) tree.push(node);
    } else if (token.trim()) current.append(document.createTextNode(token.trim()));
  }
  document.documentElement = tree[0].querySelectorAll("html")[0];
  document.body = tree[0].querySelectorAll("body")[0];
  const history = {
    state,
    replaceState(value, _, path) {
      this.state = value;
      window.location.href = new URL(path, window.location.href).href;
    },
  };
  const listeners = {};
  const window = {
    location: { href }, parent: {},
    addEventListener(type, listener) { listeners[type] = listener; },
    dispatch(type, event) { return listeners[type]?.(event); },
  };
  const requests = [];
  const timeouts = new Map();
  let nextTimeout = 0;
  const context = vm.createContext({
    window, document, history, localStorage, URL, URLSearchParams, AbortController,
    setTimeout(callback, delay) {
      const id = ++nextTimeout;
      timeouts.set(id, { callback, delay });
      return id;
    },
    setInterval() {},
    clearTimeout(id) { timeouts.delete(id); },
    async fetch(path, { headers, signal, method = "GET", body: requestBody }) {
      await beforeFetch(path, signal);
      const { status, headers: responseHeaders, body } = bridge({ path, headers, method, body: requestBody });
      requests.push({ path, headers, status, method, body: requestBody });
      return { status, ok: status >= 200 && status < 300,
        headers: { get: (name) => responseHeaders[name] }, json: async () => JSON.parse(body) };
    },
  });
  if (computedBackground) {
    context.getComputedStyle = (element) => {
      assert.equal(element, document.documentElement);
      return { backgroundColor: computedBackground(themeVariables, element.dataset) };
    };
  }
  vm.runInContext(renderer, context, { filename: "render.js" });
  vm.runInContext(script, context, { filename: "app.js" });
  function runTimeout(delay) {
    const match = [...timeouts].find(([, timer]) => timer.delay === delay);
    assert.ok(match, "Expected a timer for " + delay + " ms");
    const [id, timer] = match;
    timeouts.delete(id);
    return timer.callback();
  }
  return { ids, history, window, document, requests, themeVariables, runTimeout, poll: vm.runInContext("poll", context) };
}
function monitorUrl() {
  return "http://monitor/?conversationId=cid&token=" + encodeURIComponent(process.argv[3]);
}
function button(page, id, key, value) {
  const match = page.ids.get(id).querySelectorAll("button").find((node) => node.dataset[key] === value);
  assert.ok(match, id + " / " + key + " / " + value);
  return match;
}
function run(test) {
  test().catch((error) => { process.stderr.write(error.stack + "\n"); process.exitCode = 1; });
}
"""


def launch_env(**values):
    clean = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    for key in ("ANTIGRAVITY_SIDECAR_WEB_PORT", "ANTIGRAVITY_SIDECAR_UI_TOKEN"):
        clean.pop(key, None)
    return dict(clean, **values)


def unused_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


SOCKETPAIR_STARTUP = r"""
import runpy
import socket
import sys
from http.server import HTTPServer
from unittest.mock import patch

with socket.socket(fileno=int(sys.argv[2])) as control:
    def receive_request(_server):
        _, descriptors, _, _ = socket.recv_fds(control, 1, 1)
        return socket.socket(fileno=descriptors[0]), ("127.0.0.1", 0)

    with patch.object(HTTPServer, "server_bind"), patch.object(HTTPServer, "server_activate"), \
            patch.object(HTTPServer, "fileno", control.fileno), \
            patch.object(HTTPServer, "get_request", receive_request):
        runpy.run_path(sys.argv[1], run_name="__main__")
"""


class SocketpairSubprocess:
    def __init__(self, control):
        self.control = control

    def process_request(self, accepted, _address):
        with accepted:
            socket.send_fds(self.control, [b"r"], [accepted.fileno()])


def request(port, path, *, method="GET", token=TOKEN, headers=None, body=None, socketpair_server=None):
    headers = dict(headers or {})
    if token is not None:
        headers["X-Sidecar-Token"] = token
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        if socketpair_server is not None:
            connection.sock, accepted = socket.socketpair()
            connection.sock.settimeout(4)
            socketpair_server.process_request(accepted, ("127.0.0.1", 0))
        try:
            connection.request(method, path, body=body, headers=headers)
        except BrokenPipeError:
            if body is None:
                raise
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


class MonitorHTTPTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = self.temp / "plugin_data" / "live_runs" / "v1"
        self.registry.mkdir(mode=0o700, parents=True)
        self.socketpair_server = None
        self.gpu_cluster = self.temp / "clusters.json"
        self.gpu_launcher = mock.Mock()
        options = dict(token=TOKEN, cluster_path=self.gpu_cluster, probe_launcher=self.gpu_launcher)
        try:
            server = monitor.create_server(self.registry, **options)
        except PermissionError:
            # Sandboxes can deny TCP binding but allow the real HTTP handler over a socket pair.
            with mock.patch.object(monitor.MonitorServer, "server_bind"), mock.patch.object(
                    monitor.MonitorServer, "server_activate"):
                server = monitor.create_server(self.registry, **options)
            self.socketpair_server = server
        self.server = server
        self.addCleanup(server.server_close)
        if self.socketpair_server is None:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(server.shutdown)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.port = server.server_address[1]

    def write_gpu_cluster(self):
        self.gpu_cluster.write_text(json.dumps({"version": "1", "hosts": {
            "compute": {"ssh_target": "auto", "work_root": "/compute", "tags": ["a100"]},
            "batch": {"backend": "batch_cli", "work_root": "/batch", "monitor_probe": "manual"},
        }}))

    def test_gpu_inventory_authentication_privacy_and_etag(self):
        with mock.patch.object(monitor.gpu_inventory, "configured_hosts", side_effect=AssertionError), \
                mock.patch.object(monitor.dispatch_view, "read_object", side_effect=AssertionError):
            self.json("/api/gpu", token=None, status=401)
        self.write_gpu_cluster()
        directory = self.registry.parents[1]
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError):
            empty, headers = self.json("/api/gpu")
            self.assertEqual([row["host_id"] for row in empty["hosts"]], ["batch", "compute"])
            self.assertEqual(empty["summary"]["unprobed_hosts"], 2)
            self.assertIsNone(empty["summary"]["total_gpus"])
            self.assertEqual(empty["hosts"][1]["hardware_label"], "A100")
            self.get("/api/gpu", status=304, headers={"If-None-Match": headers["ETag"]})
            run = self.temp / "unrelated-project"
            run.mkdir()
            (directory / "dispatch_runs.json").write_text(json.dumps({"runs": {
                "private-run": {"run_dir": str(run), "workspace_root": str(run)},
            }}))
            summary = {"controller_alive": True, "host_gpu_summary": {"compute": {
                "ok": True, "probed_at": 100, "last_attempt_at": 100,
                "warning": f"password=hidden {TOKEN} cat {run}/private.log",
                "free_gpu_ids": [1], "gpus": [{"index": 0}, {"index": 1}],
            }}, "active_tasks": [{"id": "private-task", "host": "compute", "state": "running",
                                  "external_job_id": "private-job", "last_log_line": "private-log"}]}
            (run / "summary.json").write_text(json.dumps(summary))
            (directory / "dispatch_leases.json").write_text(json.dumps({"hosts": {
                "compute": {str(run): {"gpu_ids": [0], "external_job_ids": ["private-job"]}},
            }}))
            payload, headers = self.json("/api/gpu")
            self.assertEqual([row["host_id"] for row in payload["hosts"]], ["batch", "compute"])
            compute = payload["hosts"][1]
            self.assertEqual((compute["source"], compute["total_gpus"], compute["free_gpus"],
                              compute["leased_gpus"]), ("live_dispatch", 2, 1, 1))
            for hidden in (str(run), "private-task", "private-job", "private-log", "hidden", TOKEN, "cat "):
                self.assertNotIn(hidden, json.dumps(payload))
            summary["active_tasks"][0]["last_log_line"] = "new private output"
            (run / "summary.json").write_text(json.dumps(summary))
            self.get("/api/gpu", status=304, headers={"If-None-Match": headers["ETag"]})
        self.gpu_launcher.assert_not_called()

    def test_gpu_probe_validates_before_launch_and_coalesces_requests(self):
        self.write_gpu_cluster()
        path = "/api/gpu/probe"
        with mock.patch.object(monitor.gpu_inventory, "configured_hosts", side_effect=AssertionError):
            self.json(path, method="POST", token=None, body=b'{"hosts":["compute"]}', status=401)
        for body, error in (
            (b'{"hosts":["missing"]}', "invalid_host"),
            (b'{"reason":"other"}', "invalid_reason"),
            (b'{"command":"echo"}', "invalid_body"),
            (b'{broken', "invalid_body"),
            (b'x' * 16385, "invalid_body"),
        ):
            self.assertEqual(self.json(path, method="POST", body=body, status=400)[0], {"error": error})
        self.gpu_launcher.assert_not_called()
        self.assertFalse(self.json(path, method="POST", body=b'{"hosts":[]}', status=202)[0]["started"])
        done = threading.Event()
        self.gpu_launcher.return_value.poll.side_effect = lambda: 0 if done.is_set() else None
        body = b'{"hosts":["compute"],"reason":"auto"}'
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(
                    lambda _: self.json(path, method="POST", body=body, status=202)[0], range(4)))
            self.assertEqual(sum(result["started"] for result in results), 1)
            self.assertTrue(all(result["accepted"] and result["in_flight"] for result in results))
            self.assertTrue(self.json("/api/gpu")[0]["probe_in_flight"])
            self.gpu_launcher.assert_called_once()
            command, = self.gpu_launcher.call_args.args
            self.assertEqual(command[:4], [sys.executable, "-I", "-B", "-c"])
            self.assertEqual(command[-5:], ["--reason", "auto", "--cluster", str(self.gpu_cluster), "--host=compute"])
            self.assertEqual(self.gpu_launcher.call_args.kwargs, dict(
                start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        finally:
            done.set()
            thread = self.server._probe_thread
            if thread is not None:
                thread.join(2)
        self.assertFalse(self.json("/api/gpu")[0]["probe_in_flight"])

    def test_gpu_probe_runs_isolated_worker_and_publishes_capacity(self):
        adapter = "import json; print(json.dumps({'ok': True, 'cluster_capacity': {'total_gpus': 16}}))"
        self.gpu_cluster.write_text(json.dumps({"version": "1", "hosts": {"batch": {
            "backend": "batch_cli", "work_root": "/batch",
            "backend_config": {"adapter_argv": [sys.executable, "-I", "-B", "-c", adapter]},
        }}}))
        self.gpu_launcher.side_effect = subprocess.Popen
        response, _ = self.json("/api/gpu/probe", method="POST", status=202)
        self.assertTrue(response["started"])
        thread = self.server._probe_thread
        if thread is not None:
            thread.join(4)
        payload, _ = self.json("/api/gpu")
        self.assertFalse(payload["probe_in_flight"])
        host, = payload["hosts"]
        self.assertEqual((host["source"], host["total_gpus"], host["reachable"]), ("probe_cache", 16, True))

    def test_probe_timeout_and_shutdown_kill_the_worker_process_group(self):
        worker = (
            "import signal, subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', "
            "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print(\"ready\", flush=True); time.sleep(60)']); time.sleep(60)"
        )
        for stop in ("timeout", "shutdown"):
            with self.subTest(stop=stop), mock.patch.object(monitor, "_PROBE_TIMEOUT_S", 1.5):
                with mock.patch.object(monitor.MonitorServer, "server_bind"), mock.patch.object(
                        monitor.MonitorServer, "server_activate"):
                    server = monitor.create_server(self.registry, token=TOKEN)
                proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", worker], stdout=subprocess.PIPE,
                                        start_new_session=True)
                try:
                    readable, _, _ = select.select([proc.stdout], [], [], 3)
                    self.assertTrue(readable)
                    self.assertEqual(proc.stdout.readline(), b"ready\n")
                    server._probe_launcher = mock.Mock(return_value=proc)
                    with mock.patch.object(os, "killpg", wraps=os.killpg) as killpg:
                        self.assertEqual(server.trigger_gpu_probe(host_ids=None, reason="manual"), (True, True))
                        reaper = server._probe_thread
                        if stop == "shutdown":
                            server.shutdown_probe()
                        reaper.join(4)
                        self.assertFalse(reaper.is_alive())
                        self.assertEqual(killpg.call_args_list, [
                            mock.call(proc.pid, signal.SIGTERM), mock.call(proc.pid, signal.SIGKILL),
                        ])
                    self.assertFalse(server.is_probe_running())
                    self.assertEqual(proc.returncode, -signal.SIGTERM)
                    readable, _, _ = select.select([proc.stdout], [], [], 2)
                    self.assertTrue(readable)
                    self.assertEqual(proc.stdout.read(), b"")
                finally:
                    server.server_close()
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                    proc.stdout.close()

    def test_dispatch_excludes_explicitly_dead_nonterminal_controller(self):
        directory = self.registry.parents[1]
        records = {}
        for name, summary in {
            "stale": {"controller_alive": False, "terminal": False},
            "terminal": {"controller_alive": False, "terminal": True},
            "legacy": {"terminal": False},
        }.items():
            run = self.temp / name
            run.mkdir()
            (run / "summary.json").write_text(json.dumps(summary))
            records[name] = {"run_dir": str(run), "run_id": name}
        (directory / "dispatch_runs.json").write_text(json.dumps({"runs": records}))
        payload, _ = self.json("/api/dispatch", query={"scope": "all"})
        self.assertEqual(set(payload), {"runs", "leases", "active_count"})
        self.assertEqual(payload["active_count"], 1)
        self.assertEqual({row["run_id"]: row["stale_controller"] for row in payload["runs"]},
                         {"stale": True, "terminal": False, "legacy": False})

    def test_dispatch_authentication_scope_etag_and_redaction(self):
        directory = self.registry.parents[1]
        workspace = self.temp / "project"
        runs = {}
        for name, conversation, owner, terminal in (
            ("workspace-match", "previous-conversation", workspace / "experiments", False),
            ("conversation-match", "current-conversation", self.temp / "elsewhere", False),
            ("foreign", "previous-conversation", self.temp / "project-other", True),
        ):
            run_dir = self.temp / name
            run_dir.mkdir()
            runs[str(run_dir)] = {
                "run_id": name, "run_dir": str(run_dir), "conversation_id": conversation,
                "workspace_root": str(owner), "terminal": terminal, "updated_at": 100,
            }
        run_dir = self.temp / "workspace-match"
        summary = {
            "queue_name": "daily",
            "host_gpu_summary": {"batch": {"ok": True, "cluster_capacity": {"free_pods": 3},
                                          "error": "password=host-secret"}},
            "active_tasks": [{"id": "train", "host": "batch", "state": "queued", "nodes": 2, "gpus": 4,
                              "external_job_id": "job-1",
                              "last_log_line": "Authorization: Bearer private-token " + TOKEN,
                              "command": "bare-secret"}],
        }
        summary_path = run_dir / "summary.json"
        summary_path.write_text(json.dumps(summary))
        (directory / "dispatch_runs.json").write_text(json.dumps({"runs": runs}))
        (directory / "dispatch_leases.json").write_text(json.dumps({"hosts": {"batch": {
            str(run_dir): {"gpu_ids": [0], "external_job_ids": ["job-1"]},
            str(self.temp / "foreign"): {"gpu_ids": [1], "external_job_ids": ["hidden-job"]},
        }}}))

        with mock.patch.object(monitor.dispatch_view, "read_object", side_effect=AssertionError):
            self.assertEqual(self.json("/api/dispatch", token=None, status=401)[0], {"error": "unauthorized"})
            self.assertEqual(self.json("/api/dispatch", query={"scope": "invalid"}, status=400)[0],
                             {"error": "invalid_scope"})
        query = {"conversationId": "current-conversation", "workspaceUri": workspace.as_uri()}
        payload, headers = self.json("/api/dispatch", query=query)
        self.assertEqual(payload["active_count"], 2)
        self.assertEqual({run["run_id"] for run in payload["runs"]}, {"workspace-match", "conversation-match"})
        self.assertEqual(set(payload["leases"]["hosts"]["batch"]), {str(run_dir)})
        for secret in ("private-token", "host-secret", "bare-secret", "hidden-job", TOKEN):
            self.assertNotIn(secret, json.dumps(payload))
        run = next(run for run in payload["runs"] if run["run_id"] == "workspace-match")
        self.assertEqual(run["hosts"]["batch"]["free_pods"], 3)
        self.assertEqual(run["active_tasks"][0]["external_job_id"], "job-1")
        conditional = {"If-None-Match": headers["ETag"]}
        self.assertEqual(self.get("/api/dispatch", query=query, headers=conditional, status=304)[1], b"")
        self.get("/api/dispatch", query=query, headers=conditional, token="wrong", status=401)
        summary["active_tasks"][0]["last_log_line"] = "updated"
        summary_path.write_text(json.dumps(summary))
        self.get("/api/dispatch", query=query, headers=conditional)
        all_runs, _ = self.json("/api/dispatch", query={"scope": "all", "token": TOKEN}, token=None)
        self.assertEqual(len(all_runs["runs"]), 3)
        self.assertEqual(self.json("/api/dispatch")[0]["runs"], [])

    def test_dispatch_tolerates_missing_and_malformed_files(self):
        empty = {"runs": [], "leases": {"hosts": {}}, "active_count": 0}
        directory = self.registry.parents[1]
        for malformed in (None, "{", '{"runs": []}', '{"runs": {"broken": 1}}'):
            with self.subTest(malformed=malformed):
                if malformed is not None:
                    (directory / "dispatch_runs.json").write_text(malformed)
                    (directory / "dispatch_leases.json").write_text(malformed)
                self.assertEqual(self.json("/api/dispatch", query={"scope": "all"})[0], empty)
        (directory / "dispatch_runs.json").write_text(json.dumps({"runs": {"run": {
            "run_id": "run", "run_dir": str(self.temp), "terminal": False,
            "task_counts": {"running": 1}, "updated_at": float("nan"),
        }}}))
        (self.temp / "summary.json").write_text("{corrupt")
        payload, _ = self.json("/api/dispatch", query={"scope": "all"})
        self.assertEqual(payload["runs"][0]["task_counts"], {"running": 1})
        self.assertEqual(payload["runs"][0]["updated_at"], 0)
        self.assertEqual(payload["active_count"], 1)

    def test_shipped_dispatch_panel_renders_text_and_reuses_etag(self):
        directory = self.registry.parents[1]
        self.gpu_cluster.write_text(json.dumps({"version": "1", "hosts": {
            "compute": {"ssh_target": "compute", "work_root": "/compute",
                        "tags": ["a100"], "monitor_probe": "manual"},
            "batch": {"backend": "batch_cli", "work_root": "/batch",
                      "accelerator": "ppu", "monitor_probe": "manual"},
            "full": {"ssh_target": "full", "work_root": "/full", "monitor_probe": "manual"},
            "down": {"ssh_target": "down", "work_root": "/down", "monitor_probe": "auto"},
            "off": {"ssh_target": "off", "work_root": "/off", "monitor_probe": "off"},
        }}))
        run_dir = self.temp / "dispatch"
        run_dir.mkdir()
        other_dir = self.temp / "other-dispatch"
        other_dir.mkdir()
        (directory / "dispatch_runs.json").write_text(json.dumps({"runs": {
            "training": {"run_id": "training", "run_dir": str(run_dir), "conversation_id": "cid"},
            "other": {"run_id": "other", "run_dir": str(other_dir), "conversation_id": "separate"},
        }}))
        (other_dir / "summary.json").write_text(json.dumps({"queue_name": "other queue", "controller_alive": False}))
        now = time.time()
        summary = {
            "queue_name": "daily", "updated_at": now, "controller_alive": True, "task_counts": {"running": 1},
            "host_gpu_summary": {
                "batch": {"backend": "batch_cli", "ok": True, "probed_at": now, "cluster_capacity": {
                    "total_gpus": 64, "free_gpus": 50, "free_pods": 6, "pod_gpu": 8,
                    "node_gpu_histogram": {"2": 1, "8": 6},
                }},
                "compute": {"ok": True, "probed_at": now, "disk_free_gb": 401.6, "leased_gpu_ids": [0],
                            "free_gpu_ids": [1, 2], "gpus": [{"index": 0}, {"index": 1}, {"index": 2},
                                                            {"index": 3, "external_busy": True}]},
                "full": {"ok": True, "probed_at": now, "total_gpus": 8, "free_gpus": 0},
                "down": {"ok": False, "last_attempt_at": now, "error": "Host unavailable"},
            },
            "active_tasks": [{"id": "train", "state": "running", "host": "batch", "nodes": 2, "gpus": 8,
                              "external_job_id": "remote-1", "last_log_line": "<img src=x onerror=alert(1)>"}],
            "recent_failures": [{"id": "prior", "host": "batch", "failure_reason": "quota exhausted"}],
        }

        def write_summary():
            (run_dir / "summary.json").write_text(json.dumps(summary))

        def finish_run():
            summary["terminal"] = True
            summary["host_gpu_summary"]["compute"]["free_gpu_ids"] = []
            write_summary()

        def resume_run():
            summary["terminal"] = False
            summary["host_gpu_summary"]["compute"]["free_gpu_ids"] = [1, 2]
            write_summary()

        def expire_probe():
            summary["host_gpu_summary"]["down"]["last_attempt_at"] = now - 3600
            write_summary()

        done = threading.Event()
        self.gpu_launcher.return_value.poll.side_effect = lambda: 0 if done.is_set() else None

        def finish_probe():
            done.set()
            thread = self.server._probe_thread
            if thread is not None:
                thread.join(2)

        self.addCleanup(finish_probe)
        write_summary()
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const { ids, document, requests } = page;
  const gpu = ids.get("gpu-content");
  const dispatch = ids.get("dispatch-content");
  const dispatchPanel = ids.get("dispatch-panel");
  const nodes = (root, tag, className) => root.querySelectorAll(tag).filter((node) => node.classList.contains(className));
  const hosts = (root) => nodes(root, "details", "gpu-host");
  const hostIds = (rows) => rows.map((node) => node.dataset.hostId);
  const requestHistory = (path) => requests.filter((entry) => entry.path.split("?")[0] === path);
  const gpuPanel = ids.get("gpu-panel");
  assert.equal(gpuPanel.open, false);
  assert.equal(dispatchPanel.open, false);
  assert.equal(ids.get("dispatch-count").textContent, "1");
  assert.equal(ids.get("gpu-summary").title, "已探测 4/5 节点 · 可达 3");
  assert.match(ids.get("gpu-summary").textContent, /PPU 50\/64.*GPU 2\/12/);
  assert.equal(ids.get("gpu-age").textContent, "刚刚");
  gpuPanel.open = true;
  dispatchPanel.open = true;
  assert.deepEqual(hostIds(hosts(gpu)), ["batch", "compute", "down", "full", "off"]);
  const [batch, compute] = hosts(gpu);
  const [hostChevron] = nodes(nodes(batch, "span", "gpu-host-top")[0], "span", "chevron");
  assert.equal(hostChevron.attributes["aria-hidden"], "true");
  assert.equal(nodes(batch, "span", "gpu-sub")[0].textContent, "6 整Pod · 2 碎片 · 已租 16");
  assert.equal(nodes(batch, "div", "gpu-chip-grid")[0].textContent, "8卡×6机2卡×1机");
  assert.equal(nodes(compute, "span", "gpu-ratio")[0].textContent, "2/4");
  assert.match(compute.textContent, /磁盘 402 GB/);
  const drawer = nodes(gpu, "details", "gpu-collapsed")[0];
  assert.equal(drawer.children[0].textContent, "其余 3 个节点 · 1 满载 · 1 不可达 · 1 未探测");
  assert.equal(drawer.children[0].children[0].dataset.tone, "bad");
  assert.equal(hosts(drawer).length, 3);
  assert.equal(nodes(hosts(drawer)[2], "button", "gpu-host-probe").length, 0);
  const bar = nodes(compute, "svg", "gpu-bar")[0];
  assert.equal(bar.namespace, "http://www.w3.org/2000/svg");
  assert.equal(bar.attributes.viewBox, "0 0 4 1");
  assert.deepEqual(bar.querySelectorAll("rect").map((segment) =>
    [segment.className, segment.attributes.x, segment.attributes.width]), [
    ["gpu-bar-track", "0", "4"], ["gpu-bar-leased", "0", "1"],
    ["gpu-bar-busy", "1", "1"], ["gpu-bar-free", "2", "2"],
  ]);
  for (const node of [bar, ...bar.querySelectorAll("rect")]) assert.equal(node.attributes.style, undefined);
  const neutral = nodes(hosts(drawer)[2], "svg", "gpu-bar")[0];
  assert.equal(neutral.attributes.viewBox, "0 0 1 1");
  assert.equal(neutral.querySelectorAll("rect").length, 1);

  assert.match(dispatch.textContent, /dailytrainingrunning 1trainrunningbatch · 2×8 GPUsremote-1/);
  assert.match(dispatch.textContent, /<img src=x onerror=alert\(1\)>/);
  assert.match(dispatch.textContent, /近期失败 1priorbatch · quota exhausted/);
  assert.equal(dispatch.querySelectorAll("img").length, 0);
  assert.deepEqual(dispatch.querySelectorAll("strong").map((node) => node.textContent), ["daily", "train", "prior"]);
  assert.equal(dispatch.querySelectorAll("code")[0].className, "dispatch-job");
  assert.equal(nodes(dispatch, "span", "pill")[0].dataset.tone, "live");

  drawer.open = true;
  compute.open = true;
  const hostProbe = nodes(compute, "button", "gpu-host-probe")[0];
  hostProbe.focus();
  const dispatchRenderCount = dispatch.renders;
  const computeRenderCount = compute.children[0].renders;
  await page.poll();
  await settle();
  for (const path of ["/api/gpu", "/api/dispatch"]) {
    const [first, cached] = requestHistory(path);
    assert.equal(first.status, 200);
    assert.equal(first.headers["X-Sidecar-Token"], process.argv[3]);
    assert.equal(cached.status, 304);
    assert.ok(cached.headers["If-None-Match"]);
  }
  assert.equal(compute.children[0].renders, computeRenderCount);
  assert.equal(dispatch.renders, dispatchRenderCount);
  assert.equal(document.activeElement, hostProbe);

  bridge({ action: "finish" });
  await page.poll();
  await settle();
  for (const path of ["/api/gpu", "/api/dispatch"]) assert.equal(requestHistory(path).at(-1).status, 200);
  assert.equal(dispatchPanel.open, true);
  assert.equal(ids.get("dispatch-count").textContent, "0");
  assert.equal(nodes(gpu, "details", "gpu-collapsed")[0], drawer);
  assert.equal(drawer.open, true);
  assert.equal(hosts(drawer)[1], compute);
  assert.equal(compute.open, true);
  assert.equal(document.activeElement, hostProbe);
  assert.equal(drawer.children[0].textContent, "其余 4 个节点 · 2 满载 · 1 不可达 · 1 未探测");
  assert.equal(hosts(drawer).length, 4);

  button(page, "scopes", "scope", "all").click();
  assert.equal(nodes(gpu, "details", "gpu-collapsed")[0], drawer);
  await settle();
  assert.equal(requestHistory("/api/gpu").at(-1).path, "/api/gpu");
  assert.equal(requestHistory("/api/gpu").at(-1).status, 304);
  assert.match(requestHistory("/api/dispatch").at(-1).path, /scope=all/);
  assert.match(dispatch.textContent, /other queue控制器失联 · 待核实/);
  assert.equal(dispatchPanel.open, true);
  assert.equal(ids.get("dispatch-count").textContent, "0");

  dispatchPanel.open = false;
  await settle();
  bridge({ action: "resume" });
  await page.poll();
  await settle();
  assert.equal(ids.get("dispatch-count").textContent, "1");
  assert.equal(dispatchPanel.open, false);
  assert.equal(hosts(gpu)[1], compute);
  assert.equal(compute.open, true);

  ids.get("refresh").click();
  await settle();
  assert.equal(requestHistory("/api/gpu").at(-1).status, 200);
  assert.equal(requestHistory("/api/gpu").at(-1).headers["If-None-Match"], undefined);
  assert.equal(hosts(gpu)[1], compute);
  const probe = ids.get("gpu-probe-btn");
  assert.equal(probe.querySelectorAll("svg").length, 1);
  probe.click();
  await settle();
  const [post] = requestHistory("/api/gpu/probe");
  assert.equal(post.method, "POST");
  assert.equal(post.headers["X-Sidecar-Token"], process.argv[3]);
  assert.equal(post.headers["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(post.body), { reason: "manual" });
  assert.equal(post.status, 202);
  assert.equal(probe.classList.contains("spinning"), true);
  assert.equal(ids.get("gpu-panel").open, true);
  const pollsBeforeFollowup = requestHistory("/api/gpu").length;
  await page.runTimeout(1500);
  assert.equal(requestHistory("/api/gpu").length, pollsBeforeFollowup + 1);
  assert.equal(probe.classList.contains("spinning"), true);
  bridge({ action: "finishProbe" });
  await page.runTimeout(2500);
  assert.equal(requestHistory("/api/gpu").length, pollsBeforeFollowup + 2);
  assert.equal(probe.classList.contains("spinning"), false);
  hostProbe.click();
  await settle();
  assert.deepEqual(JSON.parse(requestHistory("/api/gpu/probe").at(-1).body), { hosts: ["compute"], reason: "manual" });
  bridge({ action: "finishProbe" });
  await page.runTimeout(1500);

  bridge({ action: "expireProbe" });
  document.hidden = true;
  await page.poll();
  await settle();
  assert.equal(requestHistory("/api/gpu/probe").length, 2);
  document.hidden = false;
  gpuPanel.open = false;
  await page.poll();
  await settle();
  assert.equal(requestHistory("/api/gpu/probe").length, 2);
  gpuPanel.open = true;
  await page.poll();
  await settle();
  assert.equal(requestHistory("/api/gpu").at(-1).status, 304);
  assert.deepEqual(JSON.parse(requestHistory("/api/gpu/probe")[2].body), { reason: "auto" });
  bridge({ action: "finishProbe" });
  await page.runTimeout(1500);
  await page.poll();
  await settle();
  assert.equal(requestHistory("/api/gpu/probe").length, 3);
});
""", actions={"finish": finish_run, "resume": resume_run, "finishProbe": finish_probe, "expireProbe": expire_probe})

    def add_run(self, number=1, *, conversation="cid", workspace="project", phase="running"):
        run_id = f"{number:032x}"
        directory = self.temp / f"attempt-{number}"
        directory.mkdir(mode=0o700)
        identity = directory.stat()
        index = {"v": 1, "run_id": run_id, "attempt_dir": str(directory),
                 "attempt_dev": str(identity.st_dev), "attempt_ino": str(identity.st_ino)}
        (self.registry / f"{run_id}.json").write_text(json.dumps(index), encoding="utf-8")
        live = {"v": 1, "run_id": run_id, "attempt_num": 1, "revision": 1, "phase": phase,
                "started_at": (datetime(2025, 1, 1) + timedelta(days=number - 1)).isoformat() + ".000Z",
                "mode": "implement",
                "context": {"conversation_id": conversation, "group_id": "dag", "task_key": str(number)},
                "workspace_dir": str(self.temp / workspace), "max_cmds": 10}
        (directory / "live.json").write_text(json.dumps(live), encoding="utf-8")
        return run_id, directory

    def assert_security_headers(self, headers):
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("access-control-allow-origin", {name.lower() for name in headers})

    def get(self, path, *, status=200, query=(), **kwargs):
        if query:
            path += "?" + urlencode(query, doseq=True)
        code, headers, body = request(self.port, path, socketpair_server=self.socketpair_server, **kwargs)
        self.assert_security_headers(headers)
        if status is None:
            return code, headers, body
        self.assertEqual(code, status, path)
        return headers, body

    def run_node_monitor(self, scenario, actions=None):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable")
        actions = actions or {}
        command = [node, "-e", NODE_MONITOR + scenario, str(SIDECAR / "static/app.js"),
                   str(SIDECAR / "static/index.html"), TOKEN, str(SIDECAR / "static/render.js")]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, bufsize=0) as child:
            try:
                deadline = time.monotonic() + 20
                while True:
                    remaining = max(0, deadline - time.monotonic())
                    self.assertTrue(select.select([child.stdout], [], [], remaining)[0], "Node monitor timed out")
                    line = child.stdout.readline()
                    if not line:
                        break
                    message = json.loads(line)
                    if "action" in message:
                        actions[message["action"]]()
                        response = None
                    else:
                        headers = message["headers"]
                        token = headers.pop("X-Sidecar-Token", None)
                        status, headers, body = self.get(message["path"], status=None, token=token, headers=headers,
                                                         method=message["method"], body=message.get("body"))
                        response = {"status": status, "headers": headers, "body": body.decode()}
                    child.stdin.write(json.dumps(response).encode() + b"\n")
                _, stderr = child.communicate(timeout=2)
                self.assertEqual(child.returncode, 0, stderr.decode())
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()

    def json(self, path, **kwargs):
        headers, body = self.get(path, **kwargs)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        return json.loads(body), headers

    def events(self, run_id, *, query=None, **kwargs):
        return self.json(f"/api/runs/{run_id}/events", query={"scope": "all"} if query is None else query,
                         **kwargs)[0]

    def test_authentication_precedes_registry_reads_and_conditional_requests(self):
        run_id, _ = self.add_run()
        _, tags = self.json("/api/runs", query={"scope": "all"})
        headers = {"If-None-Match": tags["ETag"]}
        with mock.patch.object(monitor.live_state, "list_runs") as list_runs, mock.patch.object(
                monitor.live_state, "resolve_run_for_read") as resolve:
            for path in ("/api/runs", f"/api/runs/{run_id}/events", f"/api/runs/{run_id}/artifacts"):
                for token in (None, "wrong", ""):
                    with self.subTest(path=path, token=token):
                        error, received = self.json(path, query={"scope": "all"}, token=token,
                                                    status=401, headers=headers)
                        self.assertEqual(error, {"error": "unauthorized"})
                        self.assertNotIn("ETag", received)
                self.assertEqual(self.json(path, query={"token": "wrong"}, token=None, status=401)[0],
                                 {"error": "unauthorized"})
            list_runs.assert_not_called()
            resolve.assert_not_called()
        fallback, _ = self.json("/api/runs", query={"scope": "all", "token": TOKEN}, token=None)
        self.assertEqual([run["run_id"] for run in fallback["runs"]], [run_id])
        self.json("/api/runs", query={"token": TOKEN}, token="wrong", status=401)

    def test_read_only_methods_and_exact_routes(self):
        self.json("/_sidecar/send-message", method="POST", status=404)
        for method in ("PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "BREW"):
            with self.subTest(method=method):
                error, headers = self.json("/_sidecar/send-message", method=method, status=405)
                self.assertEqual(error, {"error": "method_not_allowed"})
                self.assertEqual(headers["Allow"], "GET")
        headers, body = self.get("/static/app.js", method="HEAD", status=405)
        self.assertEqual(headers["Allow"], "GET")
        self.assertEqual(body, b"")
        for path in ("/_sidecar/send-message", "/_sidecar/new-conversation", "/unknown", "//api/runs",
                     "/static/../server.py", "/static/%2e%2e/server.py", "/api/runs/../events",
                     "/api/runs/%2e%2e/events", "/api/runs/..%2fserver.py/events", "/api/runs/%2e/artifacts",
                     "/api/runs/a%2fb/artifacts", "/api/runs/a/artifacts/extra"):
            with self.subTest(path=path):
                error, _ = self.json(path, token=None, status=404)
                self.assertEqual(error, {"error": "not_found"})

    def test_static_assets_csp_and_dom_sinks(self):
        for route, filename, mime in (
            ("/", "index.html", "text/html; charset=utf-8"),
            ("/static/render.js", "render.js", "application/javascript; charset=utf-8"),
            ("/static/app.js", "app.js", "application/javascript; charset=utf-8"),
            ("/static/style.css", "style.css", "text/css; charset=utf-8"),
        ):
            with self.subTest(route=route):
                headers, body = self.get(route, token=None, query={"token": TOKEN})
                self.assertEqual(headers["Content-Type"], mime)
                self.assertEqual(body, (SIDECAR / "static" / filename).read_bytes())
                self.assertNotIn(TOKEN.encode(), body)
                if route == "/":
                    self.assertEqual(headers["Content-Security-Policy"], CSP)
                    self.assertNotRegex(body, rb"(?i)<style\b|\s(?:style|on\w+)\s*=")
                    self.assertEqual(re.findall(rb"<script\b[^>]*>.*?</script>", body, re.I | re.S), [
                        b'<script src="/static/render.js" defer></script>',
                        b'<script src="/static/app.js" defer></script>',
                    ])
                elif filename.endswith(".js"):
                    self.assertNotRegex(body, rb"\b(?:innerHTML|outerHTML|insertAdjacentHTML|eval)\b")
                    self.assertNotRegex(body, rb"\bdocument\s*\.\s*write\b|\bnew\s+Function\b")
                    self.assertNotRegex(body, rb"\bdocumentElement\.style\b|\bsetAttribute\(\s*['\"](?:style|on\w+)['\"]")
                    self.assertNotRegex(body, rb"\bcssText\b")

    def test_stylesheet_namespaces_monitor_tokens_and_maps_host_theme(self):
        _, body = self.get("/static/style.css", token=None)
        css = body.decode()
        declarations = set(re.findall(r"(--[\w-]+)\s*:", css))
        self.assertTrue(declarations)
        self.assertEqual({name for name in declarations if not name.startswith("--cm-")}, set())

        host_mappings = {
            "--cm-canvas": "--background", "--cm-surface": "--card",
            "--cm-fg": "--foreground", "--cm-muted": "--muted-foreground",
            "--cm-accent": "--primary", "--cm-border": "--border",
            "--cm-font": "--font-family", "--cm-mono": "--editor-font-family",
            "--cm-bad": "--error",
        }
        for monitor_token, host_token in host_mappings.items():
            with self.subTest(token=monitor_token):
                self.assertRegex(css, rf"{monitor_token}:\s*var\({host_token}\s*,")

        references = set(re.findall(r"var\(\s*(--[\w-]+)", css))
        external = set(host_mappings.values()) | {
            "--vscode-editor-background", "--vscode-sideBar-background", "--vscode-foreground",
            "--vscode-descriptionForeground", "--vscode-focusBorder",
        }
        self.assertEqual(references - declarations - external, set())
        for theme in ("light", "dark"):
            self.assertRegex(css, rf':root\[data-theme="{theme}"\]\s*\{{\s*color-scheme:\s*{theme};')
        self.assertRegex(css, r"--cm-live:\s*light-dark\(#5e6ad2,\s*#7170ff\);")
        self.assertRegex(css, r':root\[data-theme="light"\]\s*\{[^}]*--cm-live:\s*#5e6ad2;')
        self.assertRegex(css, r':root\[data-theme="dark"\]\s*\{[^}]*--cm-live:\s*#7170ff;')
        solid_tokens = (
            "canvas sidebar surface surface-raised surface-well fg muted accent border border-subtle "
            "border-strong live live-text good good-text warm warm-text bad bad-text"
        ).split()
        for palette, scheme, hexes, shadow_tint, warm_tint in (
            ("atelier", "light", "#f7f5f0 #efece6 #fcfbf8 #f3efe8 #f1ede6 #23211e #7a7267 #a6633c "
             "#ddd7cc #e6e0d6 #c9c0b2 #a6633c #8c4d29 #2d6a4f #23533d #a6633c #8f5318 #a83b3b #8e2e2e",
             "#23211e", "#b8732a"),
            ("dawn", "light", "#faf4ed #f2e9e1 #fffaf3 #f4ede8 #f3ebe3 #575279 #9893a5 #d7827e "
             "#dfdad9 #eae3dc #cecacd #d7827e #b4637a #286983 #286983 #ea9d34 #a86b14 #b4637a #9e4f66",
             "#575279", "#ea9d34"),
            ("champagne", "dark", "#121110 #161513 #1b1917 #23201d #141311 #efece6 #91897f #d4b483 "
             "#2b2723 #24211d #3b352f #d4b483 #e2c89c #7fb098 #a8cfbc #dfb977 #ebd1a0 #c96f72 #df9a9c",
             "#000", "#dfb977"),
            ("rosepine", "dark", "#191724 #1d1b2b #1f1d2e #26233a #161420 #e0def4 #908caa #ebbcba "
             "#34304a #2b2740 #484364 #ebbcba #f2cdcb #9ccfd8 #bce0e6 #f6c177 #f8d49e #eb6f92 #f299b2",
             "#0b0a12", "#f6c177"),
        ):
            with self.subTest(palette=palette):
                selector = re.escape(f':root[data-palette="{palette}"]')
                rule = re.search(rf"{selector},\s*{selector}\[data-theme\]\s*\{{([^}}]*)\}}", css)
                self.assertIsNotNone(rule)
                self.assertGreater(rule.start(), css.index(':root[data-theme="dark"]'))
                self.assertRegex(rule[1], rf"color-scheme:\s*{scheme};")
                tokens = dict(re.findall(r"--cm-([\w-]+):\s*([^;]+);", rule[1]))
                values = hexes.split()
                self.assertEqual(len(values), len(solid_tokens))
                solid = dict(zip(solid_tokens, values))
                self.assertEqual({name: value for name, value in tokens.items() if value.startswith("#")}, solid)
                self.assertEqual(re.findall(r"#[0-9a-f]+", tokens["shadow-sm"]), [shadow_tint])
                self.assertEqual(re.findall(r"#[0-9a-f]+", tokens["shadow-float"]), [shadow_tint] * 2)
                self.assertEqual(re.findall(r"#[0-9a-f]+", tokens["hover"]), [solid["fg"]])
                for tone, tint in (("live", solid["live"]), ("good", solid["good"]),
                                   ("warm", warm_tint), ("bad", solid["bad"])):
                    for suffix in ("bg", "border"):
                        token = f"{tone}-{suffix}"
                        self.assertEqual(re.findall(r"#[0-9a-f]+", tokens[token]), [tint], token)
        self.assertNotIn('[data-palette="warm"]', css)
        self.assertNotRegex(css, r"(?i)#(?:2563eb|60a5fa)\b")

    def test_palette_menu_selects_and_restores_all_palettes(self):
        self.run_node_monitor(r"""
run(async () => {
  const key = "codexMonitor.palette";
  const stored = new Map();
  const localStorage = { getItem: (key) => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value) };
  const labels = {
    linear: "Linear 精密", atelier: "Atelier 暖羊皮纸", dawn: "Rosé Pine 拂晓",
    champagne: "香槟黑曜石", rosepine: "Rosé Pine 暮色",
  };
  const assertPalette = (page, palette) => {
    const toggle = page.ids.get("palette-toggle");
    assert.equal(page.document.documentElement.dataset.palette, palette);
    assert.equal(toggle.dataset.palette, palette);
    assert.equal(toggle.attributes["aria-label"], "配色主题：" + labels[palette]);
    assert.equal(toggle.attributes.title, "配色主题：" + labels[palette]);
    const options = page.ids.get("palette-menu").querySelectorAll("button");
    assert.deepEqual(options.map((option) => option.dataset.palette), Object.keys(labels));
    for (const option of options) {
      const id = option.dataset.palette;
      assert.equal(option.attributes.role, "menuitemradio");
      assert.equal(option.attributes["aria-checked"], String(id === palette));
      assert.equal(option.children[0].dataset.swatch, id);
      assert.equal(option.children[1].textContent, labels[id]);
    }
  };
  const assertMenu = (page, open) => {
    assert.equal(page.ids.get("palette-menu").hidden, !open);
    assert.equal(page.ids.get("palette-toggle").attributes["aria-expanded"], String(open));
  };
  const bootWithStorage = () => boot(monitorUrl(), undefined, undefined, undefined, localStorage);
  const page = bootWithStorage();
  const toggle = page.ids.get("palette-toggle");
  const menu = page.ids.get("palette-menu");
  const picker = toggle.parentNode;
  assert.equal(picker.className, "palette-picker");
  assert.deepEqual(picker.parentNode.children, [page.ids.get("scopes"), picker, page.ids.get("refresh")]);
  assert.equal(menu.parentNode, picker);
  assert.equal(menu.attributes.role, "menu");
  assert.equal(toggle.attributes["aria-haspopup"], "menu");
  assert.equal(toggle.attributes["aria-controls"], "palette-menu");
  assertPalette(page, "linear");
  assertMenu(page, false);

  for (const palette of ["atelier", "dawn", "champagne", "rosepine", "linear"]) {
    toggle.click();
    assertMenu(page, true);
    const option = button(page, "palette-menu", "palette", palette);
    option.focus();
    option.click();
    assertPalette(page, palette);
    assert.equal(stored.get(key), palette);
    assertMenu(page, false);
    assert.equal(page.document.activeElement, toggle);
  }

  toggle.click();
  page.document.dispatch("click", { target: menu });
  assertMenu(page, true);
  page.document.dispatch("click", { target: page.ids.get("refresh") });
  assertMenu(page, false);

  toggle.click();
  button(page, "palette-menu", "palette", "linear").focus();
  let escapeConsumed = false;
  page.document.dispatch("keydown", { key: "Escape", preventDefault() { escapeConsumed = true; } });
  assertMenu(page, false);
  assert.equal(escapeConsumed, true);
  assert.equal(page.document.activeElement, toggle);
  toggle.click();
  toggle.click();
  assertMenu(page, false);

  for (const [preference, expected] of [["champagne", "champagne"], ["warm", "atelier"], ["toString", "linear"]]) {
    stored.set(key, preference);
    const reloaded = bootWithStorage();
    assertPalette(reloaded, expected);
    assertMenu(reloaded, false);
    if (preference === "warm") assert.equal(stored.get(key), "atelier");
  }
  await settle();
});
""")

    def test_antigravity_theme_switches_scheme_from_computed_background(self):
        self.run_node_monitor(r"""
run(async () => {
  const backgrounds = new Map([
    [undefined, "rgba(19, 21, 26, 1)"],
    ["#f7f7f8", "color(srgb 0.968627 0.968627 0.972549)"],
    ["#181a1f", "rgb(24, 26, 31)"],
    ["transparent", "rgba(255, 255, 255, 0)"],
  ]);
  const page = boot(
    monitorUrl(), undefined, undefined, (variables, dataset) => {
      assert.equal(dataset.palette, "linear");
      return backgrounds.get(variables.get("--background"));
    },
  );
  const { window, document, ids, themeVariables } = page;
  const root = document.documentElement;
  const changeTheme = (cssVariables) => {
    window.dispatch("message", {
      source: window.parent,
      data: { type: "theme-change", payload: { cssVariables } },
    });
    assert.deepEqual(Object.fromEntries(themeVariables), cssVariables);
  };
  const light = {
    "--background": "#f7f7f8", "--card": "#ffffff", "--foreground": "#181a1f",
    "--muted": "#ededee", "--muted-foreground": "#595c65", "--accent": "#e6e6e8",
    "--primary": "#000000", "--border": "#d5d5d9",
  };
  const dark = {
    "--background": "#181a1f", "--card": "#22252b", "--foreground": "#f7f7f8",
    "--muted": "#2a2d34", "--muted-foreground": "#a7abb5", "--accent": "#32353c",
    "--primary": "#ffffff", "--border": "#393c44",
  };

  assert.equal(root.dataset.theme, "dark");
  changeTheme(light);
  assert.equal(root.dataset.theme, "light");
  changeTheme(dark);
  assert.equal(root.dataset.theme, "dark");
  for (const palette of ["atelier", "dawn", "champagne", "rosepine"]) {
    ids.get("palette-toggle").click();
    button(page, "palette-menu", "palette", palette).click();
    changeTheme({ ...dark, "--background": "transparent" });
    assert.equal(root.dataset.theme, "dark");
    assert.equal(root.dataset.palette, palette);
    changeTheme(light);
    assert.equal(root.dataset.theme, "light");
    assert.equal(root.dataset.palette, palette);
    changeTheme(dark);
    assert.equal(root.dataset.theme, "dark");
    assert.equal(root.dataset.palette, palette);
  }
  ids.get("palette-toggle").click();
  button(page, "palette-menu", "palette", "linear").click();
  assert.equal(root.dataset.theme, "dark");
  assert.equal(root.dataset.palette, "linear");
  await settle();
});
""")

    def test_shipped_monitor_authenticates_after_reloading_cleaned_url(self):
        self.add_run(phase="done")
        self.run_node_monitor(r"""
run(async () => {
  const token = process.argv[3];
  const url = "http://monitor/?conversationId=cid#runs";
  const first = boot(url.replace("#", "&token=" + encodeURIComponent(token) + "#"), { previous: 7 });
  await settle();
  assert.equal(first.window.location.href, url);
  assert.equal(first.history.state.token, token);
  assert.equal(first.history.state.previous, 7);
  const reloaded = boot(first.window.location.href, first.history.state);
  await settle();
  assert.equal(reloaded.window.location.href, url);
  for (const page of [first, reloaded]) {
    assert.equal(page.requests[0].path, "/api/runs?scope=current&conversationId=cid");
    assert.equal(page.requests[0].headers["X-Sidecar-Token"], token);
    assert.equal(page.requests[0].status, 200);
    assert.equal(page.ids.get("run-count").textContent, "1 项");
  }
});
""")

    def test_shipped_monitor_loads_and_revalidates_a_second_page_with_selection(self):
        fixtures = [self.add_run(number, phase="done") for number in range(1, 102)]
        last_id, last = fixtures[0]
        (last / "events.jsonl").write_bytes(line(item(
            "item.completed", "error", id="item_0", message="event from the 101st run",
        )))

        def update_first_page():
            live_path = fixtures[-1][1] / "live.json"
            live = self._read_json(live_path)
            live.update(revision=2, mode="review")
            live_path.write_text(json.dumps(live), encoding="utf-8")

        def remove_last_run():
            (self.registry / f"{last_id}.json").unlink()

        self.run_node_monitor(r"""
run(async () => {
  const url = "http://monitor/?conversationId=cid&token=" + encodeURIComponent(process.argv[3]);
  let holdMore = false;
  let staleSignal;
  let releaseMore;
  const page = boot(url, undefined, async (path, signal) => {
    if (holdMore && new URL(path, url).searchParams.has("cursor")) {
      staleSignal = signal;
      await new Promise((resolve) => { releaseMore = resolve; });
    }
  });
  const list = page.ids.get("runs");
  const count = page.ids.get("run-count");
  const more = page.ids.get("load-more");
  const rows = () => list.querySelectorAll("button");
  const listRequests = () => page.requests.filter(({ path }) => path.startsWith("/api/runs?"));
  const lastEvent = /^\/api\/runs\/0{31}1\/events\?/;
  await settle();
  assert.equal(rows().length, 100);
  assert.equal(count.textContent, "100+ 项");
  assert.equal(more.hidden, false);
  const loading = more.click();
  assert.equal(more.disabled, true);
  assert.equal(more.textContent, "加载中…");
  await loading;
  assert.equal(rows().length, 101);
  assert.equal(count.textContent, "101 项");
  assert.equal(more.hidden, true);
  assert.equal(more.disabled, false);
  assert.equal(more.textContent, "加载更多");
  const secondPage = new URL(listRequests()[1].path, page.window.location.href);
  assert.ok(secondPage.searchParams.get("cursor"));
  assert.equal(listRequests()[1].status, 200);

  rows()[100].click();
  assert.equal(page.ids.get("reply").hidden, false);
  button(page, "detail-tabs", "tab", "stream").click();
  await settle();
  assert.equal(page.ids.get("detail").hidden, false);
  assert.match(page.ids.get("timeline").textContent, /event from the 101st run/);
  assert.ok(page.requests.some(({ path, status }) => lastEvent.test(path) && status === 200));

  bridge({ action: "updateFirstPage" });
  await page.poll();
  await settle();
  assert.deepEqual(listRequests().slice(-2).map(({ status }) => status), [200, 304]);
  assert.match(rows()[0].textContent, /review/);
  assert.equal(rows().length, 101);
  assert.equal(count.textContent, "101 项");
  assert.equal(rows()[100].attributes["aria-pressed"], "true");
  assert.match(page.ids.get("timeline").textContent, /event from the 101st run/);
  const renders = list.renders;
  const requests = page.requests.length;
  page.ids.get("refresh").click();
  assert.equal(page.ids.get("refresh").dataset.refreshing, "true");
  await settle();
  assert.deepEqual(listRequests().slice(-2).map(({ status }) => status), [304, 304]);
  assert.equal(list.renders, renders);
  assert.equal(page.requests.slice(requests).some(({ path }) => lastEvent.test(path)), false);

  const [current, all] = page.ids.get("scopes").querySelectorAll("button");
  all.click();
  await settle();
  assert.equal(count.textContent, "100+ 项");
  holdMore = true;
  const staleLoad = more.click();
  current.click();
  await settle();
  assert.equal(staleSignal.aborted, true);
  releaseMore();
  await staleLoad;
  assert.equal(rows().length, 100);
  assert.equal(more.disabled, false);
  holdMore = false;
  await more.click();
  assert.equal(rows().length, 101);

  bridge({ action: "removeLastRun" });
  const pagesBefore = listRequests().length;
  await page.poll();
  assert.equal(listRequests().length - pagesBefore, 1);
  assert.equal(rows().length, 100);
  assert.equal(count.textContent, "100 项");
  assert.equal(more.hidden, true);
});
""", {"updateFirstPage": update_first_page, "removeLastRun": remove_last_run})

    def test_shipped_monitor_titles_status_search_and_dag_groups(self):
        def set_fields(directory, **fields):
            path = directory / "live.json"
            path.write_text(json.dumps({**self._read_json(path), **fields}), encoding="utf-8")

        _, finished = self.add_run(1, phase="done", workspace="frontend")
        _, failed = self.add_run(2, phase="done", workspace="backend")
        _, running = self.add_run(3, workspace="services")
        set_fields(finished, title="Refresh palette", model="gpt-small", effort="low")
        set_fields(failed, title="Specification: `Repair build`", result={"status": "schema_error", "exit_code": 1})
        set_fields(running, title="Ship monitor", model="gpt-big", effort="high")

        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const { ids } = page;
  const rows = () => ids.get("runs").querySelectorAll("button");
  assert.equal(rows().length, 3);
  assert.match(rows()[0].textContent, /Ship monitor.*运行中.*services.*gpt-big.*high/);
  assert.match(rows()[1].textContent, /Repair build.*格式校验失败/);
  const failedTitle = rows()[1].querySelectorAll("strong")[0];
  assert.equal(failedTitle.textContent, "Repair build");
  assert.equal(failedTitle.title, "Specification: `Repair build`");
  const { el, setDisplayTitle } = page.window.CodexMonitorRender;
  const title = el("strong");
  for (const [raw, clean] of [["Spec: Build `monitor`", "Build monitor"], ["Spec:", "Spec:"],
    ["Specification:  ", "Specification:  "], ["Publish a specification: `notes`", "Publish a specification: notes"]]) {
    setDisplayTitle(title, { title: raw });
    assert.equal(title.textContent, clean);
    assert.equal(title.title, raw);
  }
  assert.match(rows()[2].textContent, /Refresh palette.*已完成/);
  assert.doesNotMatch(rows()[2].textContent, /未知/);
  assert.equal(rows()[2].querySelectorAll("svg")[0].attributes.viewBox, "0 0 100 4");
  assert.equal(rows()[2].querySelectorAll("rect").length, 2);
  assert.equal(ids.get("detail-title").textContent, "Ship monitor");
  assert.equal(ids.get("switcher-title").textContent, "任务列表运行中 1失败 1");
  rows()[1].click();
  assert.equal(ids.get("detail-title").textContent, "Repair build");
  assert.equal(ids.get("detail-title").title, "Specification: `Repair build`");
  rows()[0].click();
  const [group] = ids.get("runs").querySelectorAll("details");
  assert.equal(group.className, "run-group");
  assert.equal(group.open, true);
  assert.match(group.querySelectorAll("summary")[0].textContent, /\/dag.*2\/3 完成 · 1 运行中 · 1 失败/);
  group.open = false;
  await settle();
  button(page, "status-filters", "status", "failed").click();
  assert.equal(rows().length, 1);
  assert.match(rows()[0].textContent, /Repair build/);
  assert.equal(ids.get("runs").querySelectorAll("details")[0].open, false);
  assert.equal(ids.get("run-count").textContent, "1 / 3 项");
  button(page, "status-filters", "status", "running").click();
  assert.match(rows()[0].textContent, /Ship monitor/);
  const search = ids.get("run-search");
  search.value = "FRONTEND";
  search.dispatch("input");
  assert.equal(rows().length, 0);
  assert.equal(ids.get("run-count").textContent, "0 / 3 项");
  button(page, "status-filters", "status", "all").click();
  assert.equal(rows().length, 1);
  assert.match(rows()[0].textContent, /Refresh palette/);
  search.value = "GPT-BIG";
  search.dispatch("input");
  assert.equal(rows().length, 1);
  assert.match(rows()[0].textContent, /Ship monitor/);
  search.value = "";
  search.dispatch("input");
  assert.equal(ids.get("run-count").textContent, "3 项");
  ids.get("switcher-bar").click();
  assert.equal(ids.get("switcher-bar").attributes["aria-expanded"], "true");
  rows()[2].click();
  assert.equal(ids.get("switcher-bar").attributes["aria-expanded"], "false");
  assert.equal(ids.get("detail-status").textContent, "已完成");
  const switcher = ids.get("switcher-bar");
  const escape = { key: "Escape", preventDefault() {} };
  switcher.click();
  search.focus();
  page.window.dispatch("keydown", escape);
  assert.equal(switcher.attributes["aria-expanded"], "true");
  rows()[2].focus();
  page.window.matchMedia = () => ({ matches: false });
  page.window.dispatch("keydown", escape);
  assert.equal(switcher.attributes["aria-expanded"], "true");
  page.window.matchMedia = () => ({ matches: true });
  page.window.dispatch("keydown", escape);
  assert.equal(switcher.attributes["aria-expanded"], "false");
  assert.equal(ids.get("sidebar").dataset.open, "false");
  assert.equal(switcher.ownerDocument.activeElement, switcher);
});
""")

    def test_shipped_monitor_sidebar_collapse_persists_independently_of_drawer(self):
        self.add_run(1)
        self.run_node_monitor(r"""
run(async () => {
  const stored = new Map();
  const localStorage = { getItem: (key) => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value) };
  const key = "codexMonitor.sidebarCollapsed";
  const assertSidebar = ({ ids }, collapsed) => {
    const toggle = ids.get("sidebar-toggle");
    const label = collapsed ? "展开左侧看板" : "折叠左侧看板";
    assert.equal(toggle.attributes["aria-expanded"], String(!collapsed));
    assert.equal(toggle.attributes["aria-label"], label);
    assert.equal(toggle.title, label);
    assert.equal(ids.get("workspace").dataset.sidebarCollapsed, String(collapsed));
  };
  const assertDrawer = ({ ids }, open) => {
    assert.equal(ids.get("switcher-bar").attributes["aria-expanded"], String(open));
    assert.equal(ids.get("sidebar").dataset.open, String(open));
  };

  const page = boot(monitorUrl(), undefined, undefined, undefined, localStorage);
  assert.equal(page.ids.get("switcher-title").textContent, "选择任务");
  const toggle = page.ids.get("sidebar-toggle");
  const [icon] = toggle.querySelectorAll("svg");
  assert.equal(icon.namespace, "http://www.w3.org/2000/svg");
  assert.equal(icon.attributes.viewBox, "0 0 20 20");
  assert.equal(toggle.attributes["aria-controls"], "sidebar");
  assertSidebar(page, false);
  await settle();
  assertDrawer(page, false);
  toggle.click();
  assertSidebar(page, true);
  assertDrawer(page, false);
  assert.equal(stored.get(key), "true");

  const reloaded = boot(page.window.location.href, page.history.state, undefined, undefined, localStorage);
  assertSidebar(reloaded, true);
  await settle();
  const switcher = reloaded.ids.get("switcher-bar");
  assertDrawer(reloaded, false);
  switcher.click();
  assertDrawer(reloaded, true);
  assertSidebar(reloaded, true);
  assert.equal(stored.get(key), "true");
  reloaded.ids.get("sidebar-toggle").click();
  assertSidebar(reloaded, false);
  assertDrawer(reloaded, true);
  assert.equal(stored.get(key), "false");
  switcher.click();
  assertDrawer(reloaded, false);
  assertSidebar(reloaded, false);
  switcher.click();
  button(reloaded, "scopes", "scope", "all").click();
  await settle();
  assertDrawer(reloaded, false);
  reloaded.window.matchMedia = () => ({ matches: true });
  switcher.click();
  reloaded.ids.get("runs").querySelectorAll("button")[0].click();
  assertDrawer(reloaded, false);
  assert.equal(reloaded.document.activeElement, switcher);
});
""")

    def test_shipped_monitor_timeline_order_filters_and_smart_scroll(self):
        _, directory = self.add_run()
        events = directory / "events.jsonl"
        events.write_bytes(b"".join(map(line, [
            {"type": "turn.started"},
            item("item.completed", "reasoning", id="r1", summary=[{"text": "Plan approach\nExtra reasoning"}]),
            item("item.completed", "command_execution", id="c1", command='/bin/zsh -lc "echo hi"',
                 exit_code=0, aggregated_output="hi\n"),
            item("item.completed", "file_change", id="f1", changes=[{"kind": "update", "path": "a.py"}]),
            item("item.completed", "error", id="e1", message="Example error"),
            item("item.started", "command_execution", id="c2", command="/bin/bash -c 'sleep 20'"),
        ])))

        upcoming = iter([
            item("item.completed", "command_execution", id="c2", command="sleep 20", exit_code=0),
            item("item.completed", "error", id="e2", message="Another error"),
            item("item.completed", "reasoning", id="r2", summary=[{"text": "Follow-up reasoning"}]),
        ])

        def append_event():
            with events.open("ab") as stream:
                stream.write(line(next(upcoming)))

        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const { ids } = page;
  const timeline = ids.get("timeline");
  const visible = () => timeline.children.filter((node) => !node.hidden);
  const types = () => visible().map((node) => {
    const row = node.classList.contains("event-command-shell") ? node.children[0] : node;
    return row.className.split(" ")[1];
  });
  const order = ids.get("order-toggle");
  const jump = ids.get("jump-bottom");
  assert.equal(order.textContent, "倒序");
  assert.equal(jump.textContent, "回到顶部");
  assert.equal(jump.hidden, true);
  assert.deepEqual(types(), ["event-error", "event-file", "event-command", "event-reasoning"]);
  const fileChange = visible()[1].querySelectorAll("li")[0];
  assert.equal(fileChange.textContent, "updatea.py");
  assert.equal(fileChange.querySelectorAll("span")[0].dataset.tone, "live");
  const shell = visible()[2];
  assert.deepEqual(shell.children.map((node) => node.tag), ["details", "button"]);
  const [command] = shell.children;
  assert.equal(command.querySelectorAll("summary")[0].querySelectorAll("button").length, 0);
  assert.match(command.querySelectorAll("summary")[0].textContent, /\$echo hi.*退出码 0.*3 B/);
  assert.doesNotMatch(command.querySelectorAll("summary")[0].textContent, /\/bin\/zsh/);
  command.open = true;
  assert.equal(command.querySelectorAll("pre")[0].textContent, '/bin/zsh -lc "echo hi"');
  assert.equal(command.querySelectorAll("pre")[1].textContent, "hi\n");
  assert.match(visible()[3].querySelectorAll("summary")[0].textContent, /思考摘要 · Plan approach/);
  assert.match(visible()[3].querySelectorAll("p")[0].textContent, /Extra reasoning/);
  assert.match(ids.get("active-commands").textContent, /sleep 20/);
  assert.equal(ids.get("stream-indicator").textContent, "1");

  const before = page.requests.length;
  for (const category of ["command", "reasoning", "error"]) {
    const chip = button(page, "event-filters", "filter", category);
    assert.match(chip.textContent, /1$/);
    chip.click();
    assert.deepEqual(types(), ["event-" + category]);
  }
  button(page, "event-filters", "filter", "all").click();
  assert.equal(page.requests.length, before);

  async function appendEvent() {
    bridge({ action: "appendEvent" });
    await page.poll();
    await settle();
  }
  const scroll = ids.get("stream-scroll");
  scroll.scrollHeight = 600;
  scroll.clientHeight = 100;
  scroll.scrollTop = 48;
  scroll.dispatch("scroll");
  assert.equal(jump.hidden, true);
  await appendEvent();
  assert.deepEqual(types(), ["event-command", "event-error", "event-file", "event-command", "event-reasoning"]);
  assert.match(timeline.children[0].textContent, /sleep 20/);
  assert.equal(scroll.scrollTop, 0);
  assert.equal(jump.hidden, true);
  assert.equal(ids.get("active-section").hidden, true);

  scroll.scrollTop = 70;
  scroll.dispatch("scroll");
  assert.equal(jump.hidden, false);
  assert.equal(jump.textContent, "回到顶部");
  await appendEvent();
  assert.match(timeline.children[0].textContent, /Another error/);
  assert.equal(scroll.scrollTop, 70);
  assert.equal(jump.hidden, false);
  jump.click();
  assert.equal(scroll.scrollTop, 0);
  assert.equal(jump.hidden, true);

  const beforeToggle = page.requests.length;
  order.click();
  assert.equal(page.requests.length, beforeToggle);
  assert.equal(order.textContent, "正序");
  assert.deepEqual(types(), ["event-reasoning", "event-command", "event-file", "event-error", "event-command", "event-error"]);
  assert.equal(visible()[1].children[0], command);
  assert.equal(command.open, true);
  assert.equal(jump.textContent, "回到底部");
  assert.equal(scroll.scrollTop, 600);
  assert.equal(jump.hidden, true);
  scroll.scrollTop = 70;
  scroll.dispatch("scroll");
  assert.equal(jump.hidden, false);
  await appendEvent();
  assert.match(timeline.children.at(-1).textContent, /Follow-up reasoning/);
  assert.equal(scroll.scrollTop, 70);
  assert.equal(jump.hidden, false);
  jump.click();
  assert.equal(scroll.scrollTop, 600);
  assert.equal(jump.hidden, true);
});
""", {"appendEvent": append_event})

    def test_shipped_monitor_command_code_blocks_preserve_shell_and_output_text(self):
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const { renderEvent } = page.window.CodexMonitorRender;
  const source = "  ls -la --color $HOME ${PWD} 'a # b' \"a\\\"b\" && cat path#name 2>&1 | tee >>out || cat <in; echo >out # note\r\n# next\n";
  const output = "\n\t<output>&\n";
  const [details, quickCopy] = renderEvent({
    kind: "command_completed", command: source, command_truncated: true,
    output_preview: output, output_truncated: true, output_bytes: 12, exit_code: 0,
  }).children;
  const [summary, body] = details.children;
  assert.equal(quickCopy.className, "copy");
  assert.equal(quickCopy.attributes["aria-label"], "复制命令");
  assert.equal(summary.querySelectorAll("button").length, 0);
  assert.equal(summary.textContent, "$" + source.split("\r\n")[0] + "退出码 012 B");
  details.open = true;
  assert.deepEqual(body.children.map((block) => [block.tag, block.className]), [
    ["div", "code-block command-code-block"], ["div", "code-block command-output-block"],
  ]);
  const [command, terminal] = body.children;
  for (const [block, label] of [[command, "shell"], [terminal, "输出预览"]]) {
    const heading = block.children[0];
    assert.equal(heading.className, "event-heading");
    assert.equal(heading.textContent, label + "已截断复制");
    assert.equal(heading.children[1].dataset.tone, "warm");
    assert.equal(heading.children[2].className, "copy");
    assert.equal(heading.children[2].type, "button");
  }
  const [commandPre, outputPre] = details.querySelectorAll("pre");
  assert.equal(commandPre.className, "command-code");
  assert.equal(commandPre.children[0].tag, "code");
  assert.equal(commandPre.textContent, source);
  assert.deepEqual(commandPre.querySelectorAll("span").map((token) => [token.className, token.textContent]), [
    ["sh-flag", "-la"], ["sh-flag", "--color"], ["sh-var", "$HOME"], ["sh-var", "${PWD}"],
    ["sh-string", "'a # b'"], ["sh-string", '"a\\"b"'], ["sh-op", "&&"],
    ["sh-op", "2>&1"], ["sh-op", "|"], ["sh-op", ">>"], ["sh-op", "||"], ["sh-op", "<"],
    ["sh-op", ";"], ["sh-op", ">"], ["sh-comment", "# note"], ["sh-comment", "# next"],
  ]);
  assert.equal(outputPre.className, "command-output");
  assert.equal(outputPre.children[0].tag, "code");
  assert.equal(outputPre.textContent, output);

  for (const shell of ["zsh", "bash", "sh", "fish", "dash", "ksh"]) {
    const wrapped = "/bin/" + shell + " -lc 'printf hello'";
    const row = renderEvent({ kind: "command_completed", command: wrapped }).children[0];
    assert.equal(row.children[1].children[0].children[0].children[0].textContent, shell);
    assert.equal(row.children[0].querySelectorAll("code")[0].textContent, "printf hello");
    assert.deepEqual(row.querySelectorAll("pre").map((pre) => pre.textContent), [wrapped]);
  }
  const empty = renderEvent({ kind: "command_completed", output_truncated: true });
  assert.deepEqual(empty.querySelectorAll("pre").map((pre) => pre.textContent), ["", ""]);
});
""")

    def test_narration_renders_pretty_json_and_markdown(self):
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const R = page.window.CodexMonitorRender;
  const text = '{"verdict":"ok","summary":"done"}';
  const final = R.renderNarration({ text, truncated: true }, true);
  const [heading, json] = final.node.children;
  assert.deepEqual(heading.children.map((child) => child.textContent), ["最终回复", "已截断", "复制"]);
  assert.equal(heading.children.at(-1).className, "copy");
  assert.equal(json.className, "pretty-json");
  assert.equal(json.textContent, '{\n  "verdict": "ok",\n  "summary": "done"\n}');
  assert.deepEqual(json.querySelectorAll("span").map((token) => token.className),
    ["json-key", "json-string", "json-key", "json-string"]);
  assert.equal(R.renderNarration({ text }, false).node.children[1].className, "pretty-json");

  const prose = R.renderNarration({ text: "See [Renderer](static/render.js) and `renderRichText`." }, false);
  const markdown = prose.node.children[1];
  assert.equal(prose.label.textContent, "阶段播报");
  assert.equal(markdown.className, "markdown");
  const [reference] = markdown.querySelectorAll("span");
  assert.equal(reference.className, "md-file-ref");
  assert.equal(reference.textContent, "Renderer");
  assert.equal(reference.title, "static/render.js");
  assert.equal(markdown.querySelectorAll("code")[0].textContent, "renderRichText");
});
""")

    def test_reasoning_renders_plain_preview_and_markdown_body(self):
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const R = page.window.CodexMonitorRender;
  const reasoning = R.renderEvent({ kind: "reasoning", text: "**Plan**\n\nCheck `render.js`." });
  const [summary, body] = reasoning.children;
  assert.equal(reasoning.open, false);
  assert.equal(summary.textContent, "思考摘要 · Plan");
  assert.equal(body.className, "event-body reasoning-body");
  const [markdown] = body.children;
  assert.equal(markdown.className, "markdown");
  assert.equal(markdown.querySelectorAll("strong")[0].textContent, "Plan");
  assert.equal(markdown.querySelectorAll("code")[0].textContent, "render.js");
  assert.equal(body.children.length, 1);

  const truncated = R.renderEvent({ kind: "reasoning", text: "*Check* `render.js`", truncated: true });
  assert.equal(truncated.children[0].textContent, "思考摘要 · Check render.js");
  const note = truncated.children[1].children.at(-1);
  assert.equal(note.textContent, "已截断");
  assert.equal(note.dataset.tone, "warm");
});
""")

    def test_shipped_monitor_tabs_safe_replies_and_artifacts(self):
        active_id, active = self.add_run(3)
        _, done = self.add_run(2, phase="done")
        _, structured = self.add_run(1, phase="done")
        active_live = active / "live.json"
        raw = (
            '# Overview\n\n<img src=x onerror=alert(1)>\n\n**Bold** and *italic* with \u0060code\u0060.\n\n'
            '\u0060\u0060\u0060sh\necho safe\n\u0060\u0060\u0060\n\n> Quote\n\n- First\n- Second\n\n1. Ordered\n\n'
            '| File | Status |\n| --- | --- |\n| a.py | Done |\n\n---'
        )
        attack = "<img src=x onerror=alert(1)>"
        (active / "events.jsonl").write_bytes(line({
            "type": "turn.completed", "usage": {"input_tokens": 2130000, "cached_input_tokens": 2051300},
        }) + b'{"partial":')
        (done / "events.jsonl").write_bytes(b"".join(map(line, [
            {"type": "turn.started"},
            item("item.completed", "agent_message", id="m1", text="Working"),
            item("item.completed", "agent_message", id="m2", text="Verifying"),
            item("item.completed", "agent_message", id="m3", text=raw),
            {"type": "turn.completed"},
        ])))
        (structured / "events.jsonl").write_bytes(line(item(
            "item.completed", "agent_message", id="partial", text=json.dumps({"literal": attack, "count": 2}),
        )))
        structured_live = structured / "live.json"
        structured_live.write_text(json.dumps({
            **self._read_json(structured_live), "result": {"status": "failed", "exit_code": 1},
        }), encoding="utf-8")
        (done / "verification.json").write_text(json.dumps({
            "ok": False, "argv": ["python3", "-B", "-m", "unittest"], "exit_code": 1,
            "duration_s": 2.4, "cwd_rel": "project", "policy_source": "repo",
            "protected_violations": ["policy.yml"], "allowed_violations": ["outside.py"],
            "red_ok": True, "green": {"ok": False, "stderr_tail": "green failure"},
            "stdout_tail": "verification output",
        }), encoding="utf-8")
        (done / "summary.json").write_text(json.dumps({
            "status": "verification_failed", "commands": 17, "duration_s": 176,
            "tokens": {"input": 2130000, "cached": 2051300, "output": 30800, "reasoning": 12500},
            "resume_bloat_warning": True, "resume_bloat_reasons": ["long session"],
            "failure_summary": {"reason": "check failed"},
            "path_policy": {"protected_violations": ["locked.py"]},
        }), encoding="utf-8")
        (done / "changes.patch").write_text(
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n-old\n+new\n+extra\n"
            "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-old b\n+new b\n"
            "diff --git a/added.py b/added.py\n--- /dev/null\n+++ b/added.py\n@@ -0,0 +1 @@\n+new\n"
            "diff --git a/removed.py b/removed.py\n--- a/removed.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
            "diff --git a/old.py b/renamed.py\nsimilarity index 100%\nrename from old.py\nrename to renamed.py\n",
            encoding="utf-8",
        )
        (done / "stderr.log").write_text("terminal error output\n", encoding="utf-8")

        def update_active_artifacts():
            (active / "stderr.log").write_text("live error output\n", encoding="utf-8")
            (active / "changes.patch").write_text(
                "--- a/project/plain.py\t2025-01-01 00:00:00\n"
                "+++ b/project/plain.py\t2025-01-01 00:00:01\n"
                "@@ -1 +1 @@\n--- removed code\n+++ added code\n",
                encoding="utf-8",
            )

        def finish_active():
            active_live.write_text(json.dumps({
                **self._read_json(active_live), "revision": 2, "phase": "done",
                "result": {"status": "ok", "exit_code": 0},
            }), encoding="utf-8")
            (active / "verification.json").write_text('{"ok": true}', encoding="utf-8")

        self.run_node_monitor(
            "const raw = " + json.dumps(raw) + ";\n"
            "const activeId = " + json.dumps(active_id) + ";\n" + r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const { ids } = page;
  const R = page.window.CodexMonitorRender;
  page.window.dispatch("message", {
    source: page.window.parent,
    data: { type: "theme-change", payload: { cssVariables: { "--vscode-foreground": "#abc", color: "red" } } },
  });
  assert.deepEqual([...page.themeVariables], [["--vscode-foreground", "#abc"]]);
  const tick = String.fromCharCode(96);
  assert.equal(R.formatBytes(null), "—");
  const markdown = R.renderMarkdown([
    tick.repeat(3) + "foo" + tick.repeat(3) + " bar", "",
    "Next paragraph with " + tick.repeat(2) + "a " + tick + "b" + tick + " c" + tick.repeat(2),
  ].join("\n"));
  assert.equal(markdown.querySelectorAll("pre").length, 0);
  assert.deepEqual(markdown.querySelectorAll("p").map((node) => node.textContent),
    ["foo bar", "Next paragraph with a " + tick + "b" + tick + " c"]);
  const references = R.renderMarkdown(
    "[**Docs**](https://example.test/docs(v2)) [Readme](/local/path/README.md:12) " +
    "[Notes](<file:///local/path/my notes.md>) [relative](../guide.md) " +
    "[unsafe](javascript:alert(1)) " + tick.repeat(2) + " `pad` " + tick.repeat(2)
  );
  const [link] = references.querySelectorAll("a");
  assert.equal(references.querySelectorAll("a").length, 1);
  assert.equal(link.className, "md-link");
  assert.equal(link.querySelectorAll("strong")[0].textContent, "Docs");
  assert.equal(link.attributes.href, "https://example.test/docs(v2)");
  assert.equal(link.attributes.target, "_blank");
  assert.equal(link.attributes.rel, "noopener noreferrer");
  assert.deepEqual(references.querySelectorAll("span").filter((node) => node.className === "md-file-ref")
    .map((node) => [node.textContent, node.title]), [
    ["Readme", "/local/path/README.md:12"], ["Notes", "file:///local/path/my notes.md"], ["relative", "../guide.md"],
  ]);
  assert.doesNotMatch(references.textContent, /\/local\/path|guide\.md/);
  assert.match(references.textContent, /\[unsafe\]\(javascript:alert\(1\)\)/);
  assert.equal(references.querySelectorAll("code")[0].textContent, "`pad`");
  assert.deepEqual(markdown.querySelectorAll("code").map((node) => node.textContent), ["foo", "a " + tick + "b" + tick + " c"]);
  const rows = () => ids.get("runs").querySelectorAll("button");
  const tab = (name) => button(page, "detail-tabs", "tab", name);
  const artifactRequests = () => page.requests.filter(({ path }) => path.includes("/artifacts?"));
  const artifacts = ids.get("artifacts-content");
  assert.equal(tab("stream").attributes["aria-selected"], "true");
  assert.doesNotMatch(ids.get("stream-note").textContent, /未写完/);
  assert.equal(artifactRequests()[0].path, "/api/runs/" + activeId + "/artifacts?scope=current&conversationId=cid");
  assert.match(artifacts.textContent, /2.13M96.3% 命中/);
  assert.equal(rows()[0].children[2].className, "run-footer");
  assert.deepEqual(rows()[0].children[2].children.map((node) => node.className), ["budget", "clock"]);
  await page.poll();
  await settle();
  assert.equal(artifactRequests().length, 2);
  assert.equal(artifactRequests()[1].status, 304);
  assert.ok(artifactRequests()[1].headers["If-None-Match"]);
  bridge({ action: "updateActiveArtifacts" });
  await page.poll();
  await settle();
  assert.equal(page.requests.filter(({ path }) => path.startsWith("/api/runs?")).at(-1).status, 304);
  assert.equal(artifactRequests().length, 3);
  assert.equal(artifactRequests()[2].status, 200);
  assert.equal(artifactRequests()[2].headers["If-None-Match"], artifactRequests()[1].headers["If-None-Match"]);
  assert.match(artifacts.textContent, /live error output/);
  const plain = artifacts.querySelectorAll("details").find((node) => node.classList.contains("diff-file"));
  assert.equal(plain.dataset.path, "project/plain.py");
  assert.equal(plain.querySelectorAll("summary")[0].textContent, "project/plain.py+1-1");
  const diffLines = plain.querySelectorAll("span").filter((node) => node.classList.contains("diff-line"));
  assert.deepEqual(diffLines.map((node) => node.dataset.kind), ["meta", "meta", "hunk", "remove", "add"]);
  assert.equal(diffLines.filter((node) => node.classList.contains("diff-meta")).length, 2);
  rows()[1].click();
  await settle();
  assert.equal(tab("reply").attributes["aria-selected"], "true");
  assert.equal(tab("artifacts").dataset.alert, "true");
  const reply = ids.get("reply-content");
  assert.equal(reply.querySelectorAll("h1")[0].textContent, "Overview");
  for (const tag of ["strong", "em", "code", "blockquote", "ul", "ol", "table", "hr"]) {
    assert.equal(reply.querySelectorAll(tag).length >= 1, true, tag);
  }
  assert.equal(reply.querySelectorAll("pre")[0].textContent, "echo safe");
  assert.match(reply.textContent, /<img src=x onerror=alert\(1\)>/);
  assert.equal(reply.querySelectorAll("img").length, 0);
  assert.equal(ids.get("narrations-title").textContent, "过程播报 (2)");
  const narrations = ids.get("narrations-content");
  assert.deepEqual(narrations.querySelectorAll("p").map((node) => node.textContent), ["Verifying", "Working"]);
  const narrationRenders = narrations.renders;
  button(page, "reply-mode-toggle", "mode", "raw").click();
  assert.equal(reply.querySelectorAll("pre")[0].textContent, raw);
  button(page, "reply-mode-toggle", "mode", "rendered").click();
  assert.equal(reply.querySelectorAll("h1").length, 1);
  assert.equal(narrations.renders, narrationRenders);
  tab("artifacts").click();
  assert.equal(ids.get("artifacts").hidden, false);
  for (const pattern of [/验证失败/, /python3 -B -m unittest/, /策略 repo/, /工作目录 project/,
    /TDD RED/, /TDD GREEN/, /locked.py/, /long session/, /terminal error output/, /2.13M96.3% 命中/,
    /78.7K3.7% 未命中/, /30.8K \/ 12.5K输出 \/ 思考 Token/, /17 命令 \/ 02:56/]) assert.match(artifacts.textContent, pattern);
  assert.equal(ids.get("detail-clock").attributes.title, "总经过耗时（含封装与等待）");
  const cards = artifacts.querySelectorAll("div").filter((node) => node.className === "metric-card");
  assert.equal(cards[3].title, "Codex 内核执行耗时");
  const disclosures = artifacts.querySelectorAll("details");
  const [diff] = disclosures.filter((node) => node.classList.contains("diff-file"));
  assert.match(diff.querySelectorAll("summary")[0].textContent, /a\.py\+2-1/);
  for (const [path, count, tone] of [["added.py", "+1", "good"], ["removed.py", "-1", "bad"],
    ["renamed.py", "0", "muted"]]) {
    const summary = disclosures.find((node) => node.dataset.path === path).querySelectorAll("summary")[0];
    const pills = summary.querySelectorAll("span").filter((node) => node.classList.contains("pill"));
    assert.deepEqual(pills.map((node) => [node.textContent, node.dataset.tone]), [[count, tone]]);
  }
  assert.equal(diff.open, false);
  artifacts.querySelectorAll("button").find((node) => node.textContent === "全部展开").click();
  assert.equal(diff.open, true);
  assert.equal(diff.querySelectorAll("span").filter((node) => node.dataset.kind === "add").length, 2);
  assert.equal(disclosures.find((node) => node.classList.contains("stderr-tail")).open, true);
  const terminalPath = "/api/runs/" + rows()[1].dataset.runId + "/events?";
  assert.ok(page.requests.some(({ path }) => path.startsWith(terminalPath)));
  const beforePoll = page.requests.length;
  await page.poll();
  await settle();
  assert.equal(page.requests.slice(beforePoll).some(({ path }) => path.startsWith(terminalPath)), false);
  rows()[2].click();
  await settle();
  assert.match(reply.textContent, /部分回复.*<img src=x onerror=alert\(1\)>/s);
  assert.equal(reply.querySelectorAll("img").length, 0);
  assert.deepEqual(reply.querySelectorAll("pre")[0].querySelectorAll("span").map((node) => node.className),
    ["json-key", "json-string", "json-key", "json-number"]);

  rows()[0].click();
  await settle();
  const conditional = artifactRequests().at(-1);
  assert.ok(conditional.headers["If-None-Match"]);
  assert.equal(conditional.status, 304);
  bridge({ action: "finishActive" });
  await page.poll();
  await settle();
  assert.equal(artifactRequests().at(-1).status, 200);
  assert.ok(artifactRequests().at(-1).headers["If-None-Match"]);
  assert.equal(ids.get("artifacts-indicator").textContent, "✓");
  assert.equal(tab("artifacts").dataset.alert, "false");
  assert.match(ids.get("stream-note").textContent, /未写完/);
  const fetched = artifactRequests().length;
  await page.poll();
  await settle();
  assert.equal(artifactRequests().length, fetched);
});
""", {"finishActive": finish_active, "updateActiveArtifacts": update_active_artifacts})

    def test_shipped_monitor_file_diff_index_matches_normalized_paths(self):
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const { buildDiffIndex, matchDiffFile, displayChangePath } = page.window.CodexMonitorRender;
  const renderPath = "sidecars/codex_monitor/static/render.js";
  const paths = ["./src\\main.py", "main.py", renderPath, "other/main.py"];
  const index = buildDiffIndex(paths.map((path) => "diff --git a/" + path + " b/" + path).join("\n"));
  assert.equal(buildDiffIndex(), null);
  assert.equal(buildDiffIndex(" \n"), null);
  assert.equal(matchDiffFile(null, "a.py"), null);
  const main = index.byPath.get("src/main.py");
  assert.ok(main);
  assert.equal(matchDiffFile(index, "./src\\main.py"), main);
  assert.equal(matchDiffFile(index, "file:///repo/project/src/main.py", "/repo/project/"), main);
  assert.equal(matchDiffFile(index, "C:\\repo\\project\\src\\main.py", "C:\\repo\\project"), main);
  assert.equal(matchDiffFile(index, "/private/tmp/_worktrees/wt-1/" + renderPath, "/repo/project"),
    index.byPath.get(renderPath));
  assert.equal(matchDiffFile(index, "/private/tmp/_worktrees/wt-1/src/main.py", "/repo/project"), null);
  assert.equal(matchDiffFile(index, "/repo/project/prefix" + renderPath), null);
  assert.equal(displayChangePath("file:///repo/project/src/main.py", "/repo/project/"), "src/main.py");
  assert.equal(displayChangePath("/repo/project-other/a.py", "/repo/project"), "/repo/project-other/a.py");
  assert.equal(displayChangePath("a.py", "/repo/project"), "a.py");
});
""")

    def test_shipped_monitor_live_file_changes_preview_cached_artifacts(self):
        run_id, directory = self.add_run()
        workspace_path = str(self.temp / "project" / "src" / "a.py")
        events = directory / "events.jsonl"
        events.write_bytes(line(item("item.started", "file_change", id="f1", changes=[
            {"kind": "update", "path": workspace_path},
            {"kind": "update", "path": "src/unchanged.py"},
        ])))

        def finish():
            (directory / "changes.patch").write_text(
                "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-old\n+new\n"
                "diff --git a/old.py b/renamed.py\nsimilarity index 100%\nrename from old.py\nrename to renamed.py\n",
                encoding="utf-8",
            )
            with events.open("ab") as stream:
                stream.write(line(item("item.completed", "file_change", id="f1", changes=[
                    {"kind": "rename", "path": "/private/tmp/_worktrees/wt-1/renamed.py"},
                ])))
            live = directory / "live.json"
            live.write_text(json.dumps({
                **self._read_json(live), "revision": 2, "phase": "done",
                "result": {"status": "ok", "exit_code": 0},
            }), encoding="utf-8")

        self.run_node_monitor(
            "const workspacePath = " + json.dumps(workspace_path) + ";\n"
            "const artifactsPath = " + json.dumps(f"/api/runs/{run_id}/artifacts") + ";\n"
            "const workspaceUri = " + json.dumps(self.temp.as_uri()) + ";\n"
            + r"""
run(async () => {
  let artifactFetches = 0;
  let releaseArtifacts;
  const initialResponse = new Promise((resolve) => { releaseArtifacts = resolve; });
  const page = boot(monitorUrl(), undefined, async (path) => {
    if (path.split("?")[0] === artifactsPath && ++artifactFetches === 1) await initialResponse;
  });
  page.window.dispatch("message", {
    source: page.window.parent, data: { type: "workspace-change", payload: { workspaceUris: [workspaceUri] } },
  });
  await settle();
  const timeline = page.ids.get("timeline");
  const cards = () => timeline.querySelectorAll("details").filter((node) => node.className === "event-row event-file");
  const [card] = cards();
  card.open = true;
  const [changed, unchanged] = card.querySelectorAll("details");
  const [summary, body] = changed.children;
  assert.equal(summary.className, "event-file-summary");
  assert.equal(summary.children[1].textContent, "src/a.py");
  assert.equal(summary.children[1].title, workspacePath);
  assert.equal(summary.children[2].className, "event-file-stats");
  assert.equal(summary.children[2].textContent, "");
  assert.equal(body.className, "event-file-body");
  assert.equal(body.childElementCount, 0);
  changed.open = true;
  unchanged.open = true;
  await settle();
  assert.equal(body.textContent, "正在加载代码差异…");
  assert.equal(artifactFetches, 1);
  releaseArtifacts();
  await settle();
  assert.equal(body.textContent, "任务运行中，完成后将自动关联最终代码差异");
  assert.equal(unchanged.children[1].textContent, body.textContent);

  bridge({ action: "finish" });
  await page.poll();
  await settle();
  assert.equal(artifactFetches, 2);
  assert.equal(changed.open, true);
  assert.deepEqual(summary.children[2].children.map((pill) => [pill.textContent, pill.dataset.tone]),
    [["+1", "good"], ["-1", "bad"]]);
  assert.equal(body.children[0].textContent, "最终补丁差异复制");
  assert.equal(body.children[1].className, "diff-viewport");
  assert.deepEqual(body.querySelectorAll("span").filter((node) => ["remove", "add"].includes(node.dataset.kind))
    .map((node) => [node.className, node.dataset.kind, node.textContent]),
    [["diff-line", "remove", "-old"], ["diff-line", "add", "+new"]]);
  assert.equal(unchanged.children[0].children[2].textContent, "");
  assert.equal(unchanged.children[1].textContent, "该文件在最终补丁中无净差异（或未采集补丁）");
  const [renamed] = cards()[0].querySelectorAll("details");
  assert.equal(renamed.children[0].children[1].textContent, "renamed.py");
  assert.equal(renamed.children[0].children[2].textContent, "0");
  assert.equal(renamed.children[1].childElementCount, 0);
  renamed.open = true;
  changed.open = false;
  await settle();
  assert.equal(renamed.children[1].children[1].className, "diff-viewport");
  assert.equal(body.childElementCount, 0);
  assert.equal(summary.children[2].textContent, "+1-1");
  assert.equal(artifactFetches, 2);
});
""", {"finish": finish})

    def test_shipped_monitor_folds_diff_context_in_both_tabs_and_persists_preference(self):
        _, directory = self.add_run(phase="done")
        filenames = ["long.py", "short.py"]
        (directory / "events.jsonl").write_bytes(line(item(
            "item.completed", "file_change", id="f1",
            changes=[{"kind": "update", "path": path} for path in filenames],
        )))

        def context(name, count):
            return [f" {name}{index}" for index in range(1, count + 1)]

        long_hunks = [
            "@@ -1,18 +1,18 @@", *context("lead", 4), "-old1", "+new1",
            *context("middle", 7), "-old2", "+new2", *context("trail", 5),
            r"\ No newline at end of file",
            "@@ -30,6 +30,6 @@", *context("unchanged", 6),
        ]
        short_hunk = [
            "@@ -1,13 +1,13 @@", *context("shortLead", 3), "-old3", "+new3",
            *context("shortMiddle", 5), "-old4", "+new4", *context("shortTrail", 3),
        ]
        (directory / "changes.patch").write_text("".join(
            "\n".join([f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}", *hunks]) + "\n"
            for path, hunks in zip(filenames, (long_hunks, short_hunk))
        ), encoding="utf-8")

        self.run_node_monitor(r"""
run(async () => {
  const key = "codexMonitor.diffFoldUnchanged";
  const stored = new Map();
  const storage = { getItem: (key) => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value) };
  const byClass = (root, tag, cls) => root.querySelectorAll(tag).filter((node) => node.classList.contains(cls));
  const groups = (viewport) => byClass(viewport, "div", "diff-fold");
  const expectedHidden = [
    [" lead1", " lead2"], [" middle3", " middle4", " middle5"], [" trail3", " trail4", " trail5"],
    [" unchanged3", " unchanged4"],
  ];
  function assertFold(group, collapsed, hiddenText) {
    const [toggle, lines] = group.children;
    assert.equal(group.dataset.collapsed, String(collapsed));
    assert.equal(toggle.className, "diff-fold-toggle");
    assert.equal(toggle.type, "button");
    assert.equal(toggle.attributes["aria-expanded"], String(!collapsed));
    assert.equal(toggle.textContent, (collapsed ? "⋯ 展开 " : "收起 ") + hiddenText.length + " 行未改动代码");
    assert.equal(lines.className, "diff-fold-lines");
    assert.equal(lines.hidden, collapsed);
    assert.deepEqual(lines.children.map((row) => [row.tag, row.className, row.textContent]),
      hiddenText.map((text) => ["span", "diff-line", text]));
  }
  function assertViewport(viewport, collapsed) {
    assert.equal(viewport.tag, "div");
    assert.equal(viewport.className, "diff-viewport");
    const folds = groups(viewport);
    assert.equal(folds.length, expectedHidden.length);
    folds.forEach((fold, i) => assertFold(fold, collapsed, expectedHidden[i]));
  }
  async function openDiffs(page) {
    await settle();
    const { ids } = page;
    const artifacts = ids.get("artifacts-content");
    const [preference] = byClass(artifacts, "button", "diff-fold-pref");
    const [artifactLong, artifactShort] = byClass(artifacts, "details", "diff-file");
    const [fileEvent] = byClass(ids.get("timeline"), "details", "event-file");
    const [inlineLong, inlineShort] = byClass(fileEvent, "details", "event-file-diff");
    assert.equal(artifactLong.dataset.path, "long.py");
    assert.equal(artifactShort.dataset.path, "short.py");
    fileEvent.open = inlineLong.open = inlineShort.open = artifactLong.open = true;
    await settle();
    return { preference, artifactLong, artifactShort, inlineLong, inlineShort };
  }

  const page = boot(monitorUrl(), undefined, undefined, undefined, storage);
  const { preference, artifactLong, artifactShort, inlineLong, inlineShort } = await openDiffs(page);
  const artifactViewport = artifactLong.children[1];
  const inlineViewport = inlineLong.children[1].children[1];
  const [local] = byClass(inlineLong, "button", "diff-fold-local");
  assert.equal(preference.textContent, "折叠未改动行");
  assert.equal(preference.title, "默认折叠过多未改动中间行，点击切换全部展开/折叠");
  assert.equal(preference.attributes["aria-pressed"], "true");
  assertViewport(artifactViewport, true);
  assertViewport(inlineViewport, true);
  assert.deepEqual(artifactViewport.children.filter((row) => row.className === "diff-line" && !row.dataset.kind)
    .map((row) => row.textContent), [
      " lead3", " lead4", " middle1", " middle2", " middle6", " middle7", " trail1", " trail2",
      "\\ No newline at end of file", " unchanged1", " unchanged2", " unchanged5", " unchanged6",
    ]);
  assert.deepEqual(groups(artifactShort.children[1]), []);
  assert.deepEqual(groups(inlineShort.children[1].children[1]), []);
  assert.deepEqual(byClass(inlineShort, "button", "diff-fold-local"), []);
  assert.equal(inlineShort.children[1].children[0].textContent, "最终补丁差异复制");

  const [first, middle] = groups(artifactViewport);
  middle.children[0].click();
  assertFold(middle, false, expectedHidden[1]);
  assertFold(first, true, expectedHidden[0]);
  assertViewport(inlineViewport, true);
  middle.children[0].click();
  assertViewport(artifactViewport, true);

  assert.equal(local.textContent, "展开未改动行");
  assert.equal(local.parentNode.children[1].className, "copy");
  local.click();
  assertViewport(inlineViewport, false);
  assertViewport(artifactViewport, true);
  assert.equal(local.textContent, "折叠未改动行");
  groups(inlineViewport)[0].children[0].click();
  assert.equal(local.textContent, "展开未改动行");
  local.click();
  local.click();
  assertViewport(inlineViewport, true);
  assert.equal(stored.has(key), false);

  button(page, "detail-tabs", "tab", "artifacts").click();
  preference.click();
  assert.equal(stored.get(key), "false");
  assert.equal(preference.attributes["aria-pressed"], "false");
  assertViewport(artifactViewport, false);
  assertViewport(inlineViewport, false);
  assert.equal(local.textContent, "折叠未改动行");
  assert.equal(artifactLong.children[1], artifactViewport);
  assert.equal(inlineLong.children[1].children[1], inlineViewport);
  const reloaded = await openDiffs(boot(monitorUrl(), undefined, undefined, undefined, storage));
  assert.equal(reloaded.preference.attributes["aria-pressed"], "false");
  assertViewport(reloaded.artifactLong.children[1], false);
  assertViewport(reloaded.inlineLong.children[1].children[1], false);

  preference.click();
  assert.equal(stored.get(key), "true");
  assert.equal(preference.attributes["aria-pressed"], "true");
  assertViewport(artifactViewport, true);
  assertViewport(inlineViewport, true);
  assert.equal(local.textContent, "展开未改动行");
});
""")

    def test_shipped_monitor_diff_provenance_and_fallbacks(self):
        _, directory = self.add_run()
        events = directory / "events.jsonl"

        def append_change(event_type, identifier, path):
            with events.open("ab") as stream:
                stream.write(line(item(event_type, "file_change", id=identifier,
                                       changes=[{"kind": "update", "path": path}])))

        def start_changes():
            append_change("item.started", "f1", "src/<started>.js")
            append_change("item.completed", "f2", "src/done.js")

        def finish_change():
            append_change("item.completed", "f1", "src/<started>.js")
            append_change("item.started", "f3", "src/<started>.js")

        def reset_events():
            replacement = events.with_suffix(".new")
            replacement.touch()
            replacement.replace(events)

        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const { renderArtifacts } = page.window.CodexMonitorRender;
  const render = (summary, patch = null, eventFiles = []) =>
    renderArtifacts({ summary, patch }, { run: {}, eventFiles }).root;
  const pills = (root) => root.querySelectorAll("span").filter((node) => node.className === "pill")
    .map((node) => [node.textContent, node.dataset.tone]);
  const paths = (root) => root.querySelectorAll("code").map((node) => node.textContent);

  const zero = render({ patch: { basis: "base_oid", custody_verified: true }, modified_files: ["irrelevant.js"] },
    { text: "", total_bytes: 0, truncated: false });
  assert.deepEqual(pills(zero), [["受管补丁", "good"]]);
  assert.match(zero.textContent, /未检测到净变化/);
  assert.doesNotMatch(zero.textContent, /无代码差异补丁|irrelevant/);
  assert.match(render({ patch: { capture_status: "complete", patch_bytes: 0 } }).textContent, /未检测到净变化/);

  const skipped = render({ patch: {
    basis: "pre_run_tree", capture_status: "skipped", partial: true, reason: "size limit",
    changed_files: ["observed.js"],
  }, modified_files: ["reported.js"] }, null, [{ path: "event.js", completed: true }]);
  assert.deepEqual(pills(skipped), [["增量快照", "live"], ["部分结果", "warm"]]);
  assert.match(skipped.textContent, /未采集代码差异 · size limit.*变更文件清单/s);
  assert.deepEqual(paths(skipped), ["observed.js"]);

  const legacy = render({ modified_files: ["reported.js"] }, null, [{ path: "event.js", completed: true }]);
  assert.deepEqual(pills(legacy), []);
  assert.match(legacy.textContent, /无代码差异补丁/);
  assert.deepEqual(paths(legacy), ["reported.js"]);
  assert.match(render({ modified_files: 4 }).textContent, /记录到 4 个修改文件（未保存补丁）/);

  const artifacts = page.ids.get("artifacts-content");
  assert.match(artifacts.textContent, /无代码差异补丁/);
  assert.doesNotMatch(artifacts.textContent, /事件中报告的文件/);
  bridge({ action: "startChanges" });
  await page.poll();
  await settle();
  assert.match(artifacts.textContent, /事件中报告的文件/);
  assert.deepEqual(paths(artifacts), ["src/<started>.js", "src/done.js"]);
  assert.deepEqual(pills(artifacts), [["进行中", "warm"]]);
  const request = page.requests.filter(({ path }) => path.includes("/artifacts")).at(-1);
  assert.equal(request.status, 304);

  bridge({ action: "finishChange" });
  await page.poll();
  await settle();
  assert.deepEqual(paths(artifacts), ["src/<started>.js", "src/done.js"]);
  assert.deepEqual(pills(artifacts), []);

  bridge({ action: "resetEvents" });
  await page.poll();
  await settle();
  assert.deepEqual(paths(artifacts), []);
  assert.doesNotMatch(artifacts.textContent, /事件中报告的文件/);
});
""", {"startChanges": start_changes, "finishChange": finish_change, "resetEvents": reset_events})

    def test_shipped_monitor_live_banner_respects_pinned_history(self):
        history_id, _ = self.add_run(phase="done")

        def launch():
            for number in (2, 3):
                self.add_run(number)

        self.run_node_monitor(
            "const historyId = " + json.dumps(history_id) + ";\n" + r"""
run(async () => {
  const pinned = boot(monitorUrl());
  const following = boot(monitorUrl());
  await settle();
  const rows = () => pinned.ids.get("runs").querySelectorAll("button");
  rows()[0].click();
  const followingSwitcher = following.ids.get("switcher-bar");
  followingSwitcher.click();
  assert.equal(followingSwitcher.attributes["aria-expanded"], "true");
  bridge({ action: "launch" });
  await pinned.poll();
  await following.poll();
  await settle();
  const banner = pinned.ids.get("live-banner");
  assert.equal(rows().find((row) => row.dataset.runId === historyId).attributes["aria-pressed"], "true");
  assert.equal(banner.hidden, false);
  assert.equal(banner.textContent, "有 2 个运行中任务 — 点击切换");
  assert.equal(pinned.ids.get("reply").hidden, false);
  assert.equal(following.ids.get("stream").hidden, false);
  assert.equal(following.ids.get("live-banner").hidden, true);
  assert.equal(following.ids.get("detail-title").textContent, "3 / project");
  assert.equal(followingSwitcher.attributes["aria-expanded"], "true");
  banner.click();
  assert.equal(pinned.ids.get("detail-title").textContent, "3 / project");
  assert.equal(pinned.ids.get("stream").hidden, false);
  assert.equal(banner.hidden, true);
  assert.equal(rows()[0].attributes["aria-pressed"], "true");
});
""", {"launch": launch})

    def test_etag_ignores_poll_time_and_tracks_contents_and_filters(self):
        _, directory = self.add_run()
        events = directory / "events.jsonl"
        events.write_bytes(line({"type": "thread.started"}))
        query = [("scope", "all"), ("workspaceUri", "file:///a"), ("workspaceUri", "file:///b")]
        with mock.patch.object(monitor.live_state, "utc_timestamp", side_effect=["first", "second"]):
            page, headers = self.json("/api/runs", query=query)
            self.assertEqual(page["as_of"], "first")
            first = headers["ETag"]
            self.assertRegex(first, r'^"[0-9a-f]+"$')
            idle, body = self.get("/api/runs", query=query[::-1], status=304, headers={"If-None-Match": first})
            self.assertEqual(body, b"")
            self.assertEqual(idle["ETag"], first)
        changed_filter, _ = self.get("/api/runs", query=query + [("limit", "1")], headers={"If-None-Match": first})
        self.assertNotEqual(changed_filter["ETag"], first)
        with events.open("ab") as out:
            out.write(line({"type": "turn.started"}))
        _, headers = self.json("/api/runs", query=query, headers={"If-None-Match": first})
        second = headers["ETag"]
        self.assertNotEqual(first, second)
        live_path = directory / "live.json"
        live = json.loads(live_path.read_bytes())
        live_path.write_text(json.dumps(dict(live, revision=2)), encoding="utf-8")
        page, headers = self.json("/api/runs", query=query, headers={"If-None-Match": second})
        self.assertNotEqual(second, headers["ETag"])
        self.assertEqual(page["runs"][0]["revision"], 2)

    def test_runs_etag_changes_when_only_the_public_title_changes(self):
        _, directory = self.add_run()
        query = {"scope": "all"}
        page, headers = self.json("/api/runs", query=query)
        self.assertIsNone(page["runs"][0]["title"])
        live_path = directory / "live.json"
        record = json.loads(live_path.read_bytes())
        record["title"] = "# curl -u user:title-canary"
        live_path.write_text(json.dumps(record), encoding="utf-8")
        page, updated = self.json("/api/runs", query=query, headers={"If-None-Match": headers["ETag"]})
        self.assertNotEqual(headers["ETag"], updated["ETag"])
        self.assertEqual(page["runs"][0]["revision"], 1)
        self.assertEqual(page["runs"][0]["title"], "curl -u [REDACTED]")

    def test_artifacts_apply_run_scope_and_read_only_methods(self):
        run_id, directory = self.add_run()
        path = f"/api/runs/{run_id}/artifacts"
        self.assertEqual(self.json(path, method="POST", status=404)[0], {"error": "not_found"})
        self.assertEqual(self.json("/api/runs/invalid/artifacts", status=400)[0], {"error": "invalid_run_id"})
        for query in ({}, {"conversationId": "other"}, {"workspaceUri": (self.temp / "other").as_uri()}):
            with self.subTest(query=query):
                self.assertEqual(self.json(path, query=query, status=404)[0], {"error": "not_found"})
        expected = {"v": 1, "run_id": run_id, "summary": None, "verification": None, "patch": None, "stderr": None}
        for query in ({"conversationId": "cid"}, {"workspaceUri": (directory.parent / "project").as_uri()}):
            self.assertEqual(self.json(path, query=query)[0], expected)

    def test_artifacts_etag_and_allowlisted_content_change_with_artifact_files(self):
        run_id, directory = self.add_run(phase="done")
        path = f"/api/runs/{run_id}/artifacts"
        query = {"scope": "all"}
        (directory / "summary.json").write_text(json.dumps({
            "status": "failed", "failure_summary": "OPENAI_API_KEY=summary-canary", "private": "omit",
        }), encoding="utf-8")
        verification = directory / "verification.json"
        verification.write_text(json.dumps({
            "ok": False, "argv": ["curl", "--user", "name:argv-canary"], "private": "omit",
        }), encoding="utf-8")
        patch = directory / "changes.patch"
        patch.write_bytes(b"+ OPENAI_API_KEY=patch-canary\n")
        (directory / "stderr.log").write_bytes(b"OPENAI_API_KEY=stderr-canary\n")

        payload, headers = self.json(path, query=query)
        tag = headers["ETag"]
        self.assertEqual(payload["run_id"], run_id)
        self.assertEqual(payload["summary"], {"status": "failed", "failure_summary": "OPENAI_API_KEY=[REDACTED]"})
        self.assertEqual(payload["verification"], {"ok": False, "argv": ["curl", "--user", "[REDACTED]"]})
        self.assertEqual(payload["patch"]["text"], "+ OPENAI_API_KEY=[REDACTED]\n")
        self.assertEqual(payload["stderr"]["text"], "OPENAI_API_KEY=[REDACTED]\n")
        cached, body = self.get(path, query=query, status=304, headers={"If-None-Match": tag})
        self.assertEqual(cached["ETag"], tag)
        self.assertEqual(body, b"")
        self.json(path, query=query, status=401, token=None, headers={"If-None-Match": tag})

        verification.write_text('{"ok":true}', encoding="utf-8")
        payload, headers = self.json(path, query=query, headers={"If-None-Match": tag})
        self.assertEqual(payload["verification"], {"ok": True})
        self.assertNotEqual(headers["ETag"], tag)
        tag = headers["ETag"]
        patch.write_bytes(b"+ changed\n")
        payload, headers = self.json(path, query=query, headers={"If-None-Match": tag})
        self.assertEqual(payload["patch"]["text"], "+ changed\n")
        self.assertNotEqual(headers["ETag"], tag)

    def test_list_cursor_and_parameter_errors(self):
        older, _ = self.add_run()
        newer, _ = self.add_run(2)
        params = {"scope": "all", "limit": 1}
        first, headers = self.json("/api/runs", query=params)
        second, second_headers = self.json("/api/runs", query=dict(params, cursor=first["next_cursor"]),
                                           headers={"If-None-Match": headers["ETag"]})
        self.assertEqual([run["run_id"] for run in first["runs"]], [newer])
        self.assertEqual([run["run_id"] for run in second["runs"]], [older])
        self.assertIsNone(second["next_cursor"])
        self.assertNotEqual(headers["ETag"], second_headers["ETag"])
        for key, values in (("scope", ["", "nearby"]), ("limit", ["", "0", "-1", "101", "a", "1.5"]),
                            ("cursor", ["", "malformed", "W10=", first["next_cursor"] + "!!"])):
            for value in values:
                with self.subTest(key=key, value=value):
                    error, _ = self.json("/api/runs", query={key: value}, status=400)
                    self.assertEqual(error, {"error": f"invalid_{key}"})
        self.assertEqual(self.events(newer, query={"scope": "other"}, status=400), {"error": "invalid_scope"})
        self.assertEqual(self.events("invalid", status=400), {"error": "invalid_run_id"})
        self.assertEqual(self.events("f" * 32, status=404), {"error": "not_found"})

    def test_scope_isolation_for_list_and_event_reads(self):
        match, _ = self.add_run(workspace="project/nested")
        other_workspace, _ = self.add_run(2, workspace="another")
        other_conversation, _ = self.add_run(3, conversation="different")
        neither, _ = self.add_run(4, conversation="different", workspace="another")
        uri = (self.temp / "project").as_uri()
        for query, expected in (
            ({"conversationId": "cid", "workspaceUri": [(self.temp / "unrelated").as_uri(), uri]},
             {match, other_workspace, other_conversation}),
            ({"conversationId": "cid"}, {match, other_workspace}),
            ({"workspaceUri": uri}, {match, other_conversation}),
            ({"conversationId": "missing", "workspaceUri": uri}, {match, other_conversation}),
            ({"conversationId": "cid", "workspaceUri": uri + "-suffix"}, {match, other_workspace}),
            ({"conversationId": "", "workspaceUri": uri + "-suffix"}, set()),
            ({}, set()),
            ({"scope": "all", "conversationId": "missing", "workspaceUri": uri},
             {match, other_workspace, other_conversation, neither}),
        ):
            with self.subTest(query=query):
                page, _ = self.json("/api/runs", query=query)
                self.assertEqual({run["run_id"] for run in page["runs"]}, expected)
                for run in (match, other_workspace, other_conversation, neither):
                    if run in expected:
                        self.assertEqual(self.events(run, query=query)["run_id"], run)
                    else:
                        self.assertEqual(self.events(run, query=query, status=404), {"error": "not_found"})

    def test_streaming_chunks_concurrent_commands_narration_and_reply(self):
        run_id, directory = self.add_run()
        events = directory / "events.jsonl"
        missing = self.events(run_id)
        self.assert_fields(missing, events=[], offset=0, next_offset=0, has_more=False, incomplete_tail=False,
                           generation=f"{run_id}:0:0", idle_s=None)
        commands = [line(item("item.started", "command_execution", id=key, status="in_progress", command=key))
                    for key in ("one", "two")]
        started = line({"type": "turn.started"}) + b"".join(commands)
        narration = line(item("item.completed", "agent_message", id="m1", text="阶段播报"))
        split = narration.index("阶".encode()) + 1
        events.write_bytes(started + narration[:split])
        self.assertEqual(self.events(run_id, query={"scope": "all", "generation": missing["generation"]},
                                     status=409), {"error": "reset_required"})
        first = self.events(run_id)
        self.assert_fields(first, next_offset=len(started), has_more=False, incomplete_tail=False)
        self.assertEqual([event["kind"] for event in first["events"]],
                         ["turn_started", "command_started", "command_started"])
        self.assertEqual([event["item_id"] for event in first["events"][1:]], ["one", "two"])
        cursor = {"scope": "all", "offset": first["next_offset"], "generation": first["generation"]}
        with events.open("ab") as out:
            out.write(narration[split:])
        middle = self.events(run_id, query=cursor)
        self.assert_fields(middle, offset=len(started), next_offset=len(started + narration), has_more=False)
        self.assert_fields(middle["events"][0], kind="agent_message", text="阶段播报", start_offset=len(started))
        completed = b"".join(line(item("item.completed", "command_execution", id=key, exit_code=0))
                             for key in ("two", "one"))
        reply = line(item("item.completed", "agent_message", id="m2", text="最终回复"))
        usage = line({"type": "turn.completed", "usage": {"input_tokens": 50, "cached_input_tokens": 10}})
        with events.open("ab") as out:
            out.write(completed + reply + usage)
        last = self.events(run_id, query=dict(cursor, offset=middle["next_offset"]))
        self.assert_fields(last, next_offset=events.stat().st_size, generation=first["generation"], has_more=False)
        self.assertEqual([event["kind"] for event in last["events"]],
                         ["command_completed", "command_completed", "agent_message", "turn_completed"])
        self.assertEqual([event["item_id"] for event in last["events"][:2]], ["two", "one"])
        self.assertEqual(last["events"][2]["text"], "最终回复")
        self.assertEqual(last["events"][3]["usage"]["cached_input_tokens"], 10)

    def test_pagination_drains_long_lines_and_marks_terminal_partial_tail(self):
        run_id, directory = self.add_run(phase="done")
        events = directory / "events.jsonl"
        record = line({"type": "thread.started"})
        oversized = b"x" * 1048577 + b"\n"
        complete = record * 150 + oversized + b"not-json\n"
        events.write_bytes(complete + b"{\"type\":")
        first = self.events(run_id)
        self.assert_fields(first, has_more=True, next_offset=128 * len(record), incomplete_tail=False)
        projected = list(first["events"])
        page = first
        for _ in range(8):
            if not page["has_more"]:
                break
            page = self.events(run_id, query={"scope": "all", "offset": page["next_offset"],
                                             "generation": first["generation"]})
            projected.extend(page["events"])
        self.assert_fields(page, has_more=False, next_offset=len(complete), incomplete_tail=True)
        self.assertEqual([event["kind"] for event in projected],
                         ["thread_started"] * 150 + ["oversized_event", "malformed_event"])
        self.assertEqual([event["start_offset"] for event in projected],
                         [0] + [event["end_offset"] for event in projected[:-1]])

    def test_invalid_offsets_and_generation_resets(self):
        run_id, directory = self.add_run()
        events = directory / "events.jsonl"
        source = line({"type": "thread.started"})
        events.write_bytes(source * 2)
        page = self.events(run_id)
        cursor = {"scope": "all", "generation": page["generation"]}
        for offset in ("", "-1", "1.2", "x", "1"):
            with self.subTest(offset=offset):
                self.assertEqual(self.events(run_id, query=dict(cursor, offset=offset), status=400),
                                 {"error": "invalid_offset"})
        events.write_bytes(source)
        self.assertEqual(self.events(run_id, query=dict(cursor, offset=page["next_offset"]), status=409),
                         {"error": "reset_required"})
        self.assertEqual(self.events(run_id)["generation"], page["generation"])
        replacement = directory / "next.jsonl"
        replacement.write_bytes(source * 2)
        replacement.replace(events)
        self.assertEqual(self.events(run_id, query=dict(cursor, offset=0), status=409), {"error": "reset_required"})
        self.assertNotEqual(self.events(run_id)["generation"], page["generation"])

    def test_large_projected_event_advances_cursor(self):
        run_id, directory = self.add_run()
        changes = [{"kind": "add", "path": f"{index:03d}-" + "文" * 340} for index in range(100)]
        change_event = line(item("item.completed", "file_change", id="large", changes=changes))
        following = line({"type": "turn.completed"})
        (directory / "events.jsonl").write_bytes(change_event + following)
        first = self.events(run_id)
        self.assert_fields(first, next_offset=len(change_event), has_more=True)
        event, = first["events"]
        self.assert_fields(event, kind="file_change_completed", changes=changes)
        second = self.events(run_id, query={"scope": "all", "offset": first["next_offset"],
                                           "generation": first["generation"]})
        self.assert_fields(second, next_offset=len(change_event + following), has_more=False)
        self.assertEqual([event["kind"] for event in second["events"]], ["turn_completed"])

    def test_symlink_fifo_and_unknown_file_are_inaccessible(self):
        run_id, directory = self.add_run()
        events = directory / "events.jsonl"
        canary = self.temp / "private-data"
        canary.write_bytes(line(item("item.completed", "agent_message", text="private-canary")))
        for substitute in (lambda: events.symlink_to(canary), lambda: os.mkfifo(events, 0o600)):
            substitute()
            self.assertEqual(self.events(run_id, status=404), {"error": "not_found"})
            registered, _ = self.json("/api/runs", query={"scope": "all"})
            self.assert_fields(registered["runs"][0], has_events=False, events_size=0, events_mtime=None)
            events.unlink()
        for filename in ("events.jsonl", "live.json", "private-data"):
            self.json(f"/api/runs/{run_id}/{filename}", status=404)

    def test_untrusted_text_stays_json_and_known_secret_patterns_are_redacted(self):
        run_id, directory = self.add_run()
        attack = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
        private = "private-secret-canary"
        lines = [
            item("item.completed", "agent_message", text=f"{attack} OPENAI_API_KEY={private}"),
            item("item.completed", "command_execution", command=f"cli --token {private}",
                 aggregated_output=f"Authorization: Bearer {private}\n{attack}"),
            item("item.completed", "file_change", changes=[{"kind": "add", "path": attack}]),
            {"type": "error", "message": attack},
        ]
        (directory / "events.jsonl").write_bytes(b"".join(line(value) for value in lines))
        headers, body = self.get(f"/api/runs/{run_id}/events", query={"scope": "all"})
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertNotIn(private.encode(), body)
        self.assertIn(b"[REDACTED]", body)
        narration, command, changes, error = json.loads(body)["events"]
        self.assertTrue(narration["text"].startswith(attack))
        self.assertIn(attack, command["output_preview"])
        self.assertEqual(changes["changes"][0]["path"], attack)
        self.assertEqual(error["message"], attack)

    def test_events_response_redacts_curl_credentials(self):
        run_id, directory = self.add_run()
        commands = ('curl --user "service:private-long-pass"', "curl -uservice:private-short-pass")
        (directory / "events.jsonl").write_bytes(b"".join(
            line(item("item.started", "command_execution", command=command)) for command in commands
        ))
        _, body = self.get(f"/api/runs/{run_id}/events", query={"scope": "all"})
        self.assertNotIn(b"private-long-pass", body)
        self.assertNotIn(b"private-short-pass", body)
        self.assertEqual([event["command"] for event in json.loads(body)["events"]],
                         ["curl --user [REDACTED]", "curl -u[REDACTED]"])


class MonitorStartupTests(TempDirTestCase):
    def test_registry_directory_precedence(self):
        app = self.temp / "app"
        executable = app / "sidecar_data" / "codex-orchestrator" / "codex_monitor"
        fallback = {"ANTIGRAVITY_EXECUTABLE_DATA_DIR": str(executable), "PLUGIN_DATA": str(executable)}
        suffix = Path("live_runs/v1")
        self.assertEqual(monitor.resolve_registry_dir(fallback), app / "plugin_data/codex-orchestrator" / suffix)
        app_override = self.temp / "app-override"
        values = dict(fallback, ANTIGRAVITY_APP_DATA_DIR=str(app_override))
        self.assertEqual(monitor.resolve_registry_dir(values), app_override / "plugin_data/codex-orchestrator" / suffix)
        plugin = self.temp / "other" / "codex-orchestrator"
        values["PLUGIN_DATA"] = str(plugin)
        self.assertEqual(monitor.resolve_registry_dir(values), plugin / suffix)
        override = self.temp / "explicit"
        values["CODEX_ORCH_PLUGIN_DATA"] = str(override)
        self.assertEqual(monitor.resolve_registry_dir(values), override / suffix)
        self.assertEqual(monitor.resolve_registry_dir({}), monitor.env.plugin_data_dir({}) / suffix)

    def test_main_fails_closed_without_port_or_token(self):
        for port, token in ((None, TOKEN), ("0", TOKEN), ("invalid", TOKEN), ("65536", TOKEN),
                            ("12345", None), ("12345", "   ")):
            variables = {key: value for key, value in (("ANTIGRAVITY_SIDECAR_WEB_PORT", port),
                         ("ANTIGRAVITY_SIDECAR_UI_TOKEN", token)) if value is not None}
            with self.subTest(port=port, token_present=bool(token)):
                result = subprocess.run([sys.executable, "-I", "-B", str(SIDECAR / "server.py")],
                                        cwd=self.temp, env=launch_env(**variables), capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"[sidecar] ANTIGRAVITY_SIDECAR_", result.stderr)
                self.assertNotIn(TOKEN.encode(), result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)

    def test_isolated_subprocess_from_tmp_and_clean_sigterm(self):
        command = [sys.executable, "-I", "-B", str(SIDECAR / "server.py")]
        transport = None
        inherited = ()
        try:
            port = unused_port()
        except PermissionError:
            # Keep the real isolated entry point, HTTP handler and signal loop under
            # test when the sandbox prohibits binding even a loopback listener.
            control, child_socket = socket.socketpair()
            self.addCleanup(control.close)
            self.addCleanup(child_socket.close)
            transport = SocketpairSubprocess(control)
            inherited = (child_socket.fileno(),)
            command[3:3] = ["-c", SOCKETPAIR_STARTUP]
            command.append(str(child_socket.fileno()))
            port = 8765
        variables = launch_env(ANTIGRAVITY_SIDECAR_WEB_PORT=str(port), ANTIGRAVITY_SIDECAR_UI_TOKEN=TOKEN,
                               CODEX_ORCH_PLUGIN_DATA=str(self.temp / "new-registry"))
        with subprocess.Popen(command, cwd="/tmp", env=variables, pass_fds=inherited,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0], "sidecar did not announce startup")
                self.assertEqual(child.stdout.readline().decode(), f"[sidecar] listening on 127.0.0.1:{port}\n")
                status, _, body = request(port, "/api/runs?scope=all", socketpair_server=transport)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["runs"], [])
                self.assertEqual(request(port, f"/api/runs?token={TOKEN}", token="wrong",
                                         socketpair_server=transport)[0], 401)
                child.terminate()
                stdout, stderr = child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0)
                self.assertEqual((stdout, stderr), (b"", b""))
                self.assertFalse((self.temp / "new-registry").exists())
            finally:
                if child.poll() is None:
                    child.kill()
