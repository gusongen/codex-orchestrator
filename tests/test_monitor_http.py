"""Exercise the monitor at its HTTP boundary with only the Python standard library."""

import http.client
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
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
  classList = { contains: (name) => this.className.split(/\s+/).includes(name) };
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
  prepend(...nodes) { this.insert(0, nodes); }
  replaceChildren(...nodes) {
    this.renders++;
    for (const node of this.children) node.parent = null;
    this.children = [];
    this.append(...nodes);
  }
  remove() {
    if (!this.parent) return;
    this.parent.children.splice(this.parent.children.indexOf(this), 1);
    this.parent = null;
  }
}

function boot(href, state, beforeFetch = async () => {}, computedBackground) {
  const ids = new Map();
  const themeVariables = new Map();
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
    addEventListener() {},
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
  const context = vm.createContext({
    window, document, history, URL, URLSearchParams, AbortController,
    setTimeout() {}, setInterval() {}, clearTimeout() {},
    async fetch(path, { headers, signal }) {
      await beforeFetch(path, signal);
      const { status, headers: responseHeaders, body } = bridge({ path, headers });
      requests.push({ path, headers, status });
      return { status, ok: status >= 200 && status < 300,
        headers: { get: (name) => responseHeaders[name] }, json: async () => JSON.parse(body) };
    },
  });
  if (computedBackground) {
    context.getComputedStyle = (element) => {
      assert.equal(element, document.documentElement);
      return { backgroundColor: computedBackground(themeVariables) };
    };
  }
  vm.runInContext(renderer, context, { filename: "render.js" });
  vm.runInContext(script, context, { filename: "app.js" });
  return { ids, history, window, document, requests, themeVariables, poll: vm.runInContext("poll", context) };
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


def request(port, path, *, method="GET", token=TOKEN, headers=None, socketpair_server=None):
    headers = dict(headers or {})
    if token is not None:
        headers["X-Sidecar-Token"] = token
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        if socketpair_server is not None:
            connection.sock, accepted = socket.socketpair()
            connection.sock.settimeout(4)
            socketpair_server.process_request(accepted, ("127.0.0.1", 0))
        connection.request(method, path, headers=headers)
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
        try:
            server = monitor.create_server(self.registry, token=TOKEN)
        except PermissionError:
            # Sandboxes can deny TCP binding but allow the real HTTP handler over a socket pair.
            with mock.patch.object(monitor.MonitorServer, "server_bind"), mock.patch.object(
                    monitor.MonitorServer, "server_activate"):
                server = monitor.create_server(self.registry, token=TOKEN)
            self.socketpair_server = server
        self.addCleanup(server.server_close)
        if self.socketpair_server is None:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(server.shutdown)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.port = server.server_address[1]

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
                        status, headers, body = self.get(message["path"], status=None, token=token, headers=headers)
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
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "BREW"):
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

    def test_antigravity_theme_switches_scheme_from_computed_background(self):
        self.run_node_monitor(r"""
run(async () => {
  const backgrounds = new Map([
    [undefined, "rgba(19, 21, 26, 1)"],
    ["#f7f7f8", "color(srgb 0.968627 0.968627 0.972549)"],
    ["#181a1f", "rgb(24, 26, 31)"],
    ["transparent", "rgba(255, 255, 255, 0)"],
  ]);
  const { window, document, themeVariables } = boot(
    monitorUrl(), undefined, undefined, (variables) => backgrounds.get(variables.get("--background")),
  );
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
  changeTheme({ ...dark, "--background": "transparent" });
  assert.equal(root.dataset.theme, "dark");
  changeTheme(light);
  assert.equal(root.dataset.theme, "light");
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
        set_fields(failed, title="Repair build", result={"status": "schema_error", "exit_code": 1})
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
  assert.match(rows()[2].textContent, /Refresh palette.*已完成/);
  assert.doesNotMatch(rows()[2].textContent, /未知/);
  assert.equal(rows()[2].querySelectorAll("svg")[0].attributes.viewBox, "0 0 100 4");
  assert.equal(rows()[2].querySelectorAll("rect").length, 2);
  assert.equal(ids.get("detail-title").textContent, "Ship monitor");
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

        def append_event():
            with events.open("ab") as stream:
                stream.write(line(item("item.completed", "command_execution", id="c2", command="sleep 20", exit_code=0)))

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
  assert.equal(ids.get("order-toggle").textContent, "正序");
  assert.deepEqual(types(), ["event-reasoning", "event-command", "event-file", "event-error"]);
  const shell = visible()[1];
  assert.deepEqual(shell.children.map((node) => node.tag), ["details", "button"]);
  const [command] = shell.children;
  assert.equal(command.querySelectorAll("summary")[0].querySelectorAll("button").length, 0);
  assert.match(command.querySelectorAll("summary")[0].textContent, /\$echo hi.*退出码 0.*3 B/);
  assert.doesNotMatch(command.querySelectorAll("summary")[0].textContent, /\/bin\/zsh/);
  command.open = true;
  assert.equal(command.querySelectorAll("pre")[0].textContent, '/bin/zsh -lc "echo hi"');
  assert.equal(command.querySelectorAll("pre")[1].textContent, "hi\n");
  assert.match(visible()[0].querySelectorAll("summary")[0].textContent, /思考摘要 · Plan approach/);
  assert.match(visible()[0].querySelectorAll("pre")[0].textContent, /Extra reasoning/);
  assert.match(ids.get("active-commands").textContent, /sleep 20/);
  assert.equal(ids.get("stream-indicator").textContent, "1");

  const before = page.requests.length;
  ids.get("order-toggle").click();
  assert.equal(ids.get("order-toggle").textContent, "倒序");
  assert.deepEqual(types(), ["event-error", "event-file", "event-command", "event-reasoning"]);
  assert.equal(command.open, true);
  for (const category of ["command", "reasoning", "error"]) {
    const chip = button(page, "event-filters", "filter", category);
    assert.match(chip.textContent, /1$/);
    chip.click();
    assert.deepEqual(types(), ["event-" + category]);
  }
  button(page, "event-filters", "filter", "all").click();
  ids.get("order-toggle").click();
  assert.equal(page.requests.length, before);

  const scroll = ids.get("stream-scroll");
  scroll.scrollHeight = 600;
  scroll.clientHeight = 100;
  scroll.scrollTop = 70;
  scroll.dispatch("scroll");
  assert.equal(ids.get("jump-bottom").hidden, false);
  bridge({ action: "appendEvent" });
  await page.poll();
  await settle();
  assert.equal(scroll.scrollTop, 70);
  assert.equal(visible().length, 5);
  assert.equal(ids.get("active-section").hidden, true);
  ids.get("jump-bottom").click();
  assert.equal(scroll.scrollTop, 600);
  assert.equal(ids.get("jump-bottom").hidden, true);
});
""", {"appendEvent": append_event})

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
            item("item.completed", "agent_message", id="m2", text=raw),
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
            "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-old b\n+new b\n",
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
  assert.match(ids.get("narrations").textContent, /过程播报 \(1\).*Working/);
  button(page, "reply-mode-toggle", "mode", "raw").click();
  assert.equal(reply.querySelectorAll("pre")[0].textContent, raw);
  button(page, "reply-mode-toggle", "mode", "rendered").click();
  assert.equal(reply.querySelectorAll("h1").length, 1);
  tab("artifacts").click();
  assert.equal(ids.get("artifacts").hidden, false);
  for (const pattern of [/验证失败/, /python3 -B -m unittest/, /策略 repo/, /工作目录 project/,
    /TDD RED/, /TDD GREEN/, /locked.py/, /long session/, /terminal error output/, /2.13M96.3% 命中/,
    /78.7K/, /30.8K \/ 12.5K/, /17 命令 \/ 02:56/]) assert.match(artifacts.textContent, pattern);
  const disclosures = artifacts.querySelectorAll("details");
  const [diff] = disclosures.filter((node) => node.classList.contains("diff-file"));
  assert.match(diff.querySelectorAll("summary")[0].textContent, /a\.py\+2-1/);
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
        self.assertEqual(self.json(path, method="POST", status=405)[1]["Allow"], "GET")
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
