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

Multi-category VLM tier (takes precedence over the scalar tier below when
a *valid* categories dict is present): a record may carry
``categories`` (top-level) or a nested VLM result under ``vlm``::

    {"categories": {"nudity": int, "sexual_activity": int, "kissing": int,
                    "immodesty": int, "violence": int, "gore": int,
                    "substance_use": int, "medical_body_process": int,
                    "vulgar_gesture": int, "frightening_disturbing": int},
     # each 0..3, optional keys
     "vlm": {"description": str, "categories": {...} | None,
             "confidence": int 0..3 | None, "error": str | None, ...}}

The source is top-level ``categories`` when it is a dict, else
``vlm["categories"]`` when ``vlm`` is a dict. A dict counts as valid when
it has at least one known category (the ten visual categories in
``KNOWN_CATEGORIES``: ``nudity``, ``sexual_activity``, ``kissing``,
``immodesty``, ``violence``, ``gore``, ``substance_use``,
``medical_body_process``, ``vulgar_gesture``, ``frightening_disturbing``)
and every present known-category value is a
non-bool finite number in [0, 3]; unknown categories are ignored entirely.
An invalid shape simply ignores this tier and falls through to the scalar
decision (never a crash). Within the valid category tier, in order:

* VLM error present (``vlm["error"]`` or ``verifier_error``) and the
  classifier score is in the suspect tier
  ``[suspect_threshold, auto_threshold)`` ->
  review (``verifier_error``, no category).
* Confidence 0 (``vlm["confidence"]`` when ``vlm`` is a dict, else the
  top-level ``vlm_confidence`` field; a missing/None VLM confidence falls
  back to ``vlm_confidence``) -> review (``verifier_uncertain``) with the
  top category, regardless of severities: the model says it cannot tell,
  so such a frame is never auto-confirmed or auto-rejected on this tier.
* Any severity >= its bar (``category_bars``, defaults: nudity 2,
  sexual_activity 2, kissing 2, immodesty 2, violence 3, gore 2,
  substance_use 2, medical_body_process 2, vulgar_gesture 2,
  frightening_disturbing 3) -> confirmed, tagged with the
  winning category (highest ``severity - bar`` margin, tie-break severity
  desc then name) as the legacy singular ``category``, plus ``tags``
  listing *all* at/above-bar categories in canonical order
  (``nudity, sexual_activity, kissing, immodesty, violence, gore,
  substance_use, medical_body_process, vulgar_gesture,
  frightening_disturbing``). Confidence 1 still
  confirms: even low-but-nonzero confidence is the model's best read and
  the bar was met.
* Else any severity exactly ``bar - 1`` (and >= 1) -> review
  (``verifier_uncertain``) with that category (same tie-break); its
  ``tags`` are all categories at exactly ``bar - 1`` (the near miss), in
  canonical order. (Confidence-0 reviews tag only the winning category;
  VLM-error reviews carry ``tags=[]``.)
* Else, when confidence is present and nonzero (the model could tell
  and nothing is at/above bar or near-bar) -> rejected: an explicit
  clean verdict on this tier. Falling through here would land every
  VLM-cleared suspect in the scalar tier's ``verifier_missing`` review,
  because category records carry no legacy scalar ``verifier`` score.
* Else (confidence missing/None) fall through to the scalar decision
  below unchanged.

Decision per point, scalar tier (fail-to-review: errors are never
silently dropped):

* ``error`` present, or ``classifier`` is None -> review
  (``classifier_error``).
* ``classifier >= auto_threshold`` -> confirmed.
* ``classifier >= suspect_threshold`` -> verifier tier:
  verifier None/error -> review (``verifier_missing``/``verifier_error``);
  ``verifier >= verifier_accept`` -> confirmed;
  ``verifier <= verifier_reject`` -> rejected;
  between -> review (``verifier_uncertain``).
* below ``suspect_threshold`` -> rejected.

