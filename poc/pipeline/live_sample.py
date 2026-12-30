#!/usr/bin/env python3
"""Live sampling monitor: score the *playing* guest session frame by frame.

Connects to the guest Chrome over the CDP tunnel (default port 9223, see
poc/windows-guest/host/cdp_nav_host.py), and at each tick:

  1. reads video.currentTime (the timestamp we record),
  2. captures the page viewport via Page.captureScreenshot (bytes in
     memory only -- frames are NEVER written to disk),
  3. gates on a cheap grayscale frame-diff (scene change),
  4. scores the frame with NudeNetClassifier,
  5. appends one JSONL record {"t", "classifier", "verifier": null,
     "hits", "diff", "shot", "vlm", "categories", "mode"} for the rules
     layer (run_pipeline.py); step mode adds "step_target"/"seek_drift".

Frames exist only in RAM and are dropped after scoring -- this samples a
live broadcast for timestamps/scores, it does not record the movie.
Verifier is left null in v1: suspect-tier points land in the rules
review queue by design until a verifier stage is wired.

Two modes:

* ``play`` (default): the original behaviour -- tick while the video
  plays, optionally sped up with ``--rate``. ``--interval`` is wall-clock
  seconds between ticks, so content-time spacing between samples is
  approximately ``interval * rate``.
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
import sys
import time
from pathlib import Path

# Reuse the proven CDP client from the guest-host tooling (same POC).
_HOST_DIR = Path(__file__).resolve().parent.parent / "windows-guest" / "host"
sys.path.insert(0, str(_HOST_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdp_nav_host import CDP, page_ws  # noqa: E402
from detect import NudeNetClassifier  # noqa: E402

# Pick the LARGEST visible <video>, not the first: the Disney+ player
# keeps a hidden 0x0 preload <video> first in the DOM (verified live
# 2026-12-28), whose currentTime stays 0/paused forever. Mirrors
# findVideo() in poc/extension/content.js.
STATE_EXPR = """(() => { const vids = [...document.querySelectorAll('video')];
  let v = null, best = -1;
  for (const c of vids) { const r = c.getBoundingClientRect();
    const a = r.width * r.height; if (a > best) { best = a; v = c; } }
  return JSON.stringify({t: v && v.currentTime, dur: v && v.duration,
    paused: v && v.paused, ended: v && v.ended,
    tab_visible: document.visibilityState === 'visible',
    title: document.title});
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


def _is_shot(diff, shot_diff) -> bool:
    """Scene-change flag: diff is None/inf/NaN, or diff >= shot_diff."""
    if diff is None:
        return True
    if isinstance(diff, float) and not math.isfinite(diff):
        return True  # inf (first frame / scene cut) or NaN both count as shot
    d = _finite_number(diff)
    threshold = _finite_number(shot_diff)
    return d is not None and threshold is not None and d >= threshold


def should_vlm(classifier_score, diff, shot_diff, vlm_on, audit_hit) -> bool:
    """Pure VLM-trigger decision. No I/O, no state.

    * ``vlm_on == "off"`` -> False (even on an audit hit: audits only
      apply when VLM is enabled at all).
    * ``audit_hit`` -> True. (The caller *also* ORs
      ``audit_hit and vlm_on != "off"`` per spec; folding it in here too
      keeps this helper self-contained for any other caller.)
    * ``"always"`` -> True.
    * ``"suspect"`` -> classifier score >= 0.08.
    * ``"shot"`` -> score >= 0.08, or a scene change: ``diff`` is
      None/inf (or NaN), or ``diff >= shot_diff``.

    Unknown ``vlm_on`` values -> False (argparse restricts the choices;
    this stays safe for programmatic callers). A missing/non-numeric
    classifier score is never suspect.
    """
    if vlm_on == "off":
        return False
    if audit_hit:
        return True
    if vlm_on == "always":
        return True
    score = _finite_number(classifier_score)
    suspect = score is not None and score >= SUSPECT_SCORE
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


def _make_record(state, t, result, diff, vlm_result, shot_flag, mode,
                 step_target=None, chunk_roll=False) -> dict:
    """One JSONL record. Play-mode keys are exactly the original ones plus
    ``shot``, ``vlm``, ``categories`` and ``mode``; step mode adds
    ``step_target``/``seek_drift`` on top of those, and ``chunk_roll``
    (only ever True, only in step mode) on the first record after a
    successful chunk rollover -- the key is absent otherwise."""
    categories = None
    if isinstance(vlm_result, dict):
        cats = vlm_result.get("categories")
        categories = cats if isinstance(cats, dict) else None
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
        "classifier": result["score"],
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


async def run(args) -> int:
    from PIL import Image

    classifier = NudeNetClassifier()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    scored = skipped_gate = skipped_paused = 0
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
    audit_every_value = _finite_number(getattr(args, "audit_every", 0))
    audit_every = (
        audit_every_value if audit_every_value and audit_every_value > 0 else 0.0
    )
    shot_diff_value = _finite_number(getattr(args, "shot_diff", 12.0))
    shot_diff = shot_diff_value if shot_diff_value is not None else 12.0

    verifier = None
    vlm_disabled = False
    last_audit_t = None

    def maybe_run_vlm(image, score, diff, t):
        """Run the VLM when triggered; return (vlm_dict|None, shot_flag).

        ``shot_flag`` is always computed (it is recorded even with VLM
        off). The verifier is imported lazily, only here and only when a
        trigger first fires; an ImportError warns on stderr and disables
        VLM for the rest of the run. Any actual VLM run resets the audit
        clock (``last_audit_t = t``), so triggered calls postpone the
        next periodic audit instead of audits piling up behind them.
        """
        nonlocal verifier, vlm_disabled, last_audit_t
        shot_flag = _is_shot(diff, shot_diff)
        audit_hit = audit_every > 0 and (
            last_audit_t is None or (float(t) - last_audit_t) >= audit_every
        )
        if vlm_disabled or vlm_on == "off":
            return None, shot_flag
        if should_vlm(score, diff, shot_diff, vlm_on, audit_hit) or (
            audit_hit and vlm_on != "off"
        ):
            if verifier is None:
                try:
                    from vlm_verifier import OllamaVLMVerifier

                    verifier = OllamaVLMVerifier(
                        model=vlm_model, width=vlm_width
                    )
                except ImportError as exc:
                    print(f"[sample] warning: VLM unavailable ({exc}); "
                          "disabling VLM, continuing",
                          file=sys.stderr, flush=True)
                    vlm_disabled = True
                    return None, shot_flag
            vlm_result = verifier.classify(image)
            vlm_result = vlm_result if isinstance(vlm_result, dict) else None
            last_audit_t = float(t)
            return vlm_result, shot_flag
        return None, shot_flag

    with out.open("a", encoding="utf-8") as fh:
        async with CDP(page_ws()) as cdp:
            await cdp.call("Page.enable")
            await cdp.call("Runtime.enable")
            prev_small = None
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
                        screenshot = await cdp.call(
                            "Page.captureScreenshot", format="png"
                        )
                        raw = base64.b64decode(screenshot["data"])
                        image = Image.open(io.BytesIO(raw)).convert("RGB")
                        cur_small = small_gray(image)
                        diff = frame_diff(prev_small, cur_small)
                        prev_small = cur_small
                        result = classifier.classify(image)
                        vlm_result, shot_flag = maybe_run_vlm(
                            image, result["score"], diff, actual_t
                        )
                        record = _make_record(
                            state, actual_t, result, diff, vlm_result,
                            shot_flag, "step", step_target=target,
                            chunk_roll=pending_chunk_roll,
                        )
                        pending_chunk_roll = False
                        fh.write(json.dumps(record) + "\n")
                        fh.flush()
                        scored += 1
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
                while True:
                    tick_no += 1
                    state = json.loads(await cdp.eval(STATE_EXPR))
                    t = state.get("t")
                    if state.get("paused") or state.get("ended") or t is None:
                        skipped_paused += 1
                        print(f"[sample] t={t} paused/ended -- skipped",
                              file=sys.stderr, flush=True)
                    else:
                        if args.rate != 1.0:
                            await cdp.eval(SETRATE_EXPR.replace("%RATE%", repr(args.rate)))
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
                            # VLM (when triggered) runs on the in-RAM image
                            # here, BEFORE the del below drops the frame.
                            vlm_result, shot_flag = maybe_run_vlm(
                                image, result["score"], diff, t
                            )
                            record = _make_record(
                                state, t, result, diff, vlm_result,
                                shot_flag, "play",
                            )
                            fh.write(json.dumps(record) + "\n")
                            fh.flush()
                            scored += 1
                            top = result["hits"][0]["label"] if result["hits"] else "-"
                            line = (f"[sample] t={t:.1f} diff={diff:.2f} "
                                    f"score={result['score']:.3f} top={top}")
                            if vlm_result is not None:
                                line += (
                                    f" vlm_categories="
                                    f"{vlm_result.get('categories')!r}"
                                )
                            print(line, file=sys.stderr, flush=True)
                        del screenshot, raw, image, cur_small
                    if args.seconds > 0 and time.monotonic() - start_wall >= args.seconds:
                        break
                    await asyncio.sleep(args.interval)
    print(f"[sample] done: scored={scored} gated={skipped_gate} "
          f"paused-skips={skipped_paused} -> {out}", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=float, default=0,
                    help="wall-clock seconds to sample (0 = until Ctrl-C)")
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
    ap.add_argument("--vlm-model", default="qwen3-vl:2b-instruct",
                    help="Ollama VLM model (default qwen3-vl:2b-instruct)")
    ap.add_argument("--vlm-width", type=int, default=672,
                    help="VLM input width in px (default 672)")
    ap.add_argument("--vlm-on", choices=("off", "suspect", "shot", "always"),
                    default="off",
                    help="when to run the VLM: off (default), suspect "
                         "(classifier >= 0.08), shot (suspect or scene "
                         "change >= --shot-diff), always (every scored frame)")
    ap.add_argument("--audit-every", type=float, default=0,
                    help="content seconds between forced VLM audits "
                         "(0 = off, default). Any VLM run resets the "
                         "audit clock; audits only apply when --vlm-on "
                         "is not off")
    ap.add_argument("--shot-diff", type=float, default=12.0,
                    help="grayscale mean-abs-diff at/above which a frame "
                         "counts as a shot change (default 12.0)")
    ap.add_argument("--out", required=True, help="output frames.jsonl path")
    args = ap.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
