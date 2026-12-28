#!/usr/bin/env python3
"""Playback remote control for the guest streaming session (host side).

Small HTTP server (binds ONE address -- pass the Mac's Tailscale IPv4)
that drives the guest <video> element over the CDP tunnel:

  GET  /state            -> {"paused", "t", "dur", "title"} (guest tab title;
                              the player page shows it as the show name)
  POST /play  /pause  /toggle
  POST /skip?delta=10    (relative seek, seconds, may be negative)
  POST /seek?t=123       (absolute seek)

The iPhone player page (player.html, served on :8080) calls these on
:8081 with big touch buttons. Tailnet-only by bind address; anyone on
the tailnet can control playback -- acceptable for this POC, not a
public service. No credentials, no recording: pure CDP DOM control.
"""

import argparse
import asyncio
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_nav_host import CDP, page_ws  # noqa: E402

# Largest visible <video>, not the first in DOM: Disney+ keeps a hidden
# 0x0 preload <video> first (verified live 2026-12-28), so querySelector
# would drive/report that instead of the real player.
_BEST = ("[...document.querySelectorAll('video')].sort((a,b)=>{"
         "const ra=a.getBoundingClientRect(),rb=b.getBoundingClientRect();"
         "return rb.width*rb.height-ra.width*ra.height})[0]")

STATE_EXPR = ("(() => { const v = " + _BEST + ";"
              " return JSON.stringify({paused: v ? v.paused : null,"
              " t: v ? v.currentTime : null, dur: v ? v.duration : null,"
              " title: document.title}); })()")

_OPEN = "(()=>{const v=" + _BEST + "; if(!v) return 'no-video';"
_CLOSE = "return 'ok'})()"


def js_action(action, params):
    if action == "state":
        return STATE_EXPR
    if action == "play":
        return "(" + _BEST + ")?.play(); 'ok'"
    if action == "pause":
        return "(" + _BEST + ")?.pause(); 'ok'"
    if action == "toggle":
        return (_OPEN + "v.paused ? v.play() : v.pause();" + _CLOSE)
    if action == "skip":
        delta = float(params.get("delta", ["10"])[0])
        return (_OPEN
                + "v.currentTime=Math.min(Math.max(0,v.currentTime+(" + repr(delta)
                + ")),v.duration||v.currentTime+(" + repr(delta) + "));"
                + _CLOSE)
    if action == "seek":
        t = float(params.get("t", ["0"])[0])
        return (_OPEN
                + "v.currentTime=Math.min(Math.max(0," + repr(t)
                + "),v.duration||" + repr(t) + ");"
                + _CLOSE)
    return None


async def eval_js(expr):
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        return await cdp.eval(expr)


def handle(action, params):
    expr = js_action(action, params)
    if expr is None:
        return 404, {"error": "unknown action", "action": action}
    try:
        out = asyncio.run(eval_js(expr))
        if action != "state":
            out = asyncio.run(eval_js(STATE_EXPR))
        state = json.loads(out)
        return 200, {"ok": True, "action": action, **state}
    except Exception as exc:  # CDP tunnel down etc -- report, never crash server
        return 502, {"ok": False, "action": action, "error": repr(exc)}


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _dispatch(self):
        parsed = urlparse(self.path)
        action = parsed.path.strip("/").split("/")[0] or "state"
        code, payload = handle(action, parse_qs(parsed.query))
        self._reply(code, payload)
        print(f"[control] {self.command} {self.path} -> {code}", file=sys.stderr, flush=True)

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)  # buttons send no body; drain anyway
        self._dispatch()

    def do_OPTIONS(self):
        self._reply(204, {})

    def log_message(self, fmt, *args):
        pass  # keep stderr to our one-line summaries


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bind", required=True, help="address to bind (Tailscale IPv4)")
    ap.add_argument("--port", type=int, default=8081)
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"[control] listening http://{args.bind}:{args.port}/ (tailnet only)",
          file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
