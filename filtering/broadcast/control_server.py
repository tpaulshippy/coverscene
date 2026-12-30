#!/usr/bin/env python3
"""Playback remote control for the guest streaming session (host side).

Small HTTP server (binds ONE address -- pass the Mac's Tailscale IPv4)
that drives the guest <video> element over the CDP tunnel:

  GET  /state            -> {"paused", "t", "dur", "title", "tab_visible", ...}
                              (guest tab title; the player page shows it as
                              the show name; tab_visible=false means another
                              guest tab is covering the player -- tab_guard
                              fronts it again)
  POST /play  /pause  /toggle
  POST /skip?delta=10    (relative seek, seconds, may be negative)
  POST /seek?t=123       (absolute seek)
  POST /rate?rate=4      (playback speed; re-applied after episode nav)
  POST /episode?n=2      (goto S1E<n>, bounded to the verified S1E1-S1E3 set)
  POST /episode?delta=1  (next/previous episode within that set)

STATE responses also carry episode {num, uuid, title} (from the guest
URL) and desired_rate (last /rate value, default 4.0).

The iPhone player page (player.html, served on :8080) calls these on
:8081 with big touch buttons. Tailnet-only by bind address; anyone on
the tailnet can control playback -- acceptable for this POC, not a
public service. No credentials, no recording: pure CDP DOM control.
"""

import argparse
import asyncio
import json
import re
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# cdp_nav_host lives in the shared windows-vm/ tooling (filtering/windows-vm/).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "windows-vm"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_nav_host import CDP, page_ws  # noqa: E402

# Largest visible <video>, not the first in DOM: Disney+ keeps a hidden
# 0x0 preload <video> first (verified live 2026-12-28), so querySelector
# would drive/report that instead of the real player.
_BEST = ("[...document.querySelectorAll('video')].sort((a,b)=>{"
         "const ra=a.getBoundingClientRect(),rb=b.getBoundingClientRect();"
         "return rb.width*rb.height-ra.width*ra.height})[0]")

# Shared seek-slider finder: mirrors extension findSlider (walk
# shadow roots; prefer data-qa=progress-bar.seekableRange; width>100).
# A light-DOM-only probe on Disney+ misses the real slider (it lives
# under <disney-web-player-ui> shadow DOM) and can match an unrelated
# slider whose valuemax is a chunk/buffered length -- which made the
# player-page clock show chunk duration instead of the whole title.
# Cached on window (element can disconnect at chunk swaps -> refind).
_FIND_SLIDER_JS = (
    "const findSlider = () => {"
    " if (window.__syftSlider && window.__syftSlider.isConnected) return window.__syftSlider;"
    " const roots = [document]; let fb = null; let fbBig = null;"
    " for (let i = 0; i < roots.length; i++) { const r = roots[i];"
    "  const cands = r.querySelectorAll ? r.querySelectorAll('[role=slider]') : [];"
    "  for (const el of cands) {"
    "   if (el.getAttribute('data-qa') === 'progress-bar.seekableRange')"
    "     { window.__syftSlider = el; return el; }"
    "   if (!fb && el.getBoundingClientRect().width >= 100) fb = el;"
    "   if (!fbBig && parseFloat(el.getAttribute('aria-valuemax')) >= 600) fbBig = el; }"
    "  if (r.querySelectorAll) r.querySelectorAll('*').forEach("
    "    el => { if (el.shadowRoot) roots.push(el.shadowRoot); });"
    " }"
    " return fb || fbBig; };"  # fallbacks NOT cached (only the qa slider is)
)

STATE_EXPR = ("(() => { const v = " + _BEST + "; " + _FIND_SLIDER_JS +
              " const s = findSlider();"
              " return JSON.stringify({paused: v ? v.paused : null,"
              " t: v ? v.currentTime : null, dur: v ? v.duration : null,"
              " rate: v ? v.playbackRate : null, url: location.href,"
              " pres_now: s ? parseFloat(s.getAttribute('aria-valuenow')) : null,"
              " pres_max: s ? parseFloat(s.getAttribute('aria-valuemax')) : null,"
              " tab_visible: document.visibilityState === 'visible',"
              " tab_focused: document.hasFocus(),"
              " vw: innerWidth, vh: innerHeight,"
              " title: document.title}); })()")

# Hide Disney+'s own player chrome (title bug top strip, seek bar +
# button bar bottom) in the broadcast capture. The controls live in
# shadow DOM under <disney-web-player-ui> as div.controls-header /
# div.controls-footer; inline opacity:0 !important hides them while
# keeping them mounted, so the AX clock nodes (_ax_clock_now) still
# resolve -- verified live (AX times + slider intact after hiding).
# Full-player containers are never hidden (would take the video).
# Re-applied on every AX fetch / episode goto / skip settle, since
# Disney remounts fresh control nodes when the mouse wakes them.
# v3 also injects a persistent opacity-0 stylesheet (never
# display/visibility -- nodes must stay mounted for AX) into the
# document head + every visited shadow root, so remounted/new-
# shadow-root controls are hidden at birth, and its observer
# re-hides scoped to the mutated root (new roots, container toggles).
# v4 also kills the overlay HOST gradient scrims
# (main-app-controls-overlay::before/::after -- the actual top/bottom
# fade pulses): a document-level rule for the host, plus a :host rule
# ONLY in that host's shadow root. Already-injected styles converge
# by textContent comparison on each visit/hide.
# v5 also hides the pointer itself (*{cursor:none!important} in BASE_CSS,
# so it lands in the document and every visited shadow root): the wake
# mousemove leaves the guest pointer parked wherever it fired, and that
# pointer is composited into the broadcast framebuffer -- over the page
# it must simply not exist. (Over Chrome's own UI the native cursor
# still shows, which is fine: that area is outside the broadcast crop.)
_HIDE_CHROME_EXPR = """(() => {
  const SEL = '.controls-header, .controls-footer';
  const OVERLAY_TAG = 'MAIN-APP-CONTROLS-OVERLAY';
  const BASE_CSS = '.controls-header,.controls-footer{opacity:0!important;pointer-events:none!important;transition:none!important;animation:none!important}*{cursor:none!important}';
  const DOC_CSS = 'main-app-controls-overlay::before,main-app-controls-overlay::after{opacity:0!important;pointer-events:none!important;transition:none!important;animation:none!important}';
  const HOST_CSS = ':host::before,:host::after{opacity:0!important;pointer-events:none!important;transition:none!important;animation:none!important}';
  const ensureStyle = (root, isOverlay) => {
    try {
      const overlay = !!isOverlay || !!(root && root.host && root.host.tagName === OVERLAY_TAG);
      const desired = BASE_CSS + (root === document ? DOC_CSS : (overlay ? HOST_CSS : ''));
      const existing = root.querySelector && root.querySelector('style[data-syft-chrome-hide]');
      if (existing) {
        if (existing.textContent !== desired) existing.textContent = desired;
        return;
      }
      const st = document.createElement('style');
      st.setAttribute('data-syft-chrome-hide', '');
      st.textContent = desired;
      const host = (root === document) ? (document.head || document.documentElement) : root;
      if (host) host.appendChild(st);
    } catch (e) {}
  };
  const hideInRoot = (root, isOverlay) => {
    let n = 0;
    ensureStyle(root, isOverlay);
    try {
      for (const el of root.querySelectorAll(SEL)) {
        const r = el.getBoundingClientRect();
        if (r.width > 0.9 * innerWidth && r.height > 0.5 * innerHeight) continue;
        if (el.style.getPropertyPriority('opacity') !== 'important') {
          el.style.setProperty('opacity', '0', 'important');
          el.style.setProperty('pointer-events', 'none', 'important');
        }
        n++;
      }
    } catch (e) {}
    return n;
  };
  const observeRoot = (root) => {
    try {
      if (!window.__syftChromeObserver || !window.__syftWatchedRoots) return;
      if (window.__syftWatchedRoots.has(root)) return;
      window.__syftWatchedRoots.add(root);
      window.__syftChromeObserver.observe(root, {childList: true, subtree: true, attributes: true, attributeFilter: ['style', 'class']});
    } catch (e) {}
  };
  const rootOf = (node) => {
    try { return (node && node.getRootNode) ? node.getRootNode() : document; }
    catch (e) { return document; }
  };
  const visit = (root, isOverlay) => {
    let n = hideInRoot(root, isOverlay);
    try {
      for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) { observeRoot(el.shadowRoot); n += visit(el.shadowRoot, el.tagName === OVERLAY_TAG); }
      }
    } catch (e) {}
    return n;
  };
  const hide = () => visit(document);
  const first = hide();
  // Version-gated reinstall so updated observer logic deploys live
  // on the next eval (no page reload). v5 = BASE_CSS cursor:none (see
  // header comment); the stylesheet converges by textContent either
  // way. v4 callback stays targeted:
  // it only re-hides, scoped to the mutated root (getRootNode()),
  // when header/footer actually mount/change, a container class
  // toggles, or a NEW shadow root appears (observe + style it via
  // visit, then hide only within that new root). Walking every
  // batch saturates guest CPU (v2-era note: Disney mutates
  // constantly -- observed ~0.34x effective playback while infected).
  // The injected stylesheet above hides header/footer from birth
  // in every visited root, so remounts under new shadow roots
  // never paint first; this callback is the backstop (e.g. inline
  // styles stripped, container toggles). v4 stylesheet also carries
  // the overlay-host ::before/::after scrim rules (document-level,
  // plus :host only in the overlay host's shadow root -- see
  // ensureStyle); existing v3 styles converge by textContent.
  var SYFT_CHROME_V = 5;
  if (window.__syftChromeObserverV !== SYFT_CHROME_V) {
    if (window.__syftChromeObserver) { try { window.__syftChromeObserver.disconnect(); } catch (e) {} }
    window.__syftWatchedRoots = new WeakSet();
    const obs = new MutationObserver((recs) => {
      try {
        const roots = new Set();
        const newRoots = [];
        for (var i = 0; i < recs.length; i++) {
          var r = recs[i];
          if (r.type === 'childList') {
            for (var j = 0; j < r.addedNodes.length; j++) {
              var n = r.addedNodes[j];
              if (n.nodeType !== 1) continue;
              try {
                if (n.shadowRoot && window.__syftWatchedRoots && !window.__syftWatchedRoots.has(n.shadowRoot)) {
                  observeRoot(n.shadowRoot);
                  newRoots.push([n.shadowRoot, n.tagName === OVERLAY_TAG]);
                } else if (n.classList && (n.classList.contains('controls-header') || n.classList.contains('controls-footer'))) {
                  roots.add(rootOf(r.target));
                } else if (n.querySelector && n.querySelector(SEL)) {
                  roots.add(rootOf(r.target));
                }
              } catch (e) {}
            }
          } else if (r.type === 'attributes' && r.target && r.target.classList
                     && (r.target.classList.contains('controls-header')
                         || r.target.classList.contains('controls-footer')
                         || r.target.classList.contains('controls-container'))) {
            roots.add(rootOf(r.target));
          }
        }
        roots.forEach((root) => hideInRoot(root));
        for (var k = 0; k < newRoots.length; k++) visit(newRoots[k][0], newRoots[k][1]);
      } catch (e) {}
    });
    window.__syftChromeObserver = obs;
    window.__syftChromeObserverV = SYFT_CHROME_V;
    try { obs.observe(document, {childList: true, subtree: true, attributes: true, attributeFilter: ['style', 'class']}); } catch (e) {}
    hide();
  }
  return 'hid:' + first;
})()"""

