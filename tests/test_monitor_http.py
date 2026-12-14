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
  style = {};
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
  focus(options) {
    this.focusOptions = options;
    this.ownerDocument.activeElement = this;
  }
  set textContent(value) { this.text = String(value); this.replaceChildren(); }
  get textContent() { return this.text + this.children.map((node) => node.textContent).join(""); }
  get childElementCount() { return this.children.length; }
  get parentNode() { return this.parent ?? null; }
  addEventListener(event, listener) { this.listeners[event] = listener; }
  dispatch(type, fields = {}) {
    return this.listeners[type]?.({ type, target: this, stopPropagation() {}, preventDefault() {}, ...fields });
  }
  click() { if (!this.disabled) return this.dispatch("click"); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  select() { this.focus(); }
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
    const focused = this.ownerDocument.activeElement;
    if (focused && this.children.some((node) => node.contains(focused))) {
      this.ownerDocument.activeElement = this.ownerDocument.body;
    }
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
  const clipboard = [];
  const timeouts = new Map();
  const intervals = new Map();
  let nextTimeout = 0;
  const context = vm.createContext({
    window, document, history, localStorage, URL, URLSearchParams, AbortController,
    navigator: { clipboard: { async writeText(text) { clipboard.push(text); } } },
    setTimeout(callback, delay) {
      const id = ++nextTimeout;
      timeouts.set(id, { callback, delay });
      return id;
    },
    setInterval(callback, delay) { intervals.set(delay, callback); },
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
  return { ids, history, window, document, navigator: context.navigator, requests, clipboard, themeVariables, runTimeout,
    loadDlc: () => vm.runInContext(fs.readFileSync(process.argv[1].replace(/app\.js$/, "dlc_jobs.js"), "utf8"), context),
    tickInterval: delay => intervals.get(delay)(),
    poll: vm.runInContext("poll", context), tickDispatch: vm.runInContext("tickDispatch", context) };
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

    def test_dispatch_projects_bounded_latest_tasks_and_keeps_snapshot_etag(self):
        directory = self.registry.parents[1]
        run_dir = self.temp / ("dispatch-" + TOKEN)
        run_dir.mkdir()
        summary_path = run_dir / "summary.json"
        latest = {
            "host_id": "gpu-" + TOKEN,
            "gpu_ids": [True, -1, "0", *range(34)],
            "job_state": "queued",
            "external_job_id": TOKEN + " " + "x" * 260 + " token=job-secret",
            "out_dir": "/output/" + TOKEN + "/" + "y" * 1024 + " password=out-secret",
            "attempt_dir": "/attempt/" + TOKEN + "/" + "z" * 1024 + " secret=attempt-secret",
            "last_log_line": "<img src=x onerror=alert(1)> api_key=log-secret " + TOKEN,
            "failure_kind": "password=reason-secret " + TOKEN,
            "cancel_reason": "Authorization: Bearer cancel-secret " + TOKEN,
            "started_at": 10, "finished_at": 20, "exit_code": 0, "last_log_change_at": float("inf"),
            "nodes": 2, "env": "private-env", "command": "private-command", "pid": 12,
            "pgid": 34, "submission_key": "private-submission",
        }
        summary = {
            "controller_alive": True, "created_at": 2, "updated_at": 30, "workspace_root": "/work/" + TOKEN,
            "task_counts": {"running": 1}, "active_tasks": [{"id": "legacy", "state": "running"}],
            "recent_failures": [{"id": "old-failure"}], "host_gpu_summary": {"a": {"free_gpus": 3}},
            "tasks": {
                **{f"done-{i:02}": {"state": "completed", "completed_host": "a"} for i in range(64)},
                "z-queued": {"state": "running", "attempts": [{"finished_at": 100, "host_id": "old-host"}, latest],
                             "retries_used": 1},
                "m-ready": {"state": "ready", "attempts": []},
                "b-blocked": {"state": "blocked_dep"},
                "a-failed": {"state": "failed", "attempts": [{"host_id": "z", "finished_at": 25}]},
                "y-other": {"state": "new-state"},
            },
        }
        legacy_dir = self.temp / "counts-only"
        legacy_dir.mkdir()
        (legacy_dir / "summary.json").write_text(json.dumps({
            "created_at": float("nan"), "task_counts": {"completed": 3, "custom": 1, "invalid": True},
        }))
        single_dir = self.temp / "single"
        single_dir.mkdir()
        single_id = TOKEN + " " + "t" * 300
        (single_dir / "summary.json").write_text(json.dumps({
            "controller_alive": False, "terminal": True, "task_counts": {"failed": 3},
            "tasks": [{"id": single_id, "state": "completed", "completed_host": "h"}],
        }))
        (directory / "dispatch_runs.json").write_text(json.dumps({"runs": {
            name: {"run_id": name, "run_dir": str(path)}
            for name, path in (("projected", run_dir), ("legacy", legacy_dir), ("single", single_dir))
        }}))

        summary_path.write_text(json.dumps(summary))
        query = {"scope": "all"}
        payload, headers = self.json("/api/dispatch", query=query)
        self.assertEqual(set(payload), {"runs", "leases", "active_count"})
        runs = {run["run_id"]: run for run in payload["runs"]}
        run = runs["projected"]
        self.assertTrue({
            "run_id", "queue_name", "workspace_root", "run_dir", "controller_alive", "terminal",
            "stale_controller", "task_counts", "hosts", "active_tasks", "recent_failures", "updated_at",
            "created_at", "controller_status", "task_total", "display_counts", "primary_task_id",
            "execution_hosts", "execution_host_count", "last_task_finished_at", "tasks",
            "tasks_truncated", "tasks_recorded",
        }.issubset(run))
        self.assertEqual(run["task_counts"], {"running": 1})
        self.assertEqual(run["active_tasks"][0]["state"], "running")
        self.assertEqual(run["recent_failures"][0]["id"], "old-failure")
        self.assertEqual(run["hosts"]["a"]["free_gpus"], 3)
        self.assertEqual(run["display_counts"], {
            "queued": 1, "ready": 1, "blocked_dep": 1, "failed": 1, "completed": 64, "new-state": 1,
        })
        self.assertEqual((run["controller_status"], run["task_total"]), ("alive", 69))
        self.assertIs(type(run["created_at"]), float)
        self.assertEqual((run["created_at"], run["last_task_finished_at"]), (2.0, 25.0))
        self.assertIsNone(run["primary_task_id"])
        self.assertEqual(run["execution_hosts"], ["a", "gpu-[REDACTED]", "z"])
        self.assertEqual(run["execution_host_count"], 3)
        self.assertEqual(run["execution_host_task_counts"]["a"], 64)
        self.assertTrue(run["tasks_truncated"])
        self.assertTrue(run["tasks_recorded"])
        self.assertEqual(len(run["tasks"]), 64)
        self.assertEqual([task["id"] for task in run["tasks"][:5]],
                         ["a-failed", "b-blocked", "z-queued", "m-ready", "done-00"])
        queued, ready = run["tasks"][2:4]
        self.assertEqual((queued["state"], queued["raw_state"], queued["job_state"]), ("queued", "running", "queued"))
        self.assertEqual((queued["attempt_count"], queued["retries_used"], queued["nodes"], queued["gpus"]), (2, 1, 2, 34))
        self.assertEqual(queued["gpu_ids"], list(range(32)))
        self.assertIs(type(queued["exit_code"]), int)
        self.assertEqual(queued["exit_code"], 0)
        self.assertIsNone(queued["last_log_change_at"])
        self.assertIn("<img src=x onerror=alert(1)>", queued["last_log_line"])
        for key, limit in (("external_job_id", 256), ("out_dir", 1024), ("attempt_dir", 1024)):
            self.assertEqual(len(queued[key]), limit)
            self.assertTrue(queued[key + "_truncated"])
        for key in ("env", "command", "pid", "pgid", "submission_key", "attempts"):
            self.assertNotIn(key, queued)
        self.assertEqual((ready["state"], ready["attempt_count"], ready["gpu_ids"]), ("ready", 0, []))
        for key in ("host", "external_job_id", "started_at", "finished_at", "exit_code", "out_dir", "attempt_dir"):
            self.assertIsNone(ready[key])
        self.assertFalse(ready["external_job_id_truncated"])
        serialized = json.dumps(payload)
        for secret in (TOKEN, "reason-secret", "cancel-secret", "log-secret", "job-secret", "out-secret",
                       "attempt-secret", "private-env", "private-command", "private-submission", "old-host"):
            self.assertNotIn(secret, serialized)
        legacy = runs["legacy"]
        self.assertEqual((legacy["controller_status"], legacy["task_total"]), ("unknown", 4))
        self.assertIsNone(legacy["created_at"])
        self.assertEqual(legacy["display_counts"], {"completed": 3, "custom": 1})
        self.assertEqual(legacy["tasks"], [])
        self.assertFalse(legacy["tasks_recorded"])
        self.assertTrue(legacy["tasks_truncated"])
        single = runs["single"]
        self.assertEqual((single["controller_status"], single["task_total"]), ("lost", 1))
        self.assertTrue(single["primary_task_id"].startswith("[REDACTED]"))
        self.assertEqual(len(single["primary_task_id"]), 256)
        self.assertEqual(single["display_counts"], {"completed": 1})

        conditional = {"If-None-Match": headers["ETag"]}
        self.assertEqual(self.get("/api/dispatch", query=query, headers=conditional, status=304)[1], b"")
        latest["external_job_id"] = "new-visible-job-id"
        summary_path.write_text(json.dumps(summary))
        updated, _ = self.json("/api/dispatch", query=query, headers=conditional)
        changed = next(run for run in updated["runs"] if run["run_id"] == "projected")
        self.assertEqual(changed["tasks"][2]["external_job_id"], "new-visible-job-id")
        self.assertFalse(changed["tasks"][2]["external_job_id_truncated"])

    def test_shipped_dispatch_detail_keeps_selection_on_polls_aging_and_scope_changes(self):
        directory = self.registry.parents[1]
        now = time.time()
        self.add_run(1, phase="done", workspace="project")
        fixtures = {
            "single": {
                "controller_alive": False, "terminal": True, "created_at": now - 70000, "updated_at": now,
                "tasks": {"train-single": {"state": "succeeded", "attempts": [{
                    "host_id": "hangzhou-dlc-ppu", "nodes": 2, "gpu_ids": list(range(8)),
                    "started_at": now - 69300, "finished_at": now - 49320, "exit_code": 0,
                    "external_job_id": "dlc-123", "out_dir": "/remote/results", "attempt_dir": "/remote/attempt",
                    "last_log_line": "<img src=x onerror=alert(1)>",
                }]}},
                "host_gpu_summary": {"hangzhou-dlc-ppu": {"backend": "batch_cli", "accelerator": "ppu",
                    "state": "ready", "free_pods": 2, "total_pods": 8, "pod_gpu": 8, "disk_free_gb": 21,
                    "probed_at": now, "warning": "quota changed"}},
            },
            "stale": {
                "queue_name": "stale queue", "controller_alive": False, "updated_at": now - 160 * 3600,
                "tasks": {**{f"done-{i}": {"state": "completed", "completed_host": "ulanqab"} for i in range(21)},
                          **{f"ready-{i}": {"state": "ready", "attempts": []} for i in range(8)}},
            },
            "crossing": {
                "queue_name": "crossing queue", "updated_at": now - 86400 + 180,
                "controller_alive": False, "tasks": {"waiting": {"state": "ready", "attempts": []}},
            },
            "active": {
                "queue_name": "active queue", "updated_at": now, "controller_alive": True,
                "tasks": {"waiting-job": {"state": "running", "attempts": [{
                    "job_state": "queued", "host_id": "ulanqab", "started_at": now - 60,
                }]}},
            },
            "foreign": {
                "queue_name": "foreign queue", "controller_alive": False, "updated_at": now,
                "terminal": True, "tasks": {"failed-job": {"state": "failed", "attempts": [{
                    "failure_kind": "quota exhausted", "exit_code": 3, "host_id": "other-host",
                    "out_dir": "/foreign-output/" + "x" * 1024, "external_job_id": "foreign-job-id",
                }]}},
            },
            "old-finished": {"queue_name": "old finished", "terminal": True, "updated_at": now - 90000},
        }
        entries = {}
        for name, summary in fixtures.items():
            run_dir = self.temp / (name + "'path")
            run_dir.mkdir()
            (run_dir / "summary.json").write_text(json.dumps(summary))
            entries[name] = {"run_id": name, "run_dir": str(run_dir), "workspace_root": str(self.temp),
                             "conversation_id": "other" if name == "foreign" else "cid"}
        (directory / "dispatch_runs.json").write_text(json.dumps({"runs": entries}))
        (directory / "dispatch_leases.json").write_text(json.dumps({"hosts": {"hangzhou-dlc-ppu": {
            entries["single"]["run_dir"]: {"run_id": "single", "gpu_ids": [0, 1]},
        }}}))

        def add_codex_run():
            self.add_run(2, phase="running", workspace="project")

        self.run_node_monitor(r"""
run(async () => {
  let blockAll;
  let failCurrent;
  let heldSignal;
  let release;
  let rejectCurrent;
  const page = boot(monitorUrl(), undefined, async (path, signal) => {
    if (blockAll && path.startsWith("/api/dispatch?scope=all")) {
      heldSignal = signal;
      await new Promise((resolve) => { release = resolve; });
    }
    if (failCurrent && path.startsWith("/api/dispatch?scope=current")) {
      await new Promise((_, reject) => { rejectCurrent = reject; });
    }
  });
  await settle();
  const { ids, document, window } = page;
  const list = ids.get("dispatch-content");
  const detail = ids.get("dispatch-detail");
  const tasks = ids.get("dispatch-tasks");
  const paths = ids.get("dispatch-paths");
  const byClass = (node, tag, cls) => node.querySelectorAll(tag).find((el) => el.classList.contains(cls));
  const card = (name) => list.querySelectorAll("button").find((el) => el.dataset.dispatchKey.endsWith("::" + name));
  const archive = () => byClass(list, "details", "dispatch-stale-group");
  const scope = (name) => button(page, "scopes", "scope", name);
  const dispatchRequests = () => page.requests.filter((entry) => entry.path.startsWith("/api/dispatch?"));
  assert.match(ids.get("dispatch-summary").textContent, /进行中 1 · 近24h结束 1 · 待核实 2/);
  assert.match(card("active").textContent, /排队中 1/);
  assert.doesNotMatch(card("active").textContent, /运行中 1/);
  assert.equal(card("active").querySelectorAll("span").find((el) => el.className === "dispatch-segment").dataset.tone, "warm");
  assert.equal(card("old-finished"), undefined);
  assert.equal(ids.get("detail").hidden, false);
  const selectedCodexRun = () => ids.get("runs").querySelectorAll("button")
    .find((el) => el.attributes["aria-pressed"] === "true");
  const initialCodexId = selectedCodexRun().dataset.runId;
  assert.match(card("single").textContent, /train-single全部完成已完成 1\/1任务结束于 13\.7h 前hangzhou-dlc-ppu/);
  assert.equal(archive().open, false);
  assert.equal(archive().children[0].textContent, "历史待核实 (1)");
  assert.match(card("stale").textContent, /已完成 21\/29就绪 8更新于 6\.7d 前ulanqab/);

  window.matchMedia = () => ({ matches: true });
  ids.get("switcher-bar").click();
  card("single").click();
  assert.equal(ids.get("detail").hidden, true);
  assert.equal(detail.hidden, false);
  assert.equal(ids.get("switcher-title").textContent, "train-single");
  assert.equal(ids.get("switcher-bar").attributes["aria-expanded"], "false");
  assert.equal(document.activeElement, ids.get("switcher-bar"));
  assert.equal(card("single").attributes["aria-pressed"], "true");
  assert.equal(tasks.querySelectorAll("details")[0].open, true);
  assert.match(ids.get("dispatch-detail-header").textContent, /全部完成.*已完成 1 \/ 1/);
  assert.equal(byClass(card("single"), "span", "dispatch-segment").dataset.tone, "good");
  assert.match(tasks.textContent, /train-singlehangzhou-dlc-ppu · 2×8 GPUsdlc-1235h 33m#1/);
  assert.match(tasks.textContent, /尝试\/退出码#1 \/ 0/);
  assert.match(tasks.textContent, /执行主机输出目录 \(out_dir\)\/remote\/results/);
  assert.equal(tasks.querySelectorAll("pre")[0].textContent, "<img src=x onerror=alert(1)>");
  assert.equal(tasks.querySelectorAll("img").length, 0);
  const copy = tasks.querySelectorAll("button").find((el) => el.attributes["aria-label"] === "复制远端 Job ID");
  await copy.click();
  assert.equal(page.clipboard.at(-1), "dlc-123");
  assert.equal(copy.textContent, "已复制");
  page.runTimeout(1600);
  assert.equal(copy.textContent, "复制");
  const tasksTab = button(page, "dispatch-tabs", "tab", "tasks");
  const hostsTab = button(page, "dispatch-tabs", "tab", "hosts");
  tasksTab.dispatch("keydown", { key: "ArrowRight" });
  assert.equal(hostsTab.attributes["aria-selected"], "true");
  assert.equal(document.activeElement, hostsTab);
  assert.match(ids.get("dispatch-hosts").textContent, /hangzhou-dlc-ppu1 项任务.*2 \/ 8 · 8 GPU\/Pod.*GPU 0, 1.*quota changed/);
  button(page, "dispatch-tabs", "tab", "paths").click();
  assert.equal(paths.hidden, false);
  const command = paths.querySelectorAll("code").find((el) => el.textContent.startsWith("remote_dispatch.sh"));
  assert.ok(command.textContent.endsWith("single'\\''path'"));

  archive().open = true;
  card("stale").click();
  assert.match(detail.textContent, /最后一次快照记录控制器已失联（最后更新于 6\.7d 前）。以下为当时状态，需核实远端作业。/);
  assert.match(detail.textContent, /已完成 21 \/ 29/);
  button(page, "dispatch-tasks", "filter", "waiting").click();
  const expanded = tasks.querySelectorAll("details").find((row) => !row.hidden);
  expanded.open = true;
  const focus = expanded.querySelectorAll("summary")[0];
  focus.focus();
  tasks.scrollTop = 42;
  bridge({ action: "addCodexRun" });
  await page.poll();
  await settle();
  assert.equal(dispatchRequests().at(-1).status, 304);
  assert.equal(detail.hidden, false);
  assert.equal(ids.get("detail").hidden, true);
  assert.equal(card("stale").attributes["aria-pressed"], "true");
  assert.equal(archive().open, true);
  assert.equal(expanded.open, true);
  assert.equal(document.activeElement, focus);
  assert.equal(tasks.scrollTop, 42);
  assert.equal(button(page, "dispatch-tasks", "filter", "waiting").attributes["aria-pressed"], "true");

  archive().open = false;
  card("crossing").click();
  const crossing = card("crossing");
  const row = tasks.querySelectorAll("details")[0];
  page.tickDispatch(Date.now() / 1000 + 240);
  assert.equal(archive().children[0].textContent, "历史待核实 (2)");
  assert.equal(archive().open, false);
  assert.ok(archive().contains(crossing));
  assert.equal(crossing.attributes["aria-pressed"], "true");
  assert.equal(detail.hidden, false);
  assert.equal(tasks.querySelectorAll("details")[0], row);
  assert.match(detail.textContent, /最后更新于 1\.0d 前/);

  scope("all").click();
  await settle();
  assert.equal(detail.hidden, false);
  assert.equal(card("crossing").attributes["aria-pressed"], "true");
  card("foreign").click();
  const truncatedCopy = tasks.querySelectorAll("button")
    .find((el) => el.attributes["aria-label"] === "复制执行主机输出目录 (out_dir)");
  assert.equal(truncatedCopy.disabled, true);
  assert.match(truncatedCopy.parentNode.textContent, /已截断/);
  button(page, "dispatch-tabs", "tab", "paths").click();
  assert.match(paths.textContent, /failed-job失败other-host · 退出码 3quota exhausted/);
  assert.match(detail.textContent, /foreign-job-id/);
  assert.match(detail.textContent, /\/foreign-output\//);
  assert.match(detail.textContent, /remote_dispatch\.sh status/);
  failCurrent = true;
  scope("current").click();
  assert.equal(detail.hidden, false);
  assert.equal(ids.get("dispatch-tabs").hidden, true);
  assert.match(ids.get("dispatch-detail-header").textContent, /正在读取所选范围的调度详情/);
  assert.equal(ids.get("switcher-title").textContent, "Dispatch");
  assert.doesNotMatch(detail.textContent, /foreign-job-id|foreign-output|foreign queue|remote_dispatch\.sh status/);
  await settle();
  assert.ok(rejectCurrent);
  rejectCurrent(new Error("request failed"));
  await settle();
  assert.equal(detail.hidden, false);
  assert.match(ids.get("dispatch-detail-header").textContent, /所选范围的调度详情读取失败/);
  assert.doesNotMatch(detail.textContent, /foreign-job-id|foreign-output|foreign queue|remote_dispatch\.sh status/);
  failCurrent = false;
  await page.poll();
  await settle();
  assert.equal(detail.hidden, true);
  assert.equal(ids.get("detail").hidden, false);
  assert.equal(card("foreign"), undefined);
  assert.equal(selectedCodexRun().dataset.runId, initialCodexId);

  blockAll = true;
  scope("all").click();
  await settle();
  assert.ok(release);
  scope("current").click();
  await settle();
  assert.equal(heldSignal.aborted, true);
  assert.match(dispatchRequests().at(-1).path, /scope=current/);
  assert.equal(dispatchRequests().at(-1).headers["If-None-Match"], undefined);
  card("single").click();
  release();
  await settle();
  assert.match(dispatchRequests().at(-1).path, /scope=all/);
  assert.equal(card("foreign"), undefined);
  assert.equal(detail.hidden, false);
  assert.equal(card("single").attributes["aria-pressed"], "true");
  ids.get("runs").querySelectorAll("button").find((el) => el.dataset.runId === initialCodexId).click();
  assert.equal(detail.hidden, true);
  assert.equal(ids.get("detail").hidden, false);
});
""", {"addCodexRun": add_codex_run})

    def test_dispatch_waiting_filter_and_live_focus_follow_visible_task_controls(self):
        run_dir = self.temp / "dispatch"
        run_dir.mkdir()
        now = time.time()
        summary = {"controller_alive": True, "updated_at": now, "tasks": {
            "execute": {"state": "running", "attempts": [{"external_job_id": "execute-job"}]},
            "remote-queue": {"state": "running", "attempts": [{"job_state": "queued", "external_job_id": "queue-job"}]},
            "ready": {"state": "ready"},
            "finished": {"state": "ok"},
        }}
        (self.registry.parents[1] / "dispatch_runs.json").write_text(json.dumps({"runs": {
            "dispatch": {"run_id": "dispatch", "run_dir": str(run_dir), "conversation_id": "cid"},
        }}))

        def write_summary():
            (run_dir / "summary.json").write_text(json.dumps(summary))

        def update_summary():
            summary["updated_at"] += 1
            write_summary()

        def remove_job_id():
            del summary["tasks"]["remote-queue"]["attempts"][0]["external_job_id"]
            update_summary()

        def remove_task():
            del summary["tasks"]["remote-queue"]
            update_summary()

        write_summary()
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const { ids, document } = page;
  ids.get("dispatch-content").querySelectorAll("button")[0].click();
  const tasks = ids.get("dispatch-tasks");
  const filters = () => tasks.querySelectorAll("button").filter((node) => node.dataset.filter);
  const visible = () => tasks.querySelectorAll("details").filter((row) => !row.hidden);
  const wait = () => button(page, "dispatch-tasks", "filter", "waiting");
  const waitingRow = () => visible().find((row) => row.dataset.taskId === "remote-queue");
  const jobCopy = () => waitingRow().querySelectorAll("button")
    .find((node) => node.attributes["aria-label"] === "复制远端 Job ID");
  const taskSummary = () => waitingRow().querySelectorAll("summary")[0];
  const assertFocus = (target) => {
    assert.equal(document.activeElement, target);
    assert.equal(target.focusOptions.preventScroll, true);
  };
  async function update(action = "updateSummary") {
    bridge({ action });
    await page.poll();
    await settle();
    assert.equal(page.requests.filter((entry) => entry.path.startsWith("/api/dispatch?")).at(-1).status, 200);
  }

  assert.match(ids.get("dispatch-detail-header").textContent, /运行中 1.*排队中 1.*就绪 1.*已完成 1/);
  assert.deepEqual(filters().map((node) => node.textContent), [
    "全部 4", "运行中 1", "异常 0", "等待中 2", "已完成 1",
  ]);
  button(page, "dispatch-tasks", "filter", "active").click();
  assert.deepEqual(visible().map((row) => row.dataset.taskId), ["execute"]);
  wait().click();
  assert.deepEqual(visible().map((row) => row.dataset.taskId).sort(), ["ready", "remote-queue"]);

  const firstFilter = wait();
  firstFilter.focus();
  await update();
  assert.notEqual(wait(), firstFilter);
  assertFocus(wait());
  assert.equal(wait().attributes["aria-pressed"], "true");

  waitingRow().open = true;
  taskSummary().focus();
  await update();
  assertFocus(taskSummary());
  assert.equal(waitingRow().open, true);

  jobCopy().focus();
  await update();
  assertFocus(jobCopy());
  await update("removeJobId");
  assert.equal(jobCopy(), undefined);
  assertFocus(taskSummary());
  await update("removeTask");
  assertFocus(button(page, "dispatch-tasks", "filter", "all"));

  const pathsTab = button(page, "dispatch-tabs", "tab", "paths");
  pathsTab.click();
  pathsTab.focus();
  await update();
  assert.equal(document.activeElement, pathsTab);
  assert.equal(pathsTab.attributes["aria-selected"], "true");
  const pathCopy = () => ids.get("dispatch-paths").querySelectorAll("button")
    .find((node) => node.attributes["aria-label"] === "复制CLI 查看命令");
  pathCopy().focus();
  await update();
  assertFocus(pathCopy());
});
""", {"updateSummary": update_summary, "removeJobId": remove_job_id, "removeTask": remove_task})

    def test_dispatch_reports_anomalies_omitted_from_task_and_legacy_details(self):
        now = time.time()
        fixtures = {
            "capped": {"tasks": {
                **{f"complete-{i}": {"state": ["done", "ok", "completed", "succeeded"][i % 4]}
                   for i in range(64)},
                "cancelled-task": {"state": "cancelled"},
                "canceled-task": {"state": "canceled"},
            }},
            "legacy": {"task_counts": {"failed": 1, "stalled": 2, "blocked_dep": 1, "cancelled": 1}},
            "clear": {"tasks": {"complete-task": {"state": "done"}}},
        }
        entries = {}
        for name, fixture in fixtures.items():
            run_dir = self.temp / name
            run_dir.mkdir()
            (run_dir / "summary.json").write_text(json.dumps({"updated_at": now, "terminal": True, **fixture}))
            entries[name] = {"run_id": name, "run_dir": str(run_dir), "conversation_id": "cid"}
        (self.registry.parents[1] / "dispatch_runs.json").write_text(json.dumps({"runs": entries}))
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const card = (id) => page.ids.get("dispatch-content").querySelectorAll("button")
    .find((node) => node.dataset.dispatchKey.endsWith("::" + id));
  const paths = page.ids.get("dispatch-paths");
  const showPaths = (id) => {
    card(id).click();
    button(page, "dispatch-tabs", "tab", "paths").click();
    return paths.textContent;
  };
  assert.match(card("capped").textContent, /已完成 64\/66/);
  const capped = showPaths("capped");
  assert.match(capped, /共 2 条异常或取消记录，当前显示 0 条。受 64 条任务明细上限影响，另有 2 条明细未显示。/);
  assert.doesNotMatch(capped, /暂无异常或取消记录/);
  const legacy = showPaths("legacy");
  assert.match(legacy, /共 5 条异常或取消记录，当前显示 0 条。另有 5 条明细未显示。/);
  assert.doesNotMatch(legacy, /暂无异常或取消记录|上限/);
  assert.match(showPaths("clear"), /暂无异常或取消记录/);
});
""")

    def test_missing_node_details_are_unknown_instead_of_zero(self):
        self.gpu_cluster.write_text(json.dumps({"version": "1", "hosts": {
            key: {"backend": "batch_cli", "work_root": "/example", "monitor_probe": "manual"}
            for key in ("unknown", "empty")
        }}))
        now = time.time()
        (self.registry.parents[1] / "cluster_gpu_cache.json").write_text(json.dumps({"hosts": {
            key: {"backend": "batch_cli", "state": "ready", "reachable": True,
                  "probed_at": now, "last_attempt_at": now, "total_gpus": 8, "free_gpus": 8,
                  "nodes_known": key == "empty", "node_details": [],
                  "warning": "GPU probe reported a warning" if key == "unknown" else None}
            for key in ("unknown", "empty")
        }}))
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const rows = page.ids.get("gpu-content").querySelectorAll("details");
  const unknown = rows.find(node => node.dataset.hostId === "unknown");
  const empty = rows.find(node => node.dataset.hostId === "empty");
  assert.match(unknown.textContent, /节点详情未知/);
  assert.doesNotMatch(unknown.textContent, /节点详情 0|GPU probe reported a warning/);
  assert.match(unknown.textContent, /节点明细查询未成功/);
  assert.match(empty.textContent, /节点详情 0/);
});
""")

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
        now = time.time()
        (other_dir / "summary.json").write_text(json.dumps({
            "queue_name": "other queue", "controller_alive": False, "updated_at": now,
        }))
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

  assert.match(dispatch.textContent, /daily运行中已完成 0\/1运行中 1/);
  const card = nodes(dispatch, "button", "dispatch-card")[0];
  card.click();
  assert.match(ids.get("dispatch-tasks").textContent, /任务明细未记录（仅保留汇总计数）/);
  assert.match(ids.get("dispatch-paths").textContent, /prior失败batch · 退出码 —quota exhausted/);
  assert.deepEqual(dispatch.querySelectorAll("strong").map((node) => node.textContent), ["daily"]);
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
  assert.match(dispatch.textContent, /other queue控制器失联/);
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

    def test_dlc_jobs_require_authentication_before_reads_or_refresh(self):
        with mock.patch.object(self.server.dlc_jobs, "snapshot", return_value={"jobs": []}) as snapshot:
            self.json("/api/dlc/jobs", token="wrong", status=401)
            snapshot.assert_not_called()
            self.assertEqual(self.json("/api/dlc/jobs")[0], {"jobs": []})
        with mock.patch.object(self.server.dlc_jobs, "trigger", return_value=True) as trigger:
            self.json("/api/dlc/jobs/refresh", method="POST", token="wrong", status=401)
            trigger.assert_not_called()
            self.assertTrue(self.json("/api/dlc/jobs/refresh", method="POST", status=202)[0]["started"])
            self.json("/api/dlc/jobs/stop", method="POST", status=404)
            self.assertEqual(trigger.call_count, 1)

    def test_dlc_panel_filters_safe_text_and_async_refresh(self):
        jobs = [{"id": name, "name": "<script>" + name, "status": status,
                 "region": "cn-shanghai", "requested_nodes": 2, "allocated_nodes": 1,
                 "requested_accelerators": 16, "accelerator": "GPU", "gpu_model": "Example Model",
                 "gpu_model_source": "quota_inventory", "pods": []}
                for name, status in (("job-running", "Running"), ("job-queued", "Queuing"), ("job-done", "Stopped"))]
        payload = {"enabled": True, "refreshing": False, "jobs": jobs, "regions": {}}
        def begin():
            payload["refreshing"] = True
            return True
        def finish():
            payload["refreshing"] = False
            jobs[1]["status"] = "Running"
        with mock.patch.object(self.server.dlc_jobs, "snapshot", side_effect=lambda: payload), \
             mock.patch.object(self.server.dlc_jobs, "trigger", side_effect=begin):
            self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  const { ids } = page;
  ids.get("dlc-filter").value = "active";
  page.loadDlc();
  await settle(); await settle();
  assert.ok(ids.get("dlc-content").textContent.includes("显示 2 / 3 项"));
  assert.ok(ids.get("dlc-content").textContent.includes("<script>job-running"));
  assert.ok(ids.get("dlc-content").textContent.includes("Example Model"));
  assert.equal(ids.get("dlc-content").querySelectorAll("script").length, 0);
  const row = ids.get("dlc-content").children[1];
  await page.tickInterval(5000);
  assert.equal(ids.get("dlc-content").children[1], row, "unchanged polling must preserve rows");
  ids.get("dlc-search").value = "job-queued";
  ids.get("dlc-search").dispatch("input");
  assert.ok(ids.get("dlc-content").textContent.includes("显示 1 / 3 项"));
  ids.get("dlc-search").value = "";
  ids.get("dlc-search").dispatch("input");
  const refresh = ids.get("dlc-refresh");
  let prevented = false;
  await refresh.dispatch("click", { preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(refresh.disabled, true);
  assert.equal(refresh.getAttribute("aria-busy"), "true");
  assert.equal(refresh.classList.contains("spinning"), true);
  const before = page.requests.filter(r => r.path === "/api/dlc/jobs/refresh").length;
  await refresh.click();
  assert.equal(page.requests.filter(r => r.path === "/api/dlc/jobs/refresh").length, before);
  bridge({action:"finish"});
  await page.tickInterval(5000);
  assert.equal(refresh.disabled, false);
  assert.equal(refresh.classList.contains("spinning"), false);
  assert.ok(ids.get("dlc-summary").textContent.includes("运行 2"));
  ids.get("dlc-filter").value = "all";
  ids.get("dlc-filter").dispatch("change");
  assert.ok(ids.get("dlc-content").textContent.includes("显示 3 / 3 项"));
});
""", {"finish": finish})

    def test_background_dlc_refresh_does_not_spin_manual_button(self):
        payload = {"enabled": True, "refreshing": True, "jobs": [], "regions": {}}
        def finish():
            payload["refreshing"] = False
        with mock.patch.object(self.server.dlc_jobs, "snapshot", side_effect=lambda: payload):
            self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  page.loadDlc();
  await settle(); await settle();
  const refresh = page.ids.get("dlc-refresh");
  assert.equal(refresh.disabled, true);
  assert.equal(refresh.getAttribute("aria-busy"), "true");
  assert.equal(refresh.classList.contains("spinning"), false);
  bridge({action:"finish"});
  await page.tickInterval(5000);
  assert.equal(refresh.disabled, false);
  assert.equal(refresh.classList.contains("spinning"), false);
});
""", {"finish": finish})

    def test_dlc_panel_hidden_when_not_configured(self):
        with mock.patch.object(self.server.dlc_jobs, "snapshot", return_value={"enabled": False}):
            self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  page.loadDlc();
  await settle(); await settle();
  assert.equal(page.ids.get("dlc-panel").hidden, true);
});
""")

    def test_static_assets_csp_and_dom_sinks(self):
        for route, filename, mime in (
            ("/", "index.html", "text/html; charset=utf-8"),
            ("/static/render.js", "render.js", "application/javascript; charset=utf-8"),
            ("/static/app.js", "app.js", "application/javascript; charset=utf-8"),
            ("/static/dlc_jobs.js", "dlc_jobs.js", "application/javascript; charset=utf-8"),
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
                        b'<script src="/static/dlc_jobs.js" defer></script>',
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

    def test_detail_inspector_can_collapse_and_release_space(self):
        self.run_node_monitor(r"""
run(async () => {
  const stored = new Map();
  const storage = { getItem: (key) => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value) };
  const page = boot(monitorUrl(), undefined, undefined, undefined, storage);
  const toggle = page.ids.get("detail-toggle");
  const workspace = page.ids.get("workspace");
  assert.equal(workspace.dataset.detailCollapsed, "true");
  assert.equal(toggle.textContent, "展开任务详情");
  assert.equal(toggle.attributes["aria-expanded"], "false");
  toggle.click();
  assert.equal(workspace.dataset.detailCollapsed, "false");
  assert.equal(toggle.attributes["aria-expanded"], "true");
  assert.equal(toggle.textContent, "收起任务详情");
  toggle.click();
  assert.equal(workspace.dataset.detailCollapsed, "true");
  assert.equal(page.ids.get("sidebar").dataset.open, "true");
  assert.equal(stored.get("codexMonitor.detailCollapsed"), "true");
  await settle();
});
""")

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
  assertPalette(page, "rosepine");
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

  for (const [preference, expected] of [["champagne", "champagne"], ["warm", "atelier"], ["toString", "rosepine"]]) {
    stored.set(key, preference);
    const reloaded = bootWithStorage();
    assertPalette(reloaded, expected);
    assertMenu(reloaded, false);
    if (preference === "warm") assert.equal(stored.get(key), "atelier");
  }
  await settle();
});
""")

    def test_palette_keyboard_navigation_moves_focus_before_committing(self):
        self.run_node_monitor(r"""
