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
  POST /episode?n=2      (goto S1E<n>, bounded to the verified set)
  POST /episode?delta=1  (next FILTERED episode: verified goto within
                          the verified set, else nearest playable
                          JustWatch catalogue neighbour, else the
                          player's PLAY NEXT button -- paused afterwards
                          when it lands on unplayable, unscanned content)
  POST /episode?delta=-1 (previous FILTERED episode: verified goto
                          within the verified set, else nearest playable
                          JustWatch catalogue neighbour)
  GET  /library          (filtered-library registry, each entry with
                          derived status filtered/checked)
  POST /play-asset?asset=<uuid> (play a library asset by UUID)
  GET  /scan             (scanner monitor page, text/html)
  GET  /scan-state?slug= (a scan run's scan-state JSON, plus ok:true)
  GET  /scan-active        (active scans, newest first; slug/phase/
                           updated_at mirror the newest fresh scan,
                           else the newest discoverable (stale but
                           unfinished) scan; "discoverable" lists the
                           latter regardless of freshness)
  GET  /catalogue?title= (JustWatch catalogue episodes for a title)
  POST /scan?slug=&title=&season=&episode=&url=&service=&profile=
                         (spawn scanner/scan_title.sh; 409 if that
                         slug is already actively scanning)
  POST /scan-stop?slug=  (stop a slug's scan processes: registry
                         process group + external ps sweep)
  POST /scan-restart?slug=
                         (stop then relaunch a scan from its registry
                         entry, or a Disney+ scan-state's asset_id)
  POST /captions?slug=&url=&service=&title=&asset=
                         (spawn scanner/caption_pull.py; 409 if that
                         slug is already pulling captions)
  GET  /captions-state?slug=
                         (a caption pull's captions-state JSON, plus
                         ok/running/pid/returncode)
  GET  /captions-active    (discovery for the scanner monitor: the
                         live/freshest caption pull to attach to
                         on page load, else the newest state)
  POST /captions-stop?slug=
                         (stop a slug's caption pull process)
  GET  /captions-file?slug=&kind=json|vtt|filter
                         (download a caption pull output file)
  POST /promote?slug=    (eyes-free promotion: subprocess
                         scanner/promote_filter.py --apply corroborates
                         localize-confirmed spans against refine and
                         pushes the promoted filter to the guest)
  POST /control-restart  (restart this control server in place via
                         execv on the stored bind/port)
  GET  /serve-mode       ({"ok", "mode": player|scan, "manual",
                          "scan_active"}: which page :8080 shows)
  POST /serve-mode?mode=player|scan
                         (manual override of the :8080 page; sticks
                         until the current scan ends)

The player may only play FILTERED content (library assets with a
known filter list: cuts or verified-clean). Navigation targets are
restricted to the library server-side; unfiltered or
currently-scanning content is blocked by the player page via the
filter_status/scan_active STATE fields.

Serve mode: :8080 (stream.sh's static SERVE_DIR) can show the player
or the scanner monitor, not both. This server swaps
SERVE_DIR/index.html between player.html and scan_monitor.html --
automatically while a scan is active (background watcher), unless a
manual POST /serve-mode override is in force (manual clears when the
scan ends). PLAYER is the default mode.

STATE responses also carry serve_mode (current :8080 page mode) and
episode {num, uuid, title, runtime_s} (guest
URL, verified set only), desired_rate (last /rate value, default 1.0),
filter_status/filter_count (extension-published filter state for the
current asset), scan_active (a fresh, unfinished scan-state exists
for the current asset), has_next_episode (PLAY NEXT presence from the
last AX fetch, overridden by the episode catalogue when known; null =
unknown), has_prev_episode, and episode_catalogue {season, episode,
index, count} (current position in the cached JustWatch catalogue;
null when unknown). Catalogues come from JustWatch's GraphQL API
(server-side, cached: 12h hits / 5min negative).

The iPhone player page (player.html, served on :8080) calls these on
:8081 with big touch buttons. Tailnet-only by bind address; anyone on
the tailnet can control playback -- acceptable for this POC, not a
public service. No credentials, no recording: pure CDP DOM control.
"""

import argparse
import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import urllib.request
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
              " title: document.title,"
              " filter: document.documentElement.dataset.bloodcloneFilter"
              " || null}); })()")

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
# Off / English / Espanol. Option labels may carry a badge suffix
# (e.g. "English [CC]\n…cc") and child nodes, so _cc_option_expr
# matches trimmed textContent.startsWith(target) with no
# children-count check. The modal lives inside the (hidden)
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
            " if((el.textContent||'').trim().startsWith("
            + repr(text) + ")"
            " && (typeof el.className==='string')"
            " && el.className.includes('subtitles-selection-list__label')){"
            " let t=el; for(let i=0;i<4&&t;i++){"
            " const role=(t.getAttribute&&t.getAttribute('role'))||'';"
            " if(t.tagName==='BUTTON'||/option|menuitem|radio/.test(role))"
            "{ t.click(); return 'clicked'; } t=t.parentElement; }"
            " el.click(); return 'clicked-span'; } }"
            " return 'not-found'; })()")

# Verified set: currently empty (no titles verified). Episode
# navigation is catalogue/PLAY-NEXT based and library-gated.
# Runtimes (Disney+ details) anchor the client's absolute clock
# display for any future verified entries.
EPISODES = {}
ALLOWED_RATES = [0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 8.0]
DESIRED_RATE = 1.0


def episode_for_url(url):
    for num, (uuid, title, runtime_s) in EPISODES.items():
        if uuid in (url or ""):
            return {"num": num, "uuid": uuid, "title": title,
                    "runtime_s": runtime_s}
    return None


_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE)


def _asset_key(url):
    """First UUID-like segment of a URL/path, lowercased (mirrors the
    extension's parseAssetId), or None when there is none."""
    if not url:
        return None
    m = _UUID_RE.search(str(url))
    return m.group(0).lower() if m else None


# --- Filtered library -------------------------------------------------
# The player may only serve assets with a known filter list (cuts > 0,
# or verified-clean with cuts == 0). library.json is the registry,
# rewritten externally on scan promotion; it is re-read on every call
# (tiny file, no mtime cache) so promotions take effect immediately.
def _library_path():
    return Path(__file__).resolve().parent / "library.json"


def _load_library(path=None):
    """Parsed library.json; missing/corrupt -> empty library."""
    try:
        data = json.loads(
            Path(path or _library_path()).read_text(encoding="utf-8"))
    except Exception:
        return {"schema": 1, "entries": []}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return {"schema": 1, "entries": []}
    schema = data.get("schema", 1)
    if isinstance(schema, bool) or not isinstance(schema, (int, float)):
        schema = 1
    return {"schema": schema,
            "entries": [e for e in data["entries"] if isinstance(e, dict)]}


def _library_index():
    """asset_id (lowercased) -> library entry."""
    index = {}
    for entry in _load_library().get("entries") or []:
        if isinstance(entry, dict) and entry.get("asset_id"):
            index[str(entry["asset_id"]).lower()] = entry
    return index


def _play_url_for_entry(entry, asset_key):
    """Playback URL for a library entry.

    A Peacock entry URL may point at the asset DETAIL page
    (/watch/asset/movies/<slug>/<uuid>): that page's largest <video>
    is the autoplaying trailer hero, so navigating there and applying
    play (see _goto_url_and_apply) plays the trailer and never starts
    the feature. The direct player URL
    (/watch/playback/vod/_/<uuid> -- the proven scanner path, feature
    dur ~11018s for Oppenheimer vs a ~2min trailer) loads the feature
    itself. Normalize Peacock asset-page URLs, and missing Peacock
    URLs, to the playback URL; every other URL passes through, and a
    missing URL otherwise keeps the historical Disney+ fallback."""
    if not isinstance(entry, dict):
        entry = {}
    url = entry.get("url") if isinstance(entry.get("url"), str) else None
    service = str(entry.get("service") or "").strip().lower()
    decoded = (url or "").replace("%2F", "/").replace("%2f", "/").lower()
    is_peacock_asset_page = ("peacocktv.com" in decoded
                             and "/watch/asset/" in decoded)
    if is_peacock_asset_page or (service == "peacock" and not url):
        return f"https://www.peacocktv.com/watch/playback/vod/_/{asset_key}"
    if url:
        return url
    return f"https://www.disneyplus.com/play/{asset_key}"


def _is_playable_asset(asset_key):
    """True iff asset_key is in the filtered library."""
    if not asset_key:
        return False
    return str(asset_key).lower() in _library_index()


def _library_status(entry):
    cuts = entry.get("cuts") if isinstance(entry, dict) else None
    if isinstance(cuts, bool) or not isinstance(cuts, (int, float)):
        return "checked"
    return "filtered" if cuts > 0 else "checked"


def _library_sort_key(entry):
    def _num(value):
        return value if isinstance(value, (int, float)) \
            and not isinstance(value, bool) else 0
    return (str(entry.get("title") or ""),
            _num(entry.get("season")), _num(entry.get("episode")))


# --- Scan activity ----------------------------------------------------
# A scan is "active" while its <slug>.scan-state.json is fresh
# (mtime < 900s) and its phase is not done/error. Landed-on assets
# that are unplayable but actively scanning are left alone (the
# player page shows the scanning state instead).
_SCAN_ACTIVE_MAX_AGE_S = 900
_SCAN_DONE_PHASES = ("done", "error")
_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
# Scans spawned by this server: slug -> {"proc", "url", "service",
# "profile"}. Entries are pruned lazily (see _scan_proc) once the
# spawned process exits; scans launched outside the server have no
# entry (stop sweeps them from ps instead). Launch metadata is also
# persisted per slug (<slug>.scan-launch.json) so an entry can be
# restored after an execv control restart (see _restore_scan_proc).
_SCAN_PROCS = {}
# Serializes scan check-and-spawn (and restart's stop-and-spawn) so
# concurrent /scan requests cannot both pass the active checks and
# launch competing scanners for one slug. RLock: handlers hold it
# across _spawn_scan/_stop_scan_processes calls.
_SCAN_SPAWN_LOCK = threading.RLock()
# Bind/port this server was started with (stored by main()); used by
# POST /control-restart to execv back onto the same address.
_CONTROL_BIND = "127.0.0.1"
_CONTROL_PORT = 8081


def _scan_runs_dir():
    env = os.environ.get("SCAN_RUNS_DIR")
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parent.parent / "scanner" / "runs"


def _scan_monitor_path():
    return Path(__file__).resolve().parent.parent / "scanner" \
        / "scan_monitor.html"


def _scan_title_path():
    return Path(__file__).resolve().parent.parent / "scanner" \
        / "scan_title.sh"


def _scan_promote_path():
    return Path(__file__).resolve().parent.parent / "scanner" \
        / "promote_filter.py"


def _scan_state_path(slug):
    return _scan_runs_dir() / f"{slug}.scan-state.json"


def _read_scan_state(path):
    """Parsed scan-state JSON dict, or None (missing/corrupt/non-dict)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _scan_mtime_age_s(path):
    try:
        return time.time() - Path(path).stat().st_mtime
    except Exception:
        return None


def _scan_data_is_active(data, path):
    """Phase not done/error and state file younger than 900s."""
    if not isinstance(data, dict):
        return False
    if data.get("phase") in _SCAN_DONE_PHASES:
        return False
    age = _scan_mtime_age_s(path)
    return age is not None and age < _SCAN_ACTIVE_MAX_AGE_S


def _scan_is_active_for_slug(slug):
    path = _scan_state_path(slug)
    return _scan_data_is_active(_read_scan_state(path), path)


def _active_scan_asset_keys():
    """Lowercased asset_ids with a fresh, unfinished scan-state file."""
    keys = set()
    try:
        paths = list(_scan_runs_dir().glob("*.scan-state.json"))
    except Exception:
        return keys
    for path in paths:
        data = _read_scan_state(path)
        if not _scan_data_is_active(data, path):
            continue
        asset_id = data.get("asset_id")
        if asset_id:
            keys.add(str(asset_id).lower())
    return keys


def _any_scan_active():
    """True iff any scan-state file is fresh and unfinished."""
    try:
        paths = list(_scan_runs_dir().glob("*.scan-state.json"))
    except Exception:
        return False
    return any(_scan_data_is_active(_read_scan_state(path), path)
               for path in paths)


def _collect_scans(fresh_only):
    """Scan-state rows [{slug, phase, updated_at, service, asset_id}],
    newest first by scan-state file mtime. Slug is derived from the
    filename (strip ".scan-state.json") -- authoritative because
    /scan-state?slug= looks up by filename -- and only files whose
    derived slug fullmatches _SLUG_RE are included. Fields come from
    the parsed JSON when str-or-None, else None. Never raises:
    unreadable entries are skipped. With fresh_only, only scans that
    are fresh (mtime < 900s) and unfinished qualify (see
    _scan_data_is_active); otherwise any readable state whose phase
    is not done/error qualifies, however stale (an abandoned/killed
    scan stuck mid-phase is discoverable for resume; finished scans
    are excluded by phase)."""
    try:
        paths = list(_scan_runs_dir().glob("*.scan-state.json"))
    except Exception:
        return []
    rows = []
    for path in paths:
        try:
            name = path.name
            if not name.endswith(".scan-state.json"):
                continue
            slug = name[:-len(".scan-state.json")]
            if not _SLUG_RE.fullmatch(slug):
                continue
            try:
                mtime = path.stat().st_mtime
            except Exception:
                continue
            data = _read_scan_state(path)
            if fresh_only:
                if not _scan_data_is_active(data, path):
                    continue
            elif not isinstance(data, dict) \
                    or data.get("phase") in _SCAN_DONE_PHASES:
                continue

            def _str_or_none(value):
                return value if isinstance(value, str) else None

            rows.append((mtime, {
                "slug": slug,
                "phase": _str_or_none(data.get("phase")),
                "updated_at": _str_or_none(data.get("updated_at")),
                "service": _str_or_none(data.get("service")),
                "asset_id": _str_or_none(data.get("asset_id")),
            }))
        except Exception:
            continue
    rows.sort(key=lambda row: row[0], reverse=True)
    return [row[1] for row in rows]


def _active_scans():
    """Fresh, unfinished scans, newest first (see _collect_scans)."""
    return _collect_scans(fresh_only=True)


def _discoverable_scans():
    """Unfinished scans regardless of freshness, newest first (see
    _collect_scans): stale in-progress states a killed/interrupted
    run or a long traverse gap left behind still surface here so the
    monitor can resume them, while done/error states never do."""
    return _collect_scans(fresh_only=False)


class _RestoredScanProc:
    """poll-by-pid stand-in for a scan process spawned before a
    control-server execv restart: the child (its own session leader)
    survives the execv, but its Popen object does not. poll() returns
    None while the pid is alive, else 0 -- the Popen contract that
    _scan_proc and _stop_scan_processes rely on."""

    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        return None if _pid_alive(self.pid) else 0


def _scan_launch_path(slug):
    return _scan_runs_dir() / f"{slug}.scan-launch.json"


def _persist_scan_launch(slug, pid, url, service, profile):
    """Persist a spawned scan's launch metadata next to its scan
    state, so POST /control-restart's execv (which loses the
    in-memory _SCAN_PROCS registry while the scan process itself
    survives) can restore the entry -- a Peacock scan's URL/profile
    cannot be re-derived from its state file. Best-effort: a write
    failure must never fail the spawn that just succeeded."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return
    try:
        _scan_runs_dir().mkdir(parents=True, exist_ok=True)
        _scan_launch_path(slug).write_text(json.dumps({
            "pid": pid, "url": url, "service": service,
            "profile": profile or ""}), encoding="utf-8")
    except Exception:
        pass


def _clear_scan_launch(slug):
    try:
        _scan_launch_path(slug).unlink()
    except Exception:
        pass


def _restore_scan_proc(slug):
    """Rebuild a registry entry from the persisted launch metadata
    when the pid is still alive (see _persist_scan_launch); a dead
    or unverifiable pid clears the stale sidecar. Returns the entry
    or None."""
    data = _read_scan_state(_scan_launch_path(slug))
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 \
            or not _pid_alive(pid):
        _clear_scan_launch(slug)
        return None
    entry = {"proc": _RestoredScanProc(pid),
             "url": str(data.get("url") or ""),
             "service": str(data.get("service") or ""),
             "profile": str(data.get("profile") or "")}
    _SCAN_PROCS[slug] = entry
    return entry


def _scan_proc(slug):
    """Live registry entry for slug, or None. Consulting the registry
    prunes an entry whose process has exited (poll() is not None);
    a proc without a poll method (test doubles) is treated as live.
    A registry miss falls back to the persisted launch metadata, so
    a scan spawned before an execv restart is restored (and then
    pruned the same way once its pid dies)."""
    entry = _SCAN_PROCS.get(slug)
    if entry is None:
        return _restore_scan_proc(slug)
    proc = entry.get("proc") if isinstance(entry, dict) else None
    if proc is None:
        _SCAN_PROCS.pop(slug, None)
        _clear_scan_launch(slug)
        return None
    try:
        exited = proc.poll() is not None
    except AttributeError:
        return entry
    except Exception:
        return entry
    if exited:
        _SCAN_PROCS.pop(slug, None)
        _clear_scan_launch(slug)
        return None
    return entry


def _spawn_scan(slug, url, service, profile):
    """Spawn scanner/scan_title.sh for slug and register it; returns
    the Popen. No env kwarg: the child inherits this server's env
    (a user-set SCAN_SECONDS applies, otherwise scan_title.sh's
    SCAN_SECONDS=0 default runs the play pass to episode end)."""
    runs_dir = _scan_runs_dir()
    log_path = runs_dir / f"{slug}-scan.log"
    args = ["sh", str(_scan_title_path()),
            "--slug", slug, "--service", service, "--url", url]
    if profile:
        args += ["--profile", profile]
    runs_dir.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(args, stdout=log_fh,
                                stderr=subprocess.STDOUT,
                                start_new_session=True)
    _SCAN_PROCS[slug] = {"proc": proc, "url": url, "service": service,
                         "profile": profile or ""}
    _persist_scan_launch(slug, getattr(proc, "pid", None), url, service,
                         profile)
    return proc


def _scan_pids_from_ps(ps_text, slug, self_pid=None):
    """Pids of a slug's scan processes in `ps -axo pid=,command=`
    output: live_sample.py / refine_window.py children first, then
    scan_title.sh shells, pid-sorted within each group. A line
    matches only when its command carries the slug as the exact
    value of the process's slug flag (--scan-slug for live_sample,
    --slug for the others), so a longer slug sharing a prefix does
    not match. pid 1 and self_pid (default: this process) are
    excluded. Pure; never raises on odd lines."""
    if self_pid is None:
        try:
            self_pid = os.getpid()
        except Exception:
            self_pid = None
    children = []
    shells = []
    seen = set()

    def _flag_matches(cmd, flag):
        pattern = (re.escape(flag) + r"\s+" + re.escape(slug)
                   + r"(?:\s|$)")
        return re.search(pattern, cmd) is not None

    for line in str(ps_text or "").splitlines():
        m = re.match(r"\s*(\d+)\s+(.*)$", line)
        if not m:
            continue
        try:
            pid = int(m.group(1))
        except ValueError:
            continue
        cmd = m.group(2)
        if pid == 1 or pid == self_pid or pid in seen:
            continue
        if "live_sample.py" in cmd and _flag_matches(cmd, "--scan-slug"):
            children.append(pid)
        elif "refine_window.py" in cmd and _flag_matches(cmd, "--slug"):
            children.append(pid)
        elif "scan_title.sh" in cmd and _flag_matches(cmd, "--slug"):
            shells.append(pid)
        else:
            continue
        seen.add(pid)
    return sorted(children) + sorted(shells)


def _scan_ps_text():
    """`ps -axo pid=,command=` output, or "" on any failure (macOS
    has no /proc, so ps is the process table)."""
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            capture_output=True, text=True, timeout=10)
        return result.stdout or ""
    except Exception:
        return ""


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    except Exception:
        return False
    return True


def _stop_scan_processes(slug):
    """Stop a slug's scan processes; returns the sorted pids
    signalled ([] when nothing was running). The registry process
    (spawned in its own session, so pgid == pid) gets SIGTERM to its
    process group, up to ~5s to exit, then SIGKILL to the group.
    External processes (scans launched outside this server) are
    swept from ps, SIGTERMed children-first, given 3s, then SIGKILLed
    if they survived. Never raises: ps/signal failures just narrow
    the result."""
    signalled = []
    try:
        entry = _scan_proc(slug)
    except Exception:
        entry = None
    if entry is not None:
        proc = entry.get("proc") if isinstance(entry, dict) else None
        _SCAN_PROCS.pop(slug, None)
        _clear_scan_launch(slug)
        pid = getattr(proc, "pid", None) if proc is not None else None
        if isinstance(pid, int) and not isinstance(pid, bool) \
                and pid > 1:
            try:
                os.killpg(pid, signal.SIGTERM)
            except Exception:
                pass
            else:
                signalled.append(pid)

                def _exited():
                    try:
                        return proc.poll() is not None
                    except AttributeError:
                        return not _pid_alive(pid)
                    except Exception:
                        return not _pid_alive(pid)

                deadline = time.monotonic() + 5
                while not _exited() and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not _exited():
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except Exception:
                        pass
    try:
        ext_pids = _scan_pids_from_ps(_scan_ps_text(), slug)
    except Exception:
        ext_pids = []
    ext_pids = [p for p in ext_pids if p not in signalled]
    termed = []
    for pid in ext_pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            continue
        termed.append(pid)
    signalled.extend(termed)
    if termed:
        deadline = time.monotonic() + 3
        survivors = [p for p in termed if _pid_alive(p)]
        while survivors and time.monotonic() < deadline:
            time.sleep(0.05)
            survivors = [p for p in survivors if _pid_alive(p)]
        for pid in survivors:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    return sorted(set(signalled))


# --- Caption pulls ----------------------------------------------------
# Caption pulls spawned by this server: slug -> {"proc", ...}. The
# pull's own captions-state file carries progress across polls. v1
# has NO persist/restore sidecar (unlike scans): after a server
# restart an orphaned pull reads running=false here even though its
# state file keeps advancing -- acceptable for now.
_CAPTIONS_PROCS = {}
_CAPTIONS_LOCK = threading.RLock()
_CAPTIONS_SERVICES = ("disneyplus", "peacock", "hulu")
_CAPTIONS_CONTENT_TYPES = {
    "json": "application/json",
    "vtt": "text/vtt",
    "filter": "application/json",
}
_CAPTIONS_ACTIVE_MAX_AGE_S = 120
_CAPTIONS_DONE_PHASES = ("done", "error")


def _captions_path():
    return Path(__file__).resolve().parent.parent / "scanner" \
        / "caption_pull.py"


def _captions_state_path(slug):
    return _scan_runs_dir() / f"{slug}.captions-state.json"


def _captions_log_path(slug):
    return _scan_runs_dir() / f"{slug}-captions.log"


def _captions_file_path(slug, kind):
    """Output path for kind json/vtt/filter under runs, or None when
    kind is not one of those."""
    names = {
        "json": f"{slug}-captions.json",
        "vtt": f"{slug}.captions.vtt",
        "filter": f"{slug}-language.json",
    }
    name = names.get(kind)
    if name is None:
        return None
    return _scan_runs_dir() / name


def _captions_entry_proc(entry):
    """Proc object from a registry entry (dict or bare proc), or
    None."""
    if isinstance(entry, dict):
        return entry.get("proc")
    return entry


def _captions_proc(slug):
    """Live registry entry for slug, or None. Consulting the registry
    prunes an entry whose process has exited (poll() is not None);
    a proc without a poll method (test doubles) is treated as live.
    No persist/restore: see the _CAPTIONS_PROCS note above."""
    entry = _CAPTIONS_PROCS.get(slug)
    if entry is None:
        return None
    proc = _captions_entry_proc(entry)
    if proc is None:
        _CAPTIONS_PROCS.pop(slug, None)
        return None
    try:
        exited = proc.poll() is not None
    except AttributeError:
        return entry
    except Exception:
        return entry
    if exited:
        _CAPTIONS_PROCS.pop(slug, None)
        return None
    return entry


def _captions_state_data(slug):
    """Parsed captions-state JSON dict for slug, or None (missing,
    unreadable, corrupt, or non-dict). Never raises."""
    try:
        return _read_scan_state(_captions_state_path(slug))
    except Exception:
        return None


def _captions_proc_status(slug):
    """(running, pid, returncode) for slug from the proc registry.

    A live (poll() is None) proc reports running with its pid; an
    exited proc still reports its pid/returncode (the raw entry is
    captured before _captions_proc prunes it); no entry reports
    (False, None, None). A proc without poll() counts as live."""
    running = False
    pid = None
    returncode = None
    try:
        raw_entry = _CAPTIONS_PROCS.get(slug)
    except Exception:
        raw_entry = None
    try:
        live_entry = _captions_proc(slug)
    except Exception:
        live_entry = None
    entry = live_entry if live_entry is not None else raw_entry
    if entry is not None:
        proc = _captions_entry_proc(entry)
        if proc is not None:
            raw_pid = getattr(proc, "pid", None)
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
                pid = raw_pid
            poll = getattr(proc, "poll", None)
            if callable(poll):
                try:
                    rc = poll()
                except Exception:
                    running = True
                else:
                    if rc is None:
                        running = True
                    elif isinstance(rc, int) \
                            and not isinstance(rc, bool):
                        returncode = rc
            else:
                running = True
    return (bool(running), pid, returncode)


def _captions_state_body(slug, data):
    """Captions-state dict plus running/pid/returncode (the
    _handle_captions_state fields beyond ok)."""
    body = dict(data)
    running, pid, returncode = _captions_proc_status(slug)
    body["running"] = running
    body["pid"] = pid
    body["returncode"] = returncode
    return body


def _collect_captions_states():
    """Readable captions-state rows [{slug, mtime, data}], newest
    first by file mtime. Slug is derived from the filename (strip
    ".captions-state.json") and only valid slugs are included.
    Unreadable/corrupt/non-dict files are skipped. Never raises."""
    suffix = ".captions-state.json"
    try:
        paths = list(_scan_runs_dir().glob("*.captions-state.json"))
    except Exception:
        return []
    rows = []
    for path in paths:
        try:
            name = path.name
            if not name.endswith(suffix):
                continue
            slug = name[:-len(suffix)]
            if not _SLUG_RE.fullmatch(slug):
                continue
            try:
                mtime = path.stat().st_mtime
            except Exception:
                continue
            data = _captions_state_data(slug)
            if not isinstance(data, dict):
                continue
            rows.append((mtime, {"slug": slug, "mtime": mtime,
                                  "data": data}))
        except Exception:
            continue
    rows.sort(key=lambda row: row[0], reverse=True)
    return [row[1] for row in rows]


def _captions_active_payload():
    """Discovery payload for GET /captions-active: {ok, active,
    running, slug, state}.

    Selection: (1) a slug with a live registry proc (newest state
    updated_at among them, else any live slug); (2) else the newest
    fresh (<120s) unfinished state file; (3) else the newest state
    file overall; (4) else nulls. Never raises."""
    empty = {"ok": True, "active": False, "running": False,
             "slug": None, "state": None}
    try:
        rows = _collect_captions_states()
        live_slugs = []
        try:
            registry_slugs = list(_CAPTIONS_PROCS.keys())
        except Exception:
            registry_slugs = []
        for slug in registry_slugs:
            if not isinstance(slug, str) \
                    or not _SLUG_RE.fullmatch(slug):
                continue
            try:
                if _captions_proc(slug) is not None:
                    live_slugs.append(slug)
            except Exception:
                continue
        slug = None
        data = None
        active = False
        running = False
        if live_slugs:
            live = set(live_slugs)
            cands = [r for r in rows if r["slug"] in live]
            if cands:
                def _live_key(row):
                    upd = row["data"].get("updated_at")
                    return (upd if isinstance(upd, str) else "",
                            row["mtime"])
                chosen = max(cands, key=_live_key)
                slug = chosen["slug"]
                data = chosen["data"]
            else:
                slug = live_slugs[0]
            active = True
            running = True
        elif rows:
            now = time.time()
            chosen = None
            for row in rows:
                if row["data"].get("phase") in _CAPTIONS_DONE_PHASES:
                    continue
                if now - row["mtime"] >= _CAPTIONS_ACTIVE_MAX_AGE_S:
                    continue
                chosen = row
                break
            if chosen is not None:
                slug = chosen["slug"]
                data = chosen["data"]
                active = True
                running = True
            else:
                slug = rows[0]["slug"]
                data = rows[0]["data"]
        else:
            return dict(empty)
        state = None
        if data is not None:
            state = _captions_state_body(slug, data)
            # Selection semantics win over the registry snapshot
            # (a fresh unfinished file with no registry entry is
            # running with pid None; a done/stale newest file is not).
            state["running"] = bool(running)
        return {"ok": True, "active": bool(active),
                "running": bool(running), "slug": slug, "state": state}
    except Exception:
        return dict(empty)


def _captions_args(slug, url, service, title, asset, runs_dir):
    """caption_pull.py argv for a pull (pure; for tests)."""
    args = [sys.executable, str(_captions_path()),
            "--slug", slug, "--url", url, "--service", service,
            "--out-dir", str(runs_dir),
            "--state-file",
            str(Path(runs_dir) / f"{slug}.captions-state.json")]
    if title:
        args += ["--title", title]
    if asset:
        args += ["--asset-id", asset]
    return args


def _captions_spawn(slug, url, service, title, asset):
    """Spawn scanner/caption_pull.py for slug and register it;
    returns the Popen. No env kwarg: the child inherits this
    server's env (CDP_PORT included)."""
    runs_dir = _scan_runs_dir()
    log_path = _captions_log_path(slug)
    args = _captions_args(slug, url, service, title, asset, runs_dir)
    runs_dir.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(args, stdout=log_fh,
                                stderr=subprocess.STDOUT,
                                start_new_session=True)
    _CAPTIONS_PROCS[slug] = {"proc": proc, "url": url,
                             "service": service, "title": title or "",
                             "asset_id": asset or "", "asset": asset or ""}
    return proc


def _captions_service_for(url, service):
    """Normalized caption-pull service, or None (unknown). "disney"
    normalizes to "disneyplus"; an empty service is derived from the
    URL host (peacocktv/disneyplus/hulu)."""
    svc = str(service or "").strip().lower()
    if svc == "disney":
        svc = "disneyplus"
    if svc:
        return svc if svc in _CAPTIONS_SERVICES else None
    lowered = str(url or "").lower()
    if "peacocktv" in lowered:
        return "peacock"
    if "disneyplus" in lowered:
        return "disneyplus"
    if "hulu" in lowered:
        return "hulu"
    return None


def _stop_captions_proc(slug):
    """Stop a slug's registered caption-pull process; returns
    [pid] signalled, or [] when nothing was running. SIGTERM
    (terminate()), a brief wait, then SIGKILL (kill()) if still
    alive. Never raises, and never deletes state/outputs."""
    try:
        entry = _captions_proc(slug)
    except Exception:
        entry = None
    if entry is None:
        return []
    proc = _captions_entry_proc(entry)
    _CAPTIONS_PROCS.pop(slug, None)
    if proc is None:
        return []
    pid = getattr(proc, "pid", None)
    pid_ok = isinstance(pid, int) and not isinstance(pid, bool) and pid > 1
    signalled = False
    terminate = getattr(proc, "terminate", None)
    if callable(terminate):
        try:
            terminate()
            signalled = True
        except Exception:
            signalled = False
    if not signalled and pid_ok:
        try:
            os.kill(pid, signal.SIGTERM)
            signalled = True
        except Exception:
            pass
    if not signalled:
        return []

    def _exited():
        poll = getattr(proc, "poll", None)
        if callable(poll):
            try:
                return poll() is not None
            except Exception:
                return not _pid_alive(pid) if pid_ok else True
        return not _pid_alive(pid) if pid_ok else True

    deadline = time.monotonic() + 3
    while not _exited() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not _exited():
        kill = getattr(proc, "kill", None)
        try:
            if callable(kill):
                kill()
            elif pid_ok:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
    return [pid] if pid_ok else []


# --- Serve mode (:8080 index.html swap) -------------------------------
# stream.sh serves SERVE_DIR (default ~/.cache/syft-restream/hls-live)
# statically on :8080. It can show the player OR the scanner monitor,
# not both, so the control server swaps SERVE_DIR/index.html between
# player.html and scan_monitor.html: automatically while a scan is
# active (background watcher in main()), with a manual override via
# POST /serve-mode that sticks until the scan ends.
_SERVE = {"mode": "player", "manual": False, "was_active": False}
_SERVE_LOCK = threading.Lock()
_SERVE_POLL_S = 5.0
_SERVE_THREAD = None


def _serve_dir():
    env = os.environ.get("SERVE_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".cache" / "syft-restream" / "hls-live"


def _serve_player_path():
    return Path(__file__).resolve().parent / "player.html"


def _serve_scan_path():
    return _scan_monitor_path()


def _serve_transition(mode, manual, was_active, active):
    """(mode, manual, active) after one scan-activity sample.

    Start edge (active rises): auto-switch to scan, unless manual
    scan was already chosen. A manual *player* choice only sticks
    mid-scan (was_active already true, no edge); set while idle it
    must not poison the next scan's auto-switch, so this edge
    overrides it (and clears manual).
    End edge (active falls): auto-switch back to player unless
    manual, and clear manual either way on this edge. Steady state
    is unchanged. Pure; the returned active feeds was_active."""
    active = bool(active)
    if active and not was_active:
        if not manual or mode == "player":
            mode = "scan"
            manual = False
    elif was_active and not active:
        if not manual:
            mode = "player"
        manual = False
    return (mode, manual, active)


def _apply_serve_mode(mode):
    """Copy the mode's source page to SERVE_DIR/index.html atomically
    (index.html.tmp-<pid> then os.replace). Never raises: failures
    log to stderr and return False."""
    tmp_path = None
    try:
        if mode == "scan":
            source = _serve_scan_path()
        elif mode == "player":
            source = _serve_player_path()
        else:
            print(f"[control] serve-mode apply: unknown mode {mode!r}",
                  file=sys.stderr, flush=True)
            return False
        data = Path(source).read_bytes()
        serve_dir = _serve_dir()
        serve_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = serve_dir / f"index.html.tmp-{os.getpid()}"
        tmp_path.write_bytes(data)
        os.replace(tmp_path, serve_dir / "index.html")
        return True
    except Exception as exc:
        print(f"[control] serve-mode apply failed for {mode!r}: {exc!r}",
              file=sys.stderr, flush=True)
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
        return False


def _serve_status():
    with _SERVE_LOCK:
        mode = _SERVE["mode"]
        manual = _SERVE["manual"]
    return {"ok": True, "mode": mode, "manual": bool(manual),
            "scan_active": _any_scan_active()}


def _serve_set_mode(mode, manual, was_active=None):
    """Set mode/manual (and was_active when given); copy the page
    when the mode changed, or always when manual (a manual POST).
    Returns the /serve-mode status payload."""
    with _SERVE_LOCK:
        changed = _SERVE["mode"] != mode
        _SERVE["mode"] = mode
        _SERVE["manual"] = bool(manual)
        if was_active is not None:
            _SERVE["was_active"] = bool(was_active)
    if changed or manual:
        _apply_serve_mode(mode)
    return _serve_status()


def _serve_watch_tick():
    """One watcher sample: fold scan activity through the transition
    and copy on a mode change. Returns the current mode."""
    active = _any_scan_active()
    with _SERVE_LOCK:
        new_mode, new_manual, new_was = _serve_transition(
            _SERVE["mode"], _SERVE["manual"], _SERVE["was_active"], active)
        changed = _SERVE["mode"] != new_mode
        _SERVE["mode"] = new_mode
        _SERVE["manual"] = new_manual
        _SERVE["was_active"] = new_was
    if changed:
        _apply_serve_mode(new_mode)
    return new_mode


def _serve_watch_loop():
    while True:
        try:
            _serve_watch_tick()
        except Exception as exc:
            print(f"[control] serve-mode watcher tick failed: {exc!r}",
                  file=sys.stderr, flush=True)
        time.sleep(_SERVE_POLL_S)


def _start_serve_watcher():
    """Start the daemon serve-mode watcher (main() only, never at
    import). Idempotent; returns the thread."""
    global _SERVE_THREAD
    if _SERVE_THREAD is not None and _SERVE_THREAD.is_alive():
        return _SERVE_THREAD
    _SERVE_THREAD = threading.Thread(target=_serve_watch_loop,
                                     daemon=True, name="serve-watcher")
    _SERVE_THREAD.start()
    return _SERVE_THREAD


def _derive_slug(title):
    """Slugify a title: lower, non-alnum runs -> hyphen, trimmed."""
    return re.sub(r"[^a-z0-9]+", "-",
                  str(title or "").lower()).strip("-")


def _param(params, name, default=""):
    vals = params.get(name) if isinstance(params, dict) else None
    if not vals:
        return default
    return vals[0]


# "off": the title has cuts but every category is disabled in the
# extension's category preferences (all-titles or per-title; published
# count is then the ENABLED count, 0). Kept distinct from "checked"
# (known title, no cuts) so the player badge never claims
# "Filtered"/"no cuts" inaccurately.
_FILTER_STATUSES = ("filtered", "checked", "unfiltered", "off")


def _filter_status_from_state(state):
    """(status, count) from state["filter"] (extension-published JSON:
    {"asset": uuid, "status": ..., "count": n}).

    The published asset must match the asset key parsed from
    state["url"], so a stale dataset from the previous title can never
    badge the current one. Any parse failure, asset mismatch/missing,
    or status outside the allowed set -> ("unfiltered", 0)."""
    if not isinstance(state, dict):
        return ("unfiltered", 0)
    raw = state.get("filter")
    if not raw:
        return ("unfiltered", 0)
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return ("unfiltered", 0)
    if not isinstance(parsed, dict):
        return ("unfiltered", 0)
    asset_key = _asset_key(state.get("url"))
    asset = parsed.get("asset")
    if (not asset_key or not isinstance(asset, str) or not asset
            or asset.lower() != asset_key):
        return ("unfiltered", 0)
    status = parsed.get("status")
    if status not in _FILTER_STATUSES:
        return ("unfiltered", 0)
    count = parsed.get("count", 0)
    if isinstance(count, bool) or not isinstance(count, (int, float)):
        count = 0
    else:
        count = int(count)
        if count < 0:
            count = 0
    return (status, count)


# --- JustWatch episode catalogue -------------------------------------
# Prev/next for ANY Disney+ show, resolved server-side: JustWatch lists
# per-episode Disney+ offers whose deeplinkURL is the exact
# disneyplus.com/play/<uuid> the guest plays. Catalogues are cached
# per title (12h for hits, 5min for failures/empty) so polling /state
# never hammers the API; _enrich reads the cache only and kicks a
# background refresh on a miss, while /episode delta may fetch inline.
_JW_URL = "https://apis.justwatch.com/graphql"
_JW_USER_AGENT = ("Mozilla/5.0 (Macintosh Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0.0.0 Safari/0.0.0.0")
_JW_TIMEOUT_S = 10
# Query shapes live-verified against the JW GraphQL schema (variables
# carry the enums/filter objects; content() requires country+language).
_JW_SEARCH_QUERY = """
query GetSearchTitles($filter: TitleFilter!, $country: Country!,
    $language: Language!) {
  popularTitles(country: $country, filter: $filter, first: 10,
      sortBy: POPULAR, sortRandomSeed: 0) {
    edges { node {
      id objectId objectType
      content(country: $country, language: $language) {
        title originalReleaseYear
        ... on ShowContent { externalIds { imdbId tmdbId } }
      }
    } }
  }
}"""
_JW_DETAILS_QUERY = """
query GetTitleNode($nodeId: ID!, $country: Country!, $language: Language!,
    $filter: OfferFilter!) {
  node(id: $nodeId) {
    id
    ... on Show {
      seasons(sortDirection: ASC) {
        content(country: $country, language: $language) {
          ... on SeasonContent { seasonNumber }
        }
        episodes(sortDirection: ASC) {
          content(country: $country, language: $language) {
            title runtime
            ... on EpisodeContent { seasonNumber episodeNumber }
          }
          offers(country: $country, platform: WEB, filter: $filter) {
            standardWebURL
            deeplinkURL(platform: WEB)
            package { packageId shortName }
            monetizationType
          }
        }
      }
    }
  }
}"""

_SERVICE_SUFFIX_RE = re.compile(
    r"\s*(?:-|–|—)\s*(Disney\+|Peacock|Hulu|Netflix|Max|HBO Max|"
    r"Paramount\+|Prime Video|Apple TV\+)\s*$", re.IGNORECASE)


def _clean_show_title(raw):
    """Guest tab title -> show title (server mirror of the player's
    cleanTitle): "Agents of S.H.I.E.L.D. | Disney+" -> the show part."""
    t = str(raw or "").strip()
    t = re.sub(r"^watch\s+", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*\|\s*.*$", "", t)
    t = _SERVICE_SUFFIX_RE.sub("", t)
    return t.strip()


def _norm_title(title):
    """Lowercased alphanumerics only, for catalogue title matching."""
    return "".join(ch for ch in str(title or "").lower() if ch.isalnum())


def _jw_pick_show(edges, cleaned_title):
    """Node id of the best search hit for cleaned_title, or None.

    Prefer exact normalized equality, then a hit whose normalized
    title contains (or is contained in) the target -- JW calls it
    "Marvel's Agents of S.H.I.E.L.D." where the guest says "Agents of
    S.H.I.E.L.D." -- earliest edge wins within a tier."""
    if not edges:
        return None
    target = _norm_title(cleaned_title)
    if not target:
        return None
    candidates = []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node") if isinstance(edge.get("node"), dict) \
            else edge
        if not isinstance(node, dict) or node.get("id") is None:
            continue
        content = node.get("content") \
            if isinstance(node.get("content"), dict) else {}
        title = content.get("title") or node.get("title")
        candidates.append((node.get("id"), _norm_title(title)))
    for node_id, norm in candidates:
        if norm and norm == target:
            return node_id
    for node_id, norm in candidates:
        if norm and (norm in target or target in norm):
            return node_id
    return None


_PLAY_URL_RE = re.compile(
    r"/play/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{12})", re.IGNORECASE)


def _play_uuid_from_url(url):
    """Disney+ play UUID in a URL, or None. Affiliate-wrapped URLs
    (…bn5x.net/…?u=<urlencoded play URL>) unwrap via the u= param."""
    if not url or not isinstance(url, str):
        return None
    m = _PLAY_URL_RE.search(url)
    if m:
        return m.group(1).lower()
    try:
        params = parse_qs(urlparse(url).query)
    except Exception:
        return None
    for value in params.get("u", []):
        m = _PLAY_URL_RE.search(value)
        if m:
            return m.group(1).lower()
    return None


_HULU_WATCH_RE = re.compile(
    r"hulu\.com/watch/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{12})", re.IGNORECASE)


def _offer_play_uuid(offer):
    """Play UUID from one JW offer, if it is a Disney+ (dnp) offer with a
    /play/ UUID, or a Hulu (hlu) offer with a /watch/ UUID.

    Hulu-on-Disney+ bundle titles list their Disney+
    offer as the *series entity* URL for every episode (no per-episode
    play UUID), but the Hulu offer's /watch/<uuid> is exactly the UUID
    the guest plays at disneyplus.com/play/<same uuid> (verified live).
    deeplinkURL wins; standardWebURL (unwrapped when affiliate-wrapped)
    is the fallback. Offers with no package info are accepted here --
    the /play/UUID URL shape is itself Disney-specific."""
    if not isinstance(offer, dict):
        return None
    pkg = offer.get("package") if isinstance(offer.get("package"), dict) \
        else {}
    is_dnp = (pkg.get("shortName") == "dnp"
              or pkg.get("packageId") == 337
              or str(pkg.get("packageId")) == "337")
    is_hlu = (pkg.get("shortName") == "hlu"
              or pkg.get("packageId") == 15
              or str(pkg.get("packageId")) == "15")
    if pkg and not (is_dnp or is_hlu):
        return None
    for key in ("deeplinkURL", "standardWebURL"):
        url = offer.get(key)
        uuid = _play_uuid_from_url(url)
        if uuid:
            return uuid
        if is_hlu and isinstance(url, str):
            m = _HULU_WATCH_RE.search(url)
            if m:
                return m.group(1).lower()
    return None


def _jw_episodes_from_details(data):
    """[{season, episode, title, runtime_min, play_uuid}] from a JW
    show-details response (or its data/node dict). Season >= 1,
    episode >= 1, Disney offer with a /play/ UUID only; deduped by
    play_uuid and sorted by (season, episode)."""
    if not isinstance(data, dict):
        return []
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    node = inner.get("node") if isinstance(inner.get("node"), dict) \
        else inner
    if not isinstance(node, dict):
        return []
    seasons = node.get("seasons")
    if not isinstance(seasons, list):
        return []
    records = []
    seen = set()
    for season in seasons:
        if not isinstance(season, dict):
            continue
        for ep in season.get("episodes") or []:
            if not isinstance(ep, dict):
                continue
            content = ep.get("content") \
                if isinstance(ep.get("content"), dict) else {}
            season_num = content.get("seasonNumber")
            if season_num is None:
                season_num = ep.get("seasonNumber", season.get("seasonNumber"))
            episode_num = content.get("episodeNumber")
            if episode_num is None:
                episode_num = ep.get("episodeNumber")
            if (isinstance(season_num, bool)
                    or isinstance(episode_num, bool)):
                continue
            try:
                season_num = int(season_num)
                episode_num = int(episode_num)
            except (TypeError, ValueError):
                continue
            if season_num < 1 or episode_num < 1:
                continue
            offers = ep.get("offers") or content.get("offers") or []
            if not isinstance(offers, list):
                offers = []
            play_uuid = None
            for offer in offers:
                play_uuid = _offer_play_uuid(offer)
                if play_uuid:
                    break
            if not play_uuid or play_uuid in seen:
                continue
            seen.add(play_uuid)
            runtime = content.get("runtime", ep.get("runtime"))
            if isinstance(runtime, bool) \
                    or not isinstance(runtime, (int, float)):
                runtime_min = None
            else:
                runtime_min = int(runtime)
            records.append({
                "season": season_num,
                "episode": episode_num,
                "title": content.get("title") or ep.get("title") or "",
                "runtime_min": runtime_min,
                "play_uuid": play_uuid,
            })
    records.sort(key=lambda r: (r["season"], r["episode"]))
    return records


def _jw_graphql(query, variables):
    """One JW GraphQL POST; returns the response data dict. Raises on
    transport failure, GraphQL errors, or a schema-less response."""
    payload = json.dumps({"query": query, "variables": variables}) \
        .encode("utf-8")
    req = urllib.request.Request(
        _JW_URL, data=payload,
        headers={"User-Agent": _JW_USER_AGENT,
                 "Content-Type": "application/json",
                 "Accept": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=_JW_TIMEOUT_S) as resp:
        body = resp.read()
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("JustWatch response is not an object")
    if data.get("errors"):
        raise RuntimeError(
            f"JustWatch GraphQL errors: {data['errors']!r}")
    result = data.get("data")
    if not isinstance(result, dict):
        raise ValueError("JustWatch response missing data object")
    return result


def _jw_fetch_catalogue(cleaned_title):
    """Episode catalogue for a cleaned show title via JW search +
    details. Raises on transport/schema failure; [] when no show
    matches or the show has no usable episodes."""
    title = str(cleaned_title or "").strip()
    if not title:
        return []
    def _search(packages):
        flt = {"searchQuery": title, "objectTypes": ["SHOW"]}
        if packages:
            flt["packages"] = packages
        result = _jw_graphql(_JW_SEARCH_QUERY, {
            "filter": flt, "country": "US", "language": "en"})
        popular = result.get("popularTitles") \
            if isinstance(result.get("popularTitles"), dict) else {}
        return popular.get("edges") or []

    # Disney+-package search first (disambiguates same-name shows);
    # fall back to an unfiltered search for Hulu-on-Disney-bundle-only
    # titles (no dnp package on JW US for some such shows, but their
    # Hulu episode UUIDs are the guest's disneyplus.com/play/ UUIDs —
    # verified live).
    node_id = _jw_pick_show(_search(["dnp"]), title)
    if not node_id:
        node_id = _jw_pick_show(_search(None), title)
    if not node_id:
        return []
    details = _jw_graphql(_JW_DETAILS_QUERY, {
        "nodeId": node_id, "country": "US", "language": "en",
        "filter": {"bestOnly": True}})
    return _jw_episodes_from_details(details)


# Catalogue cache: normalized cleaned title ->
# {fetched_at, episodes(list|None), node_id}. Hits live 12h;
# failures (episodes=None) and empty results live 5min so polls (via
# _catalogue_kick) don't hammer JW, mirroring the AX negative cache.
_CATALOGUE = {}
_CATALOGUE_LOCK = threading.Lock()
_CATALOGUE_FETCHING = set()
_CATALOGUE_TTL_S = 12 * 3600
_CATALOGUE_NEGATIVE_TTL_S = 5 * 60


def _catalogue_age_s(entry):
    """Age of a cache entry in seconds, or None if unusable. Our own
    fetched_at values are monotonic (AX-cache style); epoch-style
    values (>1e9, e.g. time.time() seeds) use the wall clock."""
    fetched = entry.get("fetched_at") if isinstance(entry, dict) else None
    if isinstance(fetched, bool) or not isinstance(fetched, (int, float)):
        return None
    fetched = float(fetched)
    now = time.time() if fetched > 1e9 else time.monotonic()
    return now - fetched


def _catalogue_is_fresh(entry):
    if not isinstance(entry, dict):
        return False
    ttl = _CATALOGUE_TTL_S if entry.get("episodes") \
        else _CATALOGUE_NEGATIVE_TTL_S
    age = _catalogue_age_s(entry)
    return age is not None and age < ttl


def _catalogue_lookup_locked(key):
    """(actual_key, entry|None) for a normalized key; caller holds
    _CATALOGUE_LOCK. Falls back to any key normalizing to the same
    title (e.g. a raw-title seed)."""
    entry = _CATALOGUE.get(key)
    if entry is not None:
        return key, entry
    for existing_key, existing in _CATALOGUE.items():
        if _norm_title(existing_key) == key:
            return existing_key, existing
    return key, None


def _catalogue_for_title(title, allow_fetch):
    """Episodes list for a (raw or cleaned) title, or None.

    A fresh entry (hit within 12h, failure/empty within 5min) is
    returned as-is -- [] for a fresh empty result, None for a fresh
    negative -- without fetching. On a miss/stale entry, fetches only
    when allow_fetch (storing a negative entry on failure); with
    allow_fetch=False a miss/stale returns None (cache-only callers
    such as _enrich then kick a background refresh)."""
    cleaned = _clean_show_title(title)
    key = _norm_title(cleaned)
    if not key:
        return None
    with _CATALOGUE_LOCK:
        _actual_key, entry = _catalogue_lookup_locked(key)
        if entry is not None and _catalogue_is_fresh(entry):
            return entry.get("episodes")
        if not allow_fetch:
            return None
        if key in _CATALOGUE_FETCHING:
            return None  # a fetch for this title is already running
        _CATALOGUE_FETCHING.add(key)
    episodes = None
    try:
        episodes = _jw_fetch_catalogue(cleaned)
    except Exception as exc:
        print(f"[control] JustWatch catalogue fetch failed for "
              f"{cleaned!r}: {exc!r}", file=sys.stderr, flush=True)
        episodes = None
    with _CATALOGUE_LOCK:
        _CATALOGUE_FETCHING.discard(key)
        for existing_key in list(_CATALOGUE):
            if existing_key != key and _norm_title(existing_key) == key:
                del _CATALOGUE[existing_key]
        _CATALOGUE[key] = {"fetched_at": time.monotonic(),
                           "episodes": episodes, "node_id": None}
    return episodes


def _catalogue_background_refresh(cleaned_title, key):
    # _catalogue_kick pre-marked this key in-flight; unmark so the
    # _catalogue_for_title call below owns the single-flight slot.
    with _CATALOGUE_LOCK:
        _CATALOGUE_FETCHING.discard(key)
    try:
        _catalogue_for_title(cleaned_title, allow_fetch=True)
    except Exception as exc:  # _catalogue_for_title stores negatives itself
        print(f"[control] JustWatch catalogue background refresh "
              f"failed for {cleaned_title!r}: {exc!r}",
              file=sys.stderr, flush=True)


def _catalogue_kick(title):
    """Spawn a daemon refresh for a miss/stale title (single-flight,
    mirroring the AX background refresh). True if spawned."""
    cleaned = _clean_show_title(title)
    key = _norm_title(cleaned)
    if not key:
        return False
    with _CATALOGUE_LOCK:
        actual_key, entry = _catalogue_lookup_locked(key)
        if entry is not None and _catalogue_is_fresh(entry):
            return False
        if key in _CATALOGUE_FETCHING or actual_key in _CATALOGUE_FETCHING:
            return False
        _CATALOGUE_FETCHING.add(key)
    threading.Thread(target=_catalogue_background_refresh,
                     args=(cleaned, key), daemon=True,
                     name="catalogue-refresh").start()
    return True


def _catalogue_index(episodes, asset_key):
    """Index of asset_key in a catalogue episodes list, or None."""
    if not episodes or not asset_key:
        return None
    for i, ep in enumerate(episodes):
        if not isinstance(ep, dict):
            continue
        uuid = ep.get("play_uuid") or ep.get("uuid")
        if uuid and str(uuid).lower() == asset_key:
            return i
    return None


def _catalogue_neighbour_uuid(episodes, idx, direction):
    """Nearest playable episode UUID stepping from idx in direction
    (+1/-1), skipping unplayable catalogue entries; None if there is
    no playable neighbour that way (filtered library only)."""
    if not episodes or idx is None:
        return None
    step = 1 if direction > 0 else -1
    j = idx + step
    while 0 <= j < len(episodes):
        ep = episodes[j]
        if isinstance(ep, dict):
            uuid = ep.get("play_uuid") or ep.get("uuid")
            if uuid and _is_playable_asset(uuid):
                return uuid
        j += step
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


# PLAY NEXT presence from the most recent AX fetch: True/False once a
# tree has been parsed for the current asset, None = unknown (no fetch
# yet for this asset). Dict-sentinel style matches _LAST_ASSET_KEY.
_AX_PLAY_NEXT = {"value": None}


async def _ax_attempt(cdp):
    """One AX-tree fetch + parse: (ax, slider_now, slider_max)."""
    tree = await cdp.call("Accessibility.getFullAXTree")
    nodes = tree.get("nodes", [])
    names = [((n.get("name") or {}).get("value", "") or "") for n in nodes]
    _AX_PLAY_NEXT["value"] = any(name == "PLAY NEXT" for name in names)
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


_AX_ASSET_UNSET = object()
_AX_EP_UNSET = _AX_ASSET_UNSET
_LAST_ASSET_KEY = {"value": _AX_ASSET_UNSET}
# Last finite pres_max (player seek-slider valuemax) seen for an asset.
# Disney+ unmounts/remounts the player chrome (and slider) between polls,
# so pres_max appears in only ~1 in 3 /state responses; stickiness here
# keeps the displayed duration from flickering to --:-- on the misses.
# Keyed by asset_key so a new asset never inherits the previous one's
# duration. Guarded by TRACKER_LOCK in _enrich (handler threads).
_LAST_PRES_MAX = {"asset_key": None, "value": None}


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
        self.asset_key = None
        self.offset = 0.0
        self.anchored = False
        self.chunk = None
        self.chunk_index = 0
        self.last_t = None
        self.last_abs = None
        self._generation = 0
        self.needs_seed = False
        self._seed_t = None
        self._seed_asset_key = None
        self._seed_chunk_index = None
        self._seed_generation = None

    def _reset(self, asset_key):
        self.asset_key = asset_key
        self.offset = 0.0
        self.anchored = False
        self.chunk = None
        self.chunk_index = 0
        self.last_t = None
        self.last_abs = None
        self._generation += 1
        self.needs_seed = False
        self._seed_t = None
        self._seed_asset_key = None
        self._seed_chunk_index = None
        self._seed_generation = None

    @staticmethod
    def _provisional_ad(chunk) -> bool:
        if chunk is None:
            return False
        if chunk["dur_max"] is None:
            # Duration never votes until finite: a legitimate
            # episode-start content chunk reports dur=None until near
            # its end (t_min~20 from preload swap-in), indistinguishable
            # by (t, dur) from a swapped-in preroll ad. The AX
            # strong-evidence path in the /state handler (presentation
            # clock frozen while t advances) is the dur-None ad signal;
            # see the scanner ChunkAdTracker fix for the same lesson.
            return False
        # Constant short duration = ad pod -- but only while t stays
        # within it. An MSE chunk may first report a short finite
        # duration and then grow (duration -> Infinity/null, which
        # never updates dur_max); t running past dur_max means the
        # chunk grew, not that it is still that short ad.
        return (chunk["samples"] >= 2
                and (chunk["dur_max"] - chunk["dur_first"]) <= 1
                and chunk["dur_max"] <= 240
                and (chunk["t_max"] or 0) <= chunk["dur_max"] + 5)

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
        self._seed_asset_key = None
        self._seed_chunk_index = None
        self._seed_generation = None

    def pending_seed(self):
        """Snapshot of a deferred seed request (see update), or None."""
        if not self.needs_seed:
            return None
        return {"t": self._seed_t, "asset_key": self._seed_asset_key,
                "chunk_index": self._seed_chunk_index,
                "generation": self._seed_generation}

    def seed_from_ax(self, ax_abs, seed_t, asset_key, chunk_index,
                     generation):
        """Anchor from an AX sample fetched OUTSIDE TRACKER_LOCK.

        ax_abs is the AX presentation position interpolated to
        seed_t (the video t of the sample that requested the seed),
        so offset = ax_abs - seed_t. Caller holds TRACKER_LOCK.
        No-ops (False) if another thread already anchored, or the
        asset/chunk/generation moved on while the fetch ran."""
        if self.anchored or ax_abs is None or seed_t is None:
            return False
        if asset_key != self.asset_key or generation != self._generation:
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
        asset_key = _asset_key(state.get("url"))
        if asset_key != self.asset_key:
            self._reset(asset_key)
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
            self._reset(asset_key)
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
                    self._seed_asset_key = asset_key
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
    filter_status, filter_count = _filter_status_from_state(state)
    state["filter_status"] = filter_status
    state["filter_count"] = filter_count
    # Asset change invalidates a negative AX entry (see
    # _ax_invalidate_negative) and any PLAY NEXT knowledge from the
    # previous title; unchanged assets never clear either.
    asset_key = _asset_key(state.get("url"))
    if (_LAST_ASSET_KEY["value"] is not _AX_ASSET_UNSET
            and asset_key != _LAST_ASSET_KEY["value"]):
        _ax_invalidate_negative()
        _AX_PLAY_NEXT["value"] = None
    _LAST_ASSET_KEY["value"] = asset_key
    # Scan activity for the current asset (set computed once here;
    # the player page blocks display while this is true).
    state["scan_active"] = bool(
        asset_key and asset_key in _active_scan_asset_keys())
    with _SERVE_LOCK:
        state["serve_mode"] = _SERVE["mode"]
    seed_info = None
    with TRACKER_LOCK:
        # Sticky pres_max: refresh the cache on a finite positive
        # sample, otherwise replay the cached value for this asset
        # (slider unmounted this poll). pres_now stays live above.
        pm = state.get("pres_max")
        if (isinstance(pm, (int, float)) and not isinstance(pm, bool)
                and 0 < pm < float("inf")):
            _LAST_PRES_MAX["asset_key"] = asset_key
            _LAST_PRES_MAX["value"] = pm
        elif (_LAST_PRES_MAX["value"] is not None
                and _LAST_PRES_MAX["asset_key"] == asset_key):
            state["pres_max"] = _LAST_PRES_MAX["value"]
        elif _LAST_PRES_MAX["asset_key"] != asset_key:
            _LAST_PRES_MAX["asset_key"] = None
            _LAST_PRES_MAX["value"] = None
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
                                        seed_info["asset_key"],
                                        seed_info["chunk_index"],
                                        seed_info["generation"]):
                    abs_t = ax_abs
    state["abs_t"] = abs_t
    state["in_ad"] = in_ad
    ax_age, ax_fetches = _ax_stats()
    state["ax_age_s"] = ax_age
    state["ax_fetches"] = ax_fetches
    # Read after any seeding fetch above, so a tree parsed during this
    # very enrich reports its PLAY NEXT presence for the new asset.
    state["has_next_episode"] = _AX_PLAY_NEXT["value"]
    # JustWatch catalogue position (Disney+ only, cache only -- never
    # fetch inline here; a miss kicks a background refresh). When the
    # current asset is in a fresh catalogue it is authoritative for
    # prev/next, overriding the AX PLAY NEXT guess above.
    state["episode_catalogue"] = None
    state["has_prev_episode"] = None
    if "disneyplus.com" in (state.get("url") or ""):
        cleaned_title = _clean_show_title(state.get("title"))
        cat_episodes = _catalogue_for_title(cleaned_title,
                                            allow_fetch=False) \
            if cleaned_title else None
        if cat_episodes:
            idx = _catalogue_index(cat_episodes, asset_key)
            if idx is not None:
                current = cat_episodes[idx]
                state["episode_catalogue"] = {
                    "season": current.get("season"),
                    "episode": current.get("episode"),
                    "index": idx,
                    "count": len(cat_episodes),
                }
                state["has_prev_episode"] = idx > 0
                state["has_next_episode"] = idx < len(cat_episodes) - 1
            # Fresh catalogue but this play UUID is not in it (e.g. a
            # form JW does not list): fields stay unknown, no kick.
        elif cat_episodes is None:
            _catalogue_kick(cleaned_title)
        # [] = fresh empty/negative catalogue: stay unknown, no kick
        # (the kick itself also suppresses fresh negatives).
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


def _apply_play_expr():
    """Unmute + desired rate + play on the best <video> (episode nav)."""
    return ("(() => { const v = " + _BEST + "; if (!v) return 'no-video';"
            " v.muted = false;"
            f" v.playbackRate = {DESIRED_RATE!r};"
            " const p = v.play(); if (p && p.catch) p.catch(() => {});"
            " return 'ok'; })()")

# Pause the guest <video> (PLAY NEXT landed on unfiltered content:
# the player must not keep playing it in play mode; the player page
# blocks display via filter_status/scan_active).
_PAUSE_VIDEO_EXPR = ("(() => { const v = " + _BEST + ";"
                     " if (v) v.pause(); return 'ok'; })()")


async def _goto_url_and_apply(url, expect=None):
    """Navigate to url, then apply rate/unmute/play once location.href
    contains expect (default: the URL's own asset UUID)."""
    if expect is None:
        expect = _asset_key(url) or url
    async with CDP(page_ws()) as cdp:
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call("Page.navigate", url=url)
        apply_expr = _apply_play_expr()
        # Wait for the URL to actually switch first (the old page's video
        # still reports t/dur during navigation -- breaking on that makes
        # prev/next a no-op that just re-applies rate to the old episode).
        for _ in range(150):
            await asyncio.sleep(0.2)
            state = json.loads(await cdp.eval(STATE_EXPR))
            if expect and expect not in (state.get("url") or ""):
                continue
            if state.get("t") is not None and state.get("dur") is not None:
                await cdp.eval(apply_expr)
                try:
                    await cdp.eval(_HIDE_CHROME_EXPR)
                except Exception:
                    pass
                break
        return json.loads(await cdp.eval(STATE_EXPR))


async def _goto_and_apply(uuid):
    return await _goto_url_and_apply(
        f"https://www.disneyplus.com/play/{uuid}", uuid)


# Disney's player exposes PLAY NEXT in shadow DOM (mounted after a
# mouse wake) as <div role=button aria-label="PLAY NEXT"
# data-qa="play-next.button-container">. Prefer the data-qa element;
# fall back to a [role=button] whose aria-label is exactly PLAY NEXT
# (case-insensitive). Largest bounding-rect area wins within a tier
# (hidden/zero-size duplicates lose); click it.
_PLAY_NEXT_EXPR = ("(() => { " + _CC_WALK +
                   " let bestQa = null; let bestQaArea = -1;"
                   " let bestFb = null; let bestFbArea = -1;"
                   " for (const el of walk(document)) {"
                   "  const get = el.getAttribute ? el.getAttribute.bind(el) : null;"
                   "  if (!get) continue;"
                   "  const qa = get('data-qa') === 'play-next.button-container';"
                   "  const fb = get('role') === 'button'"
                   "   && /^play next$/i.test(get('aria-label') || '');"
                   "  if (!qa && !fb) continue;"
                   "  const r = el.getBoundingClientRect();"
                   "  const area = r.width * r.height;"
                   "  if (qa && area > bestQaArea) { bestQaArea = area; bestQa = el; }"
                   "  else if (fb && area > bestFbArea)"
                   "   { bestFbArea = area; bestFb = el; } }"
                   " const best = bestQa || bestFb;"
                   " if (!best) return 'not-found';"
                   " best.click(); return 'clicked'; })()")


class _PlayNextNotFound(Exception):
    """No PLAY NEXT button mounted (title/position has no next episode)."""


async def _play_next_async():
    """Go to the next episode via the player's own PLAY NEXT button.

    Clones _cc_apply's wake ritual (mouse wake mounts the shadow-DOM
    chrome), clicks PLAY NEXT, then polls STATE_EXPR for the URL to
    change away from the starting URL (with t present) and re-applies
    rate/unmute/play like _goto_and_apply. Raises _PlayNextNotFound
    when no button is found; TimeoutError when the click does not
    navigate within ~15s. Returns the final STATE_EXPR dict."""
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        start_state = json.loads(await cdp.eval(STATE_EXPR))
        start_url = start_state.get("url")
        await cdp.call("Input.dispatchMouseEvent", type="mouseMoved",
                       x=_WAKE_POINT[0], y=_WAKE_POINT[1])
        await asyncio.sleep(0.8)
        try:
            await cdp.eval(_HIDE_CHROME_EXPR)
        except Exception:
            pass
        click_result = await cdp.eval(_PLAY_NEXT_EXPR)
        await _hide_chrome_and_park(cdp)
        if click_result == "not-found":
            raise _PlayNextNotFound(
                "no PLAY NEXT button (no next episode)")
        # 75 x 0.2s = ~15s for the player to navigate to the next title.
        for _ in range(75):
            await asyncio.sleep(0.2)
            state = json.loads(await cdp.eval(STATE_EXPR))
            if (state.get("url") != start_url
                    and state.get("t") is not None):
                await cdp.eval(_apply_play_expr())
                try:
                    await cdp.eval(_HIDE_CHROME_EXPR)
                except Exception:
                    pass
                break
        else:
            raise TimeoutError(
                "PLAY NEXT clicked but episode URL did not change "
                "within ~15s")
        return json.loads(await cdp.eval(STATE_EXPR))


def _handle_episode(params):
    try:
        cur = json.loads(asyncio.run(eval_js(STATE_EXPR)))
    except Exception as exc:
        return 502, {"ok": False, "action": "episode", "error": repr(exc)}
    cur_ep = episode_for_url(cur.get("url"))
    target = None
    catalogue_uuid = None
    use_play_next = False

    def _catalogue_position():
        """(episodes, index|None) for the current Disney+ title,
        fetching inline (the user asked for prev/next explicitly)."""
        episodes = _catalogue_for_title(
            _clean_show_title(cur.get("title")), allow_fetch=True)
        return episodes, _catalogue_index(
            episodes, _asset_key(cur.get("url")))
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
        if delta == 0:
            return 400, {"ok": False, "action": "episode",
                         "error": "delta must be nonzero"}
        if abs(delta) > 1:
            return 400, {"ok": False, "action": "episode",
                         "error": "delta must be 1 or -1"}
        if delta == 1:
            if (cur_ep is not None and cur_ep["num"] < 3
                    and _is_playable_asset(
                        EPISODES[cur_ep["num"] + 1][0])):
                target = cur_ep["num"] + 1
            elif "disneyplus.com" in (cur.get("url") or ""):
                # Catalogue walk to the nearest PLAYABLE next episode
                # (verified target unplayable also lands here);
                # PLAY NEXT only when the current ep is not listed.
                cat_episodes, idx = _catalogue_position()
                if idx is not None:
                    catalogue_uuid = _catalogue_neighbour_uuid(
                        cat_episodes, idx, 1)
                    if not catalogue_uuid:
                        return 404, {"ok": False, "action": "episode",
                                     "error": "no filtered next episode"}
                if not catalogue_uuid:
                    use_play_next = True
            else:
                # Past (or outside) the verified set on a non-Disney
                # player: its own PLAY NEXT button knows the next ep.
                use_play_next = True
        else:  # delta == -1; no previous-episode button in the player
            if (cur_ep is not None and cur_ep["num"] > 1
                    and _is_playable_asset(
                        EPISODES[cur_ep["num"] - 1][0])):
                target = cur_ep["num"] - 1
            elif "disneyplus.com" in (cur.get("url") or ""):
                cat_episodes, idx = _catalogue_position()
                if idx is None:
                    return 404, {"ok": False, "action": "episode",
                                 "error": "episode catalogue "
                                          "unavailable for this title"}
                catalogue_uuid = _catalogue_neighbour_uuid(
                    cat_episodes, idx, -1)
                if not catalogue_uuid:
                    return 404, {"ok": False, "action": "episode",
                                 "error": "no filtered previous episode"}
            else:
                return 400, {"ok": False, "action": "episode",
                             "error": "previous episode unavailable: "
                                      "no episode catalogue for this "
                                      "title yet"}
    else:
        return 400, {"ok": False, "action": "episode",
                     "error": "episode requires ?n= or ?delta="}
    if catalogue_uuid is not None:
        try:
            state = asyncio.run(_goto_and_apply(catalogue_uuid))
        except Exception as exc:
            return 502, {"ok": False, "action": "episode",
                         "error": repr(exc)}
        _ax_invalidate_negative()  # successful goto: retry AX immediately
        return 200, {"ok": True, "action": "episode", **_enrich(state)}
    if use_play_next:
        try:
            state = asyncio.run(_play_next_async())
        except _PlayNextNotFound:
            return 404, {"ok": False, "action": "episode",
                         "error": "no PLAY NEXT button (no next episode)"}
        except Exception as exc:
            return 502, {"ok": False, "action": "episode",
                         "error": repr(exc)}
        # PLAY NEXT is not library-aware: if it landed on an asset
        # that is neither playable nor actively being scanned, pause
        # the guest so unfiltered content does not keep playing (the
        # player page blocks display via filter_status). Best-effort.
        landed_key = _asset_key(state.get("url"))
        if (not _is_playable_asset(landed_key)
                and landed_key not in _active_scan_asset_keys()):
            try:
                asyncio.run(eval_js(_PAUSE_VIDEO_EXPR))
            except Exception:
                pass
        _ax_invalidate_negative()  # successful nav: retry AX immediately
        _AX_PLAY_NEXT["value"] = None  # new episode: presence unknown
        return 200, {"ok": True, "action": "episode", **_enrich(state)}
    if target not in EPISODES:
        return 400, {"ok": False, "action": "episode",
                     "error": f"episode {target} outside verified set"}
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


def direct_seek_target(target, dur, pres_max):
    """Asset-clock target for a direct (no bar-click) presentation seek,
    or None when the direct path is unsafe.

    The direct set is only valid when ``dur`` is the WHOLE-asset
    duration: on chunked playback (Disney+) ``dur`` is the current
    chunk's duration, far below the whole-title ``pres_max``, so
    target + (dur - pres_max) goes negative and clamps to the chunk
    start (the seek silently does nothing). Allow a small positive
    offset (Peacock whole-asset case: dur >= pres_max - 30) only;
    anything else falls through to the bar-click path. Pure helper."""
    vals = []
    for v in (target, dur, pres_max):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        vals.append(f)
    tgt, dur_f, pres_max_f = vals
    if dur_f < pres_max_f - 30:
        return None
    return tgt + (dur_f - pres_max_f)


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
        asset_target = None
        if not st0.get("paused") and st0.get("t") is not None:
            asset_target = direct_seek_target(
                target, st0.get("dur"), st0.get("pres_max"))
        if asset_target is not None:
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


def _handle_library():
    entries = []
    for entry in _load_library().get("entries") or []:
        if not isinstance(entry, dict):
            continue
        enriched_entry = dict(entry)
        enriched_entry["status"] = _library_status(entry)
        entries.append(enriched_entry)
    entries.sort(key=_library_sort_key)
    return 200, {"ok": True, "entries": entries}


def _handle_play_asset(params):
    raw_asset = str(_param(params, "asset") or "").strip()
    asset_key = _asset_key(raw_asset)
    if not asset_key:
        return 400, {"ok": False, "action": "play-asset",
                     "error": "asset must be a UUID"}
    entry = _library_index().get(asset_key)
    if entry is None:
        return 404, {"ok": False, "action": "play-asset",
                     "error": "not in filtered library"}
    url = _play_url_for_entry(entry, asset_key)
    try:
        state = asyncio.run(_goto_url_and_apply(url, asset_key))
    except Exception as exc:
        return 502, {"ok": False, "action": "play-asset",
                     "error": repr(exc)}
    _ax_invalidate_negative()  # successful goto: retry AX immediately
    return 200, {"ok": True, "action": "play-asset", **_enrich(state)}


def _handle_scan_state(params):
    slug = str(_param(params, "slug") or "")
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}
    path = _scan_state_path(slug)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return 404, {"ok": False, "error": "no scan state for slug"}
    except OSError as exc:
        return 502, {"ok": False, "error": repr(exc)}
    try:
        data = json.loads(text)
    except Exception:
        return 502, {"ok": False, "error": "corrupt scan state for slug"}
    if not isinstance(data, dict):
        return 502, {"ok": False, "error": "corrupt scan state for slug"}
    body = dict(data)
    body["ok"] = True
    return 200, body


def _handle_scan_active(params):
    """Fresh scans drive "active"/"scans" (player gating relies on
    that freshness). The top-level slug/phase/updated_at mirror the
    newest fresh scan when one exists, else the newest discoverable
    (stale but unfinished) scan, else nulls -- so a monitor reload
    after a long traverse gap or a killed run still finds the scan
    to resume instead of reporting "No scan running". The full
    discoverable list (which may duplicate the fresh subset) rides
    along as "discoverable"."""
    scans = _active_scans()
    discoverable = _discoverable_scans()
    newest = scans[0] if scans else (
        discoverable[0] if discoverable else None)
    return 200, {
        "ok": True,
        "active": bool(scans),
        "slug": newest["slug"] if newest else None,
        "phase": newest["phase"] if newest else None,
        "updated_at": newest["updated_at"] if newest else None,
        "scans": scans,
        "discoverable": discoverable,
    }


def _handle_catalogue(params):
    cleaned = _clean_show_title(_param(params, "title"))
    episodes = _catalogue_for_title(cleaned, allow_fetch=True)
    if episodes is None:
        return 502, {"ok": False, "error": "catalogue lookup failed"}
    return 200, {"ok": True, "title": cleaned, "count": len(episodes),
                 "episodes": episodes}


def _handle_scan_start(params):
    title = str(_param(params, "title") or "")
    cleaned_title = _clean_show_title(title)
    url = str(_param(params, "url") or "").strip()
    service = str(_param(params, "service") or "").strip()
    profile = str(_param(params, "profile") or "").strip()
    slug = str(_param(params, "slug") or "").strip()
    if not url:
        # Resolve via the JustWatch catalogue: title + season/episode
        # -> play_uuid -> Disney+ play URL (service disney).
        try:
            season = int(str(_param(params, "season") or ""))
            episode = int(str(_param(params, "episode") or ""))
        except (TypeError, ValueError):
            return 400, {"ok": False,
                         "error": "season and episode are required "
                                  "to resolve url from title"}
        if not cleaned_title:
            return 400, {"ok": False,
                         "error": "title is required to resolve url"}
        cat_episodes = _catalogue_for_title(cleaned_title,
                                            allow_fetch=True)
        if cat_episodes is None:
            return 502, {"ok": False, "error": "catalogue lookup failed"}
        play_uuid = None
        for ep in cat_episodes:
            if (isinstance(ep, dict) and ep.get("season") == season
                    and ep.get("episode") == episode):
                play_uuid = ep.get("play_uuid") or ep.get("uuid")
                break
        if not play_uuid:
            return 404, {"ok": False,
                         "error": "episode not found in catalogue"}
        url = f"https://www.disneyplus.com/play/{play_uuid}"
        service = "disney"
    if not service:
        if "peacocktv" in url:
            service = "peacock"
        elif "disneyplus" in url:
            service = "disney"
        else:
            service = "disney"
    if not slug:
        slug = _derive_slug(cleaned_title)
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}
    log_path = _scan_runs_dir() / f"{slug}-scan.log"
    # Atomic check-and-spawn: the scan-state file alone is not
    # enough -- a just-spawned scan has not written it yet (and the
    # state may be stale/missing), so also consult the live process
    # registry, and hold the lock across both checks and the spawn
    # so concurrent /scan requests cannot race past them.
    with _SCAN_SPAWN_LOCK:
        if _scan_is_active_for_slug(slug) \
                or _scan_proc(slug) is not None:
            return 409, {"ok": False,
                         "error": "scan already active for slug"}
        try:
            _spawn_scan(slug, url, service, profile)
        except Exception as exc:
            return 502, {"ok": False, "error": repr(exc)}
    return 202, {"ok": True, "slug": slug, "url": url,
                 "service": service, "log": str(log_path)}


def _handle_scan_stop(params):
    slug = str(_param(params, "slug") or "").strip()
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}
    stopped = _stop_scan_processes(slug)
    if stopped:
        return 200, {"ok": True, "slug": slug, "stopped": stopped}
    return 404, {"ok": False,
                 "error": "no running scan processes for slug"}


def _handle_scan_restart(params):
    slug = str(_param(params, "slug") or "").strip()
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}
    # Hold the spawn lock across determine-args/stop/spawn so a
    # concurrent /scan cannot slip in between the stop (which drops
    # the registry entry) and the respawn. Relaunch args are
    # determined BEFORE stopping: the registry entry is dropped by
    # _stop_scan_processes. (The entry may be one restored from the
    # persisted launch metadata after an execv restart -- see
    # _restore_scan_proc -- which is what makes a Peacock scan
    # restartable across a control restart at all.)
    with _SCAN_SPAWN_LOCK:
        entry = _scan_proc(slug)
        if entry is not None:
            url = str(entry.get("url") or "")
            service = str(entry.get("service") or "")
            profile = str(entry.get("profile") or "")
        else:
            state = _read_scan_state(_scan_state_path(slug))
            asset_id = state.get("asset_id") if isinstance(state, dict) \
                else None
            if isinstance(state, dict) \
                    and state.get("service") in ("disneyplus", "disney") \
                    and isinstance(asset_id, str) and asset_id:
                url = f"https://www.disneyplus.com/play/{asset_id}"
                service = "disney"
                profile = ""
            else:
                return 409, {"ok": False,
                             "error": "cannot restart: scan was not started "
                                      "by the control server and its URL "
                                      "cannot be derived (use Stop, then "
                                      "Start scan)"}
        _stop_scan_processes(slug)
        time.sleep(1)
        try:
            _spawn_scan(slug, url, service, profile)
        except Exception as exc:
            return 502, {"ok": False, "error": repr(exc)}
    return 202, {"ok": True, "slug": slug, "url": url,
                 "service": service}


def _handle_captions_start(params):
    cleaned_title = _clean_show_title(str(_param(params, "title") or ""))
    url = str(_param(params, "url") or "").strip()
    asset = str(_param(params, "asset") or "").strip()
    if not asset:
        asset = str(_param(params, "asset_id") or "").strip()
    slug = str(_param(params, "slug") or "").strip()
    if not url:
        return 400, {"ok": False, "error": "url is required"}
    service = _captions_service_for(url, str(_param(params, "service") or ""))
    if service is None:
        return 400, {"ok": False, "error": "unknown service"}
    if not slug:
        slug = _derive_slug(cleaned_title)
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}
    with _CAPTIONS_LOCK:
        if _captions_proc(slug) is not None:
            return 409, {"ok": False,
                         "error": "caption pull already running for slug"}
        try:
            proc = _captions_spawn(slug, url, service, cleaned_title, asset)
        except Exception as exc:
            return 502, {"ok": False, "error": repr(exc)}
    pid = getattr(proc, "pid", None)
    if isinstance(pid, bool) or not isinstance(pid, int):
        pid = None
    return 202, {"ok": True, "slug": slug, "pid": pid,
                 "service": service, "url": url}