# Closed-captions toggle via the player's settings modal (verified
# live 2026-12-28): gear button (.settings-modal-control-button)
# opens the modal; the "Subtitles, <language|Off>" nav item's
# aria-label is the ground-truth state; its submenu rows are
# button[role=radio].subtitles-selection-list__button labeled
# Off / English / Espanol. The modal lives inside the (hidden)
# controls chrome, but DOM clicks work regardless of opacity.
_CC_WALK = ("function* walk(root){ for(const el of root.querySelectorAll('*'))"
             "{ yield el; if(el.shadowRoot) yield* walk(el.shadowRoot); } }")
_CC_GEAR_EXPR = ("(() => { " + _CC_WALK +
                 " for(const el of walk(document)){"
                 " if(el.tagName==='BUTTON' && (typeof el.className==='string')"
                 " && el.className.includes('settings-modal-control-button'))"
                 "{ el.click(); return 'gear'; } } return 'no-gear'; })()")
_CC_LABEL_EXPR = ("(() => { " + _CC_WALK +
                  " for(const el of walk(document)){"
                  " if(el.tagName==='BUTTON'"
                  " && (el.getAttribute('aria-label')||'').startsWith('Subtitles,'))"
                  " return el.getAttribute('aria-label'); } return ''; })()")
_CC_SUBSNAV_EXPR = ("(() => { " + _CC_WALK +
                    " for(const el of walk(document)){"
                    " if(el.tagName==='BUTTON'"
                    " && (el.getAttribute('aria-label')||'').startsWith('Subtitles,'))"
                    "{ el.click(); return 'subs-nav'; } } return 'no-nav'; })()")


def _cc_option_expr(text):
    return ("(() => { " + _CC_WALK +
            " for(const el of walk(document)){"
            " if(el.children.length===0 && (el.textContent||'').trim()==="
            + repr(text) +
            " && (typeof el.className==='string')"
            " && el.className.includes('subtitles-selection-list__label')){"
            " let t=el; for(let i=0;i<4&&t;i++){"
            " const role=(t.getAttribute&&t.getAttribute('role'))||'';"
            " if(t.tagName==='BUTTON'||/option|menuitem|radio/.test(role))"
            "{ t.click(); return 'clicked'; } t=t.parentElement; }"
            " el.click(); return 'clicked-span'; } }"
            " return 'not-found'; })()")

# Verified set only (first three episodes have scan intervals; episode
# navigation is bounded to these -- ep4+ would play unfiltered).
# Runtimes (Disney+ details) anchor the client's absolute clock display.
EPISODES = {
    1: ("2a2a3219-926d-44cc-9034-cbc35cc8b9fa", "Lightning Strikes", 3072),
    2: ("dcf1f258-5d4b-449b-92e2-f7f41f07795d", "Hot-Blooded", 2762),
    3: ("336aa7ca-7546-4dcc-8cb8-e5ca3e3128b9", "We Don't Touch, We Collide", 3271),
}
ALLOWED_RATES = [0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 8.0]
DESIRED_RATE = 4.0


def episode_for_url(url):
    for num, (uuid, title, runtime_s) in EPISODES.items():
        if uuid in (url or ""):
            return {"num": num, "uuid": uuid, "title": title,
                    "runtime_s": runtime_s}
    return None


_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def _parse_ax_clock(names, slider_max=None, ref_pos=None, slider_now=None):
    """Player presentation POSITION in seconds from AX time readouts.

    Disney+'s AX time node is a *remaining-time* readout (verified
    live: at presentation 213s with slider max 3012 the node reads
    2799 = 3012-213, while ArrowRight/Left seek forward/back normally).
    Convert via the Timeline slider's valuemax when available,
    choosing the candidate closest to the slider's own value
    (slider_now = presentation position, verified live) or, failing
    that, ref_pos (tracker estimate). The slider reference matters
    during ad pods: the ad-countdown node (e.g. "0:59") appears in the
    tree alongside the content remaining-time node, and with no
    tracker anchor (e.g. right after a seek) a most-common tie-break
    picks the ad countdown, yielding a wildly wrong position.
    Without slider_max, returns the most common raw candidate
    (legacy fallback)."""
    values = []
    for nm in names:
        m = _TIME_RE.match(nm.strip()) if nm else None
        if m:
            parts = [int(x) for x in m.groups() if x is not None]
            values.append(sum(p * 60 ** i for i, p in enumerate(reversed(parts))))
    if not values:
        return None
    if slider_max is None:
        return Counter(values).most_common(1)[0][0]
    positions = [slider_max - v for v in values if slider_max - v >= 0]
    if not positions:
        return None
    eff_ref = slider_now if slider_now is not None else ref_pos
    if eff_ref is not None:
        return min(positions, key=lambda p: abs(p - eff_ref))
    return slider_max - Counter(values).most_common(1)[0][0]