Scalar-tier tags: the classifier scores only the narrow exposed-label
set (``detect.EXPOSED_LABELS`` -- nudity classes), so scalar *confirmed*
points carry ``tags=["nudity"]``. Scalar *review* points from a suspect
classifier (``>= suspect_threshold``, no error involved -- e.g. verifier
missing/uncertain) also carry ``tags=["nudity"]``; reviews that are
errors (classifier/verifier/generic error) or below the suspect
threshold carry ``tags=[]`` (unknown, not invented).

Hysteresis / point expansion: a single point has zero width, so every
confirmed (or review) point expands to ``[t - point_span_s/2,
t + point_span_s/2]`` (default span 2.0s). Spans whose gap is
``<= gap_merge_s`` are then merged -- confirmed spans among themselves,
review spans among themselves, never across the two lists. Confirmed
spans decided by the category tier carry an extra ``"category"`` key and
review spans carry ``"category"`` too when the tier named one; when spans
merge, the earliest span's ``reason``/``category`` is kept (legacy
singular behaviour, unchanged), while ``tags`` are the *union* across
all merged spans in canonical order. Every confirmed and review span
carries a ``tags`` list (possibly empty). Output
intervals are UNPADDED: the extension applies its own PAD in
``content.js`` (see ``filtering/filter-extension/intervals.js``). Starts are clamped
to ``>= 0`` and everything is sorted by start.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Union

__all__ = [
    "RulesConfig",
    "Config",
    "RuleConfig",
    "build_intervals",
    "decide_record",
    "decide_record_detailed",
    "load_jsonl",
    "write_json",
    "main",
]


#: Categories the VLM tier understands (VidAngel-like VISUAL taxonomy,
#: canonical order; no audio/language categories). Anything else in a
#: record's ``categories`` dict is ignored entirely (never confirms,
#: never reviews, and does not invalidate the known categories
#: alongside it).
KNOWN_CATEGORIES = (
    "nudity",
    "sexual_activity",
    "kissing",
    "immodesty",
    "violence",
    "gore",
    "substance_use",
    "medical_body_process",
    "vulgar_gesture",
    "frightening_disturbing",
)

#: Default per-category confirmation bars (severity scale is 0..3).
DEFAULT_CATEGORY_BARS = {
    "nudity": 2,
    "sexual_activity": 2,
    "kissing": 2,
    "immodesty": 2,
    "violence": 3,
    "gore": 2,
    "substance_use": 2,
    "medical_body_process": 2,
    "vulgar_gesture": 2,
    "frightening_disturbing": 3,
}


@dataclass(frozen=True)
class RulesConfig:
    """Thresholds for the deterministic layer (POC starting points)."""

    suspect_threshold: float = 0.08
    auto_threshold: float = 0.60
    verifier_accept: float = 0.70
    verifier_reject: float = 0.30
    gap_merge_s: float = 5.0
    point_span_s: float = 2.0
    category_bars: dict = field(
        default_factory=lambda: dict(DEFAULT_CATEGORY_BARS)
    )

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
        # category_bars: None means "all defaults"; a dict is copied so
        # callers cannot mutate this (frozen) config through their dict.
        # Partial dicts are fine -- the decision layer fills any missing
        # known category from DEFAULT_CATEGORY_BARS. Unknown-category
        # bars are kept in the copy but ignored by the decision layer.
        bars = self.category_bars
        if bars is None:
            object.__setattr__(
                self, "category_bars", dict(DEFAULT_CATEGORY_BARS)
            )
        elif not isinstance(bars, dict):
            raise ValueError(f"category_bars must be a dict, got {bars!r}")
        else:
            for cat, bar in bars.items():
                if cat in KNOWN_CATEGORIES and not _is_number(bar):
                    raise ValueError(
                        f"category_bars[{cat!r}] must be a finite number, "
                        f"got {bar!r}"
                    )
            object.__setattr__(self, "category_bars", dict(bars))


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


