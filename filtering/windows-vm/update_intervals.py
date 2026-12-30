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

After a successful ``--filter`` push (never on ``--dry-run``), it also
best-effort upserts the pushed asset(s) into the broadcast library
registry (``../broadcast/library.json``); a registry failure warns on
stderr but never fails the push.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

import websockets

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from cdp_nav_host import page_ws  # noqa: E402

#: Broadcast library registry, upserted after a successful --filter push
#: (best-effort only -- a registry failure warns, never fails the push).
LIBRARY_PATH = HERE.parent / "broadcast" / "library.json"


def load_filter(path: Path, service: str | None = None,
                asset: str | None = None):
    """``(filter_dict, intervals_by_asset)`` for a filter file path."""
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
    return flt, intervals


def load_filter_file(path: Path, service: str | None = None,
                     asset: str | None = None) -> dict:
    _flt, intervals = load_filter(path, service, asset)
    return intervals


def _is_peacock_asset_page(url: str) -> bool:
    decoded = url.replace("%2F", "/").replace("%2f", "/").lower()
    return "peacocktv.com" in decoded and "/watch/asset/" in decoded


def library_entry(flt: dict, service: str, asset_id: str) -> dict:
    """One registry entry for a pushed asset, from the filter dict.

    Peacock URLs are stored as direct PLAYBACK urls
    (/watch/playback/vod/_/<uuid>): the /watch/asset/... detail page
    autoplays its trailer hero as the largest <video>, so library
    playback from that URL plays the trailer, never the feature
    (mirrors control_server._play_url_for_entry)."""
    url = flt.get("url")
    if isinstance(url, str) and url and _is_peacock_asset_page(url):
        url = f"https://www.peacocktv.com/watch/playback/vod/_/{asset_id}"
    elif not (isinstance(url, str) and url):
        if service == "disneyplus":
            url = f"https://www.disneyplus.com/play/{asset_id}"
        elif service == "peacock":
            url = f"https://www.peacocktv.com/watch/playback/vod/_/{asset_id}"
        else:
            url = None
    return {
        "service": service,
        "asset_id": asset_id,
        "title": str(flt.get("title") or ""),
        "season": flt.get("season"),
        "episode": flt.get("episode"),
        "year": flt.get("year"),
        "cuts": len(flt.get("segments") or []),
        "url": url,
    }


def upsert_library_entry(path, entry: dict) -> dict:
    """Upsert ``entry`` by (service, asset_id) in the registry at ``path``.

    Creates ``{"schema": 1, "entries": []}`` when the file is missing.
    Writes atomically (tmp + os.replace). Returns the registry data.
    Raises on an unreadable/misshapen existing file (callers that must
    not fail use :func:`update_library_registry`).
    """
    path = Path(path)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise ValueError(f"{path}: not a library registry "
                             '({"schema": 1, "entries": [...]})')
        data.setdefault("schema", 1)
    else:
        data = {"schema": 1, "entries": []}
    entries = data["entries"]
    for i, existing in enumerate(entries):
        if (isinstance(existing, dict)
                and existing.get("service") == entry.get("service")
                and existing.get("asset_id") == entry.get("asset_id")):
            entries[i] = entry
            break
    else:
        entries.append(entry)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return data


def update_library_registry(flt: dict, path=None) -> bool:
    """Best-effort registry upsert for every identifier in ``flt``.

    Returns True on success; on any failure prints a warning to stderr
    and returns False (a registry failure must never fail a push).
    """
    target = Path(path) if path is not None else LIBRARY_PATH
    try:
        for service, asset_id in (flt.get("identifiers") or {}).items():
            upsert_library_entry(
                target, library_entry(flt, str(service), str(asset_id)))
        return True
    except Exception as exc:
        print(f"warning: could not update library registry {target}: {exc}",
              file=sys.stderr)
        return False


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
    ap.add_argument("--no-registry", action="store_true",
                    help="push intervals only; skip the library registry "
                         "upsert (staging/spot-check pushes)")
    args = ap.parse_args()
    flt = None
    if args.filter:
        flt, intervals = load_filter(Path(args.filter), args.service, args.asset)
    else:
        intervals = load_intervals(Path(args.intervals))
    result = asyncio.run(amain(intervals, args.dry_run))
    if flt is not None and result == 0 and not args.dry_run:
        if args.no_registry:
            print("staging push (--no-registry): library registry not updated")
        else:
            # Successful --filter push: best-effort library registry upsert.
            update_library_registry(flt)
    sys.exit(result)


if __name__ == "__main__":
    main()