def _handle_captions_state(params):
    slug = str(_param(params, "slug") or "")
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}
    path = _captions_state_path(slug)
    data = _captions_state_data(slug)
    if data is None:
        # Missing -> 404; present but unreadable/corrupt -> 502.
        try:
            exists = path.exists()
        except Exception:
            exists = False
        if exists:
            return 502, {"ok": False,
                         "error": "corrupt caption state for slug"}
        return 404, {"ok": False, "error": "no caption state for slug"}
    body = _captions_state_body(slug, data)
    body["ok"] = True
    return 200, body


def _handle_captions_active(params):
    """GET /captions-active: which caption pull the scanner monitor
    should attach to on page load (see _captions_active_payload)."""
    return 200, _captions_active_payload()


def _handle_captions_stop(params):
    slug = str(_param(params, "slug") or "").strip()
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}
    stopped = _stop_captions_proc(slug)
    if stopped:
        return 200, {"ok": True, "slug": slug, "stopped": stopped}
    return 404, {"ok": False,
                 "error": "no running caption pull for slug"}


def _handle_captions_file(params):
    """GET /captions-file lookup: (code, body, content_type,
    filename). On error body is a JSON-able dict and filename is
    None; on success body is the file's bytes."""
    slug = str(_param(params, "slug") or "")
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}, \
            "application/json", None
    kind = str(_param(params, "kind") or "").strip().lower()
    path = _captions_file_path(slug, kind)
    if path is None:
        return 400, {"ok": False, "error": "invalid kind"}, \
            "application/json", None
    try:
        body = path.read_bytes()
    except FileNotFoundError:
        return 404, {"ok": False, "error": "no caption file for slug"}, \
            "application/json", None
    except OSError as exc:
        return 502, {"ok": False, "error": repr(exc)}, \
            "application/json", None
    return 200, body, _CAPTIONS_CONTENT_TYPES[kind], path.name


