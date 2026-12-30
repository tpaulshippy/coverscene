#!/usr/bin/env python3
"""Guest-tab guard: keep the player tab in front of the guest Chrome
window (and the pointer parked out of the broadcast).

Why: the phone broadcast is a crop of the guest *display*, so whatever
tab is foreground in the guest window is what the phone sees, while
every CDP tool (control_server, live_sample) happily keeps driving
the player *target* even when another tab covers it. An stray
about:blank tab coming to the front therefore turned the phone video
uniform white while playback/control carried on unaffected.

Invariant enforced, once a player tab is claimed:
  * the claimed tab is the foreground tab of its window, and
  * no spare about:blank / chrome://newtab page target exists
    (the run-chrome-ext.bat seed, a re-launch against a running
    Chrome, or any window.open('')/Ctrl+T spare).

Detection is page-side: /json/list exposes no active-tab flag, but a
covered player tab reports document.visibilityState == 'hidden'.
Enforcement, after a short grace of consecutive hidden polls (so
navigation transients and manual tab clicks are not fought):
Page.bringToFront on the claimed target, Target.closeTarget on spare
blank targets (never non-blank pages, never the last page). On first
claim it also parks the pointer at the viewport's bottom-right
corner (see control_server._park_cursor for why there), and parks
the guest OS pointer over VNC at the display's bottom-right corner:
CDP mouseMoved moves only Chrome's internal hover position, NOT the
QEMU usb-tablet pointer -- and it is the tablet pointer that QEMU
composites into the framebuffer blood-stream broadcasts (verified
live 2026-12-29: `cursor:none` + CDP corner parks still left a
centre cursor on the phone; a VNC pointerEvent to the display
corner removed it). The VNC park repeats on an interval so a stray
viewer mouse left mid-frame is re-parked.

Runs alongside control_server/stream.sh/scan_title.sh over the same
CDP tunnel (CDP_PORT env, default 9223). TAB_GUARD=0 in the driver
scripts skips starting it; killing the daemon restores old behaviour.

Usage: CDP_PORT=9224 python3 tab_guard.py [--interval S] [--grace N]
                                            [--once] [--no-park]
                                            [--vnc-port N]
                                            [--vnc-password-file PATH]
                                            [--vnc-park-interval S]
                                            [--no-vnc-park]
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_nav_host import STREAMING_HOSTS, CDP  # noqa: E402

VIS_EXPR = ("(()=>JSON.stringify({vis: document.visibilityState,"
            " iw: innerWidth, ih: innerHeight}))()")

BLANK_PREFIXES = ("chrome://newtab",)


def _pages(targets):
    return [t for t in targets if t.get("type") == "page"]


def pick_player(targets, claimed_id=None):
    """The player target: the sticky claimed id while it still exists
    as a page (its URL transits about:blank during navigations), else
    the first page on a streaming host, else None (no claim yet --
    login/goto phase, guard stays hands-off)."""
    pages = _pages(targets)
    if claimed_id:
        for t in pages:
            if t.get("id") == claimed_id:
                return t
    for t in pages:
        url = t.get("url", "")
        if any(h in url for h in STREAMING_HOSTS):
            return t
    return None


def is_spare_blank(t):
    """A page target that can only ever be a stray foreground cover:
    never navigated anywhere useful."""
    url = t.get("url", "") or ""
    return (url in ("", "about:blank")
            or any(url.startswith(p) for p in BLANK_PREFIXES))


def decide(targets, claimed_id=None, hidden_ticks=0, visible_ticks=0,
           grace_ticks=3):
    """Pure enforcement decision for one tick.

    Returns {"player_id", "close_ids", "front"}. Spares close once
    either visibility state is sustained for grace_ticks (a lurking
    background blank is closed promptly; a foreground blank is closed
    together with fronting the player). Fronting (bringToFront) only
    fires on sustained-hidden. The last remaining page is never
    closed, and with no claimed player nothing happens at all.
    """
    player = pick_player(targets, claimed_id)
    if player is None:
        return {"player_id": None, "close_ids": [], "front": False}
    pages = _pages(targets)
    sustained = (hidden_ticks >= grace_ticks
                 or visible_ticks >= grace_ticks)
    close_ids = []
    if sustained and len(pages) > 1:
        close_ids = [t["id"] for t in pages
                     if t.get("id") != player["id"] and is_spare_blank(t)]
    return {"player_id": player["id"],
            "close_ids": close_ids,
            "front": hidden_ticks >= grace_ticks}


def _http_json(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}",
                                timeout=5) as r:
        return json.load(r)


def browser_ws(port):
    """Browser-level ws URL (for Target.closeTarget). Same tunnel
    port rewrite as cdp_load_ext.py: a guest-local URL carries the
    guest's own 9222, which the tunnel maps to our CDP_PORT."""
    ws_url = _http_json(port, "/json/version")["webSocketDebuggerUrl"]
    return ws_url.replace(":9222/", f":{port}/", 1)


