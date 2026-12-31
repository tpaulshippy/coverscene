#!/usr/bin/env python3
"""Live sampling monitor: score the *playing* guest session frame by frame.

Connects to the guest Chrome over the CDP tunnel (default port 9223, see
filtering/windows-vm/cdp_nav_host.py), and at each tick:

  1. reads video.currentTime (the timestamp we record),
  2. captures the page viewport via Page.captureScreenshot (bytes in
     memory only -- frames are NEVER written to disk),
     Player chrome is hidden before each capture so frames/VLM input
     are clean (see HIDE_CHROME_EXPR/_hide_chrome),
  3. gates on a cheap grayscale frame-diff (scene change),
  4. scores the frame with NudeNetClassifier + the safety ONNX
     classifier (SafetyClassifier),
  5. appends one JSONL record {"t", "classifier", "safety",
     "safety_error", "verifier": null,
     "hits", "diff", "shot", "vlm", "categories", "mode"} for the rules
     layer (run_pipeline.py); step mode adds "step_target"/"seek_drift".

In play mode each non-paused tick is first checked for an ad (DOM
ad-chrome probe + provisional constant-short-duration chunk heuristic,
fail-open -- see :func:`detect_ad_snapshot`/:class:`ChunkAdTracker`):
ad ticks are skipped entirely (no screenshot, score or record), so no
frames are recorded for ads; post-hoc ``content_time`` filtering
remains the backstop.

Frames exist only in RAM and are dropped after scoring -- this samples a
live broadcast for timestamps/scores, it does not record the movie.
Verifier is left null in v1: suspect-tier points land in the rules
review queue by design until a verifier stage is wired.

Optional ``--scan-state PATH`` (with ``--scan-phase``/``--scan-slug``/
``--asset-id``/``--service``): records are kept in memory alongside the
JSONL writes and, after each scored sample, a JSON snapshot (position,
counts, current sample, confirmed intervals so far via
``rules.build_intervals``) is atomically rewritten to PATH
(tmp + os.replace) for a no-video monitor. See
:func:`build_scan_state_payload`; state-write failures only warn and
never break sampling. The snapshot's ``current.description`` is the
sticky latest VLM description: suspect/shot runs update it synchronously,
while audit-only triggers (``--audit-every`` hit, not suspect/shot) run
asynchronously on a single background thread (image copied first, one
in flight at a time) and never land on the record -- their descriptions
are monitor-only and rules decisions for those frames are unchanged.

Two modes:

* ``play`` (default): the original behaviour -- tick while the video
  plays, optionally sped up with ``--rate``. ``--interval`` is wall-clock
  seconds between ticks, so content-time spacing between samples is
  approximately ``interval * rate``. Play mode runs until the
  presentation (episode) ends -- :func:`episode_end_reached` on the
  seek-slider pres fields, with a sustained-ended fallback -- unless
  an optional ``--seconds`` wall-clock cap is set.
* ``step``: pause the player and step ``currentTime`` forward by
  ``--step-s`` content seconds per sample (see below).

Optional multi-category VLM scoring (both modes, ``--vlm-on``): when the
trigger fires (:func:`should_vlm` -- suspect classifier score, a shot
change, always, or a periodic ``--audit-every`` content-seconds audit),
the in-RAM frame is handed to the lazily imported ``OllamaVLMVerifier``
(``vlm_verifier.py``, imported only inside :func:`run` when first needed;
if that import fails, a warning goes to stderr, VLM is disabled for the
run, and sampling continues). Each record then carries ``vlm`` (the
verifier dict or None), ``categories`` (its categories dict or None),
``shot`` (scene-change flag), and ``mode``. The audit clock resets on
*any* actual VLM run, not just audit-triggered ones, so a suspect/shot
call also postpones the next audit (no audit spam right after a
triggered call). Frames stay RAM-only either way: the image is passed to
``classify`` and deleted before the next tick, nothing hits disk.

``--vlm-async`` (opt-in, default off -- sync behavior is unchanged):
every trigger (suspect/shot/always or audit) queues on the existing
single-flight background thread instead of blocking the tick, and the
verdict attaches to its record on completion (dropped dispatches keep
``vlm=None`` with the cheap scores still recorded). Records are then
buffered in memory and flushed at loop end; SIGTERM/SIGINT (e.g. from
refine_window.py at a window's presentation end) stop the loop
gracefully, drain the in-flight verdict and flush the buffer.

Step mode note: Disney+ may refuse -- or simply not move -- on direct
``currentTime`` sets (chunked player). Step mode therefore records the
actual post-seek time, the target, and ``seek_drift`` (actual - target)
on every record, so refusal is visible in the output rather than silent.
This sampler deliberately does NOT implement keyboard-arrow seeking;
``control_server`` owns that workaround.

Chunk rollover (step mode): on Disney+ ``duration`` is the length of the
current *chunk* (ads/intro/content segments), never the episode length,
so step mode NEVER stops on ``dur`` -- reaching a chunk end is routine,
not the end of the episode. It stops only on the ``--seconds`` wall
budget, a *real* ``ended`` in STATE (see :func:`ended_action`), or
Ctrl-C. Each Disney+ chunk asset itself reports ``ended=true`` at its
end (especially while paused there), so ended at a chunk end is a
normal transition to roll through, not episode end: :func:`ended_action`
routes chunk-end ended to the same rollover as a timed-out seek, and
only other ended states stop the loop. When a seek poll times out with
the player stuck at a chunk end (:func:`should_roll`: within 1.5s of the
chunk ``dur``, or no progress across the whole poll), step mode rolls to
the next chunk: ``playbackRate=1``, ``play()``, then poll STATE every
0.5s for up to 30s until :func:`chunk_rolled` fires (t drops >5s, dur
changes, or t advances >2s past the pre-roll t), then pause and resume
stepping from the new actual t. The first record after a successful roll
carries ``"chunk_roll": true`` (the key is absent on all other records).
If no roll happens within 30s, step mode prints a "wedged at chunk
boundary" (or "still ended after chunk roll") note to stderr and stops;
records already written are flushed. Recording is exactly-once per step
around ended-rolls: a loop-top ended-roll records nothing, and a
seek-poll-ended frame is recorded once before rolling.

Usage (CDP tunnel already up: ssh -N -L 9223:127.0.0.1:9222 admin@guest):
  python3 live_sample.py --seconds 180 \
      --out runs/the-office-s1e1.frames.jsonl

Defaults are deliberately dense: 1s ticks, every tick scored (a full
tick -- screenshot+decode+score -- measures ~0.22s, so 1s sampling is
cheap; 3s sampling left ~1s blind gaps and up to 9s gaps on static
shots behind the diff gate). Sub-second flashes can still fall between
ticks; recall on brief events is a labeled-set measurement, and the
offline keyframe path is the precision route (see README).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import math
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Reuse the proven CDP client from the guest-host tooling (same POC).
_HOST_DIR = Path(__file__).resolve().parent.parent / "windows-vm"
sys.path.insert(0, str(_HOST_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdp_nav_host import CDP, page_ws  # noqa: E402
from detect import NudeNetClassifier  # noqa: E402
from safety_classifier import SafetyClassifier  # noqa: E402
from rules import DEFAULT_CATEGORY_BARS, KNOWN_CATEGORIES, build_intervals  # noqa: E402

# Pick the LARGEST visible <video>, not the first: the Disney+ player
# keeps a hidden 0x0 preload <video> first in the DOM (verified live
# 2026-12-28), whose currentTime stays 0/paused forever. Mirrors
# findVideo() in filtering/filter-extension/content.js.
STATE_EXPR = """(() => { const vids = [...document.querySelectorAll('video')];
  let v = null, best = -1;
  for (const c of vids) { const r = c.getBoundingClientRect();
    const a = r.width * r.height; if (a > best) { best = a; v = c; } }
  let pres_now = null, pres_max = null;
  try {
    let s = (window.__syftSlider && window.__syftSlider.isConnected)
      ? window.__syftSlider : null;
    if (!s) {
      const roots = [document]; let fb = null; let fbBig = null;
      for (let i = 0; i < roots.length && !s; i++) {
        const r = roots[i];
        const cands = r.querySelectorAll
          ? r.querySelectorAll('[role=slider]') : [];
        for (const el of cands) {
          if (el.getAttribute('data-qa') === 'progress-bar.seekableRange') {
            s = el; window.__syftSlider = el; break;
          }
          if (!fb && el.getBoundingClientRect().width >= 100) fb = el;
          if (!fbBig && parseFloat(el.getAttribute('aria-valuemax')) >= 600)
            fbBig = el;
        }
        if (r.querySelectorAll) r.querySelectorAll('*').forEach(
          el => { if (el.shadowRoot) roots.push(el.shadowRoot); });
      }
      if (!s) s = fb || fbBig;
    }
    if (s) {
      const n = parseFloat(s.getAttribute('aria-valuenow'));
      const m = parseFloat(s.getAttribute('aria-valuemax'));
      pres_now = Number.isFinite(n) ? n : null;
      pres_max = Number.isFinite(m) ? m : null;
    }
  } catch (e) { pres_now = null; pres_max = null; }
  return JSON.stringify({t: v && v.currentTime, dur: v && v.duration,
    paused: v && v.paused, ended: v && v.ended,
    pres_now: pres_now, pres_max: pres_max,
    tab_visible: document.visibilityState === 'visible',
    title: document.title, url: location.href});
})()"""


# Re-apply playback rate on the largest visible video: Disney+ resets
# playbackRate to 1 at every segment (ad pod / content chunk) transition,
# so a one-off set does not stick across a whole episode scan.
SETRATE_EXPR = """(() => { const vids = [...document.querySelectorAll('video')];
  let v = null, best = -1;
  for (const c of vids) { const r = c.getBoundingClientRect();
    const a = r.width * r.height; if (a > best) { best = a; v = c; } }
  if (!v) return 'no video';
  v.muted = true; v.playbackRate = %RATE%;
  return String(v.playbackRate);
})()"""


# Pause the largest visible <video> (step mode entry). Same selection
# pattern as STATE_EXPR/SETRATE_EXPR above.
PAUSE_EXPR = """(() => { const vids = [...document.querySelectorAll('video')];
  let v = null, best = -1;
  for (const c of vids) { const r = c.getBoundingClientRect();
    const a = r.width * r.height; if (a > best) { best = a; v = c; } }
  if (!v) return 'no video';
  v.pause();
  return String(v.paused);
})()"""


# Step mode seek: jump the largest visible <video> to %TARGET% content
# seconds, force playbackRate back to 1, and pause so the following
# screenshot is a still frame. Disney+ chunked playback may ignore the
# currentTime set -- the caller polls STATE_EXPR, records the ACTUAL
# time plus seek_drift, and never assumes the seek landed (see module
# docstring; keyboard-arrow seeking lives in control_server, not here).
SEEK_EXPR = """(() => { const vids = [...document.querySelectorAll('video')];
  let v = null, best = -1;
  for (const c of vids) { const r = c.getBoundingClientRect();
    const a = r.width * r.height; if (a > best) { best = a; v = c; } }
  if (!v) return 'no video';
  v.playbackRate = 1;
  v.currentTime = %TARGET%;
  v.pause();
  return String(v.currentTime);
})()"""


# Chunk rollover (step mode): the seek timed out stuck at a chunk end.
# Play the largest visible <video> at rate 1 so the player advances into
# the next chunk on its own; the caller polls STATE_EXPR and pauses
# again once chunk_rolled() fires. muted=true mirrors SETRATE_EXPR and
# keeps the script-driven play() from autoplay rejection.
ROLL_PLAY_EXPR = """(() => { const vids = [...document.querySelectorAll('video')];
  let v = null, best = -1;
  for (const c of vids) { const r = c.getBoundingClientRect();
    const a = r.width * r.height; if (a > best) { best = a; v = c; } }
  if (!v) return 'no video';
  v.muted = true;
  v.playbackRate = 1;
  v.play();
  return String(v.currentTime);
})()"""


# Play-mode ad DOM probe: snapshot for detect_ad_snapshot(), mirroring
# probeAdSignal() in filtering/filter-extension/content.js. Selects the
# largest visible <video> (same idiom as STATE_EXPR), ascends to the
# player container (parentElement, then 2 more parents -- exactly as
# content.js probeAdSignal), collects
# whitespace-collapsed container text (slice 2000), classNames from the
# video + 3 ancestors (slice 500), and adSelectorHit from the known ad
# selectors (visible = getClientRects().length > 0) scoped to
# container-or-document. Never throws: any failure returns the JSON of
# an empty snapshot (which detect_ad_snapshot() classifies as no ad).
AD_PROBE_EXPR = """(() => { try {
  const vids = [...document.querySelectorAll('video')];
  let v = null, best = -1;
  for (const c of vids) { const r = c.getBoundingClientRect();
    const a = r.width * r.height; if (a > best) { best = a; v = c; } }
  const empty = JSON.stringify({text: '', classNames: '', adSelectorHit: false});
  if (!v) return empty;
  let container = v.parentElement;
  for (let i = 0; i < 2 && container && container.parentElement; i++) {
    container = container.parentElement;
  }
  const text = container
    ? String(container.textContent || '').replace(/\\s+/g, ' ').slice(0, 2000) : '';
  let classNames = '';
  let node = v;
  for (let j = 0; j < 4 && node; j++) {
    if (typeof node.className === 'string') classNames += ' ' + node.className;
    node = node.parentElement;
  }
  classNames = classNames.slice(0, 500);
  const AD_SELECTORS = [
    '.AdUnitView__adBarContainer',
    '.AdPlayer:not(.AdPlayer--hidden)',
    '[data-automationid="ad-overlay"]',
    '[data-testid="ad-badge"]',
    '[data-testid="ad-countdown"]',
    '.Timeline__playhead--ad'
  ];
  let adSelectorHit = false;
  const scope = container || document;
  for (let k = 0; k < AD_SELECTORS.length && !adSelectorHit; k++) {
    const hits = scope.querySelectorAll ? scope.querySelectorAll(AD_SELECTORS[k]) : [];
    for (let h = 0; h < hits.length; h++) {
      if (hits[h].getClientRects && hits[h].getClientRects().length > 0) {
        adSelectorHit = true;
        break;
      }
    }
  }
  return JSON.stringify({text: text, classNames: classNames,
    adSelectorHit: adSelectorHit});
} catch (e) {
  return JSON.stringify({text: '', classNames: '', adSelectorHit: false});
} })()"""


# Hide Disney player chrome before every screenshot: parent AX polls
# (and any mouse wake) mount .controls-header/.controls-footer (seek
# bar, pause/settings/fullscreen icons, timestamps) plus the overlay
# ::before/::after scrims, and a full-viewport capture would burn
# that chrome into safe-shot thumbnails and VLM/classifier input.
# Self-contained mirror of control_server's _HIDE_CHROME_EXPR (the
# scanner stays standalone -- do NOT import control_server): install
# a converged <style data-syft-hide> in the document and every shadow
# root on each capture, so remounts at chunk swaps / new shadow roots
# are covered by the per-capture install (no MutationObserver).
# Never throws: returns 'ok'/'err'.
HIDE_CHROME_EXPR = """(() => { try {
  const OVERLAY_TAG = 'MAIN-APP-CONTROLS-OVERLAY';
  const BASE_CSS = '.controls-header,.controls-footer{opacity:0!important;pointer-events:none!important;transition:none!important;animation:none!important}*{cursor:none!important}';
  const DOC_CSS = 'main-app-controls-overlay::before,main-app-controls-overlay::after{opacity:0!important;pointer-events:none!important;transition:none!important;animation:none!important}';
  const HOST_CSS = ':host::before,:host::after{opacity:0!important;pointer-events:none!important;transition:none!important;animation:none!important}';
  const roots = [document];
  for (let i = 0; i < roots.length; i++) {
    const root = roots[i];
    try {
      const isDoc = root === document;
      const isOverlay = !!(root.host && root.host.tagName === OVERLAY_TAG);
      const desired = BASE_CSS + (isDoc ? DOC_CSS : (isOverlay ? HOST_CSS : ''));
      let existing = null;
      try {
        existing = root.querySelector
          ? root.querySelector('style[data-syft-hide]') : null;
      } catch (e) {}
      let needs = true;
      if (existing) {
        if (existing.textContent === desired) needs = false;
        else existing.remove();
      }
      if (needs) {
        const st = document.createElement('style');
        st.setAttribute('data-syft-hide', '');
        st.textContent = desired;
        const host = isDoc
          ? (document.head || document.documentElement) : root;
        if (host) host.appendChild(st);
      }
    } catch (e) {}
    try {
      if (root.querySelectorAll) root.querySelectorAll('*').forEach(
        el => { if (el.shadowRoot) roots.push(el.shadowRoot); });
    } catch (e) {}
  }
  return 'ok';
} catch (e) {
  return 'err';
} })()"""


def frame_diff(prev_small, cur_small) -> float:
    """Mean absolute grayscale difference between two small frames."""
    import numpy as np

    if prev_small is None:
        return float("inf")
    return float(np.abs(prev_small.astype("int16") - cur_small.astype("int16")).mean())


def small_gray(pil_image):
    import numpy as np

    return np.asarray(pil_image.convert("L").resize((160, 98)))


def _finite_number(value):
    """float(value) for real finite numbers, else None (None/NaN/inf/str/bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(float(value)) else None


# Classifier score at/above which a frame counts as "suspect" everywhere
# in this sampler (mirrors rules.RulesConfig.suspect_threshold default).
SUSPECT_SCORE = 0.08

# Safety suspect = max(NSFW, NSFL) >= this. Safety scores are recorded
# separately and only act as an extra VLM trigger -- never merged into
# the NudeNet `classifier` score (the rules auto-confirm tier must not
# inherit safety softmax semantics).
SAFETY_SUSPECT_THRESHOLD = 0.5


def _is_shot(diff, shot_diff) -> bool:
    """Scene-change flag: diff is None/inf/NaN, or diff >= shot_diff."""
    if diff is None:
        return True
    if isinstance(diff, float) and not math.isfinite(diff):
        return True  # inf (first frame / scene cut) or NaN both count as shot
    d = _finite_number(diff)
    threshold = _finite_number(shot_diff)
    return d is not None and threshold is not None and d >= threshold


def normalize_safety_result(result):
    """Normalize a safety-classifier result to ``(scores|None, error|None)``.

    Accepts None, a SafetyClassifier classify-result
    ``{"scores": {...}|None, "error": ...}``, or a plain scores dict
    ``{"NSFW":.., "NSFL":.., "SFW":..}``. The three scores must be
    finite numbers; valid scores are returned rounded to 4dp. On
    invalid/missing values returns ``(None, short error string)``; a
    classify-shaped result with an error and no scores propagates
    that error.
    """
    if result is None:
        return None, None
    if not isinstance(result, dict):
        return None, "invalid safety result"
    if "scores" in result or "error" in result:
        err = result.get("error")
        scores = result.get("scores")
        if scores is None:
            if err:
                return None, str(err)
            return None, "invalid safety result: missing scores"
    else:
        err = None
        scores = result
    if not isinstance(scores, dict):
        return None, "invalid safety scores"
    normalized = {}
    for key in ("NSFW", "NSFL", "SFW"):
        value = _finite_number(scores.get(key))
        if value is None:
            return None, f"invalid safety scores: {key}"
        normalized[key] = round(value, 4)
    return normalized, None


def safety_max_score(scores):
    """max(NSFW, NSFL) for a normalized safety scores dict, else None.

    Also accepts a classify-shaped result (unwrapped via
    :func:`normalize_safety_result` semantics for the NSFW/NSFL keys).
    Uses :func:`_finite_number`, so absent/invalid/non-finite values
    yield None.
    """
    if isinstance(scores, dict) and ("scores" in scores or "error" in scores):
        scores = scores.get("scores")
    if not isinstance(scores, dict):
        return None
    nsfw = _finite_number(scores.get("NSFW"))
    nsfl = _finite_number(scores.get("NSFL"))
    if nsfw is None or nsfl is None:
        return None
    return max(nsfw, nsfl)


def should_vlm(classifier_score, diff, shot_diff, vlm_on, audit_hit,
               safety_score=None,
               safety_threshold=SAFETY_SUSPECT_THRESHOLD) -> bool:
    """Pure VLM-trigger decision. No I/O, no state.

    * ``vlm_on == "off"`` -> False (even on an audit hit: audits only
      apply when VLM is enabled at all).
    * ``audit_hit`` -> True. (The caller *also* ORs
      ``audit_hit and vlm_on != "off"`` per spec; folding it in here too
      keeps this helper self-contained for any other caller.)
    * ``"always"`` -> True.
    * ``"suspect"`` -> classifier score >= 0.08, or safety score
      (max(NSFW, NSFL)) >= ``safety_threshold``.
    * ``"shot"`` -> suspect (NudeNet or safety, as above), or a scene
      change: ``diff`` is None/inf (or NaN), or ``diff >= shot_diff``.

    Unknown ``vlm_on`` values -> False (argparse restricts the choices;
    this stays safe for programmatic callers). A missing/non-numeric
    classifier score is never suspect, and a missing/non-finite
    safety score is never a safety suspect (so existing truth-table
    results are unchanged when ``safety_score`` is None).
    """
    if vlm_on == "off":
        return False
    if audit_hit:
        return True
    if vlm_on == "always":
        return True
    score = _finite_number(classifier_score)
    safety = _finite_number(safety_score)
    threshold = _finite_number(safety_threshold)
    if threshold is None:
        threshold = SAFETY_SUSPECT_THRESHOLD
    suspect = (
        (score is not None and score >= SUSPECT_SCORE)
        or (safety is not None and safety >= threshold)
    )
    if vlm_on == "suspect":
        return suspect
    if vlm_on == "shot":
        return suspect or _is_shot(diff, shot_diff)
    return False


def should_roll(actual_t, target_t, dur, moved_s, tolerance=0.6) -> bool:
    """Pure step-mode decision: is a timed-out seek stuck at a chunk end?

    Called only after a seek poll has *timed out* (target not reached
    within ``tolerance``). Returns True iff the player looks stuck at a
    chunk boundary, operationally either:

    * ``actual_t`` is within 1.5s of the chunk duration ``dur``
      (``actual_t >= dur - 1.5``; ``dur`` is chunk-local on Disney+,
      never episode length -- this is a roll trigger, NEVER a stop
      condition), or
    * no progress across the poll: ``moved_s`` (how far t moved during
      the poll, caller passes ``abs(actual_t - poll_start_t)``) is
      <= 0.1s despite the seek attempt.

    Returns False when the seek effectively landed (actual within
    ``tolerance`` of target -- the normal "still polling / landed near
    enough" case), when the player is moving but not at a chunk end, and
    on any non-numeric actual/target. A non-numeric/non-finite ``dur``
    simply disables the at-chunk-end branch (no-progress can still fire);
    a non-numeric ``moved_s`` disables the no-progress branch. An
    invalid ``tolerance`` falls back to 0.6.
    """
    actual = _finite_number(actual_t)
    target = _finite_number(target_t)
    if actual is None or target is None:
        return False
    tol = _finite_number(tolerance)
    if tol is None or tol < 0:
        tol = 0.6
    if abs(actual - target) <= tol:
        return False
    dur_f = _finite_number(dur)
    if dur_f is not None and actual >= dur_f - 1.5:
        return True
    moved = _finite_number(moved_s)
    return moved is not None and abs(moved) <= 0.1


def chunk_rolled(prev_t, prev_dur, cur_t, cur_dur) -> bool:
    """Pure step-mode decision: has the player rolled to a new chunk?

    Compares a pre-roll snapshot (``prev_t``/``prev_dur``) with a later
    STATE poll (``cur_t``/``cur_dur``). True iff any of:

    * t dropped > 5s (``prev_t - cur_t > 5.0``) -- new chunk restarted
      near its own t=0 while the old chunk had run to its end;
    * dur changed (both finite and exactly unequal) -- a different
      chunk asset reports a different duration;
    * t advanced > 2s past prev_t -- playback during rollover moved us
      decisively forward (incl. a late-landing seek).

    Both t values must be finite numbers; otherwise False (keep
    polling). A merely small dur (e.g. a 35s chunk at t=35 with no
    change) is NOT a roll -- and never a stop signal either.
    """
    prev_t_f = _finite_number(prev_t)
    cur_t_f = _finite_number(cur_t)
    if prev_t_f is None or cur_t_f is None:
        return False
    if prev_t_f - cur_t_f > 5.0:
        return True
    if cur_t_f - prev_t_f > 2.0:
        return True
    prev_dur_f = _finite_number(prev_dur)
    cur_dur_f = _finite_number(cur_dur)
    return (
        prev_dur_f is not None
        and cur_dur_f is not None
        and prev_dur_f != cur_dur_f
    )


def ended_action(t, dur, ended) -> str:
    """Pure step-mode decision for a STATE ``ended`` flag.

    Returns one of ``"continue"`` | ``"roll"`` | ``"stop"``:

    * not ended (falsy) -> ``"continue"`` (regardless of t/dur);
    * ended, ``dur`` finite and ``t`` finite with ``t >= dur - 1.5``
      -> ``"roll"``: chunk-end transition (Disney+ chunk assets report
      ended=true at their end, especially while paused; play loads the
      next chunk) -- boundary t == dur - 1.5 counts as roll;
    * ended otherwise (mid-chunk ended, or dur/t missing, non-numeric,
      bool, or non-finite) -> ``"stop"``: real episode end.

    dur is chunk-local, so "roll" here never means the episode ended;
    "stop" is reserved for ended states that are not at a chunk end.
    """
    if not ended:
        return "continue"
    t_f = _finite_number(t)
    dur_f = _finite_number(dur)
    if t_f is not None and dur_f is not None and t_f >= dur_f - 1.5:
        return "roll"
    return "stop"


def episode_end_reached(state) -> bool:
    """Pure play-mode decision: has the *presentation* reached its end?

    True only on presentation-end evidence: ``pres_now`` and
    ``pres_max`` (the seek slider's aria-valuenow/valuemax, see
    STATE_EXPR) are both finite numbers (via :func:`_finite_number`,
    which rejects bool/non-numeric/non-finite), ``pres_max`` > 0, and
    ``pres_now >= pres_max - 5``. ``pres_now`` is a stepwise floor --
    at true episode end it equals ``pres_max``. Chunk ends have
    ``pres_now << pres_max`` -> False. Missing/invalid slider fields
    -> False; the play loop's sustained-ended fallback handles those.
    """
    if not isinstance(state, dict):
        return False
    pres_now = _finite_number(state.get("pres_now"))
    pres_max = _finite_number(state.get("pres_max"))
    if pres_now is None or pres_max is None or pres_max <= 0:
        return False
    return pres_now >= pres_max - 5


SUSTAINED_ENDED_MIN_TICKS = 60
SUSTAINED_ENDED_MIN_S = 30.0


def sustained_ended_stop(streak, ended_since, now) -> bool:
    """Pure play-mode sustained-ended fallback decision.

    True only when ``ended`` has held for at least
    ``SUSTAINED_ENDED_MIN_TICKS`` consecutive ticks *over at least
    ``SUSTAINED_ENDED_MIN_S`` wall seconds* (``now - ended_since``,
    both finite via :func:`_finite_number`). The tick count alone is
    not enough: at ``--interval 0`` (refine sampling) 60 ticks elapse
    in well under a second of CDP evals, so a transient chunk-end
    ``ended`` flag would be mistaken for episode termination. The
    wall-clock floor preserves the old behaviour at normal intervals
    (60 ticks at 0.5s+ already spans >=30s)."""
    if isinstance(streak, bool) or not isinstance(streak, (int, float)):
        return False
    since_f = _finite_number(ended_since)
    now_f = _finite_number(now)
    if since_f is None or now_f is None:
        return False
    return (streak >= SUSTAINED_ENDED_MIN_TICKS
            and now_f - since_f >= SUSTAINED_ENDED_MIN_S)


def _asset_uuid_from_url(url) -> str | None:
    """First 36-char UUID in ``url`` (e.g. /play/<uuid>), lowercased.

    Returns None when absent or ``url`` is not a string."""
    if not isinstance(url, str):
        return None
    match = re.search(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        url, re.I)
    return match.group(0).lower() if match else None


def episode_transition(prev_url, url, prev_pres_now, pres_now,
                       pres_max) -> bool:
    """Pure play-mode decision: has the player moved to a *different*
    asset (next-episode autoplay)?

    True iff either:

    * both urls carry an asset UUID (:func:`_asset_uuid_from_url`)
      and they differ; or
    * pres-reset: ``prev_pres_now``/``pres_now``/``pres_max`` are all
      finite (via :func:`_finite_number`), ``prev_pres_now`` was near
      the previous presentation's end (``>= pres_max - 300``), and
      ``pres_now`` has reset to the start (``< 300``) -- an actual
      backward reset (``pres_now < prev_pres_now``), so a short
      presentation (``pres_max < 300``) advancing normally past 300s
      windows overlapping both bounds is not a transition.

    Otherwise False. Non-string/None urls and bool/non-finite pres
    values are handled safely (the uuid rule needs both urls to carry
    a UUID, so a first tick with ``prev_url=None`` is False).
    """
    prev_uuid = _asset_uuid_from_url(prev_url)
    cur_uuid = _asset_uuid_from_url(url)
    if prev_uuid is not None and cur_uuid is not None \
            and prev_uuid != cur_uuid:
        return True
    prev_f = _finite_number(prev_pres_now)
    now_f = _finite_number(pres_now)
    max_f = _finite_number(pres_max)
    if prev_f is None or now_f is None or max_f is None:
        return False
    return (now_f < prev_f and prev_f >= max_f - 300 and now_f < 300)


# Ad-text patterns ported exactly from AD_TEXT_RE in
# filtering/filter-extension/core.js detectAd() (Peacock "Ad 1 of 2" /
# "your video will resume", Disney+/Hulu SSAI "Ad 1/3 · 0:15",
# countdown / "ad break"). A bare "Ad" label is deliberately NOT a
# signal: it false-fires on titles ("Ad Astra").
AD_TEXT_RE = re.compile(
    r"(ad\s*\d+\s*of\s*\d+|ad\s*\d+\s*\/\s*\d+|ad\s*[•·]\s*\d+:\d\d|"
    r"your video will resume|will resume in|advertisement|ad ends in|"
    r"ad break|ads?\s+remaining|skip ad\b|sponsored)",
    re.IGNORECASE,
)


def detect_ad_snapshot(snapshot):
    """Pure Python port of core.js ``detectAd()``.

    ``snapshot`` is a dict ``{"text", "classNames", "adSelectorHit"}``
    (as collected by :data:`AD_PROBE_EXPR`); anything else (None,
    non-dict) -> ``(False, None)``. Returns ``(is_ad, reason)`` where
    reason is ``"selector"``, ``"text:<match lower>"``,
    ``"class:<tok>"``, or None.
    """
    if not isinstance(snapshot, dict):
        return False, None
    if snapshot.get("adSelectorHit"):
        return True, "selector"
    match = AD_TEXT_RE.search(str(snapshot.get("text") or ""))
    if match:
        return True, f"text:{match.group(0).lower()}"
    tokens = re.split(
        r"[\s_-]+", str(snapshot.get("classNames") or "").lower())
    for tok in tokens:
        if not tok:
            continue
        if tok in {"ad", "ads", "advert", "advertisement"} \
                or tok.startswith("advert"):
            return True, f"class:{tok}"
    return False, None


class ChunkAdTracker:
    """Provisional per-chunk ad classification for play mode.

    Simplified mirror of ``AbsoluteTracker._provisional_ad`` in
    broadcast/control_server.py: feed every non-paused play tick with
    ``(t, dur, pres_now)`` (chunk-local player times plus the
    presentation-clock seek-slider value); :meth:`update` reports
    whether the *current* chunk looks like an ad pod. No offset math
    -- scanner records stay chunk-local and content_time reconstructs
    absolute content time offline as before.

    A chunk boundary is a t drop of >25s (``t < last_t - 25``): the
    chunk index increments and a fresh chunk starts with the current
    sample (nothing is finalized). ``dur`` may be None/non-finite
    (Disney+ often reports no duration until near chunk end):
    ``dur_first`` is set on the first finite dur and ``dur_max`` is
    the max of finite durs. A None/non-finite ``t`` does not update
    any stats and returns False (fail-open: scan normally).

    Duration alone is NOT enough to call a chunk an ad: Disney's
    chunked-player content segments can report a constant short
    asset duration (~80s) from their first tick, indistinguishable
    by ``(t, dur)`` from an ad spot -- that false positive skipped
    sampling an entire legitimate content chunk live. The reliable
    discriminator is the presentation clock: during a real ad pod
    ``pres_now`` freezes while chunk ``t`` advances, whereas during
    content it advances with ``t`` (stepwise, changing at least
    every ~1 presentation second, so a content anchor resets long
    before 5 chunk-seconds elapse). The duration branch therefore
    also requires frozen-pres evidence (see :meth:`update`); with
    no ``pres_now`` readings duration never votes alone.
    """

    def __init__(self):
        self.chunk_index = 0
        self.last_t = None
        self.chunk = None
        self.pres_anchor_val = None
        self.pres_anchor_t = None
        self.pres_anchor_readings = 0

    def _reset_pres_anchor(self):
        self.pres_anchor_val = None
        self.pres_anchor_t = None
        self.pres_anchor_readings = 0

    def _new_chunk(self, t_f, dur_f):
        self.chunk = {"dur_first": dur_f, "dur_max": dur_f,
                      "t_min": t_f, "t_max": t_f, "samples": 1}
        self._reset_pres_anchor()

    def _provisional_ad(self, pres_frozen=False) -> bool:
        chunk = self.chunk
        if chunk is None:
            return False
        if chunk["dur_max"] is None:
            # Unknown duration: NEVER ad by duration alone. The
            # broadcast tracker's dur-None first-chunk presumption
            # (mid-stream seeding) false-fires here: a scanner starting
            # at the episode beginning legitimately sees chunk 0 with
            # dur=None and t_min~=20 (preload swap-in), indistinguishable
            # by (t, dur) from a swapped-in preroll ad. The DOM probe
            # is the ad signal for dur-None chunks; duration only
            # votes once a finite duration has been reported.
            return False
        # Constant short duration + frozen presentation clock = ad
        # pod -- but only while t stays within it (an MSE chunk may
        # first report a short finite duration and then grow; t past
        # dur_max means it grew). The frozen-pres requirement is what
        # keeps legitimate short CONTENT segments (constant short
        # ``dur`` but ``pres_now`` advancing with ``t``) from being
        # skipped as ads.
        return (pres_frozen
                and chunk["samples"] >= 2
                and chunk["dur_first"] is not None
                and (chunk["dur_max"] - chunk["dur_first"]) <= 1
                and chunk["dur_max"] <= 240
                and (chunk["t_max"] or 0) <= chunk["dur_max"] + 5)

    def update(self, t, dur, pres_now=None) -> bool:
        """Feed one play tick; True iff the current chunk is
        provisionally an ad. None/non-finite ``t`` -> False, no stats
        updated."""
        t_f = _finite_number(t)
        if t_f is None:
            return False
        dur_f = _finite_number(dur)
        pres_f = _finite_number(pres_now)
        if self.chunk is None:
            self._new_chunk(t_f, dur_f)
        elif self.last_t is not None and t_f < self.last_t - 25:
            self.chunk_index += 1
            self._new_chunk(t_f, dur_f)
        else:
            chunk = self.chunk
            if dur_f is not None:
                if chunk["dur_first"] is None:
                    chunk["dur_first"] = dur_f
                chunk["dur_max"] = (dur_f if chunk["dur_max"] is None
                                     else max(chunk["dur_max"], dur_f))
            chunk["t_min"] = min(chunk["t_min"], t_f)
            chunk["t_max"] = max(chunk["t_max"], t_f)
            chunk["samples"] += 1
        # Presentation-clock anchor (reset at every chunk boundary via
        # _new_chunk): a finite pres_now differing from the anchor
        # starts a new anchor at this tick; an equal reading
        # increments the count of readings at the anchor value.
        if pres_f is not None:
            if (self.pres_anchor_val is None
                    or pres_f != self.pres_anchor_val):
                self.pres_anchor_val = pres_f
                self.pres_anchor_t = t_f
                self.pres_anchor_readings = 1
            else:
                self.pres_anchor_readings += 1
        # Frozen evidence requires a CURRENT-tick reading equal to the
        # anchor (not a stale cached anchor from when the slider was
        # mounted): readings >= 2 at the same value spanning >= 5
        # chunk-seconds. Content pres_now advances with t, so its
        # anchor resets long before 5 chunk-seconds elapse.
        pres_frozen = (
            pres_f is not None
            and self.pres_anchor_val is not None
            and pres_f == self.pres_anchor_val
            and self.pres_anchor_readings >= 2
            and self.pres_anchor_t is not None
            and (t_f - self.pres_anchor_t) >= 5.0
        )
        self.last_t = t_f
        return self._provisional_ad(pres_frozen)


class PresOffsetTracker:
    """Presentation-clock offset anchor for scan-state display times.

    ``t`` is chunk-local (record ``t`` semantics and the final report
    stay chunk-based -- see :func:`content_time`); the seek slider's
    ``pres_now`` (STATE_EXPR) is the presentation clock the monitor
    shows. Feeding each tick ``(t, pres_now)`` anchors
    ``offset = pres_now - t`` whenever both are finite (pres_now is a
    stepwise floor lagging actual presentation by ~1-3s) and carries
    that offset across ticks with a missing/invalid pres_now. A t
    drop >25s (chunk boundary, same threshold as
    :class:`ChunkAdTracker`) resets the offset; a pres_now present on
    that same tick re-anchors immediately. A small within-chunk
    backward seek (drop <=25s) keeps the offset. A non-finite ``t``
    returns None with no state change.
    """

    def __init__(self):
        self.offset = None  # pres_now - t at anchor
        self.last_t = None

    def update(self, t, pres_now) -> float | None:
        t_f = _finite_number(t)
        if t_f is None:
            return None
        if self.last_t is not None and t_f < self.last_t - 25:
            self.offset = None  # chunk boundary
        pn = _finite_number(pres_now)
        if pn is not None:
            self.offset = pn - t_f
        self.last_t = t_f
        return round(t_f + self.offset, 3) if self.offset is not None else None


def _budget_elapsed(now, start_wall, excluded_s) -> float:
    """Active sampling elapsed seconds for the --seconds budget:
    wall elapsed minus ad-skipped time (ad ticks must not burn the
    budget -- a refine window's seconds are sized to cover its
    CONTENT span at the sample rate, and a pod inside the window
    would otherwise consume it before post-ad content is sampled)."""
    return max(0.0, (now - start_wall) - excluded_s)


def _make_record(state, t, result, diff, vlm_result, shot_flag, mode,
                 step_target=None, chunk_roll=False, safety=None,
                 safety_error=None, pres_t=None) -> dict:
    """One JSONL record. Play-mode keys are exactly the original ones plus
    ``shot``, ``vlm``, ``categories``, ``mode``, ``safety``,
    ``safety_error`` and ``pres_t`` (presentation-clock estimate for
    scan-state display; ``t`` stays chunk-local); step mode adds
    ``step_target``/``seek_drift`` on top of those, and ``chunk_roll``
    (only ever True, only in step mode) on the first record after a
    successful chunk rollover -- the key is absent otherwise. ``safety``
    accepts a classify-shaped result or a plain scores dict (see
    :func:`normalize_safety_result`)."""
    safety_scores, normalized_safety_error = normalize_safety_result(safety)
    categories = None
    if isinstance(vlm_result, dict):
        cats = vlm_result.get("categories")
        categories = cats if isinstance(cats, dict) else None
    pres_f = _finite_number(pres_t)
    record = {
        "t": round(float(t), 3),
        # Segment duration at sample time: on Disney+ ad pods play as
        # separate timeline segments (their own short duration), so this
        # lets pod frames be filtered out of content intervals later.
        "dur": (round(float(state["dur"]), 3)
                if isinstance(state.get("dur"), (int, float))
                else None),
        # False when another guest tab covered the player at sample
        # time (per-target CDP screenshots can still succeed then, so
        # stamp it: those samples' meaning is suspect post-hoc).
        # None when the STATE snapshot carried no visibility field.
        "tab_visible": state.get("tab_visible"),
        # Presentation-clock estimate (chunk t + pres offset, see
        # PresOffsetTracker); always present, None when unanchored.
        # Scan-state display times only -- "t" above stays chunk-local
        # and the final report path is unchanged.
        "pres_t": round(pres_f, 3) if pres_f is not None else None,
        "classifier": result["score"],
        "safety": safety_scores,
        "safety_error": safety_error or normalized_safety_error or None,
        "verifier": None,
        "hits": result["hits"],
        "diff": round(diff, 3) if diff != float("inf") else None,
        "shot": bool(shot_flag),
        "vlm": vlm_result if isinstance(vlm_result, dict) else None,
        "categories": categories,
        "mode": mode,
    }
    if mode == "step":
        target = float(step_target)
        record["step_target"] = round(target, 3)
        record["seek_drift"] = round(float(t) - target, 3)
        if chunk_roll:
            record["chunk_roll"] = True
    return record


# ---------------------------------------------------------------------------
# Scan-state file (--scan-state): a JSON snapshot a no-video monitor can
# poll while a scan runs. Written atomically (tmp + os.replace) after
# every scored sample; scan_title.sh seeds the preflight/navigate phases
# and scan_report.py writes the final "done" state. The payload builder
# is pure (records + scalars in, dict out) so it is unit-testable with
# synthetic records -- see test_scan_state.py.

def slug_from_scan_state_path(path) -> str:
    """Run slug from a scan-state filename: "<slug>.scan-state.json" ->
    "<slug>" (also handles a bare "<slug>.scan-state"); else file stem."""
    name = Path(path).name
    for suffix in (".scan-state.json", ".scan-state"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


def _iso(value):
    """ISO string for a datetime / pass-through string, or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def _record_pres_t(record) -> float | None:
    """Finite presentation-clock estimate from a record's ``pres_t``,
    else None (records predating pres_t, or unanchored ticks)."""
    if not isinstance(record, dict):
        return None
    return _finite_number(record.get("pres_t"))


def _description_from_record(record):
    """Sticky-description dict from one record's VLM result, or None.

    Shape: ``{text, at_t, updated_at, categories, confidence}``.
    ``updated_at`` is None for record-derived descriptions (records
    carry no wall-clock ingestion timestamp); holder-derived ones
    (async audits) stamp the completion time.
    """
    if not isinstance(record, dict):
        return None
    vlm = record.get("vlm") if isinstance(record.get("vlm"), dict) else None
    if vlm is None:
        return None
    text = vlm.get("description")
    if not text:
        return None
    cats = vlm.get("categories")
    if cats is None:
        cats = record.get("categories")
    pres_t = _record_pres_t(record)
    return {
        "text": str(text),
        # Presentation-true display time when anchored; chunk t else.
        "at_t": pres_t if pres_t is not None else _finite_number(record.get("t")),
        "updated_at": None,
        "categories": cats,
        "confidence": vlm.get("confidence"),
    }


def _sticky_description_from_records(records):
    """Description of the last record (append order) carrying one."""
    for record in reversed(records or []):
        desc = _description_from_record(record)
        if desc is not None:
            return desc
    return None


def _normalize_description_holder(holder):
    """Normalize a description holder dict (``text`` or ``description``
    key) to the payload description shape, or None when unusable."""
    if not isinstance(holder, dict):
        return None
    text = holder.get("text") or holder.get("description")
    if not text:
        return None
    updated = holder.get("updated_at")
    return {
        "text": str(text),
        "at_t": _finite_number(holder.get("at_t")),
        "updated_at": updated if isinstance(updated, str) else None,
        "categories": holder.get("categories"),
        "confidence": holder.get("confidence"),
    }


def _normalize_frame_holder(holder) -> dict | None:
    """Normalize a safe-frame holder dict to the payload frame shape,
    or None when unusable (not a dict, verdict not ``"safe"``, or a
    missing/non-data/oversized ``data_uri``)."""
    if not isinstance(holder, dict):
        return None
    if holder.get("verdict") != "safe":
        return None
    uri = holder.get("data_uri")
    if (not isinstance(uri, str) or not uri.startswith("data:image/")
            or len(uri) > 2_000_000):
        return None
    updated = holder.get("updated_at")
    categories = holder.get("categories")
    confidence = holder.get("confidence")
    return {
        "verdict": "safe",
        "data_uri": uri,
        "at_t": _finite_number(holder.get("at_t")),
        "chunk_t": _finite_number(holder.get("chunk_t")),
        "updated_at": updated if isinstance(updated, str) else None,
        "categories": dict(categories) if isinstance(categories, dict) else None,
        "confidence": confidence if _finite_number(confidence) is not None else None,
    }


def _merge_description(record_desc, holder) -> Optional[dict]:
    """Holder wins when its at_t >= the record-derived at_t (the spec
    merge rule); otherwise the record-derived sticky description."""
    holder_desc = _normalize_description_holder(holder)
    if holder_desc is None:
        return record_desc
    if record_desc is None:
        return holder_desc
    h_at, r_at = holder_desc["at_t"], record_desc["at_t"]
    if h_at is not None and r_at is not None:
        return holder_desc if h_at >= r_at else record_desc
    if h_at is not None:
        return holder_desc
    if r_at is not None:
        return record_desc
    return holder_desc


def is_clean_vlm_verdict(vlm_result) -> bool:
    """True iff a VLM result is a confirmed-clean verdict.

    Requires a dict with no truthy ``error``, a nonzero finite
    ``confidence``, and a ``categories`` dict carrying at least one
    known category whose every present known-category severity is a
    finite (non-bool) number in [0, 3] (unknown categories ignored),
    with no severity at/above its ``DEFAULT_CATEGORY_BARS`` bar or
    near-bar (``sev == bar - 1`` and ``sev >= 1``) -- mirroring the
    rules category-tier clean path.
    """
    if not isinstance(vlm_result, dict):
        return False
    if vlm_result.get("error"):
        return False
    confidence = _finite_number(vlm_result.get("confidence"))
    if confidence is None or confidence == 0:
        return False
    categories = vlm_result.get("categories")
    if not isinstance(categories, dict):
        return False
    present = {cat: categories[cat] for cat in KNOWN_CATEGORIES
               if cat in categories}
    if not present:
        return False
    for cat, raw in present.items():
        sev = _finite_number(raw)
        if sev is None or not (0.0 <= sev <= 3.0):
            return False
        bar = _finite_number(DEFAULT_CATEGORY_BARS.get(cat))
        if bar is None:
            return False
        if sev >= bar:
            return False
        if sev == bar - 1 and sev >= 1:
            return False
    return True


def jpeg_data_uri(image, width=480, quality=65) -> str | None:
    """Best-effort JPEG data URI for a PIL-like image, or None.

    Duck-types the image (``convert``/``resize``/``thumbnail``),
    converts to RGB when needed, thumbnails to fit
    ``width`` x ``width`` preserving aspect, and JPEG-encodes into a
    ``data:image/jpeg;base64,...`` URI. Never raises: any failure
    (bogus/minimal image object, encoding error, ...) returns None.
    """
    try:
        if not image:
            return None
        img = image
        copy_fn = getattr(img, "copy", None)
        if callable(copy_fn):
            copied = copy_fn()
            if copied is not None:
                img = copied
        mode = getattr(img, "mode", None)
        if mode is not None and mode != "RGB":
            img = img.convert("RGB")
        target_w = int(width)
        if target_w <= 0:
            return None
        thumbnail = getattr(img, "thumbnail", None)
        if callable(thumbnail):
            thumbnail((target_w, target_w))
        else:
            size = getattr(img, "size", None)
            if size:
                cur_w, cur_h = int(size[0]), int(size[1])
                if cur_w > target_w:
                    new_h = max(1, round(cur_h * target_w / cur_w))
                    resized = img.resize((target_w, new_h))
                    if resized is not None:
                        img = resized
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        if not encoded:
            return None
        return "data:image/jpeg;base64," + encoded
    except Exception:
        return None


class SafeFrameHolder:
    """Sticky latest confirmed-safe frame holder (thread-safe).

    ``publish`` stores a small JPEG data URI only on a clean VLM
    verdict (see :func:`is_clean_vlm_verdict`); encoding failures are
    swallowed (returns False, stores nothing) so the monitor frame is
    purely best-effort display state and can never break sampling.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._holder = None

    @property
    def holder(self):
        with self._lock:
            return dict(self._holder) if self._holder is not None else None

    def publish(self, image, vlm_result, at_t, chunk_t=None) -> bool:
        """Store ``image`` as the safe frame iff the verdict is clean.

        ``at_t`` is the display time (presentation when anchored);
        ``chunk_t`` optionally carries the raw chunk-local t alongside
        it (stored finite-or-None as ``chunk_t``)."""
        if not is_clean_vlm_verdict(vlm_result):
            return False
        try:
            uri = jpeg_data_uri(image)
        except Exception:
            return False
        if not uri:
            return False
        categories = vlm_result.get("categories")
        confidence = vlm_result.get("confidence")
        frame = {
            "verdict": "safe",
            "data_uri": uri,
            "at_t": _finite_number(at_t),
            "chunk_t": _finite_number(chunk_t),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "categories": dict(categories) if isinstance(categories, dict) else None,
            "confidence": confidence if _finite_number(confidence) is not None else None,
        }
        with self._lock:
            self._holder = frame
        return True


class VLMDescriptionHolder:
    """Sticky latest-VLM-description holder + async audit dispatch.

    ``update`` is called for every completed VLM classify (sync
    suspect/shot runs in the main thread and async audit runs in the
    worker thread). ``dispatch`` runs an audit-only classify on a
    single background daemon thread: the image is copied first, at
    most one audit is in flight at a time (later dispatches return
    False and are skipped), and on completion ``on_result(result,
    at_t)`` is invoked (the caller owns the vlm_calls/vlm_errors
    counters and holder update). ``thread`` is the most recent worker
    Thread (kept for deterministic joins in tests).
    """

    def __init__(self, frame_holder=None):
        self._lock = threading.Lock()
        self._holder = None
        self._in_flight = False
        self.thread = None
        self._frame_holder = frame_holder

    @property
    def holder(self):
        with self._lock:
            return dict(self._holder) if self._holder is not None else None

    def update(self, vlm_result, at_t):
        """Store the description from a completed VLM result (no-op
        when the result carries no description text)."""
        desc = _description_from_record(
            {"t": at_t, "vlm": vlm_result}
            if isinstance(vlm_result, dict) else None)
        if desc is None:
            return
        desc["updated_at"] = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._holder = desc

    def dispatch(self, verifier, image, at_t, on_result, chunk_t=None) -> bool:
        """Start an async audit classify; False when one is in flight.

        ``at_t`` is the display time (presentation when anchored);
        ``chunk_t`` optionally carries the raw chunk-local t through
        to the safe-frame publish on completion."""
        with self._lock:
            if self._in_flight:
                return False
            self._in_flight = True
        try:
            copied = image.copy()  # PIL copy: main thread drops its ref
        except Exception:
            copied = image
        thread = threading.Thread(
            target=self._worker,
            args=(verifier, copied, at_t, on_result, chunk_t),
            daemon=True,
        )
        self.thread = thread
        thread.start()
        return True

    def _worker(self, verifier, image, at_t, on_result, chunk_t=None):
        try:
            try:
                result = verifier.classify(image)
            except Exception:
                result = None
            if self._frame_holder is not None:
                try:
                    self._frame_holder.publish(
                        image, result, at_t, chunk_t=chunk_t)
                except Exception:
                    pass
            on_result(result, at_t)
        finally:
            with self._lock:
                self._in_flight = False


def _current_from_record(record) -> dict:
    """``current`` block for the scan-state payload from one record."""
    empty = {"classifier": None, "top_hit": None, "shot": None,
             "vlm": None, "description": None, "frame": None}
    if not isinstance(record, dict):
        return dict(empty)
    hits = record.get("hits")
    top_hit = None
    if isinstance(hits, list) and hits and isinstance(hits[0], dict):
        label = hits[0].get("label") or hits[0].get("class")
        score = _finite_number(hits[0].get("score"))
        if label:
            top_hit = f"{label} {score:.2f}" if score is not None else str(label)
    vlm_out = None
    vlm = record.get("vlm") if isinstance(record.get("vlm"), dict) else None
    if vlm is not None:
        cats = vlm.get("categories")
        if cats is None:
            cats = record.get("categories")
        vlm_out = {
            "categories": cats,
            "confidence": vlm.get("confidence"),
            "description": vlm.get("description"),
        }
    shot = record.get("shot")
    return {
        "classifier": _finite_number(record.get("classifier")),
        "top_hit": top_hit,
        "shot": shot if isinstance(shot, bool) else None,
        "vlm": vlm_out,
        "description": _description_from_record(record),
        "frame": None,
    }


def _enrich_interval(iv, records) -> dict:
    """One rules span -> state item {start,end,category,tags} enriched
    with the peak classifier score and a VLM description when the
    records inside the span carry them."""
    item = {
        "start": iv["start"],
        "end": iv["end"],
        "category": iv.get("category"),
        "tags": list(iv.get("tags") or []),
    }
    candidates = [
        r for r in records
        if isinstance(r, dict)
        and _finite_number(r.get("t")) is not None
        and iv["start"] <= float(r["t"]) <= iv["end"]
    ]
    peaks = [_finite_number(r.get("classifier")) for r in candidates]
    peaks = [p for p in peaks if p is not None]
    if peaks:
        item["peak_classifier"] = max(peaks)
    description, best = None, None
    for r in candidates:
        vlm = r.get("vlm") if isinstance(r.get("vlm"), dict) else None
        desc = vlm.get("description") if vlm is not None else None
        if desc:
            score = _finite_number(r.get("classifier"))
            key = score if score is not None else -1.0
            if best is None or key > best:
                description, best = desc, key
    if description:
        item["description"] = description
    return item


def _found_and_flagged_from_records(records, asset_id):
    """(found, flagged) from one rules.build_intervals pass: found is
    confirmed intervals only (legacy); flagged merges confirmed
    (tier "confirmed") and review (tier "review", with reason) spans
    sorted by start. Both enriched like _enrich_interval."""
    # Display copies on the presentation clock: t := pres_t where
    # anchored (record "t" itself stays chunk-local; the final report
    # path is authoritative). _enrich_interval uses t only for
    # in-span filtering, so it stays consistent over the copies.
    display_records = []
    for record in records or []:
        if not isinstance(record, dict):
            display_records.append(record)
            continue
        copy = dict(record)
        pres_t = _record_pres_t(copy)
        if pres_t is not None:
            copy["t"] = pres_t
        display_records.append(copy)
    built = build_intervals(display_records, asset_id or "")
    found = [_enrich_interval(iv, display_records) for iv in built["intervals"]]
    flagged = []
    for iv in built["intervals"]:
        item = _enrich_interval(iv, display_records)
        item["tier"] = "confirmed"
        flagged.append(item)
    for span in built["review"]:
        item = _enrich_interval(span, display_records)
        item["tier"] = "review"
        item["reason"] = span.get("reason")
        flagged.append(item)
    flagged.sort(key=lambda s: (s["start"], s["end"]))
    return found, flagged


def _found_from_records(records, asset_id) -> list:
    """Confirmed intervals (only) from rules.build_intervals, enriched."""
    return _found_and_flagged_from_records(records, asset_id)[0]


def _flagged_from_records(records, asset_id) -> list:
    """Confirmed + review spans merged and sorted by start, each with
    ``tier`` (and ``reason`` for review spans), enriched like found."""
    return _found_and_flagged_from_records(records, asset_id)[1]


def _normalize_position(position, records) -> dict:
    last = records[-1] if records else None
    pos = position if isinstance(position, dict) else {}

    def bool_or_none(value):
        return value if isinstance(value, bool) else None

    asset_t = _finite_number(pos.get("asset_t"))
    if asset_t is None and isinstance(last, dict):
        asset_t = _finite_number(last.get("t"))
    dur = _finite_number(pos.get("dur"))
    if dur is None and isinstance(last, dict):
        dur = _finite_number(last.get("dur"))
    tab_visible = bool_or_none(pos.get("tab_visible"))
    if tab_visible is None and isinstance(last, dict):
        tab_visible = bool_or_none(last.get("tab_visible"))
    return {
        "asset_t": asset_t,
        "dur": dur,
        "content_t": _finite_number(pos.get("content_t")),
        "paused": bool_or_none(pos.get("paused")),
        "ended": bool_or_none(pos.get("ended")),
        "tab_visible": tab_visible,
    }


def _normalize_counts(counts, records) -> dict:
    c = counts if isinstance(counts, dict) else {}

    def getint(key, default):
        value = _finite_number(c.get(key))
        return int(value) if value is not None else default

    scored = getint("scored", len(records))
    gated = getint("gated", 0)
    vlm_records = [
        r for r in records
        if isinstance(r, dict) and isinstance(r.get("vlm"), dict)
    ]
    return {
        "samples": getint("samples", scored + gated),
        "scored": scored,
        "gated": gated,
        "ad_skipped": getint("ad_skipped", 0),
        "vlm_calls": getint("vlm_calls", len(vlm_records)),
        "vlm_errors": getint(
            "vlm_errors",
            sum(1 for r in vlm_records if r["vlm"].get("error")),
        ),
    }


def build_scan_state_payload(
    records,
    *,
    slug=None,
    scan_state_path=None,
    service=None,
    asset_id=None,
    phase="localize",
    mode="play",
    started_at=None,
    updated_at=None,
    elapsed_s=0.0,
    counts=None,
    position=None,
    current=None,
    description_holder=None,
    frame_holder=None,
    error=None,
) -> dict:
    """Pure scan-state payload builder (see the section header above).

    ``records`` are live_sample record dicts so far (asset clock).
    ``started_at``/``updated_at`` accept datetimes or ISO strings
    (default: now, UTC). ``current`` defaults to the last record;
    ``counts`` defaults are derived from the records. ``found`` is
    always recomputed from ``records`` via rules.build_intervals
    (confirmed intervals only, content fields as built there -- on
    asset-clock records during a scan, mapped later by scan_report);
    ``flagged`` is the same spans plus review-tier spans merged and
    sorted by start. ``current.description`` is the sticky latest VLM
    description: derived from the last record carrying one, overridden
    by ``description_holder`` when the holder's at_t is fresher-or-equal
    (async audit results live only in the holder -- audit-only records
    keep ``vlm=None``). ``current.frame`` is the latest confirmed-safe
    frame from ``frame_holder`` (a clean-VLM-verdict JPEG data URI),
    normalized via ``_normalize_frame_holder`` or None.
    """
    records = list(records or [])
    if slug is None and scan_state_path:
        slug = slug_from_scan_state_path(scan_state_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    if current is None:
        current_out = _current_from_record(records[-1] if records else None)
    elif isinstance(current, dict):
        current_out = {
            "classifier": _finite_number(current.get("classifier")),
            "top_hit": current.get("top_hit")
            if isinstance(current.get("top_hit"), str) else None,
            "shot": current.get("shot")
            if isinstance(current.get("shot"), bool) else None,
            "vlm": dict(current["vlm"]) if isinstance(current.get("vlm"), dict) else None,
        }
    else:
        current_out = _current_from_record(None)
    current_out["description"] = _merge_description(
        _sticky_description_from_records(records), description_holder)
    current_out["frame"] = _normalize_frame_holder(frame_holder)
    elapsed = _finite_number(elapsed_s)
    found, flagged = _found_and_flagged_from_records(
        records, asset_id or slug)
    return {
        "schema": 1,
        "slug": slug,
        "service": service,
        "asset_id": asset_id or None,
        "phase": phase,
        "mode": mode,
        "started_at": _iso(started_at) or now_iso,
        "updated_at": _iso(updated_at) or now_iso,
        "elapsed_s": round(elapsed, 3) if elapsed is not None else 0.0,
        "position": _normalize_position(position, records),
        "counts": _normalize_counts(counts, records),
        "current": current_out,
        "found": found,
        "flagged": flagged,
        "error": error,
    }


def write_scan_state(path, payload) -> None:
    """Atomically write ``payload`` as JSON to ``path`` (tmp + replace)."""
    path = Path(path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _attach_async_verdict(records, seq, result):
    """Attach one completed async VLM verdict to ``records[seq]``."""
    rec = records[seq]
    rec["vlm"] = result
    rec["categories"] = (
        result.get("categories") if isinstance(result, dict) else None)


def _queue_or_attach_async_verdict(records, pending, seq, result) -> bool:
    """Attach ``result`` to ``records[seq]`` if that record exists yet,
    else queue it in ``pending[seq]`` for the append site to apply.

    A fast worker can complete before the caller appends the record
    it reserved ``seq`` for; bounds-checking alone would drop the
    verdict. Callers hold the run's VLM lock around this and around
    the post-append drain, so check-and-queue is atomic against the
    append+drain sequence. Returns True iff attached immediately."""
    if isinstance(seq, int) and not isinstance(seq, bool) \
            and 0 <= seq < len(records):
        _attach_async_verdict(records, seq, result)
        return True
    pending[seq] = result
    return False


def _drain_pending_async_verdicts(records, pending) -> int:
    """Attach every queued verdict whose record now exists; return the
    count applied. Callers hold the run's VLM lock (see
    :func:`_queue_or_attach_async_verdict`)."""
    applied = 0
    for seq in sorted(list(pending)):
        if isinstance(seq, int) and not isinstance(seq, bool) \
                and 0 <= seq < len(records):
            _attach_async_verdict(records, seq, pending.pop(seq))
            applied += 1
    return applied


async def run(args) -> int:
    from PIL import Image

    classifier = NudeNetClassifier()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    scored = skipped_gate = skipped_paused = skipped_ad = 0
    tick_no = 0
    start_wall = time.monotonic()
    # New-era args via getattr: programmatic callers with an old-style
    # namespace (no --mode/--vlm-*/--audit-every yet) keep working, with
    # play mode + VLM off, exactly as before.
    mode = getattr(args, "mode", "play") or "play"
    step_s_value = _finite_number(getattr(args, "step_s", 1.0))
    step_s = step_s_value if step_s_value and step_s_value > 0 else 1.0
    vlm_model = getattr(args, "vlm_model", "qwen3-vl:2b-instruct")
    vlm_width = getattr(args, "vlm_width", 672)
    vlm_on = getattr(args, "vlm_on", "off") or "off"
    # --vlm-async (opt-in, default off; sync behavior is unchanged when
    # off): triggered VLM verdicts are queued on the single-flight
    # background thread and attached to their records on completion;
    # records are buffered in memory and flushed at loop end (see the
    # drain after the loops below). stop_event is set by SIGTERM/SIGINT
    # handlers installed only in async mode so a parent terminating the
    # sampler at a window end (refine_window.py SIGTERM) drains the
    # in-flight verdict and flushes the buffer instead of losing it.
    vlm_async = bool(getattr(args, "vlm_async", False))
    stop_event = asyncio.Event()
    if vlm_async:
        _loop = asyncio.get_running_loop()
        for _sig in (signal.SIGTERM, signal.SIGINT):
            try:
                _loop.add_signal_handler(_sig, stop_event.set)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
    audit_every_value = _finite_number(getattr(args, "audit_every", 0))
    audit_every = (
        audit_every_value if audit_every_value and audit_every_value > 0 else 0.0
    )
    shot_diff_value = _finite_number(getattr(args, "shot_diff", 12.0))
    shot_diff = shot_diff_value if shot_diff_value is not None else 12.0
    safety_on = getattr(args, "safety", "on") or "on"
    safety_threshold_value = _finite_number(
        getattr(args, "safety_threshold", SAFETY_SUSPECT_THRESHOLD))
    safety_threshold = (
        safety_threshold_value if safety_threshold_value is not None
        else SAFETY_SUSPECT_THRESHOLD
    )
    # Play-mode live ad skipping (see --skip-ads): default on for
    # old-style programmatic namespaces without the arg.
    skip_ads = (getattr(args, "skip_ads", "on") or "on") != "off"
    # Construction is lazy (no onnxruntime import/download yet).
    safety_clf = SafetyClassifier() if safety_on != "off" else None
    safety_disabled = False
    safety_sticky_error = None

    def classify_safety(image):
        """Score one frame with the safety classifier.

        Returns ``(scores|None, error|None)``. When safety is off this
        is always ``(None, None)``. After the first failure the
        classifier is disabled for the run: later calls return the
        sticky error without retrying (avoiding repeated
        model-download attempts per frame) and only one warning is
        printed.
        """
        nonlocal safety_disabled, safety_sticky_error
        if safety_clf is None:
            return None, None
        if safety_disabled:
            return None, safety_sticky_error
        try:
            raw = safety_clf.classify(image)
        except Exception as exc:  # classify should not raise; belt-and-braces
            raw = {"scores": None, "error": f"{type(exc).__name__}: {exc}"}
        scores, error = normalize_safety_result(raw)
        if error is None and scores is None:
            error = "invalid safety result"
        if error is not None:
            safety_disabled = True
            safety_sticky_error = error
            print(f"[sample] warning: safety classifier unavailable "
                  f"({error}); safety classifier disabled for the run, "
                  "continuing",
                  file=sys.stderr, flush=True)
            return None, error
        return scores, None

    # Optional scan-state snapshot (--scan-state): records are also kept
    # in memory and the state file is rewritten atomically after each
    # scored sample. Best-effort: a state-write failure warns on stderr
    # but never breaks sampling. Old-style namespaces without the new
    # args simply have no state file.
    scan_state_path = getattr(args, "scan_state", None)
    scan_phase = getattr(args, "scan_phase", None) or "localize"
    scan_slug = getattr(args, "scan_slug", None) or (
        slug_from_scan_state_path(scan_state_path) if scan_state_path else None
    )
    scan_asset_id = getattr(args, "asset_id", None) or None
    scan_started_at = datetime.now(timezone.utc)
    state_records: list = []
    # Async verdicts that completed before their record was appended
    # (seq -> result); drained at each append site + at loop end.
    pending_vlm_verdicts: dict = {}
    # Last STATE snapshot seen (either loop), for the final
    # post-drain scan-state rewrite in async mode.
    last_tick_state = None
    # VLM counters shared with the async audit thread (plain dict +
    # lock; increments are single dict-store ops under the lock).
    vlm_counters = {"calls": 0, "errors": 0}
    vlm_lock = threading.Lock()
    safe_frame_holder = SafeFrameHolder()
    desc_holder = VLMDescriptionHolder(frame_holder=safe_frame_holder)
    # Presentation-clock anchor for trustworthy scan-state display
    # times (records keep chunk-local t; see PresOffsetTracker).
    # live_pres_t is read by the write_state closure below.
    pres_tracker = PresOffsetTracker()
    live_pres_t = None

    def write_state(state):
        if not scan_state_path:
            return
        position = {
            "asset_t": _finite_number(state.get("t")) if isinstance(state, dict) else None,
            "dur": _finite_number(state.get("dur")) if isinstance(state, dict) else None,
            "content_t": live_pres_t,
            "paused": state.get("paused") if isinstance(state, dict) and isinstance(state.get("paused"), bool) else None,
            "ended": state.get("ended") if isinstance(state, dict) and isinstance(state.get("ended"), bool) else None,
            "tab_visible": state.get("tab_visible") if isinstance(state, dict) and isinstance(state.get("tab_visible"), bool) else None,
        }
        try:
            payload = build_scan_state_payload(
                state_records,
                slug=scan_slug,
                service=getattr(args, "service", None),
                asset_id=scan_asset_id,
                phase=scan_phase,
                mode=mode,
                started_at=scan_started_at,
                elapsed_s=time.monotonic() - start_wall,
                counts={
                    "samples": (scored + skipped_gate + skipped_paused
                                + skipped_ad),
                    "scored": scored,
                    "gated": skipped_gate,
                    "ad_skipped": skipped_ad,
                    "vlm_calls": vlm_counters["calls"],
                    "vlm_errors": vlm_counters["errors"],
                },
                position=position,
                description_holder=desc_holder.holder,
                frame_holder=safe_frame_holder.holder,
            )
            write_scan_state(scan_state_path, payload)
        except Exception as exc:  # best-effort: never break the scan
            print(f"[sample] warning: scan-state write failed ({exc})",
                  file=sys.stderr, flush=True)

    verifier = None
    vlm_disabled = False
    last_audit_t = None

    def _ensure_verifier() -> bool:
        """Create the verifier synchronously (main thread) on first use.

        Lazy import only here; an ImportError warns, disables VLM for
        the rest of the run, and counts one VLM error.
        """
        nonlocal verifier, vlm_disabled
        if verifier is not None:
            return True
        if vlm_disabled:
            return False
        try:
            from vlm_verifier import OllamaVLMVerifier

            verifier = OllamaVLMVerifier(model=vlm_model, width=vlm_width)
            return True
        except ImportError as exc:
            print(f"[sample] warning: VLM unavailable ({exc}); "
                  "disabling VLM, continuing",
                  file=sys.stderr, flush=True)
            vlm_disabled = True
            with vlm_lock:
                vlm_counters["errors"] += 1
            return False

    def _note_vlm_result(result, at_t=None):
        """Count one completed classify and update the description holder.

        Used for sync runs (main thread) and as the async audit
        completion callback (worker thread). Returns the normalized
        result dict (or None for a non-dict result).
        """
        result = result if isinstance(result, dict) else None
        with vlm_lock:
            vlm_counters["calls"] += 1
            if result is None or result.get("error"):
                vlm_counters["errors"] += 1
        if result is not None and at_t is not None:
            desc_holder.update(result, at_t)
        return result

    def maybe_run_vlm(image, score, diff, t, safety_score=None, pres_t=None):
        """Run the VLM when triggered; return (vlm_dict|None, shot_flag).

        A safety score at/above the safety threshold counts as a
        suspect trigger in suspect/shot modes (see :func:`should_vlm`).
        ``shot_flag`` is always computed (it is recorded even with VLM
        off). Suspect/shot triggers (and "always") run synchronously and
        their result lands on the record. Audit-only triggers (periodic
        ``--audit-every`` hit, not suspect/shot) dispatch to a single
        background thread and return immediately with vlm=None on the
        record -- the description is monitor-only (scan-state holder),
        so rules decisions for audit-only frames are unchanged. The
        verifier is created synchronously in the main thread on first
        use (including the first audit); an ImportError disables VLM
        for the run. Any actual VLM run (or audit dispatch) resets the
        audit clock (``last_audit_t = t``), so triggered calls postpone
        the next periodic audit instead of audits piling up behind them.

        With ``--vlm-async`` every trigger (suspect/shot/always OR an
        audit hit) instead queues on the background thread and returns
        (None, shot_flag) immediately -- ticks never block on the VLM.
        The completion closure attaches the normalized verdict to the
        record this tick is about to create: its index is
        ``len(state_records)`` right now (records are appended exactly
        once per scored tick, in order, after this returns). Usually
        completion lands >=1s later, after the append; if a fast
        worker beats the append, the verdict is queued in
        ``pending_vlm_verdicts`` (under ``vlm_lock``, atomic against
        the append-site drain) instead of being dropped, and drained
        right after the append. A dropped dispatch (worker busy)
        leaves the record's vlm=None -- the cheap scores are still
        on it for the rules review queue -- and does NOT reset the
        audit clock, so the next tick retries.
        """
        nonlocal last_audit_t
        # Display at_t: presentation when anchored, chunk t otherwise.
        # (The audit clock below stays on chunk t, as before.)
        pres_f = _finite_number(pres_t)
        display_t = pres_f if pres_f is not None else float(t)
        shot_flag = _is_shot(diff, shot_diff)
        audit_hit = audit_every > 0 and (
            last_audit_t is None or (float(t) - last_audit_t) >= audit_every
        )
        if vlm_disabled or vlm_on == "off":
            return None, shot_flag
        if vlm_async:
            if not should_vlm(
                    score, diff, shot_diff, vlm_on, audit_hit,
                    safety_score=safety_score,
                    safety_threshold=safety_threshold):
                return None, shot_flag
            if not _ensure_verifier():
                return None, shot_flag
            # Index of the record the caller appends right after this
            # returns (see docstring). dispatch copies the image again
            # internally; our own copy is for the completion closure's
            # safe-frame publish after the caller drops its frame.
            seq = len(state_records)
            try:
                copied = image.copy()
            except Exception:
                copied = image

            def _done(result, _at_t, _seq=seq, _img=copied,
                      _dt=display_t, _ct=float(t)):
                result = _note_vlm_result(result, _dt)
                # Attach now if the caller's append already happened,
                # else queue for the append-site drain (vlm_lock makes
                # check-and-queue atomic against append+drain).
                with vlm_lock:
                    _queue_or_attach_async_verdict(
                        state_records, pending_vlm_verdicts, _seq, result)
                try:
                    safe_frame_holder.publish(
                        _img, result, _dt, chunk_t=_ct)
                except Exception:
                    pass

            if desc_holder.dispatch(verifier, copied, display_t, _done,
                                    chunk_t=float(t)):
                last_audit_t = float(t)
            return None, shot_flag
        sync_hit = should_vlm(
            score, diff, shot_diff, vlm_on, False,
            safety_score=safety_score, safety_threshold=safety_threshold)
        if sync_hit:
            if not _ensure_verifier():
                return None, shot_flag
            vlm_result = verifier.classify(image)
            vlm_result = _note_vlm_result(vlm_result, display_t)
            try:
                safe_frame_holder.publish(
                    image, vlm_result, display_t, chunk_t=float(t))
            except Exception:
                pass
            last_audit_t = float(t)
            return vlm_result, shot_flag
        if audit_hit:
            if not _ensure_verifier():
                return None, shot_flag
            if desc_holder.dispatch(verifier, image, display_t,
                                    _note_vlm_result, chunk_t=float(t)):
                last_audit_t = float(t)
            return None, shot_flag
        return None, shot_flag

    with out.open("a", encoding="utf-8") as fh:
        async with CDP(page_ws()) as cdp:
            await cdp.call("Page.enable")
            await cdp.call("Runtime.enable")
            prev_small = None
            # Play-mode ad skipping: DOM probe (fail-open -- any
            # exception/parse failure scans normally; losing content
            # coverage is worse than scanning an ad) + provisional
            # duration-chunk tracker. probe_ad warns only on the
            # first failure (sticky flag).
            probe_warned = False
            # Hide player chrome before every capture (fail-open --
            # losing the sample is worse than a frame with chrome;
            # warns only on the first failure, sticky flag, like
            # probe_ad below).
            hide_chrome_warned = False

            async def _hide_chrome(cdp):
                """Install HIDE_CHROME_EXPR in document + shadow roots."""
                nonlocal hide_chrome_warned
                try:
                    await cdp.eval(HIDE_CHROME_EXPR)
                except Exception as exc:
                    if not hide_chrome_warned:
                        hide_chrome_warned = True
                        print(f"[sample] warning: hide-chrome failed "
                              f"({exc}); continuing to capture "
                              "without it (fail-open)",
                              file=sys.stderr, flush=True)

            async def probe_ad():
                """(is_ad, reason) from the DOM ad-chrome probe."""
                nonlocal probe_warned
                try:
                    raw = await cdp.eval(AD_PROBE_EXPR)
                    return detect_ad_snapshot(json.loads(raw))
                except Exception as exc:
                    if not probe_warned:
                        probe_warned = True
                        print(f"[sample] warning: ad probe failed "
                              f"({exc}); continuing without DOM ad "
                              "detection (fail-open)",
                              file=sys.stderr, flush=True)
                    return False, None
            if mode == "step":
                await cdp.eval(PAUSE_EXPR)
                state = json.loads(await cdp.eval(STATE_EXPR))
                first_t = _finite_number(state.get("t"))
                # Chunk-end ended at entry is not a stop: fall through
                # into the loop, whose loop-top check rolls it.
                if ended_action(
                    state.get("t"), state.get("dur"), state.get("ended")
                ) == "stop":
                    print("[sample] step mode: player already ended "
                          "-- stopping",
                          file=sys.stderr, flush=True)
                elif first_t is None:
                    skipped_paused += 1
                    print("[sample] step mode: no playable <video> "
                          "currentTime -- stopping",
                          file=sys.stderr, flush=True)
                else:
                    last_actual_t = first_t
                    tolerance = max(0.6, 0.6 * step_s)
                    pending_chunk_roll = False

                    async def attempt_rollover(pre_roll_t, pre_roll_dur):
                        """Play into the next chunk; (True, new_t) or (False, None).

                        playbackRate=1 + play() (ROLL_PLAY_EXPR), then
                        poll STATE every 0.5s up to 30s for
                        chunk_rolled(), then pause and refresh state.
                        ``ended`` during the poll does NOT abort: at a
                        chunk boundary ended=true is the expected
                        starting state until the next asset loads.
                        Only a full 30s with no roll fails -- printing
                        a still-ended or wedged note here; the caller
                        then breaks. On success the caller resumes
                        stepping from new_t (next record gets
                        chunk_roll); any post-roll ended is handled by
                        the loop-top ended_action check, not here.
                        """
                        await cdp.eval(ROLL_PLAY_EXPR)
                        roll_deadline = time.monotonic() + 30.0
                        last_roll_ended = False
                        while True:
                            roll_state = json.loads(
                                await cdp.eval(STATE_EXPR)
                            )
                            last_roll_ended = bool(roll_state.get("ended"))
                            cur_t = _finite_number(roll_state.get("t"))
                            cur_dur = _finite_number(roll_state.get("dur"))
                            if cur_t is not None and chunk_rolled(
                                pre_roll_t, pre_roll_dur, cur_t, cur_dur
                            ):
                                await cdp.eval(PAUSE_EXPR)
                                settled = json.loads(
                                    await cdp.eval(STATE_EXPR)
                                )
                                settled_t = _finite_number(settled.get("t"))
                                return True, (
                                    settled_t if settled_t is not None else cur_t
                                )
                            if time.monotonic() >= roll_deadline:
                                break
                            await asyncio.sleep(0.5)
                        if last_roll_ended:
                            print("[sample] step: player still ended "
                                  "after chunk roll (no new chunk) -- "
                                  f"stopping; records flushed to {out}",
                                  file=sys.stderr, flush=True)
                        else:
                            print("[sample] step: player wedged at "
                                  f"chunk boundary (t={pre_roll_t:.1f}, "
                                  f"dur={pre_roll_dur}) -- stopping; "
                                  f"records flushed to {out}",
                                  file=sys.stderr, flush=True)
                        return False, None

                    while True:
                        if stop_event.is_set():
                            break
                        if (
                            args.seconds > 0
                            and time.monotonic() - start_wall >= args.seconds
                        ):
                            break
                        # Loop-top ended check: records NOTHING this
                        # iteration. Chunk-end ended (normal Disney+
                        # transition) rolls via attempt_rollover and
                        # resumes stepping; other ended stops. The fresh
                        # t is deliberately not adopted here -- targets
                        # stay based on last_actual_t as before.
                        top_state = json.loads(await cdp.eval(STATE_EXPR))
                        top_action = ended_action(
                            top_state.get("t"),
                            top_state.get("dur"),
                            top_state.get("ended"),
                        )
                        if top_action == "stop":
                            print("[sample] step: player ended -- stopping",
                                  file=sys.stderr, flush=True)
                            break
                        if top_action == "roll":
                            rolled_top, new_t_top = await attempt_rollover(
                                _finite_number(top_state.get("t")),
                                _finite_number(top_state.get("dur")),
                            )
                            if not rolled_top:
                                break
                            last_actual_t = new_t_top
                            pending_chunk_roll = True
                            continue
                        target = last_actual_t + step_s
                        await cdp.eval(
                            SEEK_EXPR.replace("%TARGET%", repr(float(target)))
                        )
                        # Poll until the player lands near the target or
                        # 3.0s elapse; record the ACTUAL t either way (a
                        # refused seek shows up as seek_drift, and the
                        # next target is last_actual + step_s again).
                        # A timeout stuck at a chunk end is handled by
                        # the rollover below -- dur never stops the loop.
                        poll_start_t = last_actual_t
                        actual_t = last_actual_t
                        reached_target = False
                        ended_flag = False
                        poll_start = time.monotonic()
                        while True:
                            state = json.loads(await cdp.eval(STATE_EXPR))
                            last_tick_state = state
                            polled_t = _finite_number(state.get("t"))
                            if polled_t is not None:
                                actual_t = polled_t
                            if state.get("ended"):
                                ended_flag = True
                                break
                            if abs(actual_t - target) <= tolerance:
                                reached_target = True
                                break
                            if time.monotonic() - poll_start >= 3.0:
                                break
                            await asyncio.sleep(0.2)
                        await _hide_chrome(cdp)
                        screenshot = await cdp.call(
                            "Page.captureScreenshot", format="png"
                        )
                        raw = base64.b64decode(screenshot["data"])
                        image = Image.open(io.BytesIO(raw)).convert("RGB")
                        cur_small = small_gray(image)
                        diff = frame_diff(prev_small, cur_small)
                        prev_small = cur_small
                        result = classifier.classify(image)
                        safety_scores, safety_error = classify_safety(image)
                        safety_score = safety_max_score(safety_scores)
                        pres_t = pres_tracker.update(
                            actual_t, state.get("pres_now"))
                        live_pres_t = pres_t
                        vlm_result, shot_flag = maybe_run_vlm(
                            image, result["score"], diff, actual_t,
                            safety_score=safety_score, pres_t=pres_t,
                        )
                        record = _make_record(
                            state, actual_t, result, diff, vlm_result,
                            shot_flag, "step", step_target=target,
                            chunk_roll=pending_chunk_roll,
                            safety=safety_scores, safety_error=safety_error,
                            pres_t=pres_t,
                        )
                        pending_chunk_roll = False
                        if not vlm_async:
                            fh.write(json.dumps(record) + "\n")
                            fh.flush()
                        state_records.append(record)
                        if vlm_async:
                            with vlm_lock:
                                _drain_pending_async_verdicts(
                                    state_records, pending_vlm_verdicts)
                        scored += 1
                        write_state(state)
                        top = (
                            result["hits"][0]["label"] if result["hits"] else "-"
                        )
                        line = (f"[sample] step t={actual_t:.1f} "
                                f"target={target:.1f} "
                                f"drift={record['seek_drift']:.3f} "
                                f"diff={diff:.2f} "
                                f"score={result['score']:.3f} top={top}")
                        if record.get("chunk_roll"):
                            line += " chunk_roll"
                        if safety_score is not None:
                            line += f" safety={safety_score:.3f}"
                        print(line, file=sys.stderr, flush=True)
                        del screenshot, raw, image, cur_small
                        last_actual_t = actual_t
                        # Post-record decisions (the frame above is
                        # already recorded exactly once -- a roll here
                        # must never re-record it). Ended at a chunk
                        # end rolls like a timed-out seek; other ended
                        # stops; --seconds stops before any roll. dur
                        # itself never stops the loop.
                        roll_due = False
                        if ended_flag:
                            ended_act = ended_action(
                                actual_t,
                                state.get("dur"),
                                state.get("ended"),
                            )
                            if ended_act == "stop":
                                print("[sample] step: player ended -- "
                                      "stopping",
                                      file=sys.stderr, flush=True)
                                break
                            roll_due = ended_act == "roll"
                        if (
                            args.seconds > 0
                            and time.monotonic() - start_wall >= args.seconds
                        ):
                            break
                        if (
                            not roll_due
                            and not reached_target
                            and should_roll(
                                actual_t,
                                target,
                                _finite_number(state.get("dur")),
                                abs(actual_t - poll_start_t),
                                tolerance,
                            )
                        ):
                            roll_due = True
                        if roll_due:
                            rolled, new_t = await attempt_rollover(
                                actual_t,
                                _finite_number(state.get("dur")),
                            )
                            if not rolled:
                                break
                            last_actual_t = new_t
                            pending_chunk_roll = True
                            continue
            else:
                # Play-mode ad skipping state (unused in step mode,
                # which never probes: paused stepping already skips
                # ad pods). Only fed while skip_ads is on.
                chunk_ad = ChunkAdTracker()
                was_ad = False
                # --seconds budget clock excludes ad-skipped ticks:
                # ad_excluded_s accumulates each ad tick's full wall
                # duration (probe + interval sleep) at the NEXT tick's
                # top, so a pod inside the sampled span cannot burn
                # the budget (see _budget_elapsed).
                tick_start = None
                prev_was_ad = False
                ad_excluded_s = 0.0
                # Episode-end termination (play mode): pres-based stop
                # first each tick, else sustained-ended fallback for
                # when the slider fields are unavailable. --seconds
                # remains an optional explicit cap alongside both.
                # Episode-transition detection runs before both: pres-end
                # may never fire if autoplay swaps the asset at episode
                # end (pres_now stepwise never reaches pres_max-5 and
                # `ended` clears within a few ticks), so a changed asset
                # UUID / pres reset stops the scan before it can roll
                # into (and record) the next episode.
                ended_streak = 0
                ended_since = None
                first_asset_uuid = None
                prev_url = None
                prev_pres_now = None
                while True:
                    if stop_event.is_set():
                        break
                    tick_no += 1
                    _now = time.monotonic()
                    if prev_was_ad and tick_start is not None:
                        ad_excluded_s += _now - tick_start
                    tick_start = _now
                    is_ad = False
                    state = json.loads(await cdp.eval(STATE_EXPR))
                    last_tick_state = state
                    asset_uuid = _asset_uuid_from_url(state.get("url"))
                    if first_asset_uuid is None and asset_uuid:
                        first_asset_uuid = asset_uuid
                    if episode_transition(
                            prev_url, state.get("url"), prev_pres_now,
                            state.get("pres_now"), state.get("pres_max")):
                        print("[sample] episode transition detected "
                              "(asset changed / pres reset) -- stopping",
                              file=sys.stderr, flush=True)
                        break
                    prev_url = (state.get("url")
                                if isinstance(state.get("url"), str)
                                else None)
                    cur_pres_now = _finite_number(state.get("pres_now"))
                    if cur_pres_now is not None:
                        prev_pres_now = cur_pres_now
                    if episode_end_reached(state):
                        print("[sample] episode end reached "
                              "(pres_now>=pres_max) -- stopping",
                              file=sys.stderr, flush=True)
                        break
                    if state.get("ended"):
                        if ended_streak == 0:
                            ended_since = time.monotonic()
                        ended_streak += 1
                    else:
                        ended_streak = 0
                        ended_since = None
                    # Wall-clock gated (see sustained_ended_stop):
                    # 60 ticks at --interval 0 is sub-second, not
                    # evidence of episode termination.
                    if sustained_ended_stop(
                            ended_streak, ended_since, time.monotonic()):
                        print("[sample] episode end reached "
                              "(episode-end-by-sustained-ended: ended "
                              "for 60 consecutive ticks over >=30s) "
                              "-- stopping",
                              file=sys.stderr, flush=True)
                        break
                    t = state.get("t")
                    if state.get("paused") or state.get("ended") or t is None:
                        skipped_paused += 1
                        print(f"[sample] t={t} paused/ended -- skipped",
                              file=sys.stderr, flush=True)
                    else:
                        pres_t = pres_tracker.update(
                            t, state.get("pres_now"))
                        live_pres_t = pres_t
                        if args.rate != 1.0:
                            await cdp.eval(SETRATE_EXPR.replace("%RATE%", repr(args.rate)))
                        # Live ad skip (play mode only): DOM probe +
                        # provisional duration-chunk heuristic, checked
                        # BEFORE any screenshot so ad ticks cost no
                        # capture/classify/VLM calls and record no
                        # frames. Rate enforcement above stays first so
                        # the player rate stays correct during ads.
                        # prev_small is deliberately untouched during
                        # ads: the resume diff will be large -> shot
                        # flag, fine. When skip_ads is off the tracker
                        # is not fed at all.
                        is_ad = False
                        ad_reason = None
                        if skip_ads:
                            dom_ad, dom_reason = await probe_ad()
                            dur_ad = chunk_ad.update(
                                t, state.get("dur"), state.get("pres_now"))
                            is_ad = dom_ad or dur_ad
                            ad_reason = dom_reason or "duration"
                        if is_ad:
                            skipped_ad += 1
                            if not was_ad:
                                print(f"[sample] t={t:.1f} ad detected "
                                      f"({ad_reason}) -- skipping scan "
                                      "until content resumes",
                                      file=sys.stderr, flush=True)
                            was_ad = True
                            prev_was_ad = True
                        else:
                            was_ad = False
                            prev_was_ad = False
                            await _hide_chrome(cdp)
                            screenshot = await cdp.call("Page.captureScreenshot", format="png")
                            raw = base64.b64decode(screenshot["data"])
                            image = Image.open(io.BytesIO(raw)).convert("RGB")
                            cur_small = small_gray(image)
                            diff = frame_diff(prev_small, cur_small)
                            prev_small = cur_small
                            forced = (tick_no % args.force_every == 0)
                            if diff < args.min_diff and not forced:
                                skipped_gate += 1
                                print(f"[sample] t={t:.1f} diff={diff:.2f} -- gated out",
                                      file=sys.stderr, flush=True)
                            else:
                                result = classifier.classify(image)
                                safety_scores, safety_error = classify_safety(image)
                                safety_score = safety_max_score(safety_scores)
                                # VLM (when triggered) runs on the in-RAM image
                                # here, BEFORE the del below drops the frame.
                                vlm_result, shot_flag = maybe_run_vlm(
                                    image, result["score"], diff, t,
                                    safety_score=safety_score,
                                    pres_t=pres_t,
                                )
                                record = _make_record(
                                    state, t, result, diff, vlm_result,
                                    shot_flag, "play",
                                    safety=safety_scores,
                                    safety_error=safety_error,
                                    pres_t=pres_t,
                                )
                                if not vlm_async:
                                    fh.write(json.dumps(record) + "\n")
                                    fh.flush()
                                state_records.append(record)
                                if vlm_async:
                                    with vlm_lock:
                                        _drain_pending_async_verdicts(
                                            state_records,
                                            pending_vlm_verdicts)
                                scored += 1
                                write_state(state)
                                top = result["hits"][0]["label"] if result["hits"] else "-"
                                line = (f"[sample] t={t:.1f} diff={diff:.2f} "
                                        f"score={result['score']:.3f} top={top}")
                                if vlm_result is not None:
                                    line += (
                                        f" vlm_categories="
                                        f"{vlm_result.get('categories')!r}"
                                    )
                                if safety_score is not None:
                                    line += f" safety={safety_score:.3f}"
                                print(line, file=sys.stderr, flush=True)
                            del screenshot, raw, image, cur_small
                    if args.seconds > 0 and _budget_elapsed(
                            time.monotonic(), start_wall,
                            ad_excluded_s) >= args.seconds:
                        break
                    # Ad ticks (and sustained-ended ticks awaiting the
                    # wall-clock fallback) floor the sleep at 0.25s
                    # even when --interval 0 (unbounded refine
                    # sampling): at interval 0 the probe/state evals
                    # would otherwise spin at full rate through a
                    # whole pod / chunk-end stall.
                    await asyncio.sleep(
                        max(args.interval, 0.25)
                        if (is_ad or ended_streak) else args.interval)
            if vlm_async:
                # Deferred write (async mode only): per-tick writes were
                # skipped above because verdicts attach to records from
                # the worker thread after creation. Join the in-flight
                # worker (single-flight: only the latest thread can be
                # running; join also covers its on_result callback),
                # then flush every buffered record in order. Reached on
                # natural loop end and on SIGTERM/SIGINT via stop_event.
                _worker = desc_holder.thread
                if _worker is not None:
                    _worker.join(timeout=30)
                # A verdict may have completed during the join, after
                # the last append-site drain: attach any queued
                # verdicts before flushing so they land on disk.
                with vlm_lock:
                    _drain_pending_async_verdicts(
                        state_records, pending_vlm_verdicts)
                for _record in state_records:
                    fh.write(json.dumps(_record) + "\n")
                fh.flush()
                # The worker may also have published the final
                # safe-frame verdict (and description) during the
                # join, after the last per-tick write_state: rewrite
                # scan-state once so the monitor retains the completed
                # current.frame instead of the pre-verdict snapshot.
                if last_tick_state is not None:
                    write_state(last_tick_state)
    print(f"[sample] done: scored={scored} gated={skipped_gate} "
          f"paused-skips={skipped_paused} ads-skipped={skipped_ad} "
          f"-> {out}", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=float, default=0,
                    help="optional wall-clock cap in seconds (default 0 "
                         "= no wall-clock limit: play mode runs until "
                         "episode end, step mode until the player ends "
                         "or Ctrl-C); in play mode, ad-skipped time "
                         "does not count toward the budget")
    ap.add_argument("--mode", choices=("play", "step"), default="play",
                    help="play: sample the playing video (default); "
                         "step: pause and step currentTime by --step-s "
                         "content seconds per sample")
    ap.add_argument("--step-s", type=float, default=1.0,
                    help="step mode: content seconds to advance per sample "
                         "(default 1.0). Step mode stops only on --seconds "
                         "or player ended; dur is chunk-local on Disney+, "
                         "so chunk boundaries trigger an automatic roll "
                         "into the next chunk, never a stop")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="wall-clock seconds between ticks (default 1.0; "
                         "tick cost ~0.22s). Content-time spacing between "
                         "samples is approximately interval * rate, since "
                         "--rate advances the content during each tick")
    ap.add_argument("--min-diff", type=float, default=2.0,
                    help="grayscale mean-abs-diff below this gates a frame out "
                         "(only bites when --force-every > 1)")
    ap.add_argument("--force-every", type=int, default=1,
                    help="score at least every Nth tick regardless of diff "
                         "(default 1 = score every tick, no gating)")
    ap.add_argument("--rate", type=float, default=1.0,
                    help="playbackRate to enforce on the player each tick "
                    "(>1 speeds a full-episode scan; segment transitions "
                    "reset it, hence per-tick. Default 1.0 = untouched)")
    ap.add_argument("--skip-ads", choices=("on", "off"), default="on",
                    help="play mode only (default on): skip ad chunks "
                         "live via a fail-open DOM ad-chrome probe plus "
                         "a provisional constant-short-duration chunk "
                         "heuristic -- ad ticks take no screenshot/score "
                         "and record no frames. Post-hoc content_time "
                         "filtering remains the backstop. Step mode "
                         "never probes (paused stepping skips pods)")
    ap.add_argument("--vlm-model", default="qwen3-vl:2b-instruct",
                    help="Ollama VLM model (default qwen3-vl:2b-instruct)")
    ap.add_argument("--vlm-width", type=int, default=672,
                    help="VLM input width in px (default 672)")
    ap.add_argument("--vlm-on", choices=("off", "suspect", "shot", "always"),
                    default="off",
                    help="when to run the VLM: off (default), suspect "
                         "(classifier >= 0.08), shot (suspect or scene "
                         "change >= --shot-diff), always (every scored frame)")
    ap.add_argument("--vlm-async", action="store_true",
                    help="queue triggered VLM verdicts on a single "
                         "background thread instead of blocking the tick "
                         "(default off: synchronous VLM, byte-identical "
                         "behavior). When on, every trigger from "
                         "--vlm-on/--audit-every dispatches async and "
                         "attaches to its record on completion (dropped "
                         "when busy); records are buffered in memory and "
                         "flushed on loop end or SIGTERM/SIGINT drain")
    ap.add_argument("--audit-every", type=float, default=0,
                    help="content seconds between forced VLM audits "
                         "(0 = off, default). Any VLM run resets the "
                         "audit clock; audits only apply when --vlm-on "
                         "is not off")
    ap.add_argument("--shot-diff", type=float, default=12.0,
                    help="grayscale mean-abs-diff at/above which a frame "
                         "counts as a shot change (default 12.0)")
    ap.add_argument("--safety", choices=("on", "off"), default="on",
                    help="safety ONNX classifier (default on): its "
                         "first-stage NSFW/NSFL/SFW scores are recorded "
                         "per record (safety/safety_error); off disables it")
    ap.add_argument("--safety-threshold", type=float,
                    default=SAFETY_SUSPECT_THRESHOLD,
                    help="safety suspect threshold (default 0.5): "
                         "max(NSFW, NSFL) at/above this also counts as "
                         "suspect for --vlm-on suspect/shot")
    ap.add_argument("--out", required=True, help="output frames.jsonl path")
    ap.add_argument("--scan-state", default=None,
                    help="no-video monitor state file: after each scored "
                         "sample, atomically rewrite this JSON snapshot "
                         "(records are also kept in memory for it). "
                         "Default None = no state file")
    ap.add_argument("--scan-phase", default="localize",
                    help="phase name stamped into the scan-state file "
                         "(default localize)")
    ap.add_argument("--scan-slug", default=None,
                    help="run slug stamped into the scan-state file "
                         "(default: derived from the --scan-state "
                         "filename, stripping .scan-state)")
    ap.add_argument("--asset-id", default=None,
                    help="playback asset UUID stamped into the "
                         "scan-state file (default None)")
    ap.add_argument("--service", default=None,
                    help="service name (peacock|disneyplus|hulu) stamped "
                         "into the scan-state file (default None)")
    args = ap.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
