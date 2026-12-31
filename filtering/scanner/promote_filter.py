#!/usr/bin/env python3
"""Eyes-free promotion: localize-confirmed spans corroborated by refine.

A span is promoted only when BOTH passes agree on it:

* the localize pass CONFIRMED it (``asset["intervals"]``), and
* the refine pass corroborates it -- a refine confirmed span matches,
  or (only when no refine confirmed span matches) a refine near-bar
  review span matches.

A match needs a shared tag and a clock gap of at most 40s between the
spans (``not (R.end < L.start - 40 or R.start > L.end + 40)``).
Promoted bounds come from the matched refine span(s) widened by 2s on
each side; promoted segments whose gap is at most 10s are merged.
Localize-only spans are reported as excluded (unreproduced by refine)
and refine-only confirmed spans are reported as candidates -- neither
is promoted.

Category mapping mirrors scan_report.py's syft segment builder, which
delegates to ``filterfile.asset_to_filter`` (``SCANNER_CATEGORY_MAP``
in filtering/filter-file/filterfile.py: nudity/sexual_activity/
kissing/immodesty -> sex, violence/gore -> violence, substance_use ->
substance, frightening_disturbing -> intense, medical_body_process/
vulgar_gesture -> other). For a union of tags the precedence here is
sex > violence > language > substance > intense > other (no scanner
tag maps to language; that bucket only covers alias tags).

Writes ``<slug>.promoted.syft.json`` (template metadata preserved,
segments replaced) and ``<slug>-promotion-report.md`` in the runs dir.
With --apply, also pushes the promoted filter into the live guest
extension storage and the broadcast library registry (via
filtering/windows-vm/update_intervals.py), taking effect immediately.
The last stdout line is always a single-line JSON summary.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUNS = ROOT / "filtering" / "scanner" / "runs"
_FILTERING_DIR = Path(__file__).resolve().parent.parent
WINDOWS_VM_DIR = _FILTERING_DIR / "windows-vm"
FILTER_FILE_DIR = _FILTERING_DIR / "filter-file"

MATCH_TOLERANCE_S = 40.0
REFINE_PAD_S = 2.0
MERGE_GAP_S = 10.0

# Scanner category names in canonical order (mirrors rules.KNOWN_CATEGORIES
# / filterfile.SCANNER_TAGS).
SCANNER_TAGS = (
    "nudity", "sexual_activity", "kissing", "immodesty", "violence",
    "gore", "substance_use", "medical_body_process", "vulgar_gesture",
    "frightening_disturbing",
)
_SCANNER_TAG_SET = frozenset(SCANNER_TAGS)

# CMN-collapsed category per bucket, in precedence order. Per-tag mapping
# mirrors filterfile.SCANNER_CATEGORY_MAP (see module docstring); the
# extra entries are its alias keys (sex/substance/drugs/intense/other/
# language/profanity).
_CATEGORY_BUCKETS = (
    ("sex", frozenset(
        ("sexual_activity", "kissing", "nudity", "immodesty", "sex"))),
    ("violence", frozenset(("violence", "gore"))),
    ("language", frozenset(("language", "profanity"))),
    ("substance", frozenset(("substance_use", "substance", "drugs"))),
    ("intense", frozenset(("frightening_disturbing", "intense"))),
    ("other", frozenset(("medical_body_process", "vulgar_gesture", "other"))),
)


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _effective_tags(span):
    """String tags of a span, de-duplicated in first-seen order.

    Falls back to ``[category]`` when the span carries no tags but its
    category is a scanner category name (mirrors
    filterfile.asset_to_filter)."""
    tags = []
    raw = span.get("tags") if isinstance(span, dict) else None
    if isinstance(raw, list):
        for tag in raw:
            if isinstance(tag, str) and tag and tag not in tags:
                tags.append(tag)
    if not tags and isinstance(span, dict):
        category = span.get("category")
        if isinstance(category, str) and category in _SCANNER_TAG_SET:
            tags = [category]
    return tags


def _cmn_category(tags, fallback=None):
    """CMN category for a tag union (precedence: see _CATEGORY_BUCKETS)."""
    tagset = {t for t in (tags or []) if isinstance(t, str) and t}
    if isinstance(fallback, str) and fallback:
        tagset.add(fallback)
    for category, bucket in _CATEGORY_BUCKETS:
        if tagset & bucket:
            return category
    return "other"


def _normalize_span(span, tier=None, idx=None):
    """Internal span {start,end,category,tags[,reason][,tier]} or None
    for non-dict / non-finite / inverted spans."""
    if not isinstance(span, dict):
        return None
    start = _finite(span.get("start"))
    end = _finite(span.get("end"))
    if start is None or end is None or end < start:
        return None
    category = span.get("category")
    out = {
        "start": start,
        "end": end,
        "category": category if isinstance(category, str) else None,
        "tags": _effective_tags(span),
    }
    reason = span.get("reason")
    if isinstance(reason, str) and reason:
        out["reason"] = reason
    if tier is not None:
        out["tier"] = tier
    if idx is not None:
        out["_idx"] = idx
    return out


def _span_summary(span, *, include_tier=False):
    """Report-facing span dict: {start,end,category,tags} (+reason/tier
    when present/requested), times rounded to 3dp."""
    out = {
        "start": round(float(span["start"]), 3),
        "end": round(float(span["end"]), 3),
        "category": span.get("category"),
        "tags": list(span.get("tags") or []),
    }
    if span.get("reason"):
        out["reason"] = span["reason"]
    if include_tier and span.get("tier"):
        out["tier"] = span["tier"]
    return out


def _collect_localize_spans(asset):
    if not isinstance(asset, dict):
        return []
    raw = asset.get("intervals")
    if not isinstance(raw, list):
        return []
    spans = []
    for item in raw:
        span = _normalize_span(item, idx=len(spans))
        if span is not None:
            spans.append(span)
    spans.sort(key=lambda s: (s["start"], s["end"]))
    return spans


def _collect_refine_spans(refine_reports):
    """Union over reports of confirmed (intervals) + review spans,
    de-duplicated on (tier, start, end, category, tags)."""
    spans = []
    seen = set()
    for report in refine_reports or []:
        if not isinstance(report, dict):
            continue
        for tier, key in (("confirmed", "intervals"), ("review", "review")):
            raw_list = report.get(key)
            if not isinstance(raw_list, list):
                continue
            for item in raw_list:
                span = _normalize_span(item, tier=tier, idx=len(spans))
                if span is None:
                    continue
                dedupe_key = (tier, round(span["start"], 3),
                              round(span["end"], 3), span["category"],
                              tuple(span["tags"]))
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                spans.append(span)
    return spans


def _spans_match(localize_span, refine_span, tolerance_s=MATCH_TOLERANCE_S):
    """Shared tag and clock gap <= tolerance (spec formula, inclusive)."""
    if not ({t for t in localize_span.get("tags") or []}
            & {t for t in refine_span.get("tags") or []}):
        return False
    return not (refine_span["end"] < localize_span["start"] - tolerance_s
                or refine_span["start"] > localize_span["end"] + tolerance_s)


def _note_for_refine(span):
    """Primary tag: the span's category when it is a scanner category
    name, else its first tag, else ""."""
    category = span.get("category")
    if isinstance(category, str) and category in _SCANNER_TAG_SET:
        return category
    tags = span.get("tags") or []
    if tags:
        return tags[0]
    return category if isinstance(category, str) else ""


def _union_tags(tag_lists):
    """Tag union preserving first-seen order (rules spans already carry
    canonical order, so real inputs keep it)."""
    out = []
    for tags in tag_lists:
        for tag in tags or []:
            if isinstance(tag, str) and tag and tag not in out:
                out.append(tag)
    return out


def _compute_promotion(asset, refine_reports):
    """Core matching. Returns (merged, excluded, candidates) where each
    merged entry is {"segment": {...clean segment...},
    "localize": [internal spans], "refine": [internal spans]}."""
    localize_spans = _collect_localize_spans(asset)
    refine_spans = _collect_refine_spans(refine_reports)
    confirmed = [s for s in refine_spans if s["tier"] == "confirmed"]
    review = [s for s in refine_spans if s["tier"] == "review"]

    candidates = []          # per-refine-span candidates (pre-merge)
    by_refine_idx = {}
    partner_refine_idx = set()
    excluded = []

    for local in localize_spans:
        confirmed_matches = [r for r in confirmed
                             if _spans_match(local, r)]
        if confirmed_matches:
            selected = confirmed_matches
        else:
            selected = [r for r in review if _spans_match(local, r)]
        if not selected:
            excluded.append(_span_summary(local))
            continue
        selected.sort(key=lambda s: (s["start"], s["end"], s["_idx"]))
        for refine_span in selected:
            partner_refine_idx.add(refine_span["_idx"])
            existing = by_refine_idx.get(refine_span["_idx"])
            if existing is not None:
                if local["_idx"] not in existing["_localize_idx"]:
                    existing["_localize_idx"].add(local["_idx"])
                    existing["localize"].append(local)
                continue
            segment = {
                "start": round(max(0.0, refine_span["start"] - REFINE_PAD_S), 3),
                "end": round(max(0.0, refine_span["end"] + REFINE_PAD_S), 3),
                "category": _cmn_category(refine_span["tags"],
                                          refine_span["category"]),
                "level": 2,
                "action": "blank",
                "note": _note_for_refine(refine_span),
                "source": "syft-promotion",
                "tags": list(refine_span["tags"]),
            }
            candidate = {
                "segment": segment,
                "localize": [local],
                "refine": [refine_span],
                "_localize_idx": {local["_idx"]},
                "_refine_idx": {refine_span["_idx"]},
            }
            candidates.append(candidate)
            by_refine_idx[refine_span["_idx"]] = candidate

    # Merge candidates whose (padded) gap is <= MERGE_GAP_S.
    candidates.sort(key=lambda c: (c["segment"]["start"],
                                   c["segment"]["end"]))
    merged = []
    for candidate in candidates:
        segment = candidate["segment"]
        if merged and segment["start"] - merged[-1]["segment"]["end"] <= MERGE_GAP_S:
            current = merged[-1]
            current["segment"]["start"] = min(current["segment"]["start"],
                                              segment["start"])
            current["segment"]["end"] = max(current["segment"]["end"],
                                            segment["end"])
            current["segment"]["tags"] = _union_tags(
                [current["segment"]["tags"], segment["tags"]])
            for local in candidate["localize"]:
                if local["_idx"] not in current["_localize_idx"]:
                    current["_localize_idx"].add(local["_idx"])
                    current["localize"].append(local)
            for refine_span in candidate["refine"]:
                if refine_span["_idx"] not in current["_refine_idx"]:
                    current["_refine_idx"].add(refine_span["_idx"])
                    current["refine"].append(refine_span)
        else:
            merged.append(candidate)

    for entry in merged:
        seg = entry["segment"]
        tags = _union_tags([seg["tags"]])
        entry["segment"] = {
            "start": round(max(0.0, float(seg["start"])), 3),
            "end": round(max(0.0, float(seg["end"])), 3),
            "category": _cmn_category(tags, seg.get("note") or None),
            "level": 2,
            "action": "blank",
            "note": seg.get("note") or "",
            "source": "syft-promotion",
            "tags": tags,
        }
        entry["localize"].sort(key=lambda s: (s["start"], s["end"], s["_idx"]))
        entry["refine"].sort(key=lambda s: (s["start"], s["end"], s["_idx"]))
        entry.pop("_localize_idx", None)
        entry.pop("_refine_idx", None)

    candidates_refine_only = [
        _span_summary(span)
        for span in sorted(confirmed,
                           key=lambda s: (s["start"], s["end"], s["_idx"]))
        if span["_idx"] not in partner_refine_idx
    ]
    return merged, excluded, candidates_refine_only


def build_promoted_filter(asset: dict, refine_reports: list[dict],
                          template: dict) -> tuple[dict, dict]:
    """(promoted_flt, report) for an asset/template/refine-reports set.

    The promoted filter is a shallow copy of ``template`` with
    ``segments`` replaced by the promoted segments (all other template
    fields -- format/version/title/season/episode/year/identifiers/
    offsets/anchors -- preserved exactly). The report is
    {"promoted": [segment dicts plus "localize"/"refine" span details],
    "excluded_unreproduced": [...], "candidates_refine_only": [...]}.
    Pure: inputs are not mutated."""
    merged, excluded, candidates = _compute_promotion(asset, refine_reports)
    segments = []
    promoted = []
    for entry in merged:
        seg = entry["segment"]
        segments.append({**seg, "tags": list(seg["tags"])})
        promoted_entry = {**seg, "tags": list(seg["tags"])}
        promoted_entry["localize"] = [_span_summary(s)
                                      for s in entry["localize"]]
        promoted_entry["refine"] = [_span_summary(s, include_tier=True)
                                    for s in entry["refine"]]
        promoted.append(promoted_entry)
    promoted_flt = dict(template) if isinstance(template, dict) else {}
    promoted_flt["segments"] = segments
    report = {
        "promoted": promoted,
        "excluded_unreproduced": excluded,
        "candidates_refine_only": candidates,
    }
    return promoted_flt, report


def _fmt_span(span):
    parts = []
    start, end = span.get("start"), span.get("end")
    if isinstance(start, (int, float)) and isinstance(end, (int, float)):
        parts.append(f"{start:g}-{end:g}s")
    else:
        parts.append("?")
    if span.get("category"):
        parts.append(str(span["category"]))
    tags = span.get("tags") or []
    if tags:
        parts.append("tags: " + ", ".join(str(t) for t in tags))
    if span.get("tier"):
        parts.append(f"tier: {span['tier']}")
    if span.get("reason"):
        parts.append(f"reason: {span['reason']}")
    return " · ".join(parts)


def build_promotion_markdown(slug, report) -> str:
    promoted = report.get("promoted") or []
    excluded = report.get("excluded_unreproduced") or []
    candidates = report.get("candidates_refine_only") or []
    lines = [
        f"# Promotion report — {slug} (eyes-free)",
        "",
        f"Promoted: {len(promoted)} · excluded unreproduced: "
        f"{len(excluded)} · refine-only candidates: {len(candidates)}",
        "",
        "## Promoted",
        "",
    ]
    if promoted:
        for seg in promoted:
            lines.append("- " + _fmt_span(seg)
                         + f" · action: {seg.get('action')} "
                           f"(level {seg.get('level')}, "
                           f"source: {seg.get('source')})")
            for local in seg.get("localize") or []:
                lines.append(f"  - localize (confirmed): {_fmt_span(local)}")
            for refine_span in seg.get("refine") or []:
                lines.append(f"  - refine ({refine_span.get('tier')}): "
                             f"{_fmt_span(refine_span)}")
    else:
        lines.append("- none")
    lines += ["", "## Excluded unreproduced (localize confirmed, no "
                  "refine corroboration)", ""]
    if excluded:
        lines.extend("- " + _fmt_span(s) for s in excluded)
    else:
        lines.append("- none")
    lines += ["", "## Candidates refine-only (confirmed, not promoted)", ""]
    if candidates:
        lines.extend("- " + _fmt_span(s) for s in candidates)
    else:
        lines.append("- none")
    lines.append("")
    return "\n".join(lines)


# -- push (--apply) -----------------------------------------------------------

def _import_module(name, directory):
    """Module ``name`` (respecting an already-injected sys.modules entry,
    e.g. a test fake), importing from ``directory`` when needed."""
    module = sys.modules.get(name)
    if module is not None:
        return module
    directory_str = str(directory)
    if directory_str not in sys.path:
        sys.path.insert(0, directory_str)
    return importlib.import_module(name)


def _push_promoted(flt) -> tuple[bool, bool]:
    """Push ``flt`` to the live guest extension storage + library
    registry via windows-vm/update_intervals.py. Returns
    (pushed, registry); never raises."""
    try:
        update_intervals = _import_module("update_intervals", WINDOWS_VM_DIR)
        filterfile = _import_module("filterfile", FILTER_FILE_DIR)
        intervals = filterfile.intervals_by_asset(flt)
        if not intervals:
            # No playback identifiers: intervals_by_asset is {} and
            # amain would happily store that empty map, silently
            # clearing every other guest override while reporting
            # success. Refuse instead. (An identifiers-bearing filter
            # with zero segments yields {asset: []} -- non-empty, and
            # pushed as the intentional "checked, no cuts" override.)
            print("[promote] push refused: filter has no playback "
                  "identifiers (intervals_by_asset is empty); refusing "
                  "to overwrite guest overrides with an empty map",
                  file=sys.stderr, flush=True)
            return False, False
        # amain logs to stdout; keep stdout for the JSON summary line.
        with contextlib.redirect_stdout(sys.stderr):
            result = asyncio.run(update_intervals.amain(intervals, False))
    except Exception as exc:
        print(f"[promote] push failed: {exc!r}", file=sys.stderr, flush=True)
        return False, False
    if result != 0:
        print(f"[promote] push failed: update_intervals.amain returned "
              f"{result!r}", file=sys.stderr, flush=True)
        return False, False
    try:
        registry = update_intervals.update_library_registry(flt)
    except Exception as exc:
        print(f"[promote] library registry update failed: {exc!r}",
              file=sys.stderr, flush=True)
        return True, False
    return True, bool(registry)


# -- CLI ----------------------------------------------------------------------

def _load_json_dict(path, label):
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"missing {label} file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid {label} JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} JSON in {path} is not an object")
    return data


def _default_refine_paths(runs_dir, slug):
    """runs/<slug>-refine*.json sorted, excluding refine-windows
    plan files (any <slug>-refine*-windows.json, different schema)
    and any non-report JSON (warn + skip)."""
    paths = []
    for p in sorted(Path(runs_dir).glob(f"{slug}-refine*.json"),
                    key=lambda p: p.name):
        if not p.is_file() or p.name.endswith("-windows.json"):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            print(f"warning: skipping unparsable refine JSON {p}",
                  file=sys.stderr)
            continue
        if not isinstance(data, dict) \
                or ("intervals" not in data and "review" not in data):
            print(f"warning: skipping non-report refine JSON {p}",
                  file=sys.stderr)
            continue
        paths.append(p)
    return paths


def _write_json_atomic(path, payload):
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


def _write_text_atomic(path, text):
    path = Path(path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _emit_error(slug, message):
    print(f"error: {message}", file=sys.stderr, flush=True)
    print(json.dumps({"ok": False, "slug": slug, "error": message}))
    return 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--slug", required=True)
    ap.add_argument("--runs-dir", default=str(DEFAULT_RUNS),
                    help="runs directory (default: filtering/scanner/runs "
                         "from repo root, mirroring summarize_refine.py)")
    ap.add_argument("--asset", default=None,
                    help="localize asset JSON (default: "
                         "<runs-dir>/<slug>.asset.json)")
    ap.add_argument("--template", default=None,
                    help="template syft filter (default: "
                         "<runs-dir>/<slug>.syft.json)")
    ap.add_argument("--refine-json", action="append", default=None,
                    metavar="PATH",
                    help="refine report JSON (repeatable; default: glob "
                         "<slug>-refine*.json in the runs dir, excluding "
                         "<slug>-refine-windows.json)")
    ap.add_argument("--apply", action="store_true",
                    help="also push the promoted filter to the live guest "
                         "extension storage + library registry")
    args = ap.parse_args(argv)

    slug = args.slug
    runs = Path(args.runs_dir)
    try:
        asset_path = Path(args.asset) if args.asset else runs / f"{slug}.asset.json"
        template_path = (Path(args.template) if args.template
                         else runs / f"{slug}.syft.json")
        asset = _load_json_dict(asset_path, "asset")
        template = _load_json_dict(template_path, "template")
        if args.refine_json:
            refine_paths = [Path(p) for p in args.refine_json]
        else:
            refine_paths = _default_refine_paths(runs, slug)
        if not refine_paths:
            raise FileNotFoundError(
                f"no refine JSON reports found for slug {slug} in {runs} "
                f"(expected {slug}-refine.json; pass --refine-json)")
        refine_reports = [_load_json_dict(p, "refine report")
                          for p in refine_paths]
    except (OSError, ValueError) as exc:
        return _emit_error(slug, str(exc))

    promoted_flt, report = build_promoted_filter(asset, refine_reports,
                                                 template)
    promoted_path = runs / f"{slug}.promoted.syft.json"
    report_path = runs / f"{slug}-promotion-report.md"
    try:
        _write_json_atomic(promoted_path, promoted_flt)
        _write_text_atomic(report_path,
                           build_promotion_markdown(slug, report))
    except OSError as exc:
        return _emit_error(slug, str(exc))

    pushed = False
    registry = False
    segments = promoted_flt.get("segments") or []
    # Push even when promotion produced zero segments: the empty
    # per-asset list is the intentional "checked, no cuts" override
    # and must replace any stale intervals stored for this title.
    # (_push_promoted refuses the identifiers-less case whose
    # intervals_by_asset would be an empty map.)
    if args.apply:
        pushed, registry = _push_promoted(promoted_flt)
        if not pushed:
            return _emit_error(
                slug,
                "push to guest extension storage failed "
                "(see stderr above)")

    summary = {
        "ok": True,
        "slug": slug,
        "cuts": len(segments),
        "segments": [
            {"start": s.get("start"), "end": s.get("end"),
             "category": s.get("category"),
             "tags": list(s.get("tags") or [])}
            for s in segments
        ],
        "promoted_file": str(promoted_path),
        "pushed": bool(pushed),
        "registry": bool(registry),
    }
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