def _slider_max(nodes):
    for n in nodes:
        if (n.get("role") or {}).get("value") == "slider":
            for p in n.get("properties", []):
                if p.get("name") == "valuemax":
                    v = (p.get("value") or {}).get("value")
                    if isinstance(v, (int, float)):
                        return float(v)
    return None


def _slider_value(nodes):
    """Timeline slider's current value = presentation position (s).

    Verified live during an ad pod: slider value 515 while the tree
    contained both the ad countdown (0:59) and content remaining
    (41:36 -> position 516). Used as the disambiguating reference in
    _parse_ax_clock when the tracker has no anchor."""
    for n in nodes:
        if (n.get("role") or {}).get("value") == "slider":
            v = (n.get("value") or {}).get("value")
            if isinstance(v, (int, float)):
                return float(v)
    return None


def fetch_ax_clock():
    """Legacy AX-clock fetch, now served by the single-flight cache
    below (_ax_clock_cached -> _ax_clock_now, which pairs the AX
    sample with its video t_mid). Kept for direct AbsoluteTracker
    callers/tests that do not go through _enrich; production seeding
    in _enrich fetches outside TRACKER_LOCK via _ax_clock_cached_info
    and never reaches this path under the lock."""
    ax, _t_mid, _t2 = _ax_clock_cached()
    return ax


_AX_WAKE_S = 0.6
_AX_POLL_S = 0.04

# Pointer hygiene for the broadcast: player wakes need a real pointer
# move over the page (a centre mouseMoved mounts Disney+'s chrome / AX
# slider nodes -- verified live), but the guest pointer is composited
# into the framebuffer blood-stream broadcasts, so leaving it parked
# at the wake point puts a cursor in the middle of the phone video.
# Wake at the proven centre point (494,300 = centre of the 988x605
# guest viewport), then park at the viewport's bottom-right corner:
# the arrow glyph extends down/right of its hotspot, so parked there
# it falls off-frame / outside the crop. _hide_chrome_and_park runs
# the hide AFTER the park move, because that move itself re-wakes
# Disney's chrome. (The v5 cursor:none stylesheet in _HIDE_CHROME_EXPR
# hides the pointer over the page regardless of position; parking is
# the belt to that suspender, and covers fullscreen.)
# NOTE: this CDP park moves only Chrome's internal hover pointer.
# The guest OS (QEMU usb-tablet) pointer -- the one composited into
# the broadcast framebuffer -- is parked over VNC by tab_guard
# (VncPointerPark); CDP dispatchMouseEvent does not move it.
_WAKE_POINT = (494, 300)
_VIEWPORT_EXPR = "JSON.stringify({vw: innerWidth, vh: innerHeight})"


async def _park_cursor(cdp):
    """Best-effort move of the pointer to the viewport bottom-right
    corner. Never raises: pointer hygiene must not fail the enclosing
    control action."""
    try:
        m = json.loads(await cdp.eval(_VIEWPORT_EXPR))
        x = max(0, int(m["vw"]) - 2)
        y = max(0, int(m["vh"]) - 2)
    except Exception:
        return
    try:
        await cdp.call("Input.dispatchMouseEvent", type="mouseMoved",
                       x=x, y=y)
    except Exception:
        pass


async def _hide_chrome_and_park(cdp):
    """Park the pointer, then hide player chrome (the park move
    re-wakes the chrome, so hide must come last)."""
    await _park_cursor(cdp)
    try:
        await cdp.eval(_HIDE_CHROME_EXPR)
    except Exception:
        pass


def _ax_midpoint(s1, s2):
    """(t_mid, t2) from the STATE samples bracketing an AX fetch."""
    t1, t2 = s1.get("t"), s2.get("t")
    t_mid = None
    if isinstance(t1, (int, float)) and isinstance(t2, (int, float)):
        t_mid = (float(t1) + float(t2)) / 2.0
    elif isinstance(t2, (int, float)):
        t_mid = float(t2)
    return t_mid, (float(t2) if isinstance(t2, (int, float)) else None)


async def _ax_attempt(cdp):
    """One AX-tree fetch + parse: (ax, slider_now, slider_max)."""
    tree = await cdp.call("Accessibility.getFullAXTree")
    nodes = tree.get("nodes", [])
    names = [((n.get("name") or {}).get("value", "") or "") for n in nodes]
    # AX time node is remaining time; convert via slider valuemax
    # (see _parse_ax_clock), choosing candidate closest to tracker.
    slider_max = _slider_max(nodes)
    slider_now = _slider_value(nodes)
    ax = _parse_ax_clock(names, slider_max, TRACKER.last_abs,
                         slider_now=slider_now)
    return ax, slider_now, slider_max


async def _ax_clock_now():
    """(ax_secs, t_mid, t2) from one CDP session: video t before/after
    an AX-tree fetch, so abs time can be interpolated to the fetch
    midpoint (playback advances during the ~1-3s tree fetch at 4x).

    Wake-only-if-cold (live-probed: warm trees are identical with
    and without a mouse wake, but cold trees lack the timeline
    slider entirely): try a warm fetch first -- enables, STATE,
    tree, no mouse move/sleep/hide evals (the MutationObserver
    keeps chrome hidden once installed). Accept it only if the
    timeline slider is present and sane (slider_now/max both
    present, 0 <= now <= max); _parse_ax_clock alone is NOT
    sufficient evidence cold, where it returns a bogus most-common
    candidate. Otherwise fall through to the cold path: hide-chrome
    eval BEFORE the wake (installs observer + stylesheet first, so
    the wake's mount is hidden at birth), mouse wake,
    then poll AX attempts every _AX_POLL_S until the slider is
    present+sane or a _AX_WAKE_S deadline from the wake passes (at
    least one poll attempt always; replaces the old fixed sleep so
    hide-chrome runs as soon as the slider mounts, shortening the
    visible-chrome window when the observer isn't installed yet),
    hide chrome, re-read STATE, one final tree attempt, STATE,
    hide -- and return that final attempt's result even if still
    invalid (negative caching handles Nones). Poll exceptions
    propagate like the warm path's (no retry-swallowing)."""
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        await cdp.call("Accessibility.enable")
        s1 = json.loads(await cdp.eval(STATE_EXPR))
        # NOTE: no try/except around the warm attempt. A raising
        # fetch almost certainly means CDP is down, so the cold
        # retry would only double latency and error logging;
        # propagate to _ax_perform_fetch (None, negative-cached).
        # Only a successful-but-invalid parse falls through.
        ax, slider_now, slider_max = await _ax_attempt(cdp)
        if (slider_now is not None and slider_max is not None
                and 0 <= slider_now <= slider_max):
            s2 = json.loads(await cdp.eval(STATE_EXPR))
            t_mid, t2 = _ax_midpoint(s1, s2)
            return ax, t_mid, t2
        # Cold fallback: hide BEFORE waking (installs the observer +
        # stylesheet so the wake's mount is hidden at birth), then
        # wake the player chrome and poll for the slider (same sane
        # predicate as the warm path) instead of sleeping a fixed
        # _AX_WAKE_S -- the woken chrome can paint visible during
        # that sleep, especially before the hide observer is
        # installed. Deadline is _AX_WAKE_S from the wake, so the
        # worst case is unchanged; at least one poll attempt runs
        # even when _AX_WAKE_S is 0 (deadline checked after it).
        # Raising polls propagate to _ax_perform_fetch, as warm.
        try:
            await cdp.eval(_HIDE_CHROME_EXPR)
        except Exception:
            pass
        await cdp.call("Input.dispatchMouseEvent", type="mouseMoved",
                       x=_WAKE_POINT[0], y=_WAKE_POINT[1])
        wake_deadline = time.monotonic() + _AX_WAKE_S
        while True:
            _poll_ax, poll_now, poll_max = await _ax_attempt(cdp)
            if (poll_now is not None and poll_max is not None
                    and 0 <= poll_now <= poll_max):
                break
            if time.monotonic() >= wake_deadline:
                break
            await asyncio.sleep(_AX_POLL_S)
        # Park the pointer off the wake point before hiding (the park
        # move re-wakes chrome, hence park-then-hide order).
        await _hide_chrome_and_park(cdp)
        s1 = json.loads(await cdp.eval(STATE_EXPR))
        ax, _slider_now, _slider_max = await _ax_attempt(cdp)
        s2 = json.loads(await cdp.eval(STATE_EXPR))
        try:
            await cdp.eval(_HIDE_CHROME_EXPR)
        except Exception:
            pass
        t_mid, t2 = _ax_midpoint(s1, s2)
        return ax, t_mid, t2


