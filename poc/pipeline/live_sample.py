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
     "hits", "diff"} for the rules layer (run_pipeline.py).

Frames exist only in RAM and are dropped after scoring -- this samples a
live broadcast for timestamps/scores, it does not record the movie.
Verifier is left null in v1: suspect-tier points land in the rules
review queue by design until a verifier stage is wired.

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
    paused: v && v.paused, ended: v && v.ended, title: document.title});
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


def frame_diff(prev_small, cur_small) -> float:
    """Mean absolute grayscale difference between two small frames."""
    import numpy as np

    if prev_small is None:
        return float("inf")
    return float(np.abs(prev_small.astype("int16") - cur_small.astype("int16")).mean())


def small_gray(pil_image):
    import numpy as np

    return np.asarray(pil_image.convert("L").resize((160, 98)))


async def run(args) -> int:
    from PIL import Image

    classifier = NudeNetClassifier()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    scored = skipped_gate = skipped_paused = 0
    tick_no = 0
    start_wall = time.monotonic()
    with out.open("a", encoding="utf-8") as fh:
        async with CDP(page_ws()) as cdp:
            await cdp.call("Page.enable")
            await cdp.call("Runtime.enable")
            prev_small = None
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
                    shot = await cdp.call("Page.captureScreenshot", format="png")
                    raw = base64.b64decode(shot["data"])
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
                        record = {
                            "t": round(float(t), 3),
                            # Segment duration at sample time: on Disney+ ad
                            # pods play as separate timeline segments (their
                            # own short duration), so this lets pod frames be
                            # filtered out of content intervals later.
                            "dur": (round(float(state["dur"]), 3)
                                    if isinstance(state.get("dur"), (int, float))
                                    else None),
                            "classifier": result["score"],
                            "verifier": None,
                            "hits": result["hits"],
                            "diff": round(diff, 3) if diff != float("inf") else None,
                        }
                        fh.write(json.dumps(record) + "\n")
                        fh.flush()
                        scored += 1
                        top = result["hits"][0]["label"] if result["hits"] else "-"
                        print(f"[sample] t={t:.1f} diff={diff:.2f} "
                              f"score={result['score']:.3f} top={top}",
                              file=sys.stderr, flush=True)
                    del shot, raw, image, cur_small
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
    ap.add_argument("--interval", type=float, default=1.0,
                    help="seconds between ticks (default 1.0; tick cost ~0.22s)")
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
    ap.add_argument("--out", required=True, help="output frames.jsonl path")
    args = ap.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
