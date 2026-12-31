#!/usr/bin/env python3
"""Turn refine_window.py frames into presentation-aligned refined spans.

Refine sampling records chunk-local ``t`` plus a presentation-clock
estimate ``pres_t``. Alignment prefers ``pres_t`` whenever a record
carries a finite one (``t := pres_t``), which survives >25s ``t``
drops (chunk boundaries/ad gaps) inside a window; otherwise it
anchors on the window's first sampled record: ``pres(t) ~=
trigger_pres + (t - t_first)`` in-chunk (same alignment
refine_window.py logs per window). A >25s ``t`` drop with no
``pres_t`` invalidates trigger-relative alignment, so records from
the drop onward are skipped until a ``pres_t`` record resumes
alignment (flagged truncated in the report when any were skipped).

Reads runs/<slug>-refine-<name>.frames.jsonl per window named in the
refine log's ``trigger_pres`` lines, aligns every window onto the
presentation clock, runs rules.build_intervals over all aligned
records, and writes a markdown report of per-window counts plus the
refined confirmed/review spans.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rules import build_intervals, load_jsonl  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUNS = ROOT / "filtering" / "scanner" / "runs"

# Spec pattern ^(\S+): trigger_pres=... plus an optional "[HH:MM:SS] "
# log() timestamp prefix, which is how refine_window.py actually emits
# trigger lines into the refine log.
TRIGGER_RE = re.compile(
    r"^(?:\[\S+\]\s+)?(\S+): trigger_pres=([\d.]+) sampling", re.M)
DROP_THRESHOLD_S = 25.0


def _finite_t(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def align_window_records(records, trigger_pres):
    """Align one window's chunk-local records onto presentation time.

    Returns ``(aligned_records, truncated)``: copies (other keys
    preserved, ``pres_t`` stripped) whose ``t`` is:

    * the record's finite ``pres_t`` when it carries one -- this
      never triggers truncation and resumes alignment after a chunk
      drop, even mid-window;
    * else ``round(trigger_pres + (t - first_t), 3)`` (the original
      trigger-relative anchoring) when there has been no >25s ``t``
      drop since the last record (or this is the first record).

    Records with a missing/non-finite ``t`` (or non-dict records) are
    skipped. A >25s ``t`` drop (chunk boundary/ad gap) without a
    finite ``pres_t`` skips that record and every following record
    without one -- trigger-relative arithmetic is invalid across the
    boundary -- but a later finite-``pres_t`` record resumes
    alignment. ``truncated`` is True when any record was skipped
    that way."""
    trigger = _finite_t(trigger_pres)
    if trigger is None:
        return [], False
    valid = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        t = _finite_t(record.get("t"))
        if t is None:
            continue
        valid.append((t, record))
    if not valid:
        return [], False
    first_t = valid[0][0]
    aligned = []
    truncated = False
    used_pres_t = False
    dropped_pending = False
    prev_t = None
    for t, record in valid:
        pres_t = _finite_t(record.get("pres_t"))
        drop = prev_t is not None and prev_t - t > DROP_THRESHOLD_S
        if pres_t is not None:
            # Presentation estimate is authoritative across chunk
            # drops: keep the record, clear the dropped-pending state
            # (subsequent pres_t records continue aligned).
            out = dict(record)
            out.pop("pres_t", None)  # alignment replaces it on the copy
            out["t"] = pres_t
            aligned.append(out)
            used_pres_t = True
            dropped_pending = False
        elif drop or dropped_pending:
            truncated = True
            dropped_pending = True
            prev_t = t
            continue
        else:
            out = dict(record)
            out.pop("pres_t", None)  # alignment replaces it on the copy
            out["t"] = round(trigger + (t - first_t), 3)
            aligned.append(out)
        prev_t = t
    return aligned, truncated


def _asset_id_for(slug, runs_dir):
    path = Path(runs_dir) / f"{slug}.asset.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return slug
    asset_id = data.get("asset_id") if isinstance(data, dict) else None
    return str(asset_id) if asset_id else slug


def summarize(slug, runs_dir, log_text) -> dict:
    """Parse trigger lines from ``log_text``, align each window's
    frames file, and run the rules layer over all aligned records.

    Missing frames files still list their window (``missing: True``
    plus ``error``). Returns {"windows": [...], "intervals": [...],
    "review": [...]}."""
    runs = Path(runs_dir)
    windows = []
    seen = set()
    all_aligned = []
    for match in TRIGGER_RE.finditer(log_text or ""):
        name = match.group(1)
        if name in seen:
            continue
        seen.add(name)
        try:
            trigger_pres = float(match.group(2))
        except ValueError:
            continue
        frames_path = runs / f"{slug}-refine-{name}.frames.jsonl"
        entry = {"name": name, "trigger_pres": trigger_pres,
                 "records": [], "truncated": False}
        if not frames_path.exists():
            entry["missing"] = True
            entry["error"] = f"missing frames file: {frames_path}"
            windows.append(entry)
            continue
        records, errors = load_jsonl(frames_path)
        # load_jsonl's contract: callers report skipped lines to
        # stderr and continue -- never drop malformed records
        # silently, or a partial window looks valid while missing
        # detections.
        for err in errors:
            print(f"warning: skipped invalid line: {err}", file=sys.stderr)
        aligned, truncated = align_window_records(records, trigger_pres)
        entry["records"] = aligned
        entry["truncated"] = truncated
        windows.append(entry)
        all_aligned.extend(aligned)
    asset_id = _asset_id_for(slug, runs)
    asset_out = build_intervals(all_aligned, asset_id)
    return {
        "windows": windows,
        "intervals": asset_out.get("intervals") or [],
        "review": asset_out.get("review") or [],
    }


def _span_line(span, *, review=False):
    start = span.get("start")
    end = span.get("end")
    label = span.get("reason") if review else span.get("category")
    tags = ", ".join(span.get("tags") or [])
    parts = [f"- {start:.1f}-{end:.1f}s" if isinstance(start, (int, float))
             and isinstance(end, (int, float)) else "- ?"]
    if label:
        parts.append(str(label))
    if tags:
        parts.append(f"tags: {tags}")
    return " · ".join(parts)


def build_markdown(slug, result, asset_id=None) -> str:
    lines = [
        f"# Refine report — {slug}",
        "",
    ]
    if asset_id:
        lines.append(f"Asset: `{asset_id}`")
        lines.append("")
    lines += ["## Windows", ""]
    windows = result.get("windows") or []
    if not windows:
        lines.append("No refine windows found (no trigger lines in the refine log).")
        lines.append("")
    for w in windows:
        notes = []
        if w.get("truncated"):
            notes.append("TRUNCATED (>25s t-drop inside window)")
        if w.get("missing"):
            notes.append(f"MISSING ({w.get('error') or 'frames file missing'})")
        suffix = " — " + "; ".join(notes) if notes else ""
        lines.append(
            f"- {w.get('name')}: trigger_pres={w.get('trigger_pres')} "
            f"records={len(w.get('records') or [])}{suffix}")
    lines += ["", "## Refined intervals (confirmed)", ""]
    intervals = result.get("intervals") or []
    if intervals:
        lines.extend(_span_line(s) for s in intervals)
    else:
        lines.append("- none")
    lines += ["", "## Refined review windows", ""]
    review = result.get("review") or []
    if review:
        lines.extend(_span_line(s, review=True) for s in review)
    else:
        lines.append("- none")
    lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--slug", required=True)
    ap.add_argument("--runs-dir", default=str(DEFAULT_RUNS),
                    help="directory holding <slug>-refine-*.frames.jsonl "
                         "(default: filtering/scanner/runs from repo root)")
    ap.add_argument("--log", default=None,
                    help="refine_window.py log (default: "
                         "<runs-dir>/<slug>-refine.log)")
    ap.add_argument("--out", default=None,
                    help="markdown report path (default: "
                         "<runs-dir>/<slug>-refine-report.md)")
    ap.add_argument("--json-out", default=None,
                    help="also write the summarize() dict (windows/"
                         "intervals/review, exactly as returned) as JSON "
                         "to this path")
    args = ap.parse_args(argv)

    runs = Path(args.runs_dir)
    log_path = Path(args.log) if args.log else runs / f"{args.slug}-refine.log"
    out_path = Path(args.out) if args.out else runs / f"{args.slug}-refine-report.md"
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""
    result = summarize(args.slug, runs, log_text)
    if not result["windows"]:
        # Existing frame files without trigger lines cannot be
        # aligned (no trigger_pres to anchor on), so an empty window
        # list is always an error -- never an empty "success" report.
        print(f"error: no refine trigger lines in {log_path} and no "
              f"aligned {args.slug}-refine-*.frames.jsonl windows in {runs}",
              file=sys.stderr)
        return 2
    asset_id = _asset_id_for(args.slug, runs)
    if out_path.parent and str(out_path.parent) not in ("", "."):
        out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(build_markdown(args.slug, result, asset_id),
                        encoding="utf-8")
    if args.json_out:
        json_path = Path(args.json_out)
        if json_path.parent and str(json_path.parent) not in ("", "."):
            json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(result, indent=2) + "\n",
                             encoding="utf-8")
    print(f"[summarize-refine] windows={len(result['windows'])} "
          f"records={sum(len(w['records']) for w in result['windows'])} "
          f"intervals={len(result['intervals'])} review={len(result['review'])} "
          f"-> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
