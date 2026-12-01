"""Serve the read-only Antigravity Codex Monitor on loopback."""

import base64
import hashlib
import hmac
import json
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

scripts_dir = str(Path(__file__).resolve().parents[2] / "skills" / "codex-orchestrator" / "scripts")
if scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)

from codex_orch import env, live_events, live_state


_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/render.js": ("render.js", "application/javascript; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
}
_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'")
_ETAG_FIELDS = ("run_id", "revision", "phase", "liveness", "result", "events_size", "events_mtime", "title")


def resolve_registry_dir(environ=None):
    variables = os.environ if environ is None else environ
    plugin_data = variables.get("PLUGIN_DATA", "").strip()
    if not (variables.get("CODEX_ORCH_PLUGIN_DATA", "").strip()
            or (plugin_data and Path(plugin_data).expanduser().name == "codex-orchestrator")
            or variables.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()):
        executable_data = variables.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
        if executable_data:
            for ancestor in Path(executable_data).expanduser().parents:
                if ancestor.name == "sidecar_data":
                    return ancestor.parent / "plugin_data" / "codex-orchestrator" / "live_runs" / "v1"
    return env.plugin_data_dir(environ) / "live_runs" / "v1"


def _first(params, key, default=None):
    return params.get(key, (default,))[0]


def _decimal(value):
    if not value.isascii() or not value.isdecimal():
        raise ValueError("Expected an unsigned decimal integer")
    return int(value)


def _etag(filters, limit, cursor, page):
    key = [filters["scope"], filters["conversation_id"], sorted(filters["workspace_uris"]),
           limit, cursor, page["next_cursor"], [[run[field] for field in _ETAG_FIELDS] for run in page["runs"]]]
    return _etag_for_key(key)


def _etag_for_key(key):
    digest = hashlib.sha256(json.dumps(key, sort_keys=True, separators=(",", ":")).encode("ascii"))
    return f'"{digest.hexdigest()[:32]}"'


class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # The default traceback may include request-derived data or registry paths.
        pass


class MonitorHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def parse_request(self):
        if not super().parse_request():
            return False
        if self.command != "GET":
            self._json(405, {"error": "method_not_allowed"}, (("Allow", "GET"),))
            return False
        # BaseHTTPRequestHandler collapses leading slashes. Match the original target.
        self.path = self.requestline.split()[1]
        return True

    def send_error(self, code, message=None, explain=None):
        self._json(code, {"error": "invalid_request"})

    def _respond(self, status, body=None, mime=None, headers=()):
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        self.send_response(status)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if body is not None:
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body is not None and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, payload, headers=()):
        self._respond(status, json.dumps(payload, allow_nan=False).encode("ascii"),
                      "application/json; charset=utf-8", headers)

    def _conditional_json(self, payload, tag):
        headers = (("ETag", tag),)
        if self.headers.get("If-None-Match") == tag:
            self._respond(304, headers=headers)
        else:
            self._json(200, payload, headers)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in _STATIC:
            filename, mime = _STATIC[path]
            try:
                body = (self.server.static_dir / filename).read_bytes()
            except OSError:
                self._json(404, {"error": "not_found"})
                return
            headers = (("Content-Security-Policy", _CSP),) if path == "/" else ()
            self._respond(200, body, mime, headers)
            return

        parts = path.split("/")
        run_route = None
        if len(parts) == 5 and parts[:3] == ["", "api", "runs"] and parts[4] in {"events", "artifacts"}:
            segment = unquote(parts[3])
            if segment not in {"", ".", ".."} and not any(char in segment for char in "/\\\0"):
                run_route = parts[4]
        if path != "/api/runs" and run_route is None:
            self._json(404, {"error": "not_found"})
            return

        params = parse_qs(query, keep_blank_values=True)
        supplied = self.headers.get("X-Sidecar-Token", _first(params, "token", ""))
        if not hmac.compare_digest(supplied.encode("utf-8"), self.server.ui_token):
            self._json(401, {"error": "unauthorized"})
            return

        scope = _first(params, "scope", "current")
        if scope not in {"current", "all"}:
            self._json(400, {"error": "invalid_scope"})
            return
        filters = {"scope": scope, "conversation_id": _first(params, "conversationId"),
                   "workspace_uris": params.get("workspaceUri", ())}
        if run_route == "events":
            self._events(parts[3], params, filters)
        elif run_route == "artifacts":
            self._artifacts(parts[3], filters)
        else:
            self._runs(params, filters)

    def _runs(self, params, filters):
        try:
            limit = _decimal(_first(params, "limit", "100"))
            if not 1 <= limit <= 100:
                raise ValueError("Invalid limit")
        except ValueError:
            self._json(400, {"error": "invalid_limit"})
            return
        cursor = _first(params, "cursor")
        try:
            # Stage 1 decodes the cursor content. Require canonical URL-safe base64 on the wire.
            if cursor is not None and base64.urlsafe_b64encode(base64.urlsafe_b64decode(cursor)).decode() != cursor:
                raise ValueError("Invalid cursor encoding")
            page = live_state.list_runs(self.server.registry_dir, **filters, limit=limit, cursor=cursor,
                                        liveness_cache=self.server.liveness_cache)
        except ValueError:
            self._json(400, {"error": "invalid_cursor"})
            return
        self._conditional_json(page, _etag(filters, limit, cursor, page))

    def _artifacts(self, raw_run_id, filters):
        try:
            index, live = live_state.resolve_run_for_read(self.server.registry_dir, raw_run_id, **filters)
        except live_state.RunInvalidIdError:
            self._json(400, {"error": "invalid_run_id"})
            return
        except live_state.RunNotFoundError:
            self._json(404, {"error": "not_found"})
            return
        payload, fingerprint = live_events.read_run_artifacts(index, run_id=live["run_id"])
        tag = _etag_for_key([live["run_id"], live.get("revision"), live["phase"], fingerprint])
        self._conditional_json(payload, tag)

    def _events(self, run_id, params, filters):
        try:
            offset = _decimal(_first(params, "offset", "0"))
            index, live = live_state.resolve_run_for_read(self.server.registry_dir, run_id, **filters)
        except live_state.RunInvalidIdError:
            self._json(400, {"error": "invalid_run_id"})
            return
        except live_state.RunNotFoundError:
            self._json(404, {"error": "not_found"})
            return
        except ValueError:
            self._json(400, {"error": "invalid_offset"})
            return

        try:
            fd = live_state.open_attempt_file(index, "events.jsonl")
        except FileNotFoundError:
            self._json(200, {"v": 1, "run_id": run_id, "offset": 0, "next_offset": 0, "has_more": False,
                             "incomplete_tail": False, "events": [], "generation": f"{run_id}:0:0",
                             "idle_s": None, "as_of": live_state.utc_timestamp()})
            return
        except OSError:
            self._json(404, {"error": "not_found"})
            return

        try:
            options = {"run_id": run_id, "offset": offset, "expected_generation": _first(params, "generation"),
                       "continuation_cache": self.server.continuation_cache,
                       "terminal": live.get("phase") == "done" or live.get("recovered") is True}
            page = live_events.read_events_page(fd, **options)
            if page["has_more"] and page["next_offset"] == offset:
                # JSON escaping can make one bounded event larger than Stage 1's default page.
                page = live_events.read_events_page(fd, **options, max_events=1, max_response_bytes=2 * 1024 * 1024)
        except live_events.InvalidOffsetError:
            self._json(400, {"error": "invalid_offset"})
        except live_events.ResetRequiredError:
            self._json(409, {"error": "reset_required"})
        except OSError:
            self._json(404, {"error": "not_found"})
        else:
            self._json(200, page)
        finally:
            os.close(fd)


def create_server(registry_dir, *, token, port=0, static_dir=None):
    if not isinstance(token, str) or not token.strip():
        raise ValueError("A UI token is required")
    ui_token = token.encode("utf-8")
    server = MonitorServer(("127.0.0.1", port), MonitorHandler)
    server.registry_dir = Path(registry_dir)
    server.ui_token = ui_token
    server.static_dir = Path(static_dir) if static_dir is not None else Path(__file__).resolve().parent / "static"
    server.liveness_cache = {}
    server.continuation_cache = {}
    return server


def main():
    try:
        port = _decimal(os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", ""))
        if not 1 <= port <= 65535:
            raise ValueError("Invalid TCP port")
    except ValueError:
        print("[sidecar] ANTIGRAVITY_SIDECAR_WEB_PORT must be a TCP port in 1–65535", file=sys.stderr)
        return 1
    token = os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "")
    if not token.strip():
        print("[sidecar] ANTIGRAVITY_SIDECAR_UI_TOKEN is required", file=sys.stderr)
        return 1
    try:
        server = create_server(resolve_registry_dir(), token=token, port=port)
    except (OSError, ValueError, RuntimeError):
        print("[sidecar] could not initialize the loopback listener", file=sys.stderr)
        return 1

    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    with server:
        server.timeout = 0.25
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        print(f"[sidecar] listening on 127.0.0.1:{port}", flush=True)
        while not stopping:
            server.handle_request()
    return 0


if __name__ == "__main__":
    sys.exit(main())