def _handle_promote(params):
    """POST /promote?slug=: eyes-free promotion via a promote_filter.py
    subprocess (--apply: guest extension storage + library registry,
    takes effect immediately). This handler never talks CDP itself;
    the subprocess does (and prints a single-line JSON summary last)."""
    slug = str(_param(params, "slug") or "").strip()
    if not _SLUG_RE.fullmatch(slug):
        return 400, {"ok": False, "error": "invalid slug"}
    runs_dir = _scan_runs_dir()
    if not (runs_dir / f"{slug}.asset.json").exists() \
            or not (runs_dir / f"{slug}.json").exists():
        return 404, {"ok": False,
                     "error": f"no scan artifacts for slug {slug}"}
    try:
        result = subprocess.run(
            [sys.executable, str(_scan_promote_path()),
             "--slug", slug, "--runs-dir", str(runs_dir), "--apply"],
            capture_output=True, text=True, timeout=180)
    except Exception as exc:
        return 502, {"ok": False, "error": repr(exc)}
    tail = "\n".join(part for part in
                     ((result.stderr or "").strip(),
                      (result.stdout or "").strip()) if part)[-2000:]
    lines = [line for line in (result.stdout or "").splitlines()
             if line.strip()]
    parsed = None
    if lines:
        try:
            candidate = json.loads(lines[-1])
        except (TypeError, ValueError):
            candidate = None
        if isinstance(candidate, dict):
            parsed = candidate
    if result.returncode != 0 or parsed is None \
            or parsed.get("ok") is not True:
        return 502, {"ok": False, "error": tail or "promote failed"}
    parsed["ok"] = True
    return 200, parsed