def _extract_categories(record: dict) -> Optional[dict]:
    """Raw categories source dict, or None.

    Top-level ``categories`` wins when it is a dict; otherwise fall back
    to ``vlm["categories"]`` when ``vlm`` is a dict. (A top-level dict
    that turns out invalid shadows the nested one: invalid shape means
    "ignore the category tier", per the module docstring.)
    """
    top = record.get("categories")
    if isinstance(top, dict):
        return top
    vlm = record.get("vlm")
    if isinstance(vlm, dict) and isinstance(vlm.get("categories"), dict):
        return vlm["categories"]
    return None


def _valid_categories(raw: Optional[dict]) -> Optional[dict]:
    """``{known_category: float(severity)}``, or None if unusable.

    Unusable = not a dict, no known category present, or any present
    *known*-category value that is a bool / non-number / non-finite /
    outside [0, 3]. Unknown categories are dropped here (ignored
    entirely) and never invalidate the known ones.
    """
    if not isinstance(raw, dict):
        return None
    present = {cat: raw[cat] for cat in KNOWN_CATEGORIES if cat in raw}
    if not present:
        return None
    for value in present.values():
        if not _is_number(value) or not (0.0 <= float(value) <= 3.0):
            return None
    return {cat: float(value) for cat, value in present.items()}


def _effective_bars(cfg: RulesConfig) -> dict:
    """Known-category bars with defaults filled in for missing keys."""
    bars = cfg.category_bars if isinstance(cfg.category_bars, dict) else {}
    effective = {}
    for cat in KNOWN_CATEGORIES:
        bar = bars.get(cat, DEFAULT_CATEGORY_BARS[cat])
        if not _is_number(bar):  # defensive; __post_init__ already checks
            bar = DEFAULT_CATEGORY_BARS[cat]
        effective[cat] = float(bar)
    return effective


def _pick_top_category(categories: dict, bars: dict) -> Optional[str]:
    """Winning category: highest (severity - bar) margin, then highest
    severity, then name (ascending)."""
    if not categories:
        return None
    return min(
        categories,
        key=lambda cat: (-(categories[cat] - bars[cat]), -categories[cat], cat),
    )


def _canonical_tags(tags) -> list:
    """Tags as a de-duplicated list in canonical category order.

    Known categories come first in ``KNOWN_CATEGORIES`` order; any other
    string tags follow in sorted order (defensive -- decision paths only
    ever produce known categories, but merged external spans might not).
    Non-string entries are dropped.
    """
    seen = {t for t in (tags or []) if isinstance(t, str) and t}
    ordered = [cat for cat in KNOWN_CATEGORIES if cat in seen]
    ordered.extend(sorted(seen.difference(KNOWN_CATEGORIES)))
    return ordered


def _decide_category_tier_full(record: dict, cfg: RulesConfig) -> Optional[tuple]:
    """Category-tier decision ``(decision, reason, category, tags)`` or None.

    None means "no usable/in-scope category verdict -- fall through to
    scalar logic". Ordering mirrors the module docstring exactly.
    ``tags`` are all at/above-bar categories (confirmed), all
    exactly-``bar-1`` categories (near-miss review), just the winning
    category (confidence-0 review), or [] (VLM-error review).
    """
    categories = _valid_categories(_extract_categories(record))
    if categories is None:
        return None
    bars = _effective_bars(cfg)
    classifier = record.get("classifier")
    vlm = record.get("vlm") if isinstance(record.get("vlm"), dict) else None

    # VLM-stage error on a suspect-tier classifier score: review, never
    # confirm on a possibly-bogus severity read. Mirrors the scalar
    # tier's verifier_error semantics. Checked before confidence/bars.
    vlm_error = (vlm.get("error") if vlm is not None else None) or record.get(
        "verifier_error"
    )
    if (
        vlm_error
        and _is_number(classifier)
        and cfg.suspect_threshold <= float(classifier) < cfg.auto_threshold
    ):
        return "review", "verifier_error", None, []

    # Confidence 0 = "model cannot tell": review regardless of severities,
    # never auto-confirm or auto-reject on this tier. Confidence 1 (or
    # any nonzero confidence) falls through to the bar checks below,
    # so confidence 1 still confirms at/above bar.
    confidence = vlm.get("confidence") if vlm is not None else None
    if confidence is None:
        confidence = record.get("vlm_confidence")
    if _is_number(confidence) and float(confidence) == 0.0:
        top = _pick_top_category(categories, bars)
        return (
            "review",
            "verifier_uncertain",
            top,
            [top] if top is not None else [],
        )

    at_or_above = {
        cat: sev for cat, sev in categories.items() if sev >= bars[cat]
    }
    if at_or_above:
        return (
            "confirmed",
            None,
            _pick_top_category(at_or_above, bars),
            _canonical_tags(at_or_above),
        )

    near_bar = {
        cat: sev
        for cat, sev in categories.items()
        if sev == bars[cat] - 1 and sev >= 1
    }
    if near_bar:
        return (
            "review",
            "verifier_uncertain",
            _pick_top_category(near_bar, bars),
            _canonical_tags(near_bar),
        )

    # Valid categories, nonzero confidence, nothing at/above bar and
    # nothing near-bar: the VLM looked, could tell, and saw nothing.
    # That is a clean verdict -- reject here instead of falling through
    # to the scalar tier, which would demand a legacy scalar ``verifier``
    # score category records never carry and review every VLM-cleared
    # suspect as ``verifier_missing``. Missing/None confidence keeps the
    # old fall-through (no usable "model could tell" signal).
    if _is_number(confidence) and float(confidence) != 0.0:
        return "rejected", None, None, []

    return None