def parse_vnc_password(text):
    """VNC password from a tart/QEMU log line `vnc://:PW@host` (the
    same extraction stream_capture.read_password does). None if absent.
    The password itself is never logged."""
    m = re.search(r"vnc://:([^@]*)@", text or "")
    return m.group(1) if m else None


def corner_point(width, height):
    """Display bottom-right corner: outside any broadcast crop (the
    crop lives inside the window), and the arrow glyph extends
    down/right of its hotspot so it falls off-frame there."""
    return (max(0, int(width) - 1), max(0, int(height) - 1))


class VncPointerPark:
    """Persistent vncdotool connection used only to send pointerEvent
    moves of the guest OS (usb-tablet) pointer to the display corner.
    Connects lazily, reconnects after any failure, never raises out
    of park() failure paths other than returning None."""

    def __init__(self, port, password_file):
        self.port = port
        self.password_file = password_file
        self.client = None

    def _connect(self):
        if self.client is not None:
            return self.client
        pw = parse_vnc_password(
            Path(self.password_file).read_text(encoding="utf-8"))
        if not pw:
            raise RuntimeError("no vnc password in password file")
        from vncdotool.api import connect
        client = connect(f"127.0.0.1::{self.port}", password=pw)
        client.refreshScreen()  # threaded proxy: settles the connect
        for _ in range(50):
            try:
                _ = client.screen.size
                break
            except Exception:
                time.sleep(0.1)
        self.client = client
        return client

    def park(self):
        """Move the OS pointer to the display corner; (x, y) or None."""
        try:
            client = self._connect()
            x, y = corner_point(*client.screen.size)
            client.pointerEvent(x, y, 0)
            return (x, y)
        except Exception:
            self.close()
            return None

    def close(self):
        if self.client is not None:
            try:
                self.client.disconnect()
            except Exception:
                pass
            self.client = None


async def enforce_once(port, st, grace_ticks=3, park_on_claim=True,
                       vnc_parker=None, vnc_park_interval_s=30.0):
    """One guard tick against live Chrome. `st` carries state across
    ticks: {"claimed_id", "hidden", "visible", "last_vnc_park"}.
    Returns an action summary dict (the unit-testable seam is the
    pure decide() above)."""
    targets = _http_json(port, "/json/list")
    player = pick_player(targets, st.get("claimed_id"))
    if player is None:
        st.update({"claimed_id": None, "hidden": 0, "visible": 0})
        return {"player_id": None, "close_ids": [], "front": False,
                "parked": False, "vnc_parked": None, "vis": None}
    new_claim = st.get("claimed_id") != player["id"]
    st["claimed_id"] = player["id"]

    async with CDP(player["webSocketDebuggerUrl"]) as cdp:
        await cdp.call("Runtime.enable")
        probe = json.loads(await cdp.eval(VIS_EXPR))
        hidden = probe.get("vis") != "visible"
        st["hidden"] = st.get("hidden", 0) + 1 if hidden else 0
        st["visible"] = 0 if hidden else st.get("visible", 0) + 1
        action = decide(targets, player["id"], st["hidden"],
                        st["visible"], grace_ticks)
        parked = False
        if action["front"]:
            await cdp.call("Page.enable")
            await cdp.call("Page.bringToFront")
        if new_claim and park_on_claim:
            # Park on claim so the broadcast starts cursor-free even
            # before any control_server wake flow runs (mirrors
            # control_server._park_cursor: bottom-right corner).
            try:
                await cdp.call(
                    "Input.dispatchMouseEvent", type="mouseMoved",
                    x=max(0, int(probe["iw"]) - 2),
                    y=max(0, int(probe["ih"]) - 2))
                parked = True
            except Exception:
                pass
    # OS-pointer park over VNC (the pointer QEMU composites into the
    # broadcast; CDP park above only moves Chrome's internal hover):
    # on claim, then periodically so a viewer mouse left mid-frame
    # is re-parked. Blocking vncdotool calls run in a thread.
    vnc_point = None
    if vnc_parker is not None and park_on_claim:
        now = time.monotonic()
        last = st.get("last_vnc_park")
        if (new_claim or last is None
                or now - last >= vnc_park_interval_s):
            vnc_point = await asyncio.to_thread(vnc_parker.park)
            if vnc_point is not None:
                st["last_vnc_park"] = now
    closed = []
    if action["close_ids"]:
        async with CDP(browser_ws(port)) as bcdp:
            for tid in action["close_ids"]:
                await bcdp.call("Target.closeTarget", targetId=tid)
                closed.append(tid)
    return {**action, "close_ids": closed, "parked": parked,
            "vnc_parked": (list(vnc_point) if vnc_point else None),
            "vis": probe.get("vis"), "new_claim": new_claim}