def _ax_abs(ax, t_mid, t_now):
    """Interpolate an AX-clock sample to the current video position."""
    if ax is None or t_mid is None or t_now is None:
        return None
    return float(ax) + (float(t_now) - float(t_mid))


_AX_CACHE = {"ax": None, "t_mid": None, "t2": None, "wall": 0.0, "prev_ax": None}
_AX_COND = threading.Condition(threading.Lock())
_AX_FETCHING = False
_AX_FETCH_COUNT = 0
_AX_TTL_S = 8.0


def _ax_snapshot_locked():
    """(ax, t_mid, t2, age_s|None, fetches, prev_ax); caller holds _AX_COND.

    age is seconds since the last fetch ATTEMPT (wall>0), whether
    that attempt produced a value or not (negative caching: players
    with no AX clock nodes return None on every fetch, and without
    a recorded attempt every poll would refetch synchronously).
    wall==0 means never attempted (or invalidated) -> age None."""
    ax = _AX_CACHE["ax"]
    age = None
    if _AX_CACHE["wall"]:
        age = time.monotonic() - float(_AX_CACHE["wall"])
    return (ax, _AX_CACHE["t_mid"], _AX_CACHE["t2"], age,
            _AX_FETCH_COUNT, _AX_CACHE.get("prev_ax"))


def _ax_stats():
    with _AX_COND:
        _ax, _t_mid, _t2, age, fetches, _prev = _ax_snapshot_locked()
        return age, fetches


def _ax_perform_fetch():
    """Run one AX fetch and publish it. The caller must already have
    set _AX_FETCHING under _AX_COND (single-flight). Never raises;
    a failed/empty fetch keeps any stale cache value intact."""
    global _AX_FETCHING, _AX_FETCH_COUNT
    ax = t_mid = t2 = None
    logged = False
    try:
        ax, t_mid, t2 = asyncio.run(_ax_clock_now())
    except Exception as exc:
        print(f"[control] AX clock fetch failed: {exc!r}",
              file=sys.stderr, flush=True)
        logged = True
    wall = time.monotonic()
    with _AX_COND:
        _AX_FETCH_COUNT += 1
        if ax is not None:
            _AX_CACHE["prev_ax"] = _AX_CACHE["ax"]
            _AX_CACHE.update({"ax": ax, "t_mid": t_mid, "t2": t2,
                              "wall": wall})
        else:
            # Negative caching: record the attempt time even though
            # no value came back (any stale positive value is kept),
            # so callers serve this entry for the TTL instead of
            # refetching synchronously on every poll.
            _AX_CACHE["wall"] = wall
        _AX_FETCHING = False
        _AX_COND.notify_all()
    if ax is None and not logged:
        # One concise line per actual fetch, never per request.
        print("[control] AX clock fetch returned no AX value; "
              "negative-cached for TTL", file=sys.stderr, flush=True)
    return ax, t_mid, t2


def _ax_background_refresh():
    global _AX_FETCHING
    try:
        _ax_perform_fetch()
    except Exception as exc:  # _ax_perform_fetch already swallows fetch errors
        print(f"[control] AX background refresh failed: {exc!r}",
              file=sys.stderr, flush=True)
        with _AX_COND:
            _AX_FETCHING = False
            _AX_COND.notify_all()


def _ax_kick_background_locked():
    """Start the single background refresh; caller holds _AX_COND."""
    global _AX_FETCHING
    if _AX_FETCHING:
        return False
    _AX_FETCHING = True
    threading.Thread(target=_ax_background_refresh, daemon=True,
                     name="ax-refresh").start()
    return True


def _ax_clock_cached_info(max_age_s: float = _AX_TTL_S):
    """(ax, t_mid, t2, fresh, age_s|None, fetches, prev_ax).

    Single-flight + stale-while-revalidate, with negative caching:
    an entry exists once any fetch has been ATTEMPTED (wall>0),
    even if it returned None (e.g. Peacock has no AX clock nodes).
    A fresh entry (age < max_age_s, value or None) is returned
    as-is with fresh=True; a stale entry is returned immediately
    (fresh=False) while one background daemon refresh retries.
    Only the very first attempt (wall==0) may fetch synchronously
    -- one leader fetches while waiters share its result; waiters
    waking from a failed shared fetch see the negative entry
    (age now small) and return it instead of re-leading, so a
    failing AX clock can never serialize into a per-request queue."""
    global _AX_FETCHING
    with _AX_COND:
        ax, t_mid, t2, age, fetches, prev_ax = _ax_snapshot_locked()
        if age is not None:
            if age < max_age_s:
                return ax, t_mid, t2, True, age, fetches, prev_ax
            _ax_kick_background_locked()
            return ax, t_mid, t2, False, age, fetches, prev_ax
        if _AX_FETCHING:
            deadline = time.monotonic() + 30
            while _AX_FETCHING:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                _AX_COND.wait(timeout=min(remaining, 5.0))
            ax, t_mid, t2, age, fetches, prev_ax = _ax_snapshot_locked()
            fresh = age is not None and age < max_age_s
            return ax, t_mid, t2, fresh, age, fetches, prev_ax
        _AX_FETCHING = True
    _ax_perform_fetch()
    with _AX_COND:
        ax, t_mid, t2, age, fetches, prev_ax = _ax_snapshot_locked()
        fresh = age is not None and age < max_age_s
        return ax, t_mid, t2, fresh, age, fetches, prev_ax


def _ax_clock_cached(max_age_s: float = _AX_TTL_S):
    ax, t_mid, t2, _fresh, _age, _fetches, _prev = _ax_clock_cached_info(
        max_age_s)
    return ax, t_mid, t2


_AX_EP_UNSET = object()
_LAST_EP_NUM = {"value": _AX_EP_UNSET}


def _ax_invalidate_negative():
    """Clear a negative (failed/empty) AX entry back to never-
    attempted (wall=0), so the next caller retries a fetch
    immediately. Positive entries are left untouched (their cached
    value stays valid within the TTL). Called only on observed
    episode changes (see _enrich) and successful episode gotos --
    never per poll -- so switching e.g. Peacock -> Disney does not
    sit unanchored for a full TTL behind Peacock's negative entry."""
    with _AX_COND:
        if _AX_CACHE["ax"] is None and _AX_CACHE["wall"]:
            _AX_CACHE.update({"ax": None, "t_mid": None, "t2": None,
                              "wall": 0.0, "prev_ax": None})


# Sentinel for AbsoluteTracker.update(ax_seed=...): omitted means the
# legacy direct-call behaviour (see update()); _enrich always passes
# an explicit seed (None to defer, or a fetched sample).
_AX_SEED_FROM_FETCH = object()