run(async () => {
  const key = "codexMonitor.palette";
  const stored = new Map([[key, "dawn"]]);
  const storage = { getItem: (name) => stored.get(name), setItem: (name, value) => stored.set(name, value) };
  const { ids, document } = boot(monitorUrl(), undefined, undefined, undefined, storage);
  const toggle = ids.get("palette-toggle");
  const menu = ids.get("palette-menu");
  const picker = toggle.parentNode;
  const options = menu.querySelectorAll("button");
  const assertFocus = (index) => assert.equal(document.activeElement, options[index]);
  const sendKey = (node, key, shiftKey = false) => {
    let handled = false;
    node.dispatch("keydown", { key, shiftKey, preventDefault() { handled = true; } });
    return handled;
  };
  assert.ok(options.every((option) => option.getAttribute("tabindex") === "-1"));
  toggle.click();
  assert.equal(menu.hidden, false);
  assertFocus(2);
  assert.equal(sendKey(menu, "Tab"), false);
  assert.equal(menu.hidden, true);

  assert.equal(sendKey(toggle, "ArrowUp"), true);
  assertFocus(4);
  assert.equal(sendKey(menu, "Tab", true), false);
  assert.equal(menu.hidden, true);
  assert.equal(sendKey(toggle, "ArrowDown"), true);
  assertFocus(0);
  for (const [key, destination] of [["ArrowUp", 4], ["ArrowDown", 0], ["ArrowDown", 1], ["End", 4], ["Home", 0]]) {
    assert.equal(sendKey(menu, key), true);
    assertFocus(destination);
    assert.deepEqual(options.map((option) => option.getAttribute("aria-checked")), ["false", "false", "true", "false", "false"]);
    assert.equal(document.documentElement.dataset.palette, "dawn");
    assert.equal(stored.get("codexMonitor.palette"), "dawn");
  }
  document.activeElement.click();
  assert.equal(document.documentElement.dataset.palette, "linear");
  assert.equal(stored.get(key), "linear");
  assert.equal(options[0].getAttribute("aria-checked"), "true");
  assert.equal(document.activeElement, toggle);
  assert.equal(menu.hidden, true);

  toggle.click();
  assert.equal(sendKey(document, "Escape"), true);
  assert.equal(menu.hidden, true);
  assert.equal(document.activeElement, toggle);

  const refresh = ids.get("refresh");
  toggle.click();
  picker.dispatch("focusout", { relatedTarget: options[1] });
  assert.equal(menu.hidden, false);
  refresh.focus();
  picker.dispatch("focusout", { relatedTarget: refresh });
  assert.equal(menu.hidden, true);
  assert.equal(document.activeElement, refresh);
  toggle.click();
  refresh.focus();
  document.dispatch("click", { target: refresh });
  assert.equal(menu.hidden, true);
  assert.equal(document.activeElement, refresh);
  await settle();
});
""")

    def test_copy_feedback_announces_restores_and_ignores_stale_requests(self):
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  const { ids, window, navigator, document } = page;
  const status = ids.get("sr-status");
  assert.equal(status.parentNode.className, "app-shell");
  assert.equal(status.getAttribute("role"), "status");
  assert.equal(status.getAttribute("aria-live"), "polite");
  assert.equal(status.getAttribute("aria-atomic"), "true");

  const { copyButton } = window.CodexMonitorRender;
  const copy = copyButton("run-123", "复制 Run ID");
  const feedback = (label, state) => {
    assert.equal(copy.textContent, label);
    assert.equal(copy.dataset.copyState, state);
    assert.equal(status.textContent, label);
  };
  await copy.click();
  assert.deepEqual(page.clipboard, ["run-123"]);
  feedback("已复制", "copied");
  page.runTimeout(1600);
  assert.equal(copy.textContent, "复制 Run ID");
  assert.equal(Object.hasOwn(copy.dataset, "copyState"), false);

  const writes = [];
  navigator.clipboard.writeText = () => new Promise((resolve, reject) => writes.push({ resolve, reject }));
  document.execCommand = (command) => {
    assert.equal(command, "copy");
    assert.equal(document.activeElement.value, "run-123");
    return false;
  };
  copy.focus();
  const earlier = copy.click();
  const later = copy.click();
  writes[1].reject();
  await later;
  feedback("复制失败", "error");
  assert.equal(document.activeElement, copy);
  writes[0].resolve();
  await earlier;
  feedback("复制失败", "error");
  page.runTimeout(1600);
  assert.equal(copy.textContent, "复制 Run ID");
  assert.equal(Object.hasOwn(copy.dataset, "copyState"), false);
  assert.equal(status.textContent, "复制失败");

  const pathCopy = copyButton("/dispatch/run-123");
  copy.focus();
  const runIdClick = copy.click();
  const pathClick = pathCopy.click();
  writes[3].resolve();
  await pathClick;
  assert.equal(pathCopy.textContent, "已复制");
  assert.equal(pathCopy.dataset.copyState, "copied");
  assert.equal(status.textContent, "已复制");
  writes[2].reject();
  await runIdClick;
  assert.equal(copy.textContent, "复制失败");
  assert.equal(copy.dataset.copyState, "error");
  assert.equal(pathCopy.textContent, "已复制");
  assert.equal(status.textContent, "已复制");
  page.runTimeout(1600);
  page.runTimeout(1600);
  assert.equal(pathCopy.textContent, "复制");
  assert.equal(copy.textContent, "复制 Run ID");
  assert.equal(Object.hasOwn(pathCopy.dataset, "copyState"), false);
  assert.equal(Object.hasOwn(copy.dataset, "copyState"), false);
  await settle();
});
""")

    def test_mobile_switcher_count_stays_with_selected_run_type_during_polling(self):
        run_dir = self.temp / "dispatch"
        run_dir.mkdir()
        archive_dir = self.temp / "archived-dispatch"
        archive_dir.mkdir()
        (self.registry.parents[1] / "dispatch_runs.json").write_text(json.dumps({"runs": {
            "pouch": {"run_id": "pouch", "run_dir": str(run_dir), "conversation_id": "cid"},
            "archived": {"run_id": "archived", "run_dir": str(archive_dir), "conversation_id": "cid"},
        }}))
        now = time.time()
        (run_dir / "summary.json").write_text(json.dumps({
            "queue_name": "Pouch500 泛化评测", "controller_alive": True,
            "created_at": now - 3600, "updated_at": now - 120,
        }))
        (archive_dir / "summary.json").write_text(json.dumps({
            "queue_name": "Archived run", "terminal": True, "updated_at": now - 600,
        }))
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  const { ids, window, document } = page;
  window.matchMedia = () => ({ matches: true });
  await settle();
  const codexCount = ids.get("run-count");
  const switcherCount = ids.get("switcher-count");
  assert.equal(codexCount.textContent, "0 项");
  assert.equal(switcherCount.textContent, "0 项");
  const card = ids.get("dispatch-content").querySelectorAll("button")
    .find((row) => row.className === "dispatch-card" && row.textContent.includes("Pouch500"));
  card.click();
  assert.equal(document.activeElement, ids.get("switcher-bar"));
  assert.equal(ids.get("switcher-title").textContent, "Pouch500 泛化评测");
  assert.equal(codexCount.textContent, "0 项");
  assert.equal(ids.get("dispatch-count").textContent, "1");
  assert.equal(switcherCount.textContent, "2 个调度");
  assert.equal(switcherCount.hidden, false);
  const header = ids.get("dispatch-detail-header");
  const metadata = header.querySelectorAll("span").find((node) => node.className === "dispatch-detail-time");
  const clock = header.querySelectorAll("span").find((node) => node.className === "dispatch-clock");
  const [updatedAt] = clock.querySelectorAll("time");
  assert.equal(metadata.querySelectorAll("time").length, 0);
  assert.deepEqual(metadata.children.map((node) => node.textContent), [
    "创建于 " + new Date((Number(updatedAt.dataset.ts) - 3480) * 1000).toLocaleString(),
    "更新于 " + new Date(Number(updatedAt.dataset.ts) * 1000).toLocaleString(),
  ]);
  const labels = metadata.textContent;
  page.tickDispatch(Number(updatedAt.dataset.ts) + 3600);
  assert.match(clock.textContent, /更新于 1\.0h 前/);
  assert.equal(metadata.textContent, labels);

  bridge({ action: "addCodex" });
  await page.poll();
  await settle();
  assert.equal(codexCount.textContent, "1 项");
  assert.equal(switcherCount.textContent, "2 个调度");
  const run = ids.get("runs").querySelectorAll("button").find((row) => row.className === "run");
  run.click();
  assert.equal(switcherCount.textContent, "1 项");
  assert.equal(switcherCount.hidden, false);
  await settle();
});
""", actions={"addCodex": self.add_run})

    def test_stylesheet_gates_hover_and_keeps_accessible_feedback_without_motion(self):
        _, body = self.get("/static/style.css", token=None)
        css = body.decode()

        def media(condition):
            return re.search(rf"^@media {re.escape(condition)} \{{\n(.*?)^\}}", css, re.M | re.S).group(1)

        hover = media("(hover: hover) and (pointer: fine)")
        reduced = media("(prefers-reduced-motion: reduce)")
        rest = css.replace(hover, "").replace(reduced, "")
        self.assertNotIn(":hover", rest)
        self.assertRegex(hover, r"\.event-command-shell > \.copy \{ opacity: 0; transform: scale\(0\.96\);")
        self.assertRegex(hover, r"\.event-command-shell:hover > \.copy \{ opacity: 1;")
        self.assertRegex(rest, r"\.event-command-shell > \.copy \{[^}]*opacity: 1;")
        self.assertRegex(rest, r"\.event-command-shell:focus-within > \.copy \{ opacity: 1;")
        self.assertRegex(rest, r"--cm-focus-ring: color-mix\(in srgb, var\(--cm-accent\) 62%, var\(--cm-fg\)\);")
        self.assertRegex(rest, r":focus-visible \{\s*outline: 2px solid var\(--cm-focus-ring\);\s*outline-offset: 1px;")
        self.assertRegex(rest, r":focus-visible \{\s*outline-offset: -2px;")
        self.assertRegex(reduced, r"\.event-command-shell > \.copy \{ transform: none;")
        self.assertRegex(reduced, r"\.event-command-shell:is\(:hover, :focus-within\) > \.copy \{ transform: none;")
        self.assertIn("transition: opacity 120ms ease", reduced)
        self.assertNotRegex(reduced, r"(?:animation|transition\s*:[^;]*transform)\b")
        self.assertRegex(rest, r'#refresh\[data-refreshing="true"\], \.gpu-probe-btn\.spinning \{[^}]*'
                               r"color: var\(--cm-live-text\);[^}]*border-color: var\(--cm-live-border\);")
        self.assertRegex(rest, r'\.copy\[data-copy-state="copied"\] \{[^}]*background: var\(--cm-good-bg\);')
        self.assertRegex(rest, r'\.copy\[data-copy-state="error"\] \{[^}]*background: var\(--cm-bad-bg\);')
        self.assertNotRegex(css, r"transition:\s*all\b")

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

    def test_shipped_monitor_preserves_host_managed_plugin_launch_url(self):
        self.add_run(phase="done")
        self.run_node_monitor(r"""
