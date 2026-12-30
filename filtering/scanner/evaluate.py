"""Interval-overlap evaluation for the POC pipeline (stdlib only).

Given predicted intervals and ground-truth intervals (each
``{"start", "end"[, "category"]}``, content-time seconds), compute
second-level TP/FP/FN seconds via a sweep over sorted breakpoints,
precision/recall/F1, event-level hit rate (fraction of GT intervals
overlapped by any prediction), and per-category FP/FN seconds.

Attribution rules for per-category seconds: attribution is per *tag*.
Each interval's tags are exploded (``tags`` list when present and
non-empty, else the singular ``category``/``label``, else
``["unknown"]``) and a segment's width is credited in full to *every*
tag of the attributing interval: FN segments take the GT interval's
tags, FP segments the predicted interval's tags, TP segments the GT
interval's tags. If several intervals are active on one segment the
first by (start, category) wins as the attributing interval. With
single-tag intervals per-category seconds sum to the totals; with
multi-tag intervals they intentionally sum to more (each tag is
measured against the full segment width).

CLI: ``python3 evaluate.py ground_truth.json predicted.json`` prints JSON.
Input files may be a bare interval list, ``{"intervals": [...]}`` (the
``rules.py`` output shape), or an asset-keyed dict of interval lists
(the ``intervals.js`` shape as JSON); all are flattened to one list.

Both-empty edge case: precision/recall/F1/event hit rate are defined as
1.0 (nothing to miss, nothing wrongly flagged). Pred-empty/GT-nonempty
and GT-empty/pred-nonempty both score 0.0.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional, Union

__all__ = [
    "evaluate",
    "evaluate_intervals",
    "compute_metrics",
    "load_intervals",
    "load_intervals_file",
    "main",
]

_EPS = 1e-9


def _extract_list(data: Any) -> list:
    if data is None:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("intervals"), list):
            return data["intervals"]
        if "start" in data and "end" in data:
            return [data]
        flat: list = []
        for value in data.values():
            if isinstance(value, list):
                flat.extend(v for v in value if isinstance(v, dict))
        return flat
    return []


def _normalize(data: Any) -> list:
    out = []
    for item in _extract_list(data):
        if not isinstance(item, dict):
            continue
        start, end = item.get("start"), item.get("end")
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            continue
        start = max(0.0, float(start))
        end = max(0.0, float(end))
        if end <= start:
            continue
        # Per-tag attribution keys: explicit non-empty string tags win,
        # else the singular category/label, else "unknown".
        raw_tags = item.get("tags")
        tags = ([str(t) for t in raw_tags if isinstance(t, str) and t]
                if isinstance(raw_tags, list) else [])
        category = item.get("category") or item.get("label")
        if not tags:
            tags = [str(category)] if category else ["unknown"]
        singular = str(category) if category else tags[0]
        out.append({"start": start, "end": end, "category": singular,
                    "tags": tags})
    out.sort(key=lambda iv: (iv["start"], iv["category"], iv["end"]))
    return out


def load_intervals(data: Any) -> list:
    """Normalize any supported interval container (see module docstring)."""
    return _normalize(data)


def load_intervals_file(path: Union[str, Path]) -> list:
    with open(path, "r", encoding="utf-8") as fh:
        return _normalize(json.load(fh))


def evaluate(predicted=None, ground_truth=None, **kwargs) -> dict:
    """Evaluate predicted intervals against ground truth.

    Primary signature: ``evaluate(predicted, ground_truth)``.
    Aliases ``gt``/``truth``/``y_true`` and ``pred``/``predictions``/``y_pred``
    are accepted as keywords.
    """
    if ground_truth is None:
        for key in ("gt", "truth", "y_true", "groundtruth"):
            if key in kwargs:
                ground_truth = kwargs.pop(key)
                break
    if predicted is None:
        for key in ("pred", "predictions", "y_pred"):
            if key in kwargs:
                predicted = kwargs.pop(key)
                break
    if kwargs:
        raise TypeError(f"unexpected keyword arguments: {sorted(kwargs)}")

    pred = _normalize(predicted)
    gt = _normalize(ground_truth)

    points = sorted(
        {0.0}
        | {iv["start"] for iv in pred + gt}
        | {iv["end"] for iv in pred + gt}
    )
    tp = fp = fn = 0.0
    per_cat: dict = {}

    def bucket(cat: str) -> dict:
        return per_cat.setdefault(
            cat,
            {"tp": 0.0, "fp": 0.0, "fn": 0.0},
        )

    for iv in gt:
        for tag in iv["tags"]:
            bucket(tag)
    for iv in pred:
        for tag in iv["tags"]:
            bucket(tag)

    for a, b in zip(points, points[1:]):
        width = b - a
        if width <= _EPS:
            continue
        mid = (a + b) / 2.0
        active_gt = [iv for iv in gt if iv["start"] <= mid < iv["end"]]
        active_pred = [iv for iv in pred if iv["start"] <= mid < iv["end"]]
        if active_gt and active_pred:
            tp += width
            for tag in active_gt[0]["tags"]:
                bucket(tag)["tp"] += width
        elif active_pred:
            fp += width
            for tag in active_pred[0]["tags"]:
                bucket(tag)["fp"] += width
        elif active_gt:
            fn += width
            for tag in active_gt[0]["tags"]:
                bucket(tag)["fn"] += width

    if tp + fp > 0:
        precision = tp / (tp + fp)
    else:
        precision = 1.0 if fn == 0 else 0.0
    if tp + fn > 0:
        recall = tp / (tp + fn)
    else:
        recall = 1.0 if fp == 0 else 0.0
    if tp + fp == 0 and tp + fn == 0:
        precision = recall = 1.0
    if precision + recall > 0:
        f1 = 2 * precision * recall / (precision + recall)
    else:
        f1 = 0.0

    hits = 0
    for g in gt:
        if any(min(g["end"], p["end"]) - max(g["start"], p["start"]) > _EPS for p in pred):
            hits += 1
    total_events = len(gt)
    if total_events:
        event_hit_rate = hits / total_events
    else:
        event_hit_rate = 1.0

    per_category = {}
    for cat in sorted(per_cat):
        v = per_cat[cat]
        per_category[cat] = {
            "tp": round(v["tp"], 6),
            "fp": round(v["fp"], 6),
            "fn": round(v["fn"], 6),
            "tp_seconds": round(v["tp"], 6),
            "fp_seconds": round(v["fp"], 6),
            "fn_seconds": round(v["fn"], 6),
        }

    tp_s, fp_s, fn_s = round(tp, 6), round(fp, 6), round(fn, 6)
    return {
        "tp_seconds": tp_s,
        "fp_seconds": fp_s,
        "fn_seconds": fn_s,
        "tp": tp_s,
        "fp": fp_s,
        "fn": fn_s,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "event_hits": hits,
        "event_total": total_events,
        "event_hit_rate": event_hit_rate,
        "per_category": per_category,
        "per_category_fp_seconds": {c: v["fp_seconds"] for c, v in per_category.items()},
        "per_category_fn_seconds": {c: v["fn_seconds"] for c, v in per_category.items()},
    }


# Aliases with the same (predicted, ground_truth) order.
evaluate_intervals = evaluate
compute_metrics = evaluate


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Interval-overlap evaluation (prints JSON)."
    )
    parser.add_argument("ground_truth", help="Ground-truth intervals JSON file")
    parser.add_argument("predicted", help="Predicted intervals JSON file")
    args = parser.parse_args(argv)
    try:
        gt = load_intervals_file(args.ground_truth)
        pred = load_intervals_file(args.predicted)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = evaluate(pred, gt)
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
