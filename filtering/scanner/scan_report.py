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
import bisect
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rules import build_intervals, load_jsonl, write_json  # noqa: E402
from run_pipeline import write_js_fragment  # noqa: E402

CATEGORIES = (
    "nudity", "sexual_activity", "kissing", "immodesty", "violence",
    "gore", "substance_use", "medical_body_process", "vulgar_gesture",
    "frightening_disturbing",
)
DEFAULT_BARS = {
    "nudity": 2, "sexual_activity": 2, "kissing": 2, "immodesty": 2,
    "violence": 3, "gore": 2, "substance_use": 2,
    "medical_body_process": 2, "vulgar_gesture": 2,
    "frightening_disturbing": 3,
}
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
        "| asset (s) | content | NudeNet | " + " | ".join(CATEGORIES)
        + " | What the VLM saw |",
        "|" + "---|" * (3 + len(CATEGORIES) + 1),
    ]
    for r in rows:
        cats = (r.get("vlm") or {}).get("categories") or {}
        desc = ((r.get("vlm") or {}).get("description") or "").replace("|", "/")
        content_t = float(r["t"]) - offset
        cat_cells = " | ".join(
            str(cats.get(c, "-")) for c in CATEGORIES)
        lines.append(
            f"| {r['t']:.1f} | {fmt_ts(content_t)} | {r.get('classifier') or 0:.2f} "
            f"| {cat_cells} | {desc} |")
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


# -- scan-state finalization (--scan-state) ---------------------------------
# live_sample.py maintains the state file during the scan (and
# scan_title.sh seeds preflight/navigate phases); on completion this
# module writes the final snapshot: phase "done", found = the final
# content-time confirmed intervals (with tags) and flagged = confirmed
# + review spans merged by start. When a state file already exists
# its started_at / counts / current are preserved (merged); failures
# before this point leave the file untouched (phase as-is), and
# scan_title.sh's ERR trap stamps phase "error" best-effort.

def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and value not in (float("inf"), float("-inf")) else None


def _pres_anchors(records):
    """Sorted (content_t, pres_t) anchor pairs from records carrying
    both finite clocks (mapped records pass the localize session's
    ``pres_t`` through -- see content_time.reconstruct). Duplicate
    content times keep the last anchor. Used to express the refine
    plan in AX presentation coordinates: content_time reconstruction
    accumulates per-chunk duration error across a session (observed
    lagging presentation by ~40-60s at some chunks), while the
    slider/AX presentation clock freezes during ad pods, so pres_t
    anchors are the same-session (attach auto-refine) truth."""
    by_content = {}
    for r in records or []:
        if not isinstance(r, dict):
            continue
        content = _finite(r.get("t"))
        pres = _finite(r.get("pres_t"))
        if content is None or pres is None:
            continue
        by_content[content] = pres
    return sorted(by_content.items())


def _content_to_pres(anchors, content):
    """Interpolate a content time to presentation time over sorted
    ``(content, pres)`` anchors; outside the anchor range, carry the
    nearest anchor's offset. No anchors -> content unchanged."""
    value = _finite(content)
    if value is None or not anchors:
        return content
    contents = [c for c, _p in anchors]
    idx = bisect.bisect_left(contents, value)
    if idx < len(anchors) and contents[idx] == value:
        return anchors[idx][1]
    if idx == 0:
        c0, p0 = anchors[0]
        return value + (p0 - c0)
    if idx >= len(anchors):
        c_last, p_last = anchors[-1]
        return value + (p_last - c_last)
    (c0, p0), (c1, p1) = anchors[idx - 1], anchors[idx]
    if c1 == c0:
        return value + (p0 - c0)
    return p0 + (p1 - p0) * (value - c0) / (c1 - c0)