class AbsoluteTracker:
    """Estimate absolute episode (presentation) time from chunk-local
    state samples fed by client polls.

    Disney+ swaps segment assets (ad pods / content chunks), resetting
    currentTime per chunk, so state.t alone is chunk-local. This tracker
    segments the sample stream on large t drops (with a duration-reset
    check so within-chunk seeks don't split), accumulates content-chunk
    durations as offsets, and treats constant-short-duration chunks as
    ads. It is seeded once per episode from the player's own AX clock
    (offset = ax_time - t) and resets on episode change; after manual
    cross-chunk seeks it can drift until the next episode reset --
    display aid only, not used for filtering decisions.
    """

    def __init__(self):
        self.ep_num = None
        self.offset = 0.0
        self.anchored = False
        self.chunk = None
        self.chunk_index = 0
        self.last_t = None
        self.last_abs = None
        self._generation = 0
        self.needs_seed = False
        self._seed_t = None
        self._seed_ep_num = None
        self._seed_chunk_index = None
        self._seed_generation = None

    def _reset(self, ep_num):
        self.ep_num = ep_num
        self.offset = 0.0
        self.anchored = False
        self.chunk = None
        self.chunk_index = 0
        self.last_t = None
        self.last_abs = None
        self._generation += 1
        self.needs_seed = False
        self._seed_t = None
        self._seed_ep_num = None
        self._seed_chunk_index = None
        self._seed_generation = None

    @staticmethod
    def _provisional_ad(chunk) -> bool:
        if chunk is None:
            return False
        if chunk["dur_max"] is None:
            return (chunk["index"] == 0 and (chunk["t_min"] or 0) >= 20
                    and chunk["samples"] >= 3)
        return (chunk["samples"] >= 2
                and (chunk["dur_max"] - chunk["dur_first"]) <= 1
                and chunk["dur_max"] <= 240)

    def _finalize(self, chunk, next_dur):
        dur_max = chunk["dur_max"]
        if dur_max is None:
            is_ad = (chunk["index"] == 0 and (chunk["t_min"] or 0) >= 20
                     and next_dur is not None and next_dur <= 240)
            length = chunk["t_max"] or 0.0
        else:
            is_ad = ((dur_max - chunk["dur_first"]) <= 1 and dur_max <= 240)
            length = dur_max
        if not is_ad:
            self.offset += float(length)

    def _clear_pending_seed(self):
        self.needs_seed = False
        self._seed_t = None
        self._seed_ep_num = None
        self._seed_chunk_index = None
        self._seed_generation = None

    def pending_seed(self):
        """Snapshot of a deferred seed request (see update), or None."""
        if not self.needs_seed:
            return None
        return {"t": self._seed_t, "ep_num": self._seed_ep_num,
                "chunk_index": self._seed_chunk_index,
                "generation": self._seed_generation}

    def seed_from_ax(self, ax_abs, seed_t, ep_num, chunk_index, generation):
        """Anchor from an AX sample fetched OUTSIDE TRACKER_LOCK.

        ax_abs is the AX presentation position interpolated to
        seed_t (the video t of the sample that requested the seed),
        so offset = ax_abs - seed_t. Caller holds TRACKER_LOCK.
        No-ops (False) if another thread already anchored, or the
        episode/chunk/generation moved on while the fetch ran."""
        if self.anchored or ax_abs is None or seed_t is None:
            return False
        if ep_num != self.ep_num or generation != self._generation:
            return False
        if self.chunk is None or self.chunk["index"] != chunk_index:
            return False
        self.offset = float(ax_abs) - float(seed_t)
        self.anchored = True
        self._clear_pending_seed()
        self.last_abs = float(ax_abs)
        return True

    def update(self, state, ax_seed=_AX_SEED_FROM_FETCH):
        """Feed one state sample; return (abs_t|None, in_ad).

        ax_seed controls seeding an unanchored tracker:
          omitted (legacy direct calls/tests only, NOT under
            TRACKER_LOCK): fetch via fetch_ax_clock() inline;
          None: defer -- set needs_seed/pending_seed() and let the
            caller fetch outside the lock, then seed_from_ax();
          a fetched (ax, t_mid, t2) tuple or a plain abs-at-t
            number: seed from it, interpolating the tuple to t.
        Production (_enrich) always passes an explicit ax_seed, so
        no AX fetch ever runs inside update() under TRACKER_LOCK."""
        ep = episode_for_url(state.get("url"))
        ep_num = ep["num"] if ep else None
        if ep_num != self.ep_num:
            self._reset(ep_num)
        t = state.get("t")
        dur = state.get("dur")
        if not isinstance(t, (int, float)):
            self._clear_pending_seed()
            return self.last_abs, False
        t = float(t)
        dur = float(dur) if isinstance(dur, (int, float)) else None
        # Playback restarted from the beginning (fresh play URL): drop
        # stale offsets/anchor and re-seed from the AX clock. Only on
        # content-like samples (dur unknown or >240s): ad chunks
        # (dur <=240, small t) after the 10-minute mark must freeze
        # the anchor, not reset it.
        if (self.anchored and self.last_abs is not None
                and self.last_abs > 600 and t < 60
                and (dur is None or dur > 240)):
            self._reset(ep_num)
        if self.chunk is None:
            self.chunk = {"index": self.chunk_index, "dur_first": dur,
                          "dur_max": dur, "t_min": t, "t_max": t,
                          "samples": 1}
        else:
            chunk = self.chunk
            dropped = self.last_t is not None and t < self.last_t - 25
            prev_max = chunk["dur_max"]
            dur_reset = (
                dur is None
                or prev_max is None
                or dur < prev_max - 30
                or (prev_max is not None and prev_max <= 240
                    and dur is not None and abs(dur - prev_max) <= 30
                    and chunk["samples"] >= 2
                    and (chunk["dur_max"] - chunk["dur_first"]) > 1)
            )
            if dropped and dur_reset:
                self._finalize(chunk, dur)
                self.chunk_index += 1
                self.chunk = {"index": self.chunk_index, "dur_first": dur,
                              "dur_max": dur, "t_min": t, "t_max": t,
                              "samples": 1}
            else:
                if dur is not None:
                    if chunk["dur_first"] is None:
                        chunk["dur_first"] = dur
                    chunk["dur_max"] = (dur if chunk["dur_max"] is None
                                        else max(chunk["dur_max"], dur))
                chunk["t_min"] = min(chunk["t_min"], t)
                chunk["t_max"] = max(chunk["t_max"], t)
                chunk["samples"] += 1
        self.last_t = t
        if self._provisional_ad(self.chunk):
            self._clear_pending_seed()
            return self.last_abs, True
        if not self.anchored:
            # Seed only from a definitively-content chunk (duration
            # already >240s; ads observed <=226s): seeding during an ad
            # chunk would bake the ad's local t into the offset.
            chunk = self.chunk
            if (chunk["dur_max"] is not None and chunk["dur_max"] > 240):
                if ax_seed is _AX_SEED_FROM_FETCH:
                    # Legacy direct-call compat (tests/tools, never
                    # under TRACKER_LOCK): fetch_ax_clock() now
                    # routes through the single-flight AX cache.
                    ax = fetch_ax_clock()
                    if ax is not None:
                        # Offset may be slightly negative right after a
                        # preload swap (chunk-local t leads presentation
                        # by ~20s); that is correct, not an error.
                        self.offset = ax - t
                        self.anchored = True
                elif ax_seed is not None:
                    # Caller fetched outside the lock and supplied the
                    # sample: a (ax, t_mid, t2) tuple is interpolated
                    # to t; a plain number is already abs-at-t.
                    if isinstance(ax_seed, (tuple, list)):
                        ax_abs = _ax_abs(ax_seed[0],
                                         ax_seed[1] if len(ax_seed) > 1
                                         else None, t)
                        if ax_abs is None and ax_seed[0] is not None:
                            ax_abs = float(ax_seed[0])
                    else:
                        ax_abs = float(ax_seed)
                    if ax_abs is not None:
                        self.offset = ax_abs - t
                        self.anchored = True
                else:
                    # Deferred seeding (_enrich): record what to seed
                    # from and let the caller fetch outside the lock.
                    self.needs_seed = True
                    self._seed_t = t
                    self._seed_ep_num = ep_num
                    self._seed_chunk_index = chunk["index"]
                    self._seed_generation = self._generation
            if not self.anchored:
                return None, False
        self._clear_pending_seed()
        abs_t = self.offset + t
        self.last_abs = abs_t
        return abs_t, False


TRACKER = AbsoluteTracker()
TRACKER_LOCK = threading.Lock()

# Stall watchdog: the Disney player occasionally wedges internally
# (element reports playing with data buffered ahead, but currentTime
# never advances -- seeks and pause/play don't clear it; a page
# reload does). Detect from state polls: playing but t bit-frozen
# for >=12s (and t > 5, cooldown 60s) -> reload + resume.
_STALL = {"t": None, "since": 0.0, "last_reload": 0.0}
_STALL_LOCK = threading.Lock()


def _reload_and_resume():
    async def _run():
        async with CDP(page_ws()) as cdp:
            await cdp.call("Page.enable")
            await cdp.call("Page.reload", ignoreCache=False)
            for _ in range(15):
                await asyncio.sleep(1)
                try:
                    st = json.loads(await cdp.eval(STATE_EXPR))
                except Exception:
                    continue
                if st.get("t") is not None:
                    break
            expr = ("(() => { const v = " + _BEST + ";"
                    " if (!v) return 'no-video';"
                    f" v.playbackRate = {DESIRED_RATE!r}; v.play();"
                    " return 'ok'; })()")
            await cdp.eval(expr)
    try:
        asyncio.run(_run())
    except Exception as exc:
        print(f"[control] auto-reload failed: {exc!r}",
              file=sys.stderr, flush=True)


