"""Human review report for one episode's pipeline output.

Reads a mapped frames file (content_time.py output) and an asset file
(run_pipeline.py output) and writes a Markdown checklist a human can
watch against: every confirmed interval and every review suspect with
its peak classifier score and top detection labels, plus suggested
blank windows (confirmed+review merged across small gaps, padded) for
anyone editing a copy.

This is an advisory report only -- asset.json intervals are unchanged.

Usage:
    python3 report.py EPISODE.mapped.jsonl EPISODE.asset.json \
        --title "Example S1E1" --out EPISODE.review.md \
        [--note "first-pass scan at 4x; ..."]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

__all__ = ["mmss", "suggested_windows", "build_report", "main"]

#: Canonical scanner tag order (rules.py KNOWN_CATEGORIES).
CANONICAL_TAGS = (
    "nudity", "sexual_activity", "kissing", "immodesty", "violence",
    "gore", "substance_use", "medical_body_process", "vulgar_gesture",
    "frightening_disturbing",
)


def _span_tags(span) -> set:
    """Tags of one asset span: its ``tags`` list when present (even
    empty), else its legacy singular ``category`` as a single tag."""
    raw = span.get("tags")
    if isinstance(raw, list):
        return {t for t in raw if isinstance(t, str) and t}
    cat = span.get("category")
    return {str(cat)} if cat else set()


def _ordered_tags(tags) -> list:
    seen = set(tags)
    ordered = [t for t in CANONICAL_TAGS if t in seen]
    ordered.extend(sorted(seen.difference(CANONICAL_TAGS)))
    return ordered


def mmss(seconds: float) -> str:
    total = int(round(float(seconds)))
    return f"{total // 60}:{total % 60:02d}"


def _context_labels(records: list, lo: float, hi: float) -> str:
    """Top non-exposed labels in [lo, hi] — scene context from the
    frames *around* a window, for locating it without showing the
    window's own frames. Exposed-body labels are filtered out."""
    labels: dict = {}
    for record in records:
        t = record.get("t")
        if not isinstance(t, (int, float)) or not (lo <= t <= hi):
            continue
        for hit in record.get("hits") or []:
            label = hit.get("label", "")
            if (not label or label.endswith("_EXPOSED")
                    or "GENITALIA" in label or "BUTTOCKS" in label):
                continue
            labels[label] = max(labels.get(label, 0.0),
                                float(hit.get("score", 0.0)))
    top = sorted(labels.items(), key=lambda kv: -kv[1])[:3]
    return ", ".join(f"{label} {score:.2f}" for label, score in top) or "—"


def _peak_and_labels(records: list, start: float, end: float):
    peak = 0.0
    labels: dict = {}
    for record in records:
        t = record.get("t")
        if not isinstance(t, (int, float)) or not (start - 2 <= t <= end + 2):
            continue
        score = record.get("classifier") or 0.0
        peak = max(peak, float(score))
        for hit in record.get("hits") or []:
            label = hit.get("label", "")
            if label and not label.startswith("FACE"):
                labels[label] = max(labels.get(label, 0.0),
                                    float(hit.get("score", 0.0)))
    top = sorted(labels.items(), key=lambda kv: -kv[1])[:3]
    return peak, ", ".join(f"{label} {score:.2f}" for label, score in top)


def suggested_windows(asset: dict, gap_s: float = 20.0, pad_s: float = 3.0):
    """Merge confirmed+review spans whose gap is <= gap_s, padded.

    Each window carries ``tags``: the union of the constituent spans'
    tags (see :func:`_span_tags`) in canonical order.
    """
    spans = []
    for kind, key in (("confirmed", "intervals"), ("review", "review")):
        for span in asset.get(key, []):
            spans.append({"start": float(span["start"]),
                          "end": float(span["end"]), "kinds": {kind},
                          "tags": _span_tags(span)})
    spans.sort(key=lambda s: s["start"])
    merged: list = []
    for span in spans:
        if merged and span["start"] - merged[-1]["end"] <= gap_s:
            merged[-1]["end"] = max(merged[-1]["end"], span["end"])
            merged[-1]["kinds"] |= span["kinds"]
            merged[-1]["tags"] |= span["tags"]
        else:
            merged.append({"start": span["start"], "end": span["end"],
                           "kinds": set(span["kinds"]),
                           "tags": set(span["tags"])})
    return [
        {"start": max(0.0, m["start"] - pad_s), "end": m["end"] + pad_s,
         "kinds": m["kinds"], "tags": _ordered_tags(m["tags"])}
        for m in merged
    ]