def _log(msg):
    print(f"[tabguard] {msg}", file=sys.stderr, flush=True)


DEFAULT_VNC_PASSWORD_FILE = str(
    Path.home() / ".cache" / "syft-restream" / "utm-trial" / "vnc.log")


async def run(args):
    port = int(os.environ.get("CDP_PORT", "9223"))
    parker = None
    if not args.no_vnc_park:
        parker = VncPointerPark(args.vnc_port, args.vnc_password_file)
    st = {"claimed_id": None, "hidden": 0, "visible": 0,
          "last_vnc_park": None}
    try:
        while True:
            try:
                a = await enforce_once(
                    port, st, grace_ticks=args.grace,
                    park_on_claim=not args.no_park,
                    vnc_parker=parker,
                    vnc_park_interval_s=args.vnc_park_interval)
            except Exception as exc:
                _log(f"tick failed: {exc!r}")
                a = None
            if a is not None:
                if a.get("new_claim"):
                    _log(f"claimed player {a['player_id'][:8]}... "
                         f"parked={a['parked']} "
                         f"vnc_parked={a.get('vnc_parked')}")
                elif a.get("vnc_parked"):
                    _log(f"re-parked OS pointer at {a['vnc_parked']}")
                if a["front"]:
                    _log("player hidden >= grace -> brought to front")
                if a["close_ids"]:
                    _log(f"closed spare blank tab(s): "
                         f"{[c[:8] for c in a['close_ids']]}")
            if args.once:
                print(json.dumps(a))
                return 0
            await asyncio.sleep(args.interval)
    finally:
        if parker is not None:
            parker.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--interval", type=float, default=1.0,
                    help="seconds between guard ticks (default 1.0)")
    ap.add_argument("--grace", type=int, default=3,
                    help="consecutive ticks a state must persist "
                         "before enforcing (default 3)")
    ap.add_argument("--once", action="store_true",
                    help="run one tick, print its action summary, exit")
    ap.add_argument("--no-park", action="store_true",
                    help="do not park the pointer on claim")
    ap.add_argument("--vnc-port",
                    type=int, default=int(os.environ.get("VNC_PORT", "5901")),
                    help="guest VNC port for OS-pointer parks (default 5901)")
    ap.add_argument("--vnc-password-file",
                    default=os.environ.get("VNC_PASSWORD_FILE",
                                           DEFAULT_VNC_PASSWORD_FILE),
                    help="file containing a vnc://:PW@ line (tart log or "
                         "QEMU vnc.log); default: QEMU utm-trial vnc.log")
    ap.add_argument("--vnc-park-interval", type=float, default=30.0,
                    help="seconds between OS-pointer re-parks (default 30)")
    ap.add_argument("--no-vnc-park", action="store_true",
                    help="disable OS-pointer parking over VNC")
    args = ap.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