def _maybe_unstick(state):
    import time as _time
    if state.get("paused") or not isinstance(state.get("t"), (int, float)):
        with _STALL_LOCK:
            _STALL["t"] = None
        return
    now = _time.monotonic()
    t = float(state["t"])
    with _STALL_LOCK:
        if _STALL["t"] != t:
            _STALL["t"] = t
            _STALL["since"] = now
            return
        if (now - _STALL["since"] >= 12 and t > 5
                and now - _STALL["last_reload"] >= 60):
            _STALL["last_reload"] = now
            _STALL["since"] = now
            print("[control] stall detected (t frozen 12s while "
                  "playing) -> reloading guest player",
                  file=sys.stderr, flush=True)
            threading.Thread(target=_reload_and_resume, daemon=True).start()


def _enrich(state):
    state = dict(state)
    ep = episode_for_url(state.get("url"))
    state["episode"] = ep
    if ep:
        state["runtime_s"] = ep["runtime_s"]
    state["desired_rate"] = DESIRED_RATE
    # Episode change invalidates a negative AX entry (see
    # _ax_invalidate_negative); unchanged episodes never clear it.
    ep_num = ep["num"] if ep else None
    if (_LAST_EP_NUM["value"] is not _AX_EP_UNSET
            and ep_num != _LAST_EP_NUM["value"]):
        _ax_invalidate_negative()
    _LAST_EP_NUM["value"] = ep_num
    seed_info = None
    with TRACKER_LOCK:
        # Deferred seeding: update() never fetches AX under the lock.
        abs_t, in_ad = TRACKER.update(state, ax_seed=None)
        if TRACKER.needs_seed:
            seed_info = TRACKER.pending_seed()
    if seed_info is not None:
        # Fetch outside TRACKER_LOCK via the single-flight/cache path
        # (cold: one shared synchronous fetch; stale: served at once
        # with a background refresh). Pair the AX sample with its
        # t_mid so the seed offset interpolates to this sample's t.
        ax, t_mid, _t2, _fresh, _age, _fetches, _prev = (
            _ax_clock_cached_info())
        ax_abs = _ax_abs(ax, t_mid, seed_info["t"])
        if ax_abs is None and ax is not None:
            ax_abs = float(ax)
        if ax_abs is not None:
            with TRACKER_LOCK:
                if TRACKER.seed_from_ax(ax_abs, seed_info["t"],
                                        seed_info["ep_num"],
                                        seed_info["chunk_index"],
                                        seed_info["generation"]):
                    abs_t = ax_abs
    state["abs_t"] = abs_t
    state["in_ad"] = in_ad
    ax_age, ax_fetches = _ax_stats()
    state["ax_age_s"] = ax_age
    state["ax_fetches"] = ax_fetches
    _maybe_unstick(state)
    return state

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
    # "skip" never reaches js_action: _handle_skip drives the player's
    # own keyboard seek (see there for why currentTime sets don't work).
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


_PAGE_WS_CACHE = {"url": None}
_PAGE_WS_LOCK = threading.Lock()


def _page_ws_cached(force=False):
    """Cached page_ws() result (skips the /json/list round-trip per
    request). Rediscovery happens only on force or after
    _invalidate_page_ws_cache() (connect failure in the combined
    action+state path below)."""
    if not force:
        with _PAGE_WS_LOCK:
            if _PAGE_WS_CACHE["url"]:
                return _PAGE_WS_CACHE["url"]
    url = page_ws()
    with _PAGE_WS_LOCK:
        _PAGE_WS_CACHE["url"] = url
    return url


def _invalidate_page_ws_cache(expected=None):
    with _PAGE_WS_LOCK:
        if expected is None or _PAGE_WS_CACHE["url"] == expected:
            _PAGE_WS_CACHE["url"] = None


async def _cdp_action_and_state(action_expr=None):
    """One CDP session for handle(): Runtime.enable, optional action
    eval, then STATE_EXPR eval; returns the STATE_EXPR JSON string.

    The page target URL is cached module-level; only a CONNECT
    failure (__aenter__) invalidates it and rediscovers once.
    Failures after connecting never retry, so an action (e.g.
    toggle) can never execute twice."""
    url = _page_ws_cached()
    cdp = CDP(url)
    try:
        entered = await cdp.__aenter__()
    except Exception:
        _invalidate_page_ws_cache(url)
        cdp = CDP(_page_ws_cached())
        entered = await cdp.__aenter__()
    if entered is not None:
        cdp = entered
    try:
        await cdp.call("Runtime.enable")
        if action_expr is not None:
            await cdp.eval(action_expr)
        return await cdp.eval(STATE_EXPR)
    finally:
        try:
            await cdp.__aexit__(None, None, None)
        except Exception:
            pass


async def _goto_and_apply(uuid):
    async with CDP(page_ws()) as cdp:
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call("Page.navigate",
                       url=f"https://www.disneyplus.com/play/{uuid}")
        apply_expr = ("(() => { const v = " + _BEST + "; if (!v) return 'no-video';"
                      " v.muted = false;"
                      f" v.playbackRate = {DESIRED_RATE!r};"
                      " const p = v.play(); if (p && p.catch) p.catch(() => {});"
                      " return 'ok'; })()")
        # Wait for the URL to actually switch first (the old page's video
        # still reports t/dur during navigation -- breaking on that makes
        # prev/next a no-op that just re-applies rate to the old episode).
        for _ in range(150):
            await asyncio.sleep(0.2)
            state = json.loads(await cdp.eval(STATE_EXPR))
            if uuid not in (state.get("url") or ""):
                continue
            if state.get("t") is not None and state.get("dur") is not None:
                await cdp.eval(apply_expr)
                try:
                    await cdp.eval(_HIDE_CHROME_EXPR)
                except Exception:
                    pass
                break
        return json.loads(await cdp.eval(STATE_EXPR))


def _handle_episode(params):
    try:
        cur = json.loads(asyncio.run(eval_js(STATE_EXPR)))
    except Exception as exc:
        return 502, {"ok": False, "action": "episode", "error": repr(exc)}
    cur_ep = episode_for_url(cur.get("url"))
    if "n" in params:
        try:
            target = int(params["n"][0])
        except (TypeError, ValueError):
            return 400, {"ok": False, "action": "episode",
                         "error": "n must be an episode number"}
    elif "delta" in params:
        try:
            delta = int(params["delta"][0])
        except (TypeError, ValueError):
            return 400, {"ok": False, "action": "episode",
                         "error": "delta must be an integer"}
        if cur_ep is None:
            return 400, {"ok": False, "action": "episode",
                         "error": "current episode unknown (not on S1E1-S1E3 playback)"}
        target = cur_ep["num"] + delta
    else:
        return 400, {"ok": False, "action": "episode",
                     "error": "episode requires ?n= or ?delta="}
    if target not in EPISODES:
        return 400, {"ok": False, "action": "episode",
                     "error": f"episode {target} outside verified set S1E1-S1E3"}
    try:
        state = asyncio.run(_goto_and_apply(EPISODES[target][0]))
    except Exception as exc:
        return 502, {"ok": False, "action": "episode", "error": repr(exc)}
    _ax_invalidate_negative()  # successful goto: retry AX immediately
    return 200, {"ok": True, "action": "episode", **_enrich(state)}