def build_report(title: str, asset: dict, records: list, note: str = "") -> str:
    lines = [f"# {title} — human review", ""]
    lines.append(f"- Asset: `{asset.get('asset_id')}`")
    stats = asset.get("stats", {})
    lines.append(
        f"- Pipeline stats: confirmed={stats.get('confirmed')} "
        f"review={stats.get('review')} rejected={stats.get('rejected')}")
    if note:
        lines.append(f"- Note: {note}")
    lines.append(
        "- How to verify: play the episode, jump to each window, and "
        "confirm/expand/reject. Confirmed = classifier >= 0.60 alone; "
        "review = suspect tier with no verifier wired yet.")
    lines.append(
        "- Before/after columns are text context from the scored "
        "records surrounding each window (no frames are shown in "
        "this report, and exposed-body labels are filtered out).")
    lines.append("")

    def section(heading: str, spans: list, kind_label: str):
        lines.append(f"## {heading} ({len(spans)})")
        lines.append("")
        if not spans:
            lines.append("- none")
            lines.append("")
            return
        lines.append("| window | seconds | peak | top labels | before | after |")
        lines.append("|---|---|---|---|---|---|")
        for span in spans:
            peak, labels = _peak_and_labels(
                records, float(span["start"]), float(span["end"]))
            before = _context_labels(
                records, float(span["start"]) - 30, float(span["start"]) - 3)
            after = _context_labels(
                records, float(span["end"]) + 3, float(span["end"]) + 30)
            lines.append(
                f"| {mmss(span['start'])}–{mmss(span['end'])} "
                f"({kind_label}) | {span['start']:.0f}–{span['end']:.0f} "
                f"| {peak:.2f} | {labels or '—'} | {before} | {after} |")
        lines.append("")

    section("Confirmed intervals", asset.get("intervals", []), "confirmed")
    section("Review suspects", asset.get("review", []), "review")

    windows = suggested_windows(asset)
    lines.append(f"## Suggested blank windows ({len(windows)})")
    lines.append("")
    lines.append(
        "Confirmed+review merged across gaps <= 20s, padded ±3s. "
        "Advisory only — asset.json spans are unchanged.")
    lines.append("")
    if not windows:
        lines.append("- none")
    else:
        lines.append("| window | seconds | kinds | tags | peak |")
        lines.append("|---|---|---|---|---|")
        for win in windows:
            peak, _ = _peak_and_labels(records, win["start"], win["end"])
            tags = ",".join(win.get("tags") or []) or "—"
            lines.append(
                f"| {mmss(win['start'])}–{mmss(win['end'])} "
                f"| {win['start']:.0f}–{win['end']:.0f} "
                f"| {','.join(sorted(win['kinds']))} | {tags} | {peak:.2f} |")
    lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mapped", help="mapped frames JSONL (content_time.py)")
    parser.add_argument("asset", help="asset JSON (run_pipeline.py)")
    parser.add_argument("--title", default="Episode review")
    parser.add_argument("--note", default="")
    parser.add_argument("--out", required=True, help="output Markdown path")
    args = parser.parse_args(argv)
    records = []
    for line in Path(args.mapped).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    asset = json.loads(Path(args.asset).read_text(encoding="utf-8"))
    report = build_report(args.title, asset, records, args.note)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"[report] -> {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
