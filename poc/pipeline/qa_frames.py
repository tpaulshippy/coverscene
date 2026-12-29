"""QA context frames for human verification -- before/after only.

Plays one episode in the guest (same CDP/NudeNet setup as
live_sample.py, frames scored in RAM) and, as the reconstructed
content time crosses each QA target, saves that tick's viewport frame
-- but ONLY if the frame itself scores clean (< suspect threshold).
A target-adjacent frame that scores suspect is replaced with a black
placeholder. Frames from inside a window are never saved: targets are
computed as window.start - before_s and window.end + after_s, i.e.
outside the span by construction.

Frames land in a gitignored runs/qa/ directory (runs/ is ignored) as
small JPEGs plus a JSON manifest. This is the one deliberate exception
to live_sample's never-write-frames rule, and it is gated: clean
context frames only, never suspect frames, never interior frames.

Usage:
    python3 qa_frames.py EPISODE.mapped.jsonl EPISODE.asset.json \
        --play-url https://www.disneyplus.com/play/<uuid> \
        --out-dir runs/qa/s1e1 --rate 4 --seconds 2700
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

_HOST_DIR = Path(__file__).resolve().parent.parent / "windows-guest" / "host"
sys.path.insert(0, str(_HOST_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdp_nav_host import CDP, page_ws  # noqa: E402
from detect import NudeNetClassifier  # noqa: E402

try:  # package import
    from .content_time import reconstruct
    from .live_sample import SETRATE_EXPR, STATE_EXPR
    from .report import suggested_windows
except ImportError:  # script import
    from content_time import reconstruct
    from live_sample import SETRATE_EXPR, STATE_EXPR
    from report import suggested_windows

__all__ = ["qa_targets", "is_clean", "estimate_content_t",
           "manifest_payload", "nearest_capture", "certainty_fields",
           "build_qa_summary", "main"]

CLEAN_THRESHOLD = 0.08  # rules.py suspect_threshold: below this = clean
CAPTURE_TOLERANCE_S = 4.0


def qa_targets(windows: list, before_s: float = 6.0,
               after_s: float = 6.0) -> list:
    """Before/after target times for each window (outside the spans)."""
    targets = []
    for index, win in enumerate(windows):
        before = float(win["start"]) - before_s
        if before >= 0:
            targets.append({"window": index, "kind": "before",
                            "t": round(before, 3)})
        targets.append({"window": index, "kind": "after",
                        "t": round(float(win["end"]) + after_s, 3)})
    targets.sort(key=lambda t: t["t"])
    return targets


def is_clean(score, threshold: float = CLEAN_THRESHOLD) -> bool:
    return isinstance(score, (int, float)) and float(score) < threshold


def estimate_content_t(records: list):
    """Content-time estimate for the latest tick, or None in an ad chunk.

    Re-runs the offline reconstruction on the records so far; the last
    chunk's kind/offset are final for completed chunks and the current
    chunk's own local t maps through its (already final) offset.
    """
    if not records:
        return None
    mapped, table = reconstruct(records)
    if not table or table[-1]["is_ad"] or not mapped:
        return None
    return mapped[-1]["t"]


def certainty_fields(score) -> dict:
    """Exposed-class probability as % and its complement (clean
    certainty %) for one captured frame. None score (missed) -> None."""
    if not isinstance(score, (int, float)):
        return {"exposed_pct": None, "clean_pct": None}
    return {"exposed_pct": round(float(score) * 100, 1),
            "clean_pct": round((1.0 - float(score)) * 100, 1)}


def build_qa_summary(asset_id, windows: list, captures: list) -> str:
    """Per-window before/after certainty summary (Markdown).

    Saved frames are clean-gated (< 8% exposed); a withheld frame is a
    black placeholder file. No interior frames exist in this output.
    """
    by_key = {(c.get("window"), c.get("kind")): c for c in captures}
    lines = [f"# QA frames — asset `{asset_id}`", "",
             "Clean gate: frames are saved only when exposed score "
             "< 8%. Withheld = black placeholder (frame scored "
             "suspect, never written). Exposed % is the classifier's "
             "exposed-class probability for that frame; clean "
             "certainty % is 100 − exposed.", ""]
    for idx, win in enumerate(windows):
        lines.append(f"## w{idx:02d} — window "
                     f"{win['start']:.0f}–{win['end']:.0f}s")
        lines.append("")
        for kind in ("before", "after"):
            cap = by_key.get((idx, kind))
            if cap is None:
                lines.append(f"- {kind}: — no capture recorded")
            elif cap.get("captured_t") is None:
                lines.append(f"- {kind}: — missed ({cap.get('note', '')})")
            elif cap.get("saved_frame"):
                lines.append(
                    f"- {kind}: [{cap['file']}]({cap['file']}) — "
                    f"captured {cap['captured_t']:.1f}s "
                    f"(target {cap['t']:.1f}s) · "
                    f"exposed {cap['exposed_pct']:.1f}% · "
                    f"clean certainty {cap['clean_pct']:.1f}% · saved clean")
            else:
                lines.append(
                    f"- {kind}: [{cap['file']}]({cap['file']}) — "
                    f"BLACK PLACEHOLDER (withheld) · "
                    f"exposed {cap['exposed_pct']:.1f}% · "
                    f"clean certainty {cap['clean_pct']:.1f}%")
        lines.append("")
    return "\n".join(lines)


def manifest_payload(asset: dict, windows: list, captures: list) -> dict:
    """JSON-serializable manifest (suggested_windows kinds are sets)."""
    serial_windows = [
        {**win, "kinds": sorted(win.get("kinds", ()))} for win in windows
    ]
    return {"asset_id": asset.get("asset_id"),
            "windows": serial_windows, "captures": captures}


def nearest_capture(prev_t, cur_t, target: float, max_dist_s: float = 20.0):
    """Choose the nearer tick frame when the estimate jumps over a target
    (ad-gap resume): returns ("prev"|"cur", t) or None if both are too far.
    The chosen frame is saved with its true captured_t in the manifest,
    so a before-target landed 11s early is honestly labelled as such."""
    candidates = []
    if prev_t is not None:
        candidates.append((abs(prev_t - target), "prev", prev_t))
    if cur_t is not None:
        candidates.append((abs(cur_t - target), "cur", cur_t))
    if not candidates:
        return None
    dist, kind, t = min(candidates)
    return (kind, t) if dist <= max_dist_s else None


def _save_frame(image, score, path: Path) -> bool:
    """Save a downscaled JPEG iff clean; else a same-size black frame."""
    from PIL import Image

    frame = image.copy()
    frame.thumbnail((800, 800))
    if not is_clean(score):
        frame = Image.new("RGB", frame.size, (0, 0, 0))
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.save(path, format="JPEG", quality=85)
    return is_clean(score)


async def run(args) -> int:
    from PIL import Image

    asset = json.loads(Path(args.asset).read_text(encoding="utf-8"))
    windows = suggested_windows(asset)
    pending = qa_targets(windows, args.before, args.after)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "qa-manifest.json"
    manifest: list = []

    def flush_manifest():
        manifest_path.write_text(
            json.dumps(manifest_payload(asset, windows, manifest),
                       indent=2) + "\n")
        (out_dir / "qa-summary.md").write_text(
            build_qa_summary(asset.get("asset_id"), windows, manifest),
            encoding="utf-8")

    classifier = NudeNetClassifier()
    records: list = []
    resolved = 0
    prev_est = None
    prev_score = None
    prev_image = None
    start_wall = time.monotonic()
    async with CDP(page_ws()) as cdp:
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        if args.play_url:
            await cdp.call("Page.navigate", url=args.play_url)
            await asyncio.sleep(8)
        while pending:
            if args.seconds > 0 and time.monotonic() - start_wall >= args.seconds:
                break
            state = json.loads(await cdp.eval(STATE_EXPR))
            t = state.get("t")
            if state.get("paused") or state.get("ended") or t is None:
                await asyncio.sleep(args.interval)
                continue
            # Rate ramp: slow to 1x when the next target is within 45s
            # of content time, so tick steps (~1.3s at 1x) cannot jump
            # over the ±4s capture tolerance near a target.
            desired_rate = args.rate
            if (prev_est is not None and pending
                    and pending[0]["t"] - prev_est <= 45):
                desired_rate = 1.0
            await cdp.eval(SETRATE_EXPR.replace("%RATE%", repr(desired_rate)))
            shot = await cdp.call("Page.captureScreenshot", format="png")
            raw = base64.b64decode(shot["data"])
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            result = classifier.classify(image)
            records.append({
                "t": round(float(t), 3),
                "dur": state.get("dur"),
                "classifier": result["score"],
                "verifier": None,
                "hits": result["hits"],
            })
            est = estimate_content_t(records)
            if est is not None:
                still_pending = []
                for target in pending:
                    if abs(est - target["t"]) <= CAPTURE_TOLERANCE_S:
                        name = (f"w{target['window']:02d}-"
                                f"{target['kind']}.jpg")
                        saved = _save_frame(
                            image, result["score"], out_dir / name)
                        manifest.append({
                            **target, "captured_t": round(est, 3),
                            "score": result["score"],
                            **certainty_fields(result["score"]),
                            "file": name,
                            "saved_frame": saved,
                            "note": "" if saved else "withheld: frame scored "
                            "suspect; black placeholder saved",
                        })
                        resolved += 1
                        flush_manifest()
                    elif est > target["t"] + CAPTURE_TOLERANCE_S:
                        choice = nearest_capture(prev_est, est, target["t"])
                        if choice is not None:
                            kind, chosen_t = choice
                            chosen_img = prev_image if kind == "prev" else image
                            chosen_score = (prev_score if kind == "prev"
                                            else result["score"])
                            name = (f"w{target['window']:02d}-"
                                    f"{target['kind']}.jpg")
                            saved = _save_frame(
                                chosen_img, chosen_score, out_dir / name)
                            manifest.append({
                                **target, "captured_t": round(chosen_t, 3),
                                "score": chosen_score,
                                **certainty_fields(chosen_score),
                                "file": name,
                                "saved_frame": saved,
                                "note": f"nearest tick after jump-over "
                                f"({kind})" + ("" if saved else
                                "; withheld: frame scored suspect"),
                            })
                        else:
                            manifest.append({
                                **target, "captured_t": None, "score": None,
                                **certainty_fields(None),
                                "file": None, "saved_frame": False,
                                "note": "passed without a capture tick "
                                "(rate step / ad gap)",
                            })
                        resolved += 1
                        flush_manifest()
                    else:
                        still_pending.append(target)
                pending = still_pending
            if est is not None:
                prev_est, prev_score, prev_image = est, result["score"], image
            del shot, raw, image
            await asyncio.sleep(args.interval)
    for target in pending:
        manifest.append({**target, "captured_t": None, "score": None,
                         **certainty_fields(None),
                         "file": None, "saved_frame": False,
                         "note": "not reached before stop"})
    flush_manifest()
    print(f"[qa] resolved={resolved}/{resolved + len(pending)} "
          f"targets -> {out_dir}", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("mapped", help="mapped frames JSONL (only used to "
                    "document provenance in --out-dir selection; windows "
                    "come from the asset via report.suggested_windows)")
    ap.add_argument("asset", help="asset JSON (run_pipeline.py)")
    ap.add_argument("--play-url", default="",
                    help="guest playback URL to open first")
    ap.add_argument("--out-dir", required=True,
                    help="directory for QA JPEGs + qa-manifest.json")
    ap.add_argument("--rate", type=float, default=4.0)
    ap.add_argument("--before", type=float, default=6.0,
                    help="seconds before window start (default 6)")
    ap.add_argument("--after", type=float, default=6.0,
                    help="seconds after window end (default 6)")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--seconds", type=float, default=0,
                    help="wall-clock cap (0 = until all targets resolved)")
    args = ap.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
