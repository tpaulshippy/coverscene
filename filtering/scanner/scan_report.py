#!/usr/bin/env python3
"""Turn a scan's frames.jsonl into report.md + asset.json + JS fragment.

Part of the scan-a-title workflow (see SCAN-TITLE.md). The localize pass
records ASSET-clock timestamps (video.currentTime, ad pods included on
Peacock). Intervals must be CONTENT (presentation) time, so records are
shifted by --offset (asset dur - presentation dur, measured from /state;
0 for already-mapped Disney+ records) before the rules layer runs.

Outputs (never edits intervals.js):
  <slug>-report.md        flagged-sample table (both clocks) + counts
  <slug>.asset.json       rules.build_intervals output (content time)
  <slug>.fragment.js      paste-ready "<uuid>": [...] entry (legacy)
  <slug>.syft.json        interchange filter file (../filter-file/SPEC.md)
  <slug>.skp / <slug>.mcf same segments for CMN/VideoSkip + MCF tools

Stdlib only. Frames never touch disk (records in, text out).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rules import build_intervals, load_jsonl, write_json  # noqa: E402
from run_pipeline import write_js_fragment  # noqa: E402

CATEGORIES = ("nudity", "sexual_activity", "gore", "violence")
DEFAULT_BARS = {"nudity": 2, "sexual_activity": 2, "gore": 2, "violence": 3}
UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def asset_id_from_url(url: str, fallback: str) -> str:
    m = UUID_RE.search(url or "")
    return m.group(0) if m else fallback


def shift_records(records, offset: float):
    """Copy records with t shifted asset->content; keep asset_t alongside."""
    out = []
    for r in records:
        r2 = dict(r)
        r2["asset_t"] = r.get("t")
        r2["t"] = round(float(r["t"]) - offset, 3)
        out.append(r2)
    return out


def summarize(records):
    """Counts over RAW records (asset clock): samples, VLM calls/errors,
    per-category hit counts at/above the default bars, max severities,
    and suspect-tier samples the verifier rejected (all-zero categories)."""
    vlm = [r for r in records if isinstance(r.get("vlm"), dict)]
    hits = {c: 0 for c in CATEGORIES}
    maxsev = {c: 0 for c in CATEGORIES}
    rejected = 0
    for r in vlm:
        cats = r["vlm"].get("categories") or {}
        for c in CATEGORIES:
            v = cats.get(c)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                maxsev[c] = max(maxsev[c], int(v))
                if v >= DEFAULT_BARS[c]:
                    hits[c] += 1
        if (isinstance(r.get("classifier"), (int, float))
                and r["classifier"] >= 0.08 and cats
                and all((cats.get(c) or 0) == 0 for c in CATEGORIES)
                and not r["vlm"].get("error")):
            rejected += 1
    return {
        "samples": len(records),
        "vlm_calls": len(vlm),
        "vlm_errors": sum(1 for r in vlm if r["vlm"].get("error")),
        "hits_at_bar": hits,
        "max_severity": maxsev,
        "verifier_rejected_suspects": rejected,
    }


def fmt_ts(t) -> str:
    if t is None:
        return "-"
    t = max(0.0, float(t))
    h = int(t // 3600); m = int((t % 3600) // 60); s = int(t % 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def flagged_rows(records):
    rows = []
    for r in records:
        cats = (r.get("vlm") or {}).get("categories") or {}
        if (any((cats.get(c) or 0) > 0 for c in CATEGORIES)
                or (r.get("classifier") or 0) > 0.08):
            rows.append(r)
    return rows


def build_report(slug, service, asset_id, offset, raw_records, asset_out) -> str:
    stats = summarize(raw_records)
    rows = flagged_rows(raw_records)
    lines = [
        f"# Scan report — {slug} ({service})",
        "",
        f"Asset: `{asset_id}` · offset (asset−content): {offset:.1f}s · "
        f"frames: `{slug}-localize.frames.jsonl` (records only; no frames stored)",
        "",
        "## Counts",
        "",
        f"- Samples: {stats['samples']}",
        f"- VLM calls: {stats['vlm_calls']} (errors: {stats['vlm_errors']})",
        f"- Verifier-rejected suspects (NudeNet ≥0.08, VLM all-zero): "
        f"{stats['verifier_rejected_suspects']}",
        "- Hits at/above bar " + ", ".join(
            f"{c}≥{DEFAULT_BARS[c]}: {stats['hits_at_bar'][c]}"
            for c in CATEGORIES),
        "- Max severity: " + ", ".join(
            f"{c}={stats['max_severity'][c]}" for c in CATEGORIES),
        f"- Rules: {asset_out['stats']} → {len(asset_out['intervals'])} "
        f"confirmed interval(s), {len(asset_out['review'])} review window(s)",
        "",
        "## Flagged samples (asset t → content t)",
        "",
        "| asset (s) | content | NudeNet | nudity | sex | gore | violence | What the VLM saw |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        cats = (r.get("vlm") or {}).get("categories") or {}
        desc = ((r.get("vlm") or {}).get("description") or "").replace("|", "/")
        content_t = float(r["t"]) - offset
        lines.append(
            f"| {r['t']:.1f} | {fmt_ts(content_t)} | {r.get('classifier') or 0:.2f} "
            f"| {cats.get('nudity', '-')} | {cats.get('sexual_activity', '-')} "
            f"| {cats.get('gore', '-')} | {cats.get('violence', '-')} | {desc} |")
    lines += [
        "",
        "## Proposed intervals (content time, unpadded — NOT applied)",
        "",
        "See `" + slug + ".fragment.js`. Verify each window by watching it",
        "before promoting it into a filter file (run_pipeline.py --filter-*)",
        "or editing `filtering/filter-extension/intervals.js`.",
        "",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--frames", required=True, help="localize frames.jsonl (asset clock)")
    ap.add_argument("--slug", required=True)
    ap.add_argument("--service", default="peacock")
    ap.add_argument("--url", default="", help="playback URL (asset UUID source)")
    ap.add_argument("--asset-id", default=None)
    ap.add_argument("--offset", type=float, default=0.0,
                    help="asset−content seconds (Peacock: dur−pres_max; "
                         "0 for content_time.py-mapped Disney records)")
    ap.add_argument("--out-dir", default="runs")
    ap.add_argument("--title", default=None,
                    help="title/series name for filter files (default: slug, title-cased)")
    ap.add_argument("--year", type=int, default=None)
    args = ap.parse_args(argv)

    records, errors = load_jsonl(args.frames)
    for e in errors:
        print(f"warning: skipped invalid line: {e}", file=sys.stderr)
    if not records:
        print(f"error: no usable records in {args.frames}", file=sys.stderr)
        return 2
    asset_id = args.asset_id or asset_id_from_url(args.url, f"UNKNOWN-{args.slug}")
    shifted = shift_records(records, args.offset)
    asset_out = build_intervals(shifted, asset_id)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_json(asset_out, out / f"{args.slug}.asset.json")
    write_js_fragment(asset_id, asset_out["intervals"],
                      out / f"{args.slug}.fragment.js")
    # Interchange filter files (product 1 imports these; CMN-compatible).
    sys.path.insert(
        0, str(Path(__file__).resolve().parent.parent / "filter-file"))
    import filterfile  # noqa: E402

    service_key = {"disney": "disneyplus"}.get(args.service, args.service)
    flt = filterfile.asset_to_filter(
        asset_out, service=service_key,
        title=args.title or args.slug.replace("-", " ").title(),
        year=args.year)
    for ext, fmt in (("syft.json", "json"), ("skp", "skp"), ("mcf", "mcf")):
        (out / f"{args.slug}.{ext}").write_text(
            filterfile.serialize_filter(flt, fmt), encoding="utf-8")
    report = build_report(args.slug, args.service, asset_id, args.offset,
                          records, asset_out)
    (out / f"{args.slug}-report.md").write_text(report, encoding="utf-8")
    s = summarize(records)
    print(f"[scan-report] samples={s['samples']} vlm={s['vlm_calls']} "
          f"errors={s['vlm_errors']} rejected={s['verifier_rejected_suspects']} "
          f"intervals={len(asset_out['intervals'])} review={len(asset_out['review'])} "
          f"-> {out}/{args.slug}-report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
