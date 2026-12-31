#!/usr/bin/env python3
"""Compute the broadcast crop rectangle for the guest streaming video.

Reads the <video> element's viewport rect + window metrics over CDP and
maps them to guest-display coordinates, writing {"x","y","w","h"} JSON
for blood-stream --crop-file. Empirically calibrated 2026-12-28 against
a VNC framebuffer capture (mean abs pixel diff 0.03 at the chosen
offset): display_x = screenX + (outerW-innerW)/2 + rect.x,
display_y = screenY + (outerH-innerH) - 8 + rect.y (the -8 is the
windowed Chrome bottom frame included in outerHeight-innerHeight).

Valid for the windowed Chrome layout launched by run-chrome-ext.bat.
If the guest window is moved/resized/maximized mid-stream the crop
goes stale -- restart stream.sh after any such change. In fullscreen
playback the crop is the full display.

Usage: CDP_PORT=9224 python3 crop_rect.py --out crop.json
Exits non-zero (and writes nothing) when no video element is present.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

# cdp_nav_host lives in the shared windows-vm/ tooling (filtering/windows-vm/),
# mirroring control_server.py -- inserting only this dir breaks the import.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "windows-vm"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_nav_host import CDP, page_ws  # noqa: E402

EXPR = """JSON.stringify((()=>{ const v=[...document.querySelectorAll('video')]
    .sort((a,b)=>{ const ra=a.getBoundingClientRect(), rb=b.getBoundingClientRect();
      return rb.width*rb.height - ra.width*ra.height; })[0];
  if (!v) return null;
  const r=v.getBoundingClientRect();
  return {x:r.x, y:r.y, w:r.width, h:r.height, vw:v.videoWidth||0, vh:v.videoHeight||0, sx:window.screenX, sy:window.screenY,
    ow:window.outerWidth, oh:window.outerHeight, iw:window.innerWidth, ih:window.innerHeight,
    sw:window.screen.width, sh:window.screen.height, fs:!!document.fullscreenElement};
})())"""


def compute_crop(m):
    """Viewport metrics -> display-coords crop dict (even dimensions)."""
    if m.get("fs"):
        x, y, w, h = 0, 0, m["sw"], m["sh"]
    else:
        x = int(m["sx"] + (m["ow"] - m["iw"]) // 2 + m["x"])
        y = int(m["sy"] + (m["oh"] - m["ih"]) - 8 + m["y"])
        w, h = int(m["w"]), int(m["h"])
        # Crop to the rendered picture (object-fit: contain letterbox
        # inside the element box), not the box itself: Peacock's
        # <video> box is taller than the 2.39:1 picture (page
        # controls/recommendations sit below it inside the box);
        # Disney's box already fits the picture, so this is a no-op
        # there.
        vw, vh = m.get("vw") or 0, m.get("vh") or 0
        if vw and vh and w > 0 and h > 0:
            scale = min(w / vw, h / vh)
            pw, ph = int(vw * scale), int(vh * scale)
            if 0 < pw <= w and 0 < ph <= h:
                x += (w - pw) // 2
                y += (h - ph) // 2
                w, h = pw, ph
                # Letterboxed box (ph << h): the calibrated display
                # offset overshoots into page furniture below the
                # picture (Peacock "MORE TO WATCH" strip, ~40px);
                # trim it from the bottom (still inside the encoded
                # letterbox bar). Exact-fit boxes (Disney) untouched.
                if ph < 0.95 * int(m["h"]):
                    h = max(2, h - 44 - (h % 2))
    x = max(0, x)
    y = max(0, y)
    w = min(w - w % 2, m["sw"] - x)
    h = min(h - h % 2, m["sh"] - y)
    w -= w % 2
    h -= h % 2
    if w < 2 or h < 2:
        return None
    return {"x": x, "y": y, "w": w, "h": h}


async def run(out_path):
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        raw = await cdp.eval(EXPR)
    metrics = json.loads(raw)
    crop = compute_crop(metrics)
    if crop is None:
        print("[crop] no usable video rect", file=sys.stderr)
        return 3
    Path(out_path).write_text(json.dumps(crop) + "\n", encoding="utf-8")
    print(f"[crop] {crop} (fullscreen={metrics.get('fs')})", file=sys.stderr)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    return asyncio.run(run(args.out))


if __name__ == "__main__":
    raise SystemExit(main())