def _decide_category_tier(record: dict, cfg: RulesConfig) -> Optional[tuple]:
    """Compat wrapper: ``(decision, reason, category)`` or None (no tags)."""
    full = _decide_category_tier_full(record, cfg)
    if full is None:
        return None
    decision, reason, category, _tags = full
    return decision, reason, category


def _decide_scalar(record: dict, cfg: RulesConfig) -> tuple:
    """The original scalar decision -- unchanged semantics."""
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


def _scalar_tags(record: dict, cfg: RulesConfig, decision: str,
                 reason: Optional[str]) -> list:
    """Tags for a scalar-tier decision (see module docstring).

    Confirmed -> ["nudity"] (the classifier only scores nudity-class
    exposed labels). Review -> ["nudity"] only for a suspect classifier
    (>= suspect_threshold) with no error involved; error reviews and
    below-threshold reviews -> [] (unknown, do not invent).
    """
    if decision == "confirmed":
        return ["nudity"]
    if decision != "review":
        return []
    if reason in ("classifier_error", "verifier_error"):
        return []
    if (record.get("error") or record.get("classifier_error")
            or record.get("verifier_error")):
        return []
    classifier = record.get("classifier")
    if _is_number(classifier) and float(classifier) >= cfg.suspect_threshold:
        return ["nudity"]
    return []


def _decide_scalar_full(record: dict, cfg: RulesConfig) -> tuple:
    """Scalar full decision ``(decision, reason, None, tags)``."""
    decision, reason = _decide_scalar(record, cfg)
    return decision, reason, None, _scalar_tags(record, cfg, decision, reason)


def _decide_record_full(
    record: dict, config: Optional[Union[RulesConfig, dict]] = None
) -> tuple:
    """Internal full decision ``(decision, reason, category, tags)``.

    Category tier first (when it has a verdict), else the scalar tier.
    ``decide_record``/``decide_record_detailed`` delegate here so their
    public tuple shapes stay exactly as before; ``build_intervals`` uses
    the tags. ``tags`` is a fresh list in canonical order.
    """
    cfg = _coerce_config(config)
    tier = _decide_category_tier_full(record, cfg)
    if tier is not None:
        return tier
    return _decide_scalar_full(record, cfg)


def decide_record_detailed(
    record: dict, config: Optional[Union[RulesConfig, dict]] = None
) -> tuple:
    """Return ``(decision, reason, category_or_None)`` for one record.

    ``decision`` is ``"confirmed"``, ``"rejected"``, or ``"review"``;
    ``reason`` is None unless reviewing. ``category`` is a known VLM
    category name when the multi-category tier (which takes precedence
    over the scalar tier whenever a valid categories dict is present --
    see the module docstring) produced the decision, else None. When the
    category tier has no verdict, this is exactly the scalar decision
    with ``category`` None, so scalar records behave exactly as before.
    Tags (see :func:`_decide_record_full`) are intentionally not part of
    this public 3-tuple.
    """
    decision, reason, category, _tags = _decide_record_full(record, config)
    return decision, reason, category