def build_refine_windows(asset, margin_s=25.0, max_content_s=180.0,
                         sample_rate=0.5, include_review=True,
                         pres_records=None) -> list[dict]:
    """Plan automatic-refinement windows from a rules asset payload.

    Spans are ``asset["intervals"]`` (confirmed) plus
    ``asset.get("review", [])`` when ``include_review``. Each span is
    expanded by ``margin_s`` on both sides (start clamped >= 0), spans
    are sorted by start and overlapping/touching expanded windows
    merged, then each merged window is capped at ``max_content_s`` of
    CONTENT length by splitting into consecutive chunks (last chunk is
    the remainder). ``secs`` is WALL seconds at ``sample_rate``
    (refine_window.py semantics: content_len / sample_rate, ceiled).
    Names ``w00``, ``w01``, ... are stable in start order. When
    ``pres_records`` carry finite ``pres_t`` anchors, the finished
    windows are converted from content time to AX presentation
    coordinates (see :func:`_pres_anchors`) and ``secs`` recomputed
    from the converted span. Pure. Fail-closed: when ``pres_records``
    are supplied but carry no usable ``pres_t`` anchors, returns []
    rather than emitting content-time windows mislabeled as
    presentation coordinates (``pres_records=None`` keeps the legacy
    unconverted plan)."""
    margin = _finite(margin_s)
    max_content = _finite(max_content_s)
    rate = _finite(sample_rate)
    if margin is None or max_content is None or rate is None:
        return []
    if margin < 0 or max_content <= 0 or rate <= 0:
        return []
    if not isinstance(asset, dict):
        return []
    spans = []
    raw = list(asset.get("intervals") or [])
    if include_review:
        raw += list(asset.get("review") or [])
    for span in raw:
        if not isinstance(span, dict):
            continue
        start = _finite(span.get("start"))
        end = _finite(span.get("end"))
        if start is None or end is None or end < start:
            continue
        spans.append((max(0.0, start - margin), end + margin))
    spans.sort(key=lambda s: (s[0], s[1]))
    merged = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    windows = []
    for m_start, m_end in merged:
        cur = m_start
        while cur < m_end:
            chunk_end = min(m_end, cur + max_content)
            content_len = chunk_end - cur
            windows.append({
                "name": f"w{len(windows):02d}",
                "pres": round(cur, 3),
                "secs": int(math.ceil(content_len / rate)),
                "start": round(cur, 3),
                "end": round(chunk_end, 3),
            })
            cur = chunk_end
    # Convert the plan from content time to AX presentation
    # coordinates using the localize session's pres_t anchors (the
    # auto-refine pass reuses that session via --attach, so these
    # are current-session presentation coordinates for traverse and
    # the /seek start). secs is recomputed from the converted span.
    anchors = _pres_anchors(pres_records)
    if pres_records is not None and not anchors:
        return []
    if anchors:
        for w in windows:
            pres = round(float(_content_to_pres(anchors, w["pres"])), 3)
            end = round(float(_content_to_pres(anchors, w["end"])), 3)
            w["pres"] = pres
            w["start"] = pres
            w["end"] = end
            # Stamp the coordinate contract refine_window.py enforces:
            # only converted (presentation-coordinate) windows may be
            # refined; unconverted content-time plans are refused there.
            w["coords"] = "presentation"
            if end > pres:
                w["secs"] = int(math.ceil((end - pres) / rate))
    return windows


def _description_from_record(record):
    """Sticky-description dict {text, at_t, updated_at, categories,
    confidence} from one record's VLM result, or None."""
    if not isinstance(record, dict):
        return None
    vlm = record.get("vlm") if isinstance(record.get("vlm"), dict) else None
    if vlm is None or not vlm.get("description"):
        return None
    cats = vlm.get("categories")
    if cats is None:
        cats = record.get("categories")
    return {"text": str(vlm["description"]), "at_t": _finite(record.get("t")),
            "updated_at": None, "categories": cats,
            "confidence": vlm.get("confidence")}


def _sticky_description(records):
    for record in reversed(records or []):
        desc = _description_from_record(record)
        if desc is not None:
            return desc
    return None


