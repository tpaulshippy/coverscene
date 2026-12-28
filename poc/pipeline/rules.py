"""Deterministic rule layer for the VidAngel-style Peacock filter POC.

Pure stdlib, no I/O in the core decision path (``build_intervals``).
Implements step 1 of ``POC-NEXT-STEPS.md``: suspicious-frame scores in,
content-time ``{start, end}`` intervals out, keyed by asset UUID.

Input frame records (one per sampled/keyframe point, content-time seconds)::

    {"t": float, "classifier": float | None, "verifier": float | None,
     "error": str | None}          # optional: "label"

Optionally a record may carry explicit ``classifier_error`` /
``verifier_error`` fields; a non-numeric ``verifier`` value is also treated
as a verifier error.

Decision per point (fail-to-review: errors are never silently dropped):

* ``error`` present, or ``classifier`` is None -> review
  (``classifier_error``).
* ``classifier >= auto_threshold`` -> confirmed.
* ``classifier >= suspect_threshold`` -> verifier tier:
  verifier None/error -> review (``verifier_missing``/``verifier_error``);
  ``verifier >= verifier_accept`` -> confirmed;
  ``verifier <= verifier_reject`` -> rejected;
  between -> review (``verifier_uncertain``).
* below ``suspect_threshold`` -> rejected.

Hysteresis / point expansion: a single point has zero width, so every
confirmed (or review) point expands to ``[t - point_span_s/2,
t + point_span_s/2]`` (default span 2.0s). Spans whose gap is
``<= gap_merge_s`` are then merged -- confirmed spans among themselves,
review spans among themselves, never across the two lists. Output
intervals are UNPADDED: the extension applies its own PAD in
``content.js`` (see ``poc/extension/intervals.js``). Starts are clamped
to ``>= 0`` and everything is sorted by start.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional, Union

__all__ = [
    "RulesConfig",
    "Config",
    "RuleConfig",
    "build_intervals",
    "decide_record",
    "load_jsonl",
    "write_json",
    "main",
]


@dataclass(frozen=True)
class RulesConfig:
    """Thresholds for the deterministic layer (POC starting points)."""

    suspect_threshold: float = 0.08
    auto_threshold: float = 0.60
    verifier_accept: float = 0.70
    verifier_reject: float = 0.30
    gap_merge_s: float = 5.0
    point_span_s: float = 2.0

    def __post_init__(self) -> None:
        for name in (
            "suspect_threshold",
            "auto_threshold",
            "verifier_accept",
            "verifier_reject",
        ):
            value = getattr(self, name)
            if not (0.0 <= float(value) <= 1.0):
                raise ValueError(f"{name} must be in [0, 1], got {value!r}")
        if float(self.gap_merge_s) < 0:
            raise ValueError(f"gap_merge_s must be >= 0, got {self.gap_merge_s!r}")
        if float(self.point_span_s) <= 0:
            raise ValueError(f"point_span_s must be > 0, got {self.point_span_s!r}")


# Aliases: callers/tests may reasonably use either name.
Config = RulesConfig
RuleConfig = RulesConfig


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _coerce_config(
    config: Optional[Union[RulesConfig, dict]] = None, **overrides: Any
) -> RulesConfig:
    if config is None:
        base = RulesConfig()
    elif isinstance(config, RulesConfig):
        base = config
    elif isinstance(config, dict):
        allowed = {f.name for f in dataclasses.fields(RulesConfig)}
        base = RulesConfig(**{k: v for k, v in config.items() if k in allowed})
    else:
        raise TypeError(f"config must be RulesConfig, dict, or None, got {type(config)!r}")
    if overrides:
        base = dataclasses.replace(base, **overrides)
    return base


def decide_record(record: dict, config: Optional[Union[RulesConfig, dict]] = None) -> tuple:
    """Return ``(decision, reason)`` for one record.

    ``decision`` is ``"confirmed"``, ``"rejected"``, or ``"review"``;
    ``reason`` is None unless reviewing, else one of
    ``classifier_error``, ``verifier_missing``, ``verifier_error``,
    ``verifier_uncertain``.
    """
    cfg = _coerce_config(config)
    classifier = record.get("classifier")
    verifier = record.get("verifier")
    generic_error = record.get("error")
    classifier_error = record.get("classifier_error")
    verifier_error = record.get("verifier_error")

    if verifier is not None and not _is_number(verifier):
        verifier_error = verifier_error or f"invalid verifier score: {verifier!r}"
        verifier = None

    # Classifier stage errors: never silently dropped, never auto-confirmed.
    if classifier is None or classifier_error:
        return "review", "classifier_error"
    if not _is_number(classifier):
        return "review", "classifier_error"

    if generic_error:
        # A generic error on a suspect-tier record with no usable verifier
        # score is most honestly a verifier-stage failure; anything else
        # is a classifier-stage failure. Either way: review, not dropped.
        if (
            cfg.suspect_threshold <= float(classifier) < cfg.auto_threshold
            and (verifier is None or verifier_error)
        ):
            return "review", "verifier_error"
        return "review", "classifier_error"

    if float(classifier) >= cfg.auto_threshold:
        return "confirmed", None
    if float(classifier) < cfg.suspect_threshold:
        return "rejected", None

    # Suspect tier: verifier decides.
    if verifier_error:
        return "review", "verifier_error"
    if verifier is None:
        return "review", "verifier_missing"
    verifier = float(verifier)
    if verifier >= cfg.verifier_accept:
        return "confirmed", None
    if verifier <= cfg.verifier_reject:
        return "rejected", None
    return "review", "verifier_uncertain"


def _expand(t: float, cfg: RulesConfig) -> tuple:
    half = cfg.point_span_s / 2.0
    start = max(0.0, float(t) - half)
    end = max(0.0, float(t) + half)
    if end < start:
        end = start
    return start, end


def _merge_spans(spans: list, gap_merge_s: float) -> list:
    """Sort spans by start and merge those with gap <= gap_merge_s.

    Each span is ``{"start":..., "end":...[, "reason":...]}``. When review
    spans with different reasons merge, the earliest span's reason is kept.
    """
    cleaned = []
    for span in spans:
        start = max(0.0, float(span["start"]))
        end = max(0.0, float(span["end"]))
        if end <= start:
            continue
        item = {"start": round(start, 6), "end": round(end, 6)}
        if "reason" in span:
            item["reason"] = span["reason"]
        cleaned.append(item)
    cleaned.sort(key=lambda s: (s["start"], s["end"]))
    merged: list = []
    for span in cleaned:
        if merged and span["start"] - merged[-1]["end"] <= gap_merge_s + 1e-9:
            if span["end"] > merged[-1]["end"]:
                merged[-1]["end"] = span["end"]
        else:
            merged.append(dict(span))
    return merged


def build_intervals(
    records: Iterable[dict],
    asset_id: str,
    config: Optional[Union[RulesConfig, dict]] = None,
    **overrides: Any,
) -> dict:
    """Build the rules output for one asset from frame records.

    Returns ``{"schema": 1, "asset_id": str, "intervals": [{start, end}],
    "review": [{start, end, reason}], "stats": {counts per decision}}``.
    Intervals are unpadded (the extension applies PAD), sorted, and
    clamped to ``start >= 0``. Records with a missing/invalid ``t`` cannot
    be placed on the timeline: they are counted as review
    (``classifier_error``) but emit no span.
    """
    cfg = _coerce_config(config, **overrides)
    confirmed_spans: list = []
    review_spans: list = []
    stats = {"confirmed": 0, "rejected": 0, "review": 0}

    for record in records:
        if not isinstance(record, dict):
            stats["review"] += 1
            continue
        decision, reason = decide_record(record, cfg)
        t = record.get("t")
        if not _is_number(t):
            stats["review"] += 1
            continue
        stats[decision] += 1
        if decision == "confirmed":
            start, end = _expand(float(t), cfg)
            confirmed_spans.append({"start": start, "end": end})
        elif decision == "review":
            start, end = _expand(float(t), cfg)
            review_spans.append({"start": start, "end": end, "reason": reason})

    return {
        "schema": 1,
        "asset_id": str(asset_id),
        "intervals": _merge_spans(confirmed_spans, cfg.gap_merge_s),
        "review": _merge_spans(review_spans, cfg.gap_merge_s),
        "stats": stats,
    }


def load_jsonl(path: Union[str, Path]) -> tuple:
    """Tolerantly read a JSONL frame file.

    Returns ``(records, errors)``. Blank lines are skipped silently;
    malformed JSON, non-object lines, and records with missing/invalid
    ``t`` are collected in ``errors`` (with line numbers) and skipped --
    callers report them to stderr and continue.
    """
    records: list = []
    errors: list = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                errors.append(f"{path}:{lineno}: invalid JSON: {exc}")
                continue
            if not isinstance(obj, dict):
                errors.append(f"{path}:{lineno}: not a JSON object")
                continue
            if not _is_number(obj.get("t")):
                errors.append(f"{path}:{lineno}: missing/invalid 't'")
                continue
            records.append(obj)
    return records, errors


def write_json(obj: Any, path: Union[str, Path]) -> None:
    path = Path(path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2)
        fh.write("\n")


def main(argv: Optional[list] = None) -> int:
    """Small CLI mirror of run_pipeline.py (without the JS fragment)."""
    parser = argparse.ArgumentParser(description="Deterministic rule layer (POC step 1).")
    parser.add_argument("frames", help="JSONL frame records file")
    parser.add_argument("--asset", required=True, help="asset UUID from the playback URL (Peacock/Disney+/Hulu)")
    parser.add_argument("--out", required=True, help="Output JSON asset file")
    args = parser.parse_args(argv)
    if not args.asset or not args.asset.strip():
        parser.error("--asset must be a non-empty asset UUID")
    try:
        records, errors = load_jsonl(args.frames)
    except OSError as exc:
        print(f"error: cannot read {args.frames}: {exc}", file=sys.stderr)
        return 2
    for err in errors:
        print(f"warning: skipped invalid line: {err}", file=sys.stderr)
    output = build_intervals(records, args.asset)
    write_json(output, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