def decide_record(record: dict, config: Optional[Union[RulesConfig, dict]] = None) -> tuple:
    """Return ``(decision, reason)`` for one record.

    ``decision`` is ``"confirmed"``, ``"rejected"``, or ``"review"``;
    ``reason`` is None unless reviewing, else one of
    ``classifier_error``, ``verifier_missing``, ``verifier_error``,
    ``verifier_uncertain``. Delegates to :func:`decide_record_detailed`
    and drops the category, so existing callers are unaffected.
    """
    decision, reason, _category = decide_record_detailed(record, config)
    return decision, reason


def _expand(t: float, cfg: RulesConfig) -> tuple:
    half = cfg.point_span_s / 2.0
    start = max(0.0, float(t) - half)
    end = max(0.0, float(t) + half)
    if end < start:
        end = start
    return start, end


def _merge_spans(spans: list, gap_merge_s: float) -> list:
    """Sort spans by start and merge those with gap <= gap_merge_s.

    Each span is ``{"start":..., "end":...[, "reason":...][, "category":...]
    [, "tags": [...]]}``. When spans merge, the earliest span's
    ``reason``/``category`` are kept (the existing behaviour, unchanged)
    and only ``end`` is extended on the already-appended earliest span --
    except ``tags``, which are the union across all merged spans in
    canonical order (present on a merged span iff any constituent span
    carried a ``tags`` key; ``build_intervals`` always sets it).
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
        if "category" in span:
            item["category"] = span["category"]
        if "tags" in span:
            item["tags"] = _canonical_tags(span.get("tags"))
        cleaned.append(item)
    cleaned.sort(key=lambda s: (s["start"], s["end"]))
    merged: list = []
    for span in cleaned:
        if merged and span["start"] - merged[-1]["end"] <= gap_merge_s + 1e-9:
            if span["end"] > merged[-1]["end"]:
                merged[-1]["end"] = span["end"]
            if "tags" in span or "tags" in merged[-1]:
                merged[-1]["tags"] = _canonical_tags(
                    list(merged[-1].get("tags") or []) + list(span.get("tags") or [])
                )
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

    Returns ``{"schema": 1, "asset_id": str,
    "intervals": [{start, end[, category], tags}],
    "review": [{start, end, reason[, category], tags}],
    "stats": {counts per decision}}``.
    Every confirmed/review span carries ``tags`` (canonical order, union
    across merged spans; possibly empty); the legacy singular
    ``category`` (category-tier winner / earliest merged span) is kept
    unchanged for back-compat and is absent on scalar spans. Intervals
    are unpadded (the extension applies PAD), sorted, and clamped to
    ``start >= 0``. Records with a missing/invalid ``t`` cannot be placed
    on the timeline: they are counted as review (``classifier_error``)
    but emit no span.
    """
    cfg = _coerce_config(config, **overrides)
    confirmed_spans: list = []
    review_spans: list = []
    stats = {"confirmed": 0, "rejected": 0, "review": 0}

    for record in records:
        if not isinstance(record, dict):
            stats["review"] += 1
            continue
        decision, reason, category, tags = _decide_record_full(record, cfg)
        t = record.get("t")
        if not _is_number(t):
            stats["review"] += 1
            continue
        stats[decision] += 1
        if decision == "confirmed":
            start, end = _expand(float(t), cfg)
            span = {"start": start, "end": end}
            if category is not None:
                span["category"] = category
            span["tags"] = list(tags)
            confirmed_spans.append(span)
        elif decision == "review":
            start, end = _expand(float(t), cfg)
            span = {"start": start, "end": end, "reason": reason}
            if category is not None:
                span["category"] = category
            span["tags"] = list(tags)
            review_spans.append(span)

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