def _current_from_record(record):
    empty = {"classifier": None, "top_hit": None, "shot": None,
             "vlm": None, "description": None}
    if not isinstance(record, dict):
        return dict(empty)
    top_hit = None
    hits = record.get("hits")
    if isinstance(hits, list) and hits and isinstance(hits[0], dict):
        label = hits[0].get("label") or hits[0].get("class")
        score = _finite(hits[0].get("score"))
        if label:
            top_hit = f"{label} {score:.2f}" if score is not None else str(label)
    vlm_out = None
    vlm = record.get("vlm") if isinstance(record.get("vlm"), dict) else None
    if vlm is not None:
        cats = vlm.get("categories")
        if cats is None:
            cats = record.get("categories")
        vlm_out = {"categories": cats, "confidence": vlm.get("confidence"),
                   "description": vlm.get("description")}
    shot = record.get("shot")
    return {"classifier": _finite(record.get("classifier")),
            "top_hit": top_hit,
            "shot": shot if isinstance(shot, bool) else None,
            "vlm": vlm_out,
            "description": _description_from_record(record)}


def _enrich_interval(iv, records):
    """One content-time span -> state item {start,end,category,tags},
    enriched with peak classifier / VLM description from the (shifted)
    records inside the span when available."""
    item = {"start": iv["start"], "end": iv["end"],
            "category": iv.get("category"),
            "tags": list(iv.get("tags") or [])}
    candidates = [
        r for r in records or []
        if isinstance(r, dict) and _finite(r.get("t")) is not None
        and iv["start"] <= float(r["t"]) <= iv["end"]
    ]
    peaks = [_finite(r.get("classifier")) for r in candidates]
    peaks = [p for p in peaks if p is not None]
    if peaks:
        item["peak_classifier"] = max(peaks)
    description, best = None, None
    for r in candidates:
        vlm = r.get("vlm") if isinstance(r.get("vlm"), dict) else None
        desc = vlm.get("description") if vlm is not None else None
        if desc:
            score = _finite(r.get("classifier"))
            key = score if score is not None else -1.0
            if best is None or key > best:
                description, best = desc, key
    if description:
        item["description"] = description
    return item


def _found_from_intervals(intervals, records):
    """Final found list: confirmed content-time intervals (with tags)."""
    return [_enrich_interval(iv, records) for iv in intervals or []]


def _flagged_from_intervals(intervals, review, records):
    """Final flagged list: confirmed (tier "confirmed") + review
    (tier "review", with reason) content-time spans merged and sorted
    by start, enriched like found."""
    flagged = []
    for iv in intervals or []:
        item = _enrich_interval(iv, records)
        item["tier"] = "confirmed"
        flagged.append(item)
    for span in review or []:
        item = _enrich_interval(span, records)
        item["tier"] = "review"
        item["reason"] = span.get("reason")
        flagged.append(item)
    flagged.sort(key=lambda s: (s["start"], s["end"]))
    return flagged


