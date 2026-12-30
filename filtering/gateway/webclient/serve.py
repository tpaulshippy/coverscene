"""BloodClone webclient status server (Phase-0 scaffold).

Stdlib-only. Serves exactly two things:

  * ``GET /`` (and ``/index.html``) — the static setup/status page.
  * ``GET /status.json`` — ``{"mode": ..., "engine": "ok"|"unreachable",
    "engine_url": "http://127.0.0.1:8765/health"}``

``/status.json`` probes the Blood engine health endpoint with a 0.5s
timeout on every request. "unreachable" is a normal Phase-0 state (the
engine is a separate lane and may be down while we only observe); it is
reported, never raised.

Listens on 127.0.0.1:8000 by default. Override with ``--host``/``--port``
arguments, or the ``WEBCLIENT_HOST`` / ``WEBCLIENT_PORT`` environment
variables (arguments win over env). Loopback-only is deliberate: this page
is meant to be opened on the Mac; the iPhone steps on it are instructions,
not something the phone fetches. Bind wider only if you understand why.
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_ENGINE_BASE_URL = "http://127.0.0.1:8765"
ENGINE_PROBE_TIMEOUT_SECONDS = 0.5

STATIC_DIR = Path(__file__).resolve().parent


def engine_health_url() -> str:
    """Blood health endpoint URL (env ``BLOODCLONE_ENGINE_URL`` may override
    the base; the default yields exactly the contract URL)."""
    base = (os.environ.get("BLOODCLONE_ENGINE_URL") or DEFAULT_ENGINE_BASE_URL).rstrip("/")
    if base.endswith("/health"):
        return base
    return f"{base}/health"


def probe_engine(url=None, timeout=ENGINE_PROBE_TIMEOUT_SECONDS) -> str:
    """Return ``"ok"`` if the engine health endpoint answers 2xx in time."""
    try:
        with urllib.request.urlopen(url or engine_health_url(), timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            return "ok" if 200 <= int(status) < 300 else "unreachable"
    except Exception:  # connection refused, timeout, HTTP error, garbage URL...
        return "unreachable"


def build_status() -> dict:
    """The exact /status.json payload. Keep keys to the contract shape."""
    health_url = engine_health_url()
    return {
        "mode": (os.environ.get("BLOODCLONE_MODE") or "observe").strip().lower() or "observe",
        "engine": probe_engine(health_url),
        "engine_url": health_url,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "BloodCloneWeb/0.1"

    def do_GET(self) -> None:
        # Route on the path only; query strings are ignored (no query API here).
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        if path == "/status.json":
            self._send_json(200, build_status())
        elif path in ("/", "/index.html"):
            self._send_file(STATIC_DIR / "index.html")
        else:
            self._send_json(404, {"error": "not found"})

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, file_path: Path) -> None:
        try:
            body = file_path.read_bytes()
        except OSError:
            self._send_json(404, {"error": "not found"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args) -> None:  # keep the terminal readable
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def make_server(host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True  # a stuck status probe must not block shutdown
    return server


def parse_host_port(argv=None):
    parser = argparse.ArgumentParser(description="BloodClone webclient status server")
    parser.add_argument("--host", default=None, help=f"bind host (default {DEFAULT_HOST}, env WEBCLIENT_HOST)")
    parser.add_argument("--port", type=int, default=None, help=f"bind port (default {DEFAULT_PORT}, env WEBCLIENT_PORT)")
    args = parser.parse_args(argv)

    host = args.host or os.environ.get("WEBCLIENT_HOST") or DEFAULT_HOST

    port = args.port
    if port is None:
        env_port = os.environ.get("WEBCLIENT_PORT")
        if env_port:
            try:
                port = int(env_port)
            except ValueError:
                parser.error(f"WEBCLIENT_PORT must be an integer, got {env_port!r}")
        else:
            port = DEFAULT_PORT
    if not (0 <= port <= 65535):
        parser.error(f"port out of range: {port}")
    return host, port


def main(argv=None) -> int:
    host, port = parse_host_port(argv)
    server = make_server(host, port)
    print(f"Serving BloodClone status page at http://{host}:{port}/ (status: /status.json)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
