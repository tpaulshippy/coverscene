"""Static HTML QA review page for scanned episodes.

One row per suggested blank window (confirmed+review merged, see
report.suggested_windows): episode, window time, length, type, peak
exposed certainty % (and its complement, clean certainty %), and the
before/after QA frames for that window. Frames are the clean-gated
context shots from qa_frames.py (saved only when the frame itself
scores < 8% exposed; withheld frames are black placeholders) --
interior/suspect frames are never included or written.

Usage:
    python3 qa_page.py [--runs-dir runs] --out runs/qa-review.html
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path

try:  # package import
    from .report import _peak_and_labels, mmss, suggested_windows
except ImportError:  # script import
    from report import _peak_and_labels, mmss, suggested_windows

_CSS = """
body { font-family: system-ui, sans-serif; margin: 2rem; background: #111; color: #eee; }
table { border-collapse: collapse; width: 100%; margin-bottom: 2.5rem; }
th, td { border: 1px solid #333; padding: 0.5rem; vertical-align: top; text-align: left; }
th { background: #222; }
img { width: 240px; height: auto; display: block; background: #000; }
.figcap { font-size: 0.85em; color: #bbb; margin-top: 0.3rem; }
.missed { color: #888; font-style: italic; }
.withheld { color: #f88; }
.confirmed { color: #8d8; } .review { color: #fd8; }
"""


def _frame_cell(cap, ep_num: int) -> str:
    if cap is None or cap.get("captured_t") is None or not cap.get("file"):
        return '<span class="missed">— missed</span>'
    src = f"qa/s1e{ep_num}/{html.escape(cap['file'])}"
    exposed = cap.get("exposed_pct")
    clean = cap.get("clean_pct")
    if cap.get("saved_frame"):
        status = "saved clean"
    else:
        status = '<span class="withheld">WITHHELD placeholder</span>'
    pct = ""
    if exposed is not None:
        pct = f" · exposed {exposed:.1f}% · clean certainty {clean:.1f}%"
    return (f'<img src="{src}" alt="{html.escape(cap["file"])}">'
            f'<div class="figcap">captured {cap["captured_t"]:.1f}s'
            f"{pct} · {status}</div>")


def build_qa_page(episodes_data: list) -> str:
    """episodes_data: [{num, asset, records, qa_manifest}] -> HTML str."""
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        "<title>QA review — scanned episodes</title>",
        f"<style>{_CSS}</style></head><body>",
        "<h1>QA review — scanned episodes</h1>",
        "<p>Suggested blank windows (confirmed+review merged across "
        "gaps ≤20s, padded ±3s). Peak % is the strongest exposed-class "
        "score among scored frames in the window; most review windows "
        "are likely false positives — verify against picture. "
        "Before/after frames are clean-gated context shots only "
        "(saved when exposed &lt; 8%; black placeholder when withheld); "
        "no interior frames are shown. Mapped times may drift up to "
        "~90s late by episode end (internal ad pods) — confirm "
        "boundaries against picture.</p>",
    ]
    for ep in episodes_data:
        num, asset = ep["num"], ep["asset"]
        records, manifest = ep["records"], ep["qa_manifest"]
        caps = {(c.get("window"), c.get("kind")): c
                for c in manifest.get("captures", [])}
        parts.append(f"<h2>S1E{num}</h2>")
        parts.append("<table><thead><tr>"
                     "<th>Window</th><th>Length</th><th>Type</th>"
                     "<th>Peak exposed %</th><th>Clean certainty %</th>"
                     "<th>Before</th><th>After</th></tr></thead><tbody>")
        for idx, win in enumerate(suggested_windows(asset)):
            peak, _labels = _peak_and_labels(records, win["start"], win["end"])
            kind_label = ",".join(sorted(win["kinds"]))
            kind_cls = ("confirmed" if win["kinds"] == {"confirmed"}
                        else "review" if win["kinds"] == {"review"}
                        else "mixed")
            parts.append(
                f'<tr><td>{mmss(win["start"])}–{mmss(win["end"])}<br>'
                f'<span class="figcap">{win["start"]:.0f}–{win["end"]:.0f}s</span></td>'
                f"<td>{win['end'] - win['start']:.1f}s</td>"
                f'<td class="{kind_cls}">{html.escape(kind_label)}</td>'
                f"<td>{peak * 100:.1f}%</td>"
                f"<td>{(1 - peak) * 100:.1f}%</td>"
                f"<td>{_frame_cell(caps.get((idx, 'before')), num)}</td>"
                f"<td>{_frame_cell(caps.get((idx, 'after')), num)}</td></tr>")
        parts.append("</tbody></table>")
    parts.append("</body></html>")
    return "\n".join(parts) + "\n"


def _load_jsonl(path: Path) -> list:
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return records


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs-dir", default="runs",
                        help="pipeline runs directory (default runs/)")
    parser.add_argument("--out", required=True, help="output HTML path")
    args = parser.parse_args(argv)
    runs = Path(args.runs_dir)
    episodes_data = []
    qa_dir = runs / "qa"
    episode_dirs = []
    if qa_dir.is_dir():
        for entry in qa_dir.iterdir():
            if not entry.is_dir():
                continue
            match = re.fullmatch(r"s1e(\d+)", entry.name)
            if match and (entry / "qa-manifest.json").is_file():
                episode_dirs.append((int(match.group(1)), entry))
    episode_dirs.sort(key=lambda item: item[0])
    for num, ep_dir in episode_dirs:
        asset_matches = sorted(runs.glob(f"*s1e{num}.asset.json"))
        mapped_matches = sorted(runs.glob(f"*s1e{num}.mapped.jsonl"))
        if not asset_matches or not mapped_matches:
            print(f"[qa_page] skipping {ep_dir}: missing asset/mapped "
                  f"for s1e{num}", file=sys.stderr)
            continue
        episodes_data.append({
            "num": num,
            "asset": json.loads(asset_matches[0].read_text()),
            "records": _load_jsonl(mapped_matches[0]),
            "qa_manifest": json.loads(
                (ep_dir / "qa-manifest.json").read_text()),
        })
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_qa_page(episodes_data), encoding="utf-8")
    print(f"[qa_page] -> {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