run(async () => {
  const token = process.argv[3];
  const url = "plugin://codex-orchestrator--codex_monitor-1234/?token=" +
    encodeURIComponent(token) + "&urlSync=1&conversationId=cid#runs";
  const page = boot(url, { previous: 7 });
  await settle();
  assert.equal(page.window.location.href, url);
  assert.deepEqual(page.history.state, { previous: 7 });
  assert.equal(page.requests[0].path, "/api/runs?scope=current&conversationId=cid");
  assert.equal(page.requests[0].headers["X-Sidecar-Token"], token);
  assert.equal(page.requests[0].status, 200);
  assert.equal(page.ids.get("run-count").textContent, "1 项");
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
            item("item.completed", "reasoning", id="r0", summary=[{"text": " \n"}]),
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
    if (category === "reasoning") assert.match(chip.textContent, /^思考\s*1$/);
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

  const leadingBlanks = R.renderEvent({ kind: "reasoning", text: "\n\n**Plan**\n\nBody" });
  assert.equal(leadingBlanks.children[0].textContent, "思考摘要 · Plan");
  assert.equal(leadingBlanks.children[1].querySelectorAll("p").at(-1).textContent, "Body");

  const heading = R.renderEvent({ kind: "reasoning", text: "**Factoring n²+n−2**" });
  assert.equal(heading.children[0].textContent, "思考摘要 · Factoring n²+n−2");
  assert.equal(heading.children[1].querySelectorAll("strong")[0].textContent, "Factoring n²+n−2");

  const truncated = R.renderEvent({ kind: "reasoning", text: "*Check* `render.js`", truncated: true });
  assert.equal(truncated.children[0].textContent, "思考摘要 · Check render.js");
  const note = truncated.children[1].children.at(-1);
  assert.equal(note.textContent, "已截断");
  assert.equal(note.dataset.tone, "warm");
});
""")

    def test_math_response_renders_native_mathml_in_reply_and_stream(self):
        _, run_dir = self.add_run(1, phase="done")
        response = (
            r"No. Suppose a nonzero solution exists, and divide \(a,b,c\) by their gcd so that \(\gcd(a,b,c)=1\). "
            r"Squares modulo \(3\) are \(0\) or \(1\), so \(a^2+b^2\equiv 0\pmod 3\) forces \(3\mid a\) and "
            r"\(3\mid b\). Thus \(9\mid a^2+b^2=3c^2\), which implies \(3\mid c\) as well. "
            r"This contradicts \(\gcd(a,b,c)=1\)."
        )
        (run_dir / "events.jsonl").write_bytes(b"".join(map(line, [
            {"type": "turn.started"},
            item("item.completed", "agent_message", id="m1", text=response),
            item("item.completed", "agent_message", id="m2", text=response),
            {"type": "turn.completed"},
        ])))
        self.run_node_monitor("const response = " + json.dumps(response) + ";\n" + r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const R = page.window.CodexMonitorRender;
  const reasoning = R.renderEvent({ kind: "reasoning", text: String.raw`Check \(x^2\) and $y_1$.` });
  const [summary, body] = reasoning.children;
  assert.equal(summary.textContent, "思考摘要 · Check x^2 and y_1.");
  assert.equal(summary.querySelectorAll("math").length, 0);
  assert.equal(body.querySelectorAll("math").length, 2);
  const displayReasoning = R.renderEvent({ kind: "reasoning", text: "$$\nx^2+y^2\n$$" });
  assert.equal(displayReasoning.children[0].textContent, "思考摘要 · x^2+y^2");

  button(page, "detail-tabs", "tab", "reply").click();
  await settle();
  const mathNS = "http://www.w3.org/1998/Math/MathML";
  for (const root of [R.renderMarkdown(response), page.ids.get("narrations-content"), page.ids.get("reply-content")]) {
    const maths = root.querySelectorAll("math");
    assert.equal(maths.length, 11);
    assert.ok(maths.every((math) => math.namespace === mathNS && !math.getAttribute("display")));
    assert.deepEqual(root.querySelectorAll("msup").map((node) => node.children.map((child) => child.textContent)),
      [["a", "2"], ["b", "2"], ["a", "2"], ["b", "2"], ["c", "2"]]);
    assert.equal(root.querySelectorAll("mi").filter((node) => node.textContent === "gcd"
      && node.getAttribute("mathvariant") === "normal").length, 2);
    const operators = root.querySelectorAll("mo").map((node) => node.textContent);
    assert.equal(operators.filter((value) => value === "∣").length, 4);
    assert.ok(operators.includes("≡"));
    const mod = root.querySelectorAll("mrow").find((node) => node.textContent === "(mod3)");
    assert.deepEqual(mod.children.map((node) => [node.tag, node.textContent, node.getAttribute("width")]),
      [["mspace", "", "0.5em"], ["mo", "(", null], ["mi", "mod", null], ["mspace", "", "0.25em"],
        ["mn", "3", null], ["mo", ")", null]]);
    assert.doesNotMatch(root.textContent, /\\(?:[()]|equiv|pmod|mid)/);
  }
});
""")

    def test_math_display_delimiters_and_latex_structures(self):
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const R = page.window.CodexMonitorRender;
  const root = R.renderMarkdown(String.raw`Before
   $$\frac{1}{2}+\sqrt{x}$$
Between
\[\sqrt[3]{y}+\binom{n}{k}\]
$$
\sum_{i=1}^n x_i+\lim_{x\to 0}x
$$
   \[
   \begin{pmatrix}a&b\\c&d\end{pmatrix}
   \]
After`);
  assert.deepEqual(root.children.map((node) => node.className || node.textContent),
    ["Before", "md-math-block", "Between", "md-math-block", "md-math-block", "md-math-block", "After"]);
  const [fraction, radicals, limits, matrix] = root.querySelectorAll("math");
  for (const math of [fraction, radicals, limits, matrix]) {
    assert.equal(math.getAttribute("display"), "block");
    assert.equal(math.parentNode.className, "md-math-block");
  }
  assert.equal(fraction.querySelectorAll("mfrac")[0].textContent, "12");
  assert.equal(fraction.querySelectorAll("msqrt")[0].textContent, "x");
  assert.equal(radicals.querySelectorAll("mroot")[0].textContent, "y3");
  assert.equal(radicals.querySelectorAll("mfrac")[0].getAttribute("linethickness"), "0");
  assert.deepEqual(limits.querySelectorAll("munderover")[0].children.map((node) => node.textContent), ["∑", "i=1", "n"]);
  assert.equal(limits.querySelectorAll("munder")[0].textContent, "limx→0");
  assert.deepEqual(matrix.querySelectorAll("mtd").map((node) => node.textContent), ["a", "b", "c", "d"]);
  assert.equal(matrix.querySelectorAll("mtr").length, 2);
  assert.deepEqual(matrix.querySelectorAll("mo").map((node) => node.textContent), ["(", ")"]);

  const inline = R.renderMarkdown(String.raw`**\(a^2_b*x\)** and \(\sum_i^n\).
- $$\frac{x}{y}$$ and \[\mathbb{R}+\alpha\]

| A | B |
| --- | --- |
\[\left| x \right|+\left\|y\right\|\] | $z_{i+1}$ |`);
  assert.equal(inline.querySelectorAll("math").length, 6);
  assert.ok(inline.querySelectorAll("math").every((node) => !node.getAttribute("display")));
  assert.equal(inline.querySelectorAll("strong")[0].querySelectorAll("math").length, 1);
  assert.deepEqual(inline.querySelectorAll("msubsup").map((node) => node.textContent), ["ab2", "∑in"]);
  assert.equal(inline.querySelectorAll("li")[0].querySelectorAll("math").length, 2);
  assert.match(inline.textContent, /ℝ\+α/);
  assert.deepEqual(inline.querySelectorAll("td").map((node) => node.textContent), ["|x|+‖y‖", "zi+1"]);

  const aligned = R.renderMarkdown(String.raw`\(\left.\begin{aligned}a&=b\\c&=d\end{aligned}\right]\)`);
  assert.deepEqual(aligned.querySelectorAll("mtd").map((node) => node.textContent), ["a", "=b", "c", "=d"]);
  assert.equal(aligned.querySelectorAll("mo").at(-1).textContent, "]");
  const commands = R.renderMarkdown(String.raw`\(\hat{x}+\underline{y}+\operatorname{argmax}+\text{<img src=x>}+\pmod{7}\)`);
  assert.equal(commands.querySelectorAll("mover")[0].getAttribute("accent"), "true");
  assert.equal(commands.querySelectorAll("munder")[0].getAttribute("accentunder"), "true");
  assert.equal(commands.querySelectorAll("mtext")[0].textContent, "<img src=x>");
  assert.equal(commands.querySelectorAll("img").length, 0);
  assert.match(commands.textContent, /argmax\+<img src=x>\+\(mod7\)/);
});
""")

    def test_math_preserves_currency_shell_code_and_source_line_boundaries(self):
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const R = page.window.CodexMonitorRender;
  const literals = ["$100 and $200", "$HOME", "awk $1", String.raw`\$5`, "$ x$", "$x $", "2$x$", "$x$5",
    "$x\n+y$", String.raw`\(x` + "\n" + String.raw`+y\)`];
  const root = R.renderMarkdown(literals.join("\n\n") + "\n\n" +
    "`\\(x^2\\)`\n\n```text\n$$x^2$$\n```\n\n~~~\n\\[y\\]\n~~~");
  assert.equal(root.querySelectorAll("math").length, 0);
  assert.deepEqual(root.querySelectorAll("p").map((node) => node.textContent),
    [...literals.map((value) => value.replace("\n", " ")), "\\(x^2\\)"]);
  assert.deepEqual(root.querySelectorAll("code").map((node) => node.textContent), ["\\(x^2\\)", "$$x^2$$", "\\[y\\]"]);
  const escaped = R.renderMarkdown(String.raw`\(x\\) gives an escaped closing marker. \(y\)`);
  assert.equal(escaped.querySelectorAll("math").length, 1);
  assert.equal(escaped.querySelectorAll("math")[0].textContent, "y");
});
""")

    def test_malformed_and_over_limit_math_falls_back_to_source(self):
        self.run_node_monitor(r"""
run(async () => {
  const page = boot(monitorUrl());
  await settle();
  const R = page.window.CodexMonitorRender;
  const delimited = (source) => "\\(" + source + "\\)";
  const malformed = [
    String.raw`\(\frac{1\)`,
    String.raw`\(\left(x\)`,
    String.raw`\(\begin{cases}x&y\end{matrix}\)`,
    String.raw`\(x^^2\)`,
    String.raw`\(\)`,
    String.raw`\(unclosed`,
    delimited("{".repeat(25) + "x" + "}".repeat(25)),
    delimited("x".repeat(2049)),
  ];
  const root = R.renderMarkdown(malformed.join("\n\n") + "\n\n$$\n\\frac{1\n$$");
  assert.equal(root.querySelectorAll("math").length, 0);
  assert.deepEqual(root.querySelectorAll("p").map((node) => node.textContent), [...malformed, "$$\n\\frac{1\n$$"]);
  const boundary = R.renderMarkdown(delimited("{".repeat(24) + "x" + "}".repeat(24)) + " " + delimited("x".repeat(2048)));
  assert.deepEqual(boundary.querySelectorAll("math").map((node) => node.textContent.length), [1, 2048]);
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
                # Background cache creation races with shutdown; only the empty task
                # response and clean process termination above are startup invariants.
            finally:
                if child.poll() is None:
                    child.kill()
