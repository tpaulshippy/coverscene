#!/usr/bin/env python3
"""Push blackout intervals into the LIVE guest extension (no Chrome restart).

The bundled intervals.js is only read when the extension (re)loads, but
content.js merges chrome.storage.local `intervalsByAsset` over the
bundled values and listens for storage changes -- so writing the full
map to extension storage updates blackouts immediately, in the running
guest Chrome, and persists across restarts for this profile.

Usage: push either a filter file (the normal path --
``filtering/filter-file/filterfile.py`` parses .syft.json/.skp/.mcf) or, for
the legacy bundled workflow, intervals.js:

    python3 filtering/windows-vm/update_intervals.py --filter out.syft.json [--dry-run]
    python3 filtering/windows-vm/update_intervals.py [--intervals filtering/filter-extension/intervals.js]

It parses intervals.js with node, finds the BloodClone extension's
isolated CDP execution context(s) in the guest tab, writes
intervalsByAsset via chrome.storage.local.set, reads it back to
verify, and prints the content script's "intervals loaded" log line.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

import websockets

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from cdp_nav_host import page_ws  # noqa: E402


def load_filter_file(path: Path, service: str | None = None,
                     asset: str | None = None) -> dict:
    sys.path.insert(0, str(HERE.parent / "filter-file"))
    import filterfile

    flt = filterfile.parse_filter_text(
        Path(path).read_text(encoding="utf-8"), str(path))
    if asset:
        flt.setdefault("identifiers", {})[service or "peacock"] = asset
    intervals = filterfile.intervals_by_asset(flt)
    if not intervals:
        raise SystemExit(
            f"{path}: filter file has no playback asset identifiers; "
            "pass --asset <uuid> (and usually --service) to stamp one")
    return intervals


def load_intervals(path: Path) -> dict:
    js = ("const fs=require('fs');"
          "eval(fs.readFileSync(process.argv[1],'utf8'));"
          "console.log(JSON.stringify(globalThis.BLOODCLONE_INTERVALS));")
    out = subprocess.run(["node", "-e", js, str(path)],
                         capture_output=True, text=True, check=True)
    data = json.loads(out.stdout.strip().splitlines()[-1])
    if not isinstance(data, dict) or not data:
        raise SystemExit(f"no BLOODCLONE_INTERVALS parsed from {path}")
    return data


class CDP:
    def __init__(self, ws):
        self.ws = ws
        self.mid = 0
        self.contexts = {}
        self.logs = []

    def _note_event(self, msg):
        method = msg.get("method")
        if method == "Runtime.executionContextCreated":
            ctx = msg["params"]["context"]
            self.contexts[ctx["id"]] = ctx
        elif method == "Runtime.executionContextDestroyed":
            self.contexts.pop(msg["params"]["executionContextId"], None)
        elif method == "Runtime.consoleAPICalled":
            parts = []
            for a in msg["params"].get("args", []):
                parts.append(str(a.get("value", a.get("description", ""))))
            text = " ".join(parts)
            if "bloodclone" in text:
                self.logs.append(text)
        elif method == "Log.entryAdded":
            text = str(msg["params"].get("entry", {}).get("text", ""))
            if "bloodclone" in text:
                self.logs.append(text)

    async def call(self, method, **params):
        self.mid += 1
        mid = self.mid
        await self.ws.send(json.dumps(
            {"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self._note_event(msg)

    async def collect_contexts(self, seconds=2.0):
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        while loop.time() < end:
            try:
                msg = json.loads(await asyncio.wait_for(self.ws.recv(),
                                                        timeout=0.4))
            except asyncio.TimeoutError:
                continue
            self._note_event(msg)

    async def evaluate(self, expr, context_id=None):
        params = {"expression": expr, "returnByValue": True,
                  "awaitPromise": True}
        if context_id is not None:
            params["contextId"] = context_id
        res = await self.call("Runtime.evaluate", **params)
        r = res.get("result", {})
        if "exceptionDetails" in res:
            raise RuntimeError(f"evaluate failed: "
                               f"{res['exceptionDetails'].get('text')}")
        return r.get("value", r.get("description"))


async def amain(intervals: dict, dry_run: bool):
    summary = {k: len(v) for k, v in intervals.items()}
    print("intervals to push:", summary)
    if dry_run:
        print("dry-run: parsed OK, not touching guest Chrome")
        return 0
    payload = json.dumps({"intervalsByAsset": intervals})
    expr = ("(async () => {"
            " await chrome.storage.local.set(" + payload + ");"
            " const r = await chrome.storage.local.get('intervalsByAsset');"
            " return JSON.stringify(r); })()")
    async with websockets.connect(page_ws(),
                                  max_size=8 * 1024 * 1024) as ws:
        cdp = CDP(ws)
        await cdp.call("Runtime.enable")
        try:
            await cdp.call("Log.enable")
        except Exception:
            pass
        await cdp.collect_contexts(2.0)
        ext_ctx = [c for c in cdp.contexts.values()
                   if str(c.get("origin", "")).startswith("chrome-extension://")]
        if not ext_ctx:
            print("ERROR: no extension execution context found in guest "
                  "Chrome (extension not loaded? load it with "
                  "cdp_load_ext.py, then retry)", file=sys.stderr)
            return 2
        # Prefer contexts on the main page frame; fall back to all.
        main_frames = {c.get("auxData", {}).get("frameId")
                       for c in cdp.contexts.values()
                       if c.get("auxData", {}).get("isDefault")}
        on_main = [c for c in ext_ctx
                   if c.get("auxData", {}).get("frameId") in main_frames]
        targets = on_main or ext_ctx
        print(f"extension contexts: {[c['id'] for c in targets]} "
              f"(of {len(ext_ctx)} total)")
        ok = True
        for ctx in targets:
            raw = await cdp.evaluate(expr, context_id=ctx["id"])
            try:
                readback = json.loads(raw).get("intervalsByAsset", {})
            except Exception:
                print(f"ctx {ctx['id']}: unreadable read-back: {raw!r}")
                ok = False
                continue
            counts = {k: len(v) for k, v in readback.items()}
            match = counts == summary
            print(f"ctx {ctx['id']}: storage now {counts} "
                  f"{'MATCH' if match else 'MISMATCH vs pushed'}")
            ok = ok and match
        await cdp.collect_contexts(1.5)  # let the reload log line arrive
        for line in cdp.logs:
            print("guest console:", line[:300])
        return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--intervals",
                    default=str(HERE.parent / "filter-extension"
                                / "intervals.js"),
                    help="path to intervals.js (default: repo filter-extension/)")
    ap.add_argument("--filter", default=None,
                    help="filter file (.syft.json/.skp/.mcf) to push instead of intervals.js")
    ap.add_argument("--service", default=None,
                    help="service name when stamping --asset (peacock|disneyplus|hulu)")
    ap.add_argument("--asset", default=None,
                    help="playback asset UUID to stamp onto a filter file without identifiers")
    ap.add_argument("--dry-run", action="store_true",
                    help="parse the input and print counts only")
    args = ap.parse_args()
    if args.filter:
        intervals = load_filter_file(Path(args.filter), args.service, args.asset)
    else:
        intervals = load_intervals(Path(args.intervals))
    sys.exit(asyncio.run(amain(intervals, args.dry_run)))


if __name__ == "__main__":
    main()