def _schedule_control_restart():
    """Restart this server in place: after a beat (so the 200 reply
    flushes), execv a fresh interpreter on the stored bind/port.
    The environment is inherited across execv (CDP_PORT preserved)."""

    def _run():
        time.sleep(1.5)
        os.execv(sys.executable,
                 [sys.executable, os.path.abspath(__file__),
                  "--bind", _CONTROL_BIND, "--port", str(_CONTROL_PORT)])

    threading.Thread(target=_run, daemon=True,
                     name="control-restart").start()


def _handle_control_restart(params=None):
    _schedule_control_restart()
    return 200, {"ok": True, "restarting": True}


def _handle_serve_mode_status():
    return 200, _serve_status()


def _handle_serve_mode_set(params):
    mode = str(_param(params, "mode") or "").strip().lower()
    if mode not in ("player", "scan"):
        return 400, {"ok": False, "error": "mode must be player or scan"}
    return 200, _serve_set_mode(mode, True)


def handle(action, params):
    global DESIRED_RATE
    if action == "serve-mode":
        return _handle_serve_mode_set(params)
    if action == "library":
        return _handle_library()
    if action == "play-asset":
        return _handle_play_asset(params)
    if action == "scan":
        return _handle_scan_start(params)
    if action == "scan-stop":
        return _handle_scan_stop(params)
    if action == "scan-restart":
        return _handle_scan_restart(params)
    if action == "captions":
        return _handle_captions_start(params)
    if action == "captions-stop":
        return _handle_captions_stop(params)
    if action == "captions-state":
        return _handle_captions_state(params)
    if action == "captions-active":
        return _handle_captions_active(params)
    # "captions-file" (GET) is served as bytes by
    # Handler._serve_captions_file, bypassing this JSON router.
    if action == "promote":
        return _handle_promote(params)
    if action == "control-restart":
        return _handle_control_restart(params)
    if action == "scan-state":
        return _handle_scan_state(params)
    if action == "scan-active":
        return _handle_scan_active(params)
    if action == "catalogue":
        return _handle_catalogue(params)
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
            # Refresh after this branch's fetch (the _enrich snapshot
            # predates it when seeding did not fetch) -- unless the
            # episode catalogue already answered authoritatively.
            if enriched.get("episode_catalogue") is None:
                enriched["has_next_episode"] = _AX_PLAY_NEXT["value"]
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

    def _reply_bytes(self, code, body, content_type,
                     content_disposition=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if content_disposition:
            self.send_header("Content-Disposition", content_disposition)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_scan_monitor(self):
        """GET /scan: the scanner monitor page (plain 404 if absent)."""
        try:
            body = _scan_monitor_path().read_bytes()
        except OSError:
            self._reply_bytes(404, b"scan monitor not found\n",
                              "text/plain; charset=utf-8")
            return 404
        self._reply_bytes(200, body, "text/html; charset=utf-8")
        return 200

    def _serve_captions_file(self, params):
        """GET /captions-file: output bytes as an attachment (JSON
        error dict on failure, via _handle_captions_file)."""
        code, body, content_type, filename = _handle_captions_file(params)
        if code == 200:
            disposition = f'attachment; filename="{filename}"' \
                if filename else None
            self._reply_bytes(code, body, content_type,
                              content_disposition=disposition)
        else:
            self._reply(code, body)
        return code

    def _dispatch(self):
        parsed = urlparse(self.path)
        action = parsed.path.strip("/").split("/")[0] or "state"
        if action == "scan" and self.command == "GET":
            _code = self._serve_scan_monitor()
            print(f"[control] {self.command} {self.path} -> {_code}",
                  file=sys.stderr, flush=True)
            return
        if action == "captions-file" and self.command == "GET":
            _code = self._serve_captions_file(parse_qs(parsed.query))
            print(f"[control] {self.command} {self.path} -> {_code}",
                  file=sys.stderr, flush=True)
            return
        if action == "serve-mode" and self.command == "GET":
            _code, _payload = _handle_serve_mode_status()
            self._reply(_code, _payload)
            print(f"[control] {self.command} {self.path} -> {_code}",
                  file=sys.stderr, flush=True)
            return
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
    global _CONTROL_BIND, _CONTROL_PORT
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bind", required=True, help="address to bind (Tailscale IPv4)")
    ap.add_argument("--port", type=int, default=8081)
    args = ap.parse_args()
    _CONTROL_BIND = args.bind
    _CONTROL_PORT = args.port
    # Larger listen backlog than socketserver's default (5): the
    # player polls /state concurrently with action requests, and a
    # burst of simultaneous connects otherwise resets clients
    # (observed live: 1 of 12 burst requests dropped).
    class Server(ThreadingHTTPServer):
        request_queue_size = 64

    server = Server((args.bind, args.port), Handler)
    # Boot-sync SERVE_DIR/index.html with the initial mode: a restart
    # resets _SERVE to player while :8080 may still serve the monitor
    # from before the restart (watcher only copies on transitions).
    _apply_serve_mode(_SERVE["mode"])
    _start_serve_watcher()
    print(f"[control] listening http://{args.bind}:{args.port}/ (tailnet only)",
          file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