def build_final_scan_state(existing, *, slug, service, asset_id, intervals,
                           records, raw_records=None, review=None,
                           now_iso=None):
    """Final (phase "done") scan-state payload. Pure: ``existing`` is the
    parsed current state file ({} / None when absent) and is not mutated.
    ``records`` are the shifted (content-time) records used for
    peak/description enrichment; ``raw_records`` (asset clock) feed the
    summarize-derived counts when no existing counts are preserved.
    ``review`` spans (final content-time, with tags/reason) join
    ``intervals`` in the ``flagged`` list merged by start.
    """
    base = dict(existing) if isinstance(existing, dict) else {}
    now = now_iso or datetime.now(timezone.utc).isoformat()
    service_key = {"disney": "disneyplus"}.get(service, service)
    existing_counts = base.get("counts") if isinstance(base.get("counts"), dict) else None
    if existing_counts:
        def _int(key):
            v = _finite(existing_counts.get(key))
            return int(v) if v is not None else 0
        counts = {"samples": _int("samples"), "scored": _int("scored"),
                  "gated": _int("gated"), "vlm_calls": _int("vlm_calls"),
                  "vlm_errors": _int("vlm_errors")}
    else:
        s = summarize(raw_records if raw_records is not None else records)
        counts = {"samples": s["samples"], "scored": s["samples"], "gated": 0,
                  "vlm_calls": s["vlm_calls"], "vlm_errors": s["vlm_errors"]}
    existing_current = base.get("current") if isinstance(base.get("current"), dict) else None
    if existing_current:
        current = dict(existing_current)
    else:
        current = _current_from_record(records[-1] if records else None)
        current["description"] = _sticky_description(records)
    existing_position = base.get("position") if isinstance(base.get("position"), dict) else None
    if existing_position:
        position = dict(existing_position)
    else:
        last_raw = raw_records[-1] if raw_records else None
        last = records[-1] if records else None
        tab = last_raw.get("tab_visible") if isinstance(last_raw, dict) else None
        position = {
            "asset_t": _finite(last_raw.get("t")) if isinstance(last_raw, dict) else None,
            "dur": _finite(last_raw.get("dur")) if isinstance(last_raw, dict) else None,
            "content_t": _finite(last.get("t")) if isinstance(last, dict) else None,
            "paused": None,
            "ended": None,
            "tab_visible": tab if isinstance(tab, bool) else None,
        }
    elapsed = _finite(base.get("elapsed_s"))
    return {
        "schema": 1,
        "slug": slug,
        "service": base.get("service") or service_key,
        "asset_id": asset_id,
        "phase": "done",
        "mode": base.get("mode"),
        "started_at": base.get("started_at") or now,
        "updated_at": now,
        "elapsed_s": elapsed if elapsed is not None else 0.0,
        "position": position,
        "counts": counts,
        "current": current,
        "found": _found_from_intervals(intervals, records),
        "flagged": _flagged_from_intervals(intervals, review, records),
        "error": None,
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
    ap.add_argument("--scan-state", default=None,
                    help="scan-state JSON path: on completion write the "
                         "final state (phase done, content-time found "
                         "intervals with tags), preserving started_at / "
                         "counts / current from the existing file when "
                         "present")
    ap.add_argument("--refine-windows-out", default=None,
                    help="also write the automatic-refinement window plan "
                         "(JSON list for refine_window.py --windows-file) "
                         "to this path")
    ap.add_argument("--refine-include", choices=("both", "confirmed", "review"),
                    default="both",
                    help="which spans --refine-windows-out plans over "
                         "(default: both confirmed + review)")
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
    if args.refine_windows_out:
        # Fail closed: a refine plan without pres_t anchors would be
        # content time labeled as presentation time (the exact
        # wrong-scene bug conversion exists to prevent). Refuse to
        # write it when the chosen plan actually has spans; an empty
        # plan (nothing to refine) is legitimate.
        if args.refine_include == "review":
            plan_spans = asset_out.get("review") or []
        elif args.refine_include == "confirmed":
            plan_spans = asset_out.get("intervals") or []
        else:
            plan_spans = (asset_out.get("intervals") or []) \
                + (asset_out.get("review") or [])
        if plan_spans and not _pres_anchors(shifted):
            print("error: no usable pres_t anchors in frames; "
                  "refusing to write a content-time refine plan "
                  "labeled as presentation time", file=sys.stderr)
            return 2
        if args.refine_include == "review":
            plan_asset = {"intervals": [],
                          "review": asset_out.get("review") or []}
            refine_windows = build_refine_windows(
                plan_asset, pres_records=shifted)
        elif args.refine_include == "confirmed":
            refine_windows = build_refine_windows(
                asset_out, include_review=False, pres_records=shifted)
        else:
            refine_windows = build_refine_windows(
                asset_out, pres_records=shifted)
        write_json(refine_windows, args.refine_windows_out)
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
    if args.scan_state:
        existing = {}
        state_path = Path(args.scan_state)
        if state_path.exists():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, json.JSONDecodeError):
                existing = {}
        final_state = build_final_scan_state(
            existing, slug=args.slug, service=args.service,
            asset_id=asset_id, intervals=asset_out["intervals"],
            records=shifted, raw_records=records,
            review=asset_out["review"])
        write_scan_state(state_path, final_state)
    s = summarize(records)
    print(f"[scan-report] samples={s['samples']} vlm={s['vlm_calls']} "
          f"errors={s['vlm_errors']} rejected={s['verifier_rejected_suspects']} "
          f"intervals={len(asset_out['intervals'])} review={len(asset_out['review'])} "
          f"-> {out}/{args.slug}-report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