async def _keyboard_skip(delta):
    """Seek via the player's own keyboard shortcuts (ArrowRight/Left).

    Direct video.currentTime sets do not move Disney+'s presentation
    clock (verified live 2026-12-28: the element playhead moved but the
    AX presentation clock was unchanged -- only ~1s of media is
    buffered behind the playhead, so backward sets land in unbuffered
    space and the player keeps its own position). Arrow keys make the
    player load the segment at the target presentation time instead
    (+~11s / -~9s per press, AX-measured). The player resumes playback
    after a keyboard seek even when it was paused, so restore the prior
    pause state and desired rate once the new segment settles.
    """
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        state = json.loads(await cdp.eval(STATE_EXPR))
        was_paused = bool(state.get("paused"))
        key = "ArrowRight" if delta > 0 else "ArrowLeft"
        vk = 39 if delta > 0 else 37
        presses = max(1, round(abs(delta) / 10))
        await cdp.call("Input.dispatchMouseEvent",
                       type="mouseMoved",
                       x=_WAKE_POINT[0], y=_WAKE_POINT[1])
        await asyncio.sleep(0.3)
        for _ in range(presses):
            await cdp.call("Input.dispatchKeyEvent", type="keyDown",
                           key=key, code=key, windowsVirtualKeyCode=vk,
                           nativeVirtualKeyCode=vk)
            await cdp.call("Input.dispatchKeyEvent", type="keyUp",
                           key=key, code=key, windowsVirtualKeyCode=vk,
                           nativeVirtualKeyCode=vk)
            await asyncio.sleep(0.35)
        await asyncio.sleep(1.2)  # let the target segment load/settle
        restore = ("(() => { const v = " + _BEST + ";"
                   " if (!v) return 'no-video';"
                   f" v.playbackRate = {DESIRED_RATE!r};"
                   + (" v.pause();" if was_paused else "")
                   + " return 'ok'; })()")
        await cdp.eval(restore)
        if was_paused:
            # A late segment swap can resurrect playback on the new
            # element after the restore pause (observed in ad pods);
            # re-check and re-apply once.
            await asyncio.sleep(0.8)
            now = json.loads(await cdp.eval(STATE_EXPR))
            if not now.get("paused"):
                await cdp.eval(restore)
        await _hide_chrome_and_park(cdp)
        return json.loads(await cdp.eval(STATE_EXPR))


def _handle_skip(params):
    try:
        delta = float(params.get("delta", ["10"])[0])
        if delta == 0:
            raise ValueError("zero delta")
    except (TypeError, ValueError, IndexError):
        return 400, {"ok": False, "action": "skip",
                     "error": "delta must be a nonzero number"}
    try:
        cur = json.loads(asyncio.run(eval_js(STATE_EXPR)))
    except Exception as exc:
        return 502, {"ok": False, "action": "skip", "error": repr(exc)}
    url = cur.get("url") or ""
    try:
        if "disneyplus.com" in url or "hulu.com" in url:
            state = asyncio.run(_keyboard_skip(delta))
        else:
            state = asyncio.run(_skip_pres_async(delta))
            if state is None:
                return 502, {"ok": False, "action": "skip",
                             "error": "no playable video for skip"}
    except Exception as exc:
        return 502, {"ok": False, "action": "skip", "error": repr(exc)}
    return 200, {"ok": True, "action": "skip", **_enrich(state)}


async def _cc_apply(on):
    """Set subtitle state (on=None toggles) via the settings modal.

    Returns the STATE_EXPR dict augmented with cc_on, verified by
    re-reading the "Subtitles, <...>" nav label after the click."""
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        await cdp.call("Input.dispatchMouseEvent",
                       type="mouseMoved",
                       x=_WAKE_POINT[0], y=_WAKE_POINT[1])
        await asyncio.sleep(0.8)
        try:
            await cdp.eval(_HIDE_CHROME_EXPR)
        except Exception:
            pass

        async def esc():
            await cdp.call("Input.dispatchKeyEvent", type="keyDown",
                           key="Escape", code="Escape",
                           windowsVirtualKeyCode=27)
            await cdp.call("Input.dispatchKeyEvent", type="keyUp",
                           key="Escape", code="Escape",
                           windowsVirtualKeyCode=27)

        label = ""
        for _ in range(2):  # gear toggles the modal; retry if it closed
            await cdp.eval(_CC_GEAR_EXPR)
            await asyncio.sleep(1.0)
            label = await cdp.eval(_CC_LABEL_EXPR)
            if label:
                break
            await asyncio.sleep(0.8)
        if not label:
            raise RuntimeError("settings modal subtitles label not found")
        currently_on = not label.rstrip().endswith(", Off")
        target = (not currently_on) if on is None else on
        if target != currently_on:
            await cdp.eval(_CC_SUBSNAV_EXPR)
            await asyncio.sleep(1.0)
            res = await cdp.eval(_cc_option_expr("Off" if not target
                                                 else "English"))
            await asyncio.sleep(1.0)
            if res == "not-found":
                raise RuntimeError("subtitle option not found")
            await esc()
            await asyncio.sleep(0.7)
            await cdp.eval(_CC_GEAR_EXPR)
            await asyncio.sleep(1.0)
            label2 = await cdp.eval(_CC_LABEL_EXPR)
            await esc()
            verified_on = (not label2.rstrip().endswith(", Off")
                           if label2 else target)
        else:
            await esc()
            verified_on = currently_on
        await _hide_chrome_and_park(cdp)
        state = json.loads(await cdp.eval(STATE_EXPR))
        state["cc_on"] = verified_on
        return state


def _handle_cc(params):
    on = None
    if "on" in params:
        v = params["on"][0].lower()
        if v in ("1", "true", "on"):
            on = True
        elif v in ("0", "false", "off"):
            on = False
        else:
            return 400, {"ok": False, "action": "cc",
                         "error": "on must be 1/0, true/false, or on/off"}
    try:
        state = asyncio.run(_cc_apply(on))
    except Exception as exc:
        return 502, {"ok": False, "action": "cc", "error": repr(exc)}
    return 200, {"ok": True, "action": "cc", **_enrich(state)}


_SEEK_INFO_EXPR = ("(() => { " + _FIND_SLIDER_JS + " const s = findSlider();"
                    " if (!s) return '{}'; const r = s.getBoundingClientRect();"
                    " return JSON.stringify({x: r.x, y: r.y, w: r.width, h: r.height,"
                    " now: parseFloat(s.getAttribute('aria-valuenow')),"
                    " max: parseFloat(s.getAttribute('aria-valuemax'))}); })()")


async def _click_seek_bar(cdp, target_pres):
    """Wake player chrome, then click the seek bar at presentation
    fraction target/max. Returns True when a usable slider was
    clicked. (Idle-hidden controls report no rect, so the wake +
    fresh rect read must happen here, not in callers.)"""
    await cdp.call("Input.dispatchMouseEvent", type="mouseMoved",
                   x=_WAKE_POINT[0], y=_WAKE_POINT[1])
    await asyncio.sleep(1.0)
    info = json.loads(await cdp.eval(_SEEK_INFO_EXPR))
    maxv = info.get("max")
    if not (info.get("w") and maxv and maxv > 0):
        await _hide_chrome_and_park(cdp)
        return False
    frac = min(1.0, max(0.0, float(target_pres) / float(maxv)))
    # Scrub-drag semantics (press, move, release): plain clicks on
    # the Peacock track are ignored intermittently, drag-release
    # seeks reliably (verified live). Release point determines the
    # landing; +5px compensates the release inset (~5px short).
    x_rel = float(info["x"]) + 5.0 + frac * float(info["w"])
    y = float(info["y"]) + float(info["h"]) / 2.0
    x0 = max(float(info["x"]), x_rel - 24.0)
    await cdp.call("Input.dispatchMouseEvent", type="mouseMoved", x=x0, y=y)
    await asyncio.sleep(0.4)
    await cdp.call("Input.dispatchMouseEvent", type="mousePressed",
                   x=x0, y=y, button="left", clickCount=1)
    await asyncio.sleep(0.35)
    await cdp.call("Input.dispatchMouseEvent", type="mouseMoved",
                   x=x_rel, y=y, button="left")
    await asyncio.sleep(0.35)
    await cdp.call("Input.dispatchMouseEvent", type="mouseReleased",
                   x=x_rel, y=y, button="left", clickCount=1)
    await asyncio.sleep(2.0)
    # Release leaves the pointer on the seek bar inside the crop:
    # park it in the corner (and re-hide chrome the park move wakes).
    await _hide_chrome_and_park(cdp)
    return True


async def _seek_pres_async(target):
    """Seek by PRESENTATION time via the player's own seek-bar click.

    The slider's aria-valuemax is the presentation duration (Peacock:
    10824 vs asset-element 11018.8), so clicking at fraction
    target/max lands on the presentation position through the
    player's native seek path. Raw video.currentTime sets wedge this
    player (decode stall after seek+play, observed repeatedly);
    player-native bar seeks do not. Falls back to currentTime+play
    when no usable slider exists."""
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        # Playing: direct asset-clock set is exact and does not wedge
        # (wedges were seek-then-play from PAUSED). Offset from the
        # two durations (asset dur - presentation dur), not from the
        # stepwise-floor valuenow.
        st0 = json.loads(await cdp.eval(STATE_EXPR))
        if (not st0.get("paused") and st0.get("t") is not None
                and st0.get("pres_max") and st0.get("dur")):
            offset = float(st0["dur"]) - float(st0["pres_max"])
            asset_target = float(target) + offset
            await cdp.eval(js_action("seek", {"t": [repr(asset_target)]}))
            await asyncio.sleep(1.2)
            now = json.loads(await cdp.eval(STATE_EXPR))
            if (now.get("t") is not None
                    and abs(float(now["t"]) - asset_target) < 25):
                return now, None
        if not await _click_seek_bar(cdp, target):
            # No slider: convert via measured offset, set + play.
            st = json.loads(await cdp.eval(STATE_EXPR))
            if st.get("pres_now") is None or st.get("t") is None:
                return None, "no presentation clock (no slider, no pres_now)"
            asset_target = float(target) + (float(st["t"]) - float(st["pres_now"]))
            expr = js_action("seek", {"t": [repr(asset_target)]})
            await cdp.eval(expr)
            await asyncio.sleep(1.0)
        play_expr = ("(() => { const v = " + _BEST + ";"
                     " if (v) { v.playbackRate = " + repr(DESIRED_RATE) + ";"
                     " const p = v.play(); if (p && p.catch) p.catch(() => {}); }"
                     " return 'ok'; })()")
        await cdp.eval(play_expr)
        await asyncio.sleep(1.2)
        return json.loads(await cdp.eval(STATE_EXPR)), None


async def _skip_pres_async(delta):
    """Relative skip for non-Disney players (Peacock ignores arrow
    keys entirely -- verified live: ArrowLeft moved t by <0.2s).
    Computes the presentation target from the asset clock plus the
    measured offset (asset dur - presentation dur), clicks the seek
    bar, and restores the prior play/pause state at the current rate.
    Falls back to a direct currentTime delta when no slider exists."""
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        st = json.loads(await cdp.eval(STATE_EXPR))
        if st.get("t") is None:
            return None
        was_paused = bool(st.get("paused"))
        # Direct currentTime delta: exact (+/-0s measured live) both
        # playing and paused; bar clicks/drags land +-30s off, which
        # makes a +/-10s skip meaningless. Never call play() after a
        # paused set (seek+play from paused wedges this player);
        # while playing the set alone keeps playback running.
        tgt = float(st["t"]) + float(delta)
        if tgt < 0:
            tgt = 0.0
        if st.get("dur"):
            tgt = min(tgt, float(st["dur"]))
        await cdp.eval(js_action("seek", {"t": [repr(tgt)]}))
        await asyncio.sleep(0.8)
        if not was_paused:
            play_expr = ("(() => { const v = " + _BEST + ";"
                         " if (v) { const p = v.play();"
                         " if (p && p.catch) p.catch(() => {}); }"
                         " return 'ok'; })()")
            await cdp.eval(play_expr)
            await asyncio.sleep(0.5)
        return json.loads(await cdp.eval(STATE_EXPR))


def _handle_seek_pres(params):
    try:
        target = float(params.get("pres", [""])[0])
    except (TypeError, ValueError, IndexError):
        return 400, {"ok": False, "action": "seek",
                     "error": "pres must be a number (presentation seconds)"}
    try:
        state, err = asyncio.run(_seek_pres_async(target))
    except Exception as exc:
        return 502, {"ok": False, "action": "seek", "error": repr(exc)}
    if state is None:
        return 409, {"ok": False, "action": "seek", "error": err or "seek failed"}
    return 200, {"ok": True, "action": "seek", **_enrich(state)}


def handle(action, params):
    global DESIRED_RATE
    if action == "episode":
        return _handle_episode(params)
    if action == "skip":
        return _handle_skip(params)
    if action == "cc":
        return _handle_cc(params)
    if action == "seek" and "pres" in params:
        return _handle_seek_pres(params)
    if action == "rate":
        try:
            rate = float(params.get("rate", [""])[0])
        except (TypeError, ValueError):
            return 400, {"ok": False, "action": action,
                         "error": "rate must be a number"}
        if rate not in ALLOWED_RATES:
            return 400, {"ok": False, "action": action,
                         "error": f"rate must be one of {ALLOWED_RATES}"}
        DESIRED_RATE = rate
        expr = ("(() => { const v = " + _BEST + ";"
                f" if (v) v.playbackRate = {rate!r}; return 'ok'; }})()")
    else:
        expr = js_action(action, params)
        if expr is None:
            return 404, {"error": "unknown action", "action": action}
    try:
        # One CDP session: action eval (unless state) + STATE eval.
        out = asyncio.run(_cdp_action_and_state(
            None if action == "state" else expr))
        state = json.loads(out)
        enriched = _enrich(state)
        if action == "state":
            # Accurate presentation clock straight from the player (AX
            # time node), interpolated to the fetched video position.
            # Tracker estimate remains the fallback when AX is absent.
            # The AX-comparison in_ad evidence applies only to a
            # fresh (within-TTL / just-fetched) sample; a stale-served
            # sample keeps the tracker _enrich result above. Even
            # fresh, AX evidence is one-directional: presentation
            # unchanged across fetches while chunk t advanced is
            # strong evidence FOR an ad, but a fresh sample has
            # t ~= t_mid by construction, so a small |t - t_mid| is
            # no evidence about ads at all. Only ever ADD evidence
            # here -- never let a fresh sample clear a tracker True
            # (doing so made in_ad flicker at every refresh).
            _ax_t0 = time.monotonic()
            ax, t_mid, t2, ax_fresh, ax_age, ax_fetches, prev_ax = (
                _ax_clock_cached_info())
            enriched["ax_ms"] = int((time.monotonic() - _ax_t0) * 1000)
            enriched["ax_age_s"] = ax_age
            enriched["ax_fetches"] = ax_fetches
            abs_ax = _ax_abs(ax, t_mid, state.get("t"))
            if abs_ax is not None:
                enriched["abs_t"] = abs_ax
                if ax_fresh:
                    strong_evidence = bool(
                        prev_ax is not None and ax == prev_ax
                        and isinstance(state.get("t"), (int, float))
                        and isinstance(t_mid, (int, float))
                        and abs(float(state["t"]) - float(t_mid)) > 2)
                    enriched["in_ad"] = bool(enriched.get("in_ad")) or strong_evidence
        return 200, {"ok": True, "action": action, **enriched}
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
        _t0 = time.monotonic()
        code, payload = handle(action, parse_qs(parsed.query))
        _ms = int((time.monotonic() - _t0) * 1000)
        self._reply(code, payload)
        if action == "state" and isinstance(payload, dict):
            _extra = f" {_ms}ms"
            if payload.get("ax_ms") is not None:
                _extra += f" ax_ms={payload['ax_ms']}"
            if payload.get("ax_fetches") is not None:
                _extra += f" ax_fetches={payload['ax_fetches']}"
            if payload.get("ax_age_s") is not None:
                _extra += f" ax_age_s={payload['ax_age_s']:.1f}"
            print(f"[control] {self.command} {self.path} -> {code}{_extra}",
                  file=sys.stderr, flush=True)
        else:
            print(f"[control] {self.command} {self.path} -> {code}",
                  file=sys.stderr, flush=True)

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
    # Larger listen backlog than socketserver's default (5): the
    # player polls /state concurrently with action requests, and a
    # burst of simultaneous connects otherwise resets clients
    # (observed live: 1 of 12 burst requests dropped).
    class Server(ThreadingHTTPServer):
        request_queue_size = 64

    server = Server((args.bind, args.port), Handler)
    print(f"[control] listening http://{args.bind}:{args.port}/ (tailnet only)",
          file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
