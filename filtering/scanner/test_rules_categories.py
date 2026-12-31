"""Unit tests for the multi-category VLM tier in rules.py + should_vlm.

Synthetic records and a fake verifier only (stdlib unittest; the real
``vlm_verifier.OllamaVLMVerifier`` is never imported here, so this file
passes before that module exists). Run from the repo root:

    python3 -m unittest filtering.scanner.test_rules_categories -v
"""

import importlib
import inspect
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    from filtering.scanner import rules
except ImportError:  # imported as a top-level test module inside filtering/scanner
    import rules

ASSET = "602fd345-3ad6-33fd-a70d-a0e059b8d38a"

DEFAULT_BARS = {
    "nudity": 2, "sexual_activity": 2, "kissing": 2, "immodesty": 2,
    "violence": 3, "gore": 2, "substance_use": 2,
    "medical_body_process": 2, "vulgar_gesture": 2,
    "frightening_disturbing": 3,
}


class FakeVLMVerifier:
    """Stand-in for vlm_verifier.OllamaVLMVerifier (same return contract).

    classify(image) -> {"description", "categories", "confidence",
    "error", "model", "latency_s"}.
    """

    def __init__(self, categories=None, confidence=2, error=None,
                 description="fake frame"):
        self._categories = categories
        self._confidence = confidence
        self._error = error
        self._description = description
        self.calls = []

    def classify(self, image):
        self.calls.append(image)
        return {
            "description": self._description,
            "categories": self._categories,
            "confidence": self._confidence,
            "error": self._error,
            "model": "fake-vlm",
            "latency_s": 0.01,
        }


def rec(t=10.0, classifier=0.4, **extra):
    """Scalar-shaped record (suspect-tier classifier by default)."""
    r = {"t": t, "classifier": classifier, "verifier": None, "error": None}
    r.update(extra)
    return r


def vlm_result(categories, confidence=2, error=None):
    return FakeVLMVerifier(categories, confidence, error).classify("frame")


def cat_rec(t=10.0, classifier=0.4, categories=None, confidence=2,
            error=None, via="both"):
    """Record carrying a fake VLM result, sampler-style.

    via="both":   top-level "categories" AND nested vlm dict (live_sample
                  writes both).
    via="nested": only vlm["categories"].
    via="top":    only top-level "categories" (+ vlm_confidence), no vlm.
    """
    r = rec(t, classifier=classifier)
    result = vlm_result(categories, confidence=confidence, error=error)
    if via in ("both", "nested"):
        r["vlm"] = result
    if via == "both":
        r["categories"] = result["categories"]
    elif via == "top":
        r["categories"] = categories
        r["vlm_confidence"] = confidence
        if error is not None:
            r["verifier_error"] = error
    return r


def detailed(record, config=None):
    return rules.decide_record_detailed(record, config)


class CategoryConfirmTest(unittest.TestCase):
    def test_confirm_at_bar_per_category(self):
        for cat, bar in DEFAULT_BARS.items():
            with self.subTest(category=cat, bar=bar):
                r = cat_rec(categories={cat: bar})
                self.assertEqual(detailed(r), ("confirmed", None, cat))
                # decide_record delegates and drops the category.
                self.assertEqual(rules.decide_record(r), ("confirmed", None))

    def test_confirm_above_bar(self):
        r = cat_rec(categories={"nudity": 0, "violence": 3})
        self.assertEqual(detailed(r), ("confirmed", None, "violence"))

    def test_confidence_one_still_confirms(self):
        # Documented rule: confidence 1 (low but nonzero) still confirms
        # when a severity meets its bar.
        r = cat_rec(categories={"gore": 2}, confidence=1)
        self.assertEqual(detailed(r), ("confirmed", None, "gore"))

    def test_tie_break_margin_then_severity_then_name(self):
        # nudity 3 (margin 1) beats violence 3 (margin 0).
        r = cat_rec(categories={"nudity": 3, "violence": 3})
        self.assertEqual(detailed(r)[2], "nudity")
        # nudity 2 / violence 3: margins tie at 0, severity desc wins.
        r = cat_rec(categories={"nudity": 2, "violence": 3})
        self.assertEqual(detailed(r)[2], "violence")
        # gore 2 / nudity 2: margin and severity tie, name asc wins.
        r = cat_rec(categories={"nudity": 2, "gore": 2})
        self.assertEqual(detailed(r)[2], "gore")

    def test_fake_verifier_sampler_shape(self):
        fake = FakeVLMVerifier({"sexual_activity": 2}, confidence=3)
        result = fake.classify("sentinel-image")
        self.assertEqual(fake.calls, ["sentinel-image"])
        r = rec(classifier=0.4)
        r["vlm"] = result
        r["categories"] = result["categories"]
        self.assertEqual(
            detailed(r), ("confirmed", None, "sexual_activity")
        )

    def test_custom_bars_config_and_dict_config(self):
        cfg = rules.RulesConfig(category_bars={"violence": 2})
        r = cat_rec(categories={"violence": 2})
        self.assertEqual(detailed(r, cfg), ("confirmed", None, "violence"))
        # Missing known categories keep their default bars.
        r = cat_rec(categories={"nudity": 2})
        self.assertEqual(detailed(r, cfg), ("confirmed", None, "nudity"))
        # Dict config accepts category_bars too (_coerce_config path).
        r = cat_rec(categories={"nudity": 2})
        self.assertEqual(
            detailed(r, {"category_bars": {"nudity": 3}}),
            ("review", "verifier_uncertain", "nudity"),
        )

    def test_default_bars(self):
        self.assertEqual(rules.RulesConfig().category_bars, DEFAULT_BARS)
        # Canonical category order matches the bars dict order.
        self.assertEqual(tuple(DEFAULT_BARS), rules.KNOWN_CATEGORIES)


class CategoryReviewTest(unittest.TestCase):
    def test_below_bar_at_bar_minus_one_per_category(self):
        for cat, bar in DEFAULT_BARS.items():
            with self.subTest(category=cat, severity=bar - 1):
                r = cat_rec(categories={cat: bar - 1})
                self.assertEqual(
                    detailed(r),
                    ("review", "verifier_uncertain", cat),
                )

    def test_severity_zero_rejected_fallthrough(self):
        r = cat_rec(classifier=0.0, categories={"nudity": 0})
        self.assertEqual(detailed(r), ("rejected", None, None))
        r = cat_rec(
            classifier=0.0,
            categories={"nudity": 0, "gore": 0, "violence": 0},
        )
        self.assertEqual(detailed(r), ("rejected", None, None))

    def test_suspect_classifier_clean_vlm_rejected_not_review(self):
        # Regression (live run "24"): NudeNet suspect (MALE_GENITALIA /
        # BUTTOCKS false positives on clothed people) + VLM all-zero
        # categories at confidence 3 used to fall through to the scalar
        # tier and land in review as verifier_missing, because category
        # records carry no legacy scalar verifier score.
        clean = {cat: 0 for cat in DEFAULT_BARS}
        for classifier in (0.08, 0.44, 0.9):
            with self.subTest(classifier=classifier):
                r = cat_rec(classifier=classifier, categories=clean)
                self.assertEqual(detailed(r), ("rejected", None, None))
        # Low-but-nonzero confidence is still the model's best read.
        r = cat_rec(classifier=0.44, categories=clean, confidence=1)
        self.assertEqual(detailed(r), ("rejected", None, None))
        # And a clean suspect frame produces no review interval at all.
        out = rules.build_intervals(
            [cat_rec(t=10.0, classifier=0.44, categories=clean)], ASSET)
        self.assertEqual(out["intervals"], [])
        self.assertEqual(out["review"], [])

    def test_clean_vlm_missing_confidence_keeps_scalar_fallthrough(self):
        # No confidence anywhere -> no "model could tell" signal -> the
        # scalar tier still decides (here: verifier_missing review).
        clean = {cat: 0 for cat in DEFAULT_BARS}
        r = cat_rec(classifier=0.44, categories=clean, confidence=None)
        self.assertEqual(
            detailed(r), ("review", "verifier_missing", None))

    def test_confidence_zero_review_even_at_severity_3(self):
        r = cat_rec(categories={"nudity": 3}, confidence=0)
        self.assertEqual(
            detailed(r), ("review", "verifier_uncertain", "nudity")
        )

    def test_confidence_zero_top_level_field(self):
        r = cat_rec(categories={"gore": 2}, confidence=0, via="top")
        self.assertNotIn("vlm", r)
        self.assertEqual(
            detailed(r), ("review", "verifier_uncertain", "gore")
        )

    def test_confidence_zero_never_auto_rejects(self):
        # Even with every severity 0, confidence 0 -> review, not rejected:
        # the model said it cannot tell.
        r = cat_rec(classifier=0.0, categories={"nudity": 0}, confidence=0)
        self.assertEqual(
            detailed(r), ("review", "verifier_uncertain", "nudity")
        )

    def test_confidence_zero_falls_back_to_top_level_when_vlm_none(self):
        r = cat_rec(categories={"nudity": 3}, confidence=None, via="nested")
        r["vlm_confidence"] = 0
        self.assertEqual(
            detailed(r), ("review", "verifier_uncertain", "nudity")
        )


class CategoryErrorValidationTest(unittest.TestCase):
    def test_vlm_error_suspect_classifier_review(self):
        r = cat_rec(categories={"nudity": 3}, error="ollama down")
        self.assertEqual(
            detailed(r), ("review", "verifier_error", None)
        )

    def test_verifier_error_field_suspect_review(self):
        r = cat_rec(
            categories={"violence": 3}, error="kaboom", via="top"
        )
        self.assertEqual(
            detailed(r), ("review", "verifier_error", None)
        )

    def test_vlm_error_outside_suspect_tier_does_not_block(self):
        # The error check is scoped to the suspect tier (mirroring the
        # scalar tier, where auto-tier ignores verifier problems):
        # below-suspect classifier + at-bar category still confirms.
        r = cat_rec(
            classifier=0.0, categories={"nudity": 2}, error="ollama down"
        )
        self.assertEqual(detailed(r), ("confirmed", None, "nudity"))

    def test_categories_via_nested_vlm_only(self):
        r = cat_rec(categories={"gore": 2}, via="nested")
        self.assertNotIn("categories", r)
        self.assertEqual(detailed(r), ("confirmed", None, "gore"))

    def test_top_level_categories_win_over_nested(self):
        r = cat_rec(categories={"nudity": 2}, via="nested")
        r["categories"] = {"nudity": 2}
        r["vlm"] = vlm_result({"gore": 3}, confidence=2)
        self.assertEqual(detailed(r), ("confirmed", None, "nudity"))

    def test_invalid_top_level_shadows_nested_and_falls_through(self):
        r = cat_rec(classifier=0.0, categories={"gore": 3}, via="nested")
        r["categories"] = {"nudity": 99}  # invalid shape: ignore tier
        self.assertEqual(detailed(r), ("rejected", None, None))

    def test_invalid_categories_fall_through_to_scalar(self):
        cases = [
            # (categories, classifier, verifier, expected scalar outcome)
            ({"nudity": 4}, 0.9, None, ("confirmed", None, None)),
            ({"nudity": "high"}, 0.0, None, ("rejected", None, None)),
            ({"nudity": True}, 0.9, None, ("confirmed", None, None)),
            ({"nudity": float("nan")}, 0.0, None, ("rejected", None, None)),
            ({"nudity": -1}, 0.4, 0.85, ("confirmed", None, None)),
            ({"nudity": None}, 0.0, None, ("rejected", None, None)),
            ({}, 0.9, None, ("confirmed", None, None)),
            ("nudity", 0.9, None, ("confirmed", None, None)),
            (None, 0.9, None, ("confirmed", None, None)),
        ]
        for cats, classifier, verifier, expected in cases:
            with self.subTest(categories=cats, classifier=classifier):
                r = rec(classifier=classifier, verifier=verifier)
                r["categories"] = cats
                self.assertEqual(detailed(r), expected)

    def test_float_severity_in_range_is_valid(self):
        r = cat_rec(categories={"nudity": 2.5})
        self.assertEqual(detailed(r), ("confirmed", None, "nudity"))

    def test_unknown_category_ignored(self):
        # Only unknown categories: no valid tier, scalar decides.
        r = cat_rec(classifier=0.0, categories={"profanity": 3})
        self.assertEqual(detailed(r), ("rejected", None, None))
        # Unknown at max alongside a known 0: still rejected at classifier 0.
        r = cat_rec(
            classifier=0.0, categories={"profanity": 3, "nudity": 0}
        )
        self.assertEqual(detailed(r), ("rejected", None, None))
        # Unknown alongside a known at-bar: known wins, unknown ignored.
        r = cat_rec(categories={"profanity": 3, "gore": 2})
        self.assertEqual(detailed(r), ("confirmed", None, "gore"))
        # Even a bogus unknown *value* does not invalidate known ones.
        r = cat_rec(categories={"profanity": "bogus", "gore": 2})
        self.assertEqual(detailed(r), ("confirmed", None, "gore"))


class BuildIntervalsCategoryTest(unittest.TestCase):
    def build(self, records):
        return rules.build_intervals(records, ASSET)

    def test_confirmed_span_tagged_with_category(self):
        out = self.build([cat_rec(t=10.0, categories={"nudity": 2})])
        self.assertEqual(
            out["intervals"],
            [{"start": 9.0, "end": 11.0, "category": "nudity",
              "tags": ["nudity"]}],
        )
        self.assertEqual(
            out["stats"], {"confirmed": 1, "rejected": 0, "review": 0}
        )

    def test_review_span_tagged_with_category_and_reason(self):
        out = self.build([cat_rec(t=20.0, categories={"violence": 2})])
        self.assertEqual(
            out["review"],
            [{
                "start": 19.0,
                "end": 21.0,
                "reason": "verifier_uncertain",
                "category": "violence",
                "tags": ["violence"],
            }],
        )

    def test_scalar_confirmed_span_has_no_category_key(self):
        # Legacy singular "category" stays absent on scalar spans, but
        # the span gains tags=["nudity"] (exposed-label classifier).
        out = self.build([rec(10.0, classifier=0.9)])
        self.assertEqual(
            out["intervals"],
            [{"start": 9.0, "end": 11.0, "tags": ["nudity"]}],
        )
        self.assertNotIn("category", out["intervals"][0])

    def test_merge_keeps_earliest_category_confirmed(self):
        # Singular category: earliest span wins (legacy). Tags: union
        # across the merged spans, canonical order.
        out = self.build([
            cat_rec(t=10.0, categories={"nudity": 2}),
            cat_rec(t=16.0, categories={"gore": 3}),
        ])
        self.assertEqual(
            out["intervals"],
            [{"start": 9.0, "end": 17.0, "category": "nudity",
              "tags": ["nudity", "gore"]}],
        )

    def test_merge_keeps_earliest_category_review(self):
        out = self.build([
            cat_rec(t=10.0, categories={"nudity": 1}),
            cat_rec(t=16.0, categories={"violence": 2}),
        ])
        self.assertEqual(
            out["review"],
            [{
                "start": 9.0,
                "end": 17.0,
                "reason": "verifier_uncertain",
                "category": "nudity",
                "tags": ["nudity", "violence"],
            }],
        )

    def test_merge_earliest_without_category_stays_untagged(self):
        # Same "keep first span's extra keys" rule as reason for the
        # legacy singular: a later span's category does not retrofit
        # onto the merged span (no "category" key at all). Tags DO union.
        out = self.build([
            rec(10.0, classifier=0.9),
            cat_rec(t=16.0, categories={"nudity": 2}),
        ])
        self.assertEqual(
            out["intervals"],
            [{"start": 9.0, "end": 17.0, "tags": ["nudity"]}],
        )
        self.assertNotIn("category", out["intervals"][0])


class TagsTest(unittest.TestCase):
    """Per-interval category tags (Goal A): all at/above-bar categories
    on the category tier, nudity on the scalar tier, canonical order,
    union across merges; legacy singular category unchanged."""

    def build(self, records):
        return rules.build_intervals(records, ASSET)

    def test_multi_category_confirmed_tags_all_at_or_above_bar(self):
        # violence 2 is below its bar (3) -> not tagged; gore wins the
        # singular (margin 1 > nudity 0) but tags keep both, canonical.
        out = self.build([cat_rec(
            t=10.0,
            categories={"nudity": 2, "gore": 3, "violence": 2},
        )])
        self.assertEqual(
            out["intervals"],
            [{"start": 9.0, "end": 11.0, "category": "gore",
              "tags": ["nudity", "gore"]}],
        )

    def test_all_categories_at_bar_tags_canonical_order(self):
        out = self.build([cat_rec(
            t=10.0,
            categories={"nudity": 2, "sexual_activity": 2, "kissing": 2,
                        "immodesty": 2, "violence": 3, "gore": 2,
                        "substance_use": 2, "medical_body_process": 2,
                        "vulgar_gesture": 2, "frightening_disturbing": 3},
        )])
        self.assertEqual(
            out["intervals"][0]["tags"],
            ["nudity", "sexual_activity", "kissing", "immodesty",
             "violence", "gore", "substance_use", "medical_body_process",
             "vulgar_gesture", "frightening_disturbing"],
        )

    def test_near_miss_review_tags_all_bar_minus_one(self):
        # nudity 1 (bar2-1), gore 1 (bar2-1), violence 2 (bar3-1) are all
        # near misses; singular winner is violence (margin 0 tie ->
        # severity desc), tags are all three in canonical order.
        out = self.build([cat_rec(
            t=10.0,
            categories={"nudity": 1, "gore": 1, "violence": 2},
        )])
        self.assertEqual(out["review"][0]["category"], "violence")
        self.assertEqual(out["review"][0]["tags"],
                         ["nudity", "violence", "gore"])

    def test_merge_tags_union_canonical_despite_reverse_order(self):
        # Earliest span is gore, later is nudity: singular stays gore
        # (earliest), tags are unioned in canonical (not span) order.
        out = self.build([
            cat_rec(t=10.0, categories={"gore": 2}),
            cat_rec(t=16.0, categories={"nudity": 2}),
        ])
        self.assertEqual(out["intervals"][0]["category"], "gore")
        self.assertEqual(out["intervals"][0]["tags"], ["nudity", "gore"])

    def test_scalar_suspect_reviews_get_nudity_tag(self):
        out = self.build([
            rec(10.0, classifier=0.40, verifier=None),   # verifier_missing
            rec(30.0, classifier=0.40, verifier=0.50),   # verifier_uncertain
        ])
        self.assertEqual([s["tags"] for s in out["review"]],
                         [["nudity"], ["nudity"]])

    def test_scalar_error_and_below_threshold_reviews_have_no_tags(self):
        out = self.build([
            rec(10.0, classifier=None, error="boom"),
            rec(20.0, classifier=0.92, verifier=0.9, error="boom"),
            rec(30.0, classifier=0.05, error="boom"),
            rec(40.0, classifier=0.40, verifier=None,
                verifier_error="kaboom"),
        ])
        self.assertEqual([s["tags"] for s in out["review"]],
                         [[], [], [], []])
        self.assertEqual(out["stats"]["review"], 4)

    def test_scalar_confirmed_tag_via_verifier_accept(self):
        out = self.build([rec(10.0, classifier=0.40, verifier=0.85)])
        self.assertEqual(out["intervals"][0]["tags"], ["nudity"])
        self.assertNotIn("category", out["intervals"][0])

    def test_confidence_zero_review_tags_only_top_category(self):
        out = self.build([cat_rec(
            t=10.0, categories={"nudity": 3, "gore": 1}, confidence=0,
        )])
        self.assertEqual(out["review"][0]["category"], "nudity")
        self.assertEqual(out["review"][0]["tags"], ["nudity"])

    def test_vlm_error_category_review_has_no_tags(self):
        out = self.build([cat_rec(
            t=10.0, categories={"nudity": 3}, error="ollama down",
        )])
        self.assertEqual(out["review"][0]["reason"], "verifier_error")
        self.assertEqual(out["review"][0]["tags"], [])
        self.assertNotIn("category", out["review"][0])

    def test_decide_record_still_two_tuple(self):
        record = cat_rec(categories={"nudity": 2, "gore": 2})
        self.assertEqual(rules.decide_record(record), ("confirmed", None))
        self.assertEqual(len(rules.decide_record_detailed(record)), 3)


class ScalarBackwardCompatTest(unittest.TestCase):
    """Spot checks: scalar records behave exactly as before the tier."""

    def test_scalar_decisions_unchanged(self):
        cases = [
            (rec(10.0, classifier=0.92, verifier=0.0),
             ("confirmed", None, None)),
            (rec(10.0, classifier=0.60), ("confirmed", None, None)),
            (rec(10.0, classifier=0.40, verifier=0.85),
             ("confirmed", None, None)),
            (rec(10.0, classifier=0.40, verifier=0.10),
             ("rejected", None, None)),
            (rec(10.0, classifier=0.05, verifier=0.99),
             ("rejected", None, None)),
            (rec(10.0, classifier=0.40, verifier=None),
             ("review", "verifier_missing", None)),
            (rec(10.0, classifier=0.40, verifier=0.50),
             ("review", "verifier_uncertain", None)),
            (rec(10.0, classifier=0.40, verifier=None,
                 verifier_error="kaboom"),
             ("review", "verifier_error", None)),
            (rec(10.0, classifier=None, error="boom"),
             ("review", "classifier_error", None)),
            (rec(10.0, classifier=0.92, verifier=0.9, error="boom"),
             ("review", "classifier_error", None)),
        ]
        for record, expected in cases:
            with self.subTest(record=record):
                self.assertEqual(detailed(record), expected)
                self.assertEqual(
                    rules.decide_record(record), expected[:2]
                )

    def test_scalar_build_intervals_unchanged(self):
        out = rules.build_intervals(
            [
                rec(10.0, classifier=0.9),
                rec(20.0, classifier=0.4, verifier=0.85),
                rec(30.0, classifier=None, error="boom"),
            ],
            ASSET,
        )
        self.assertEqual(
            out["intervals"],
            [{"start": 9.0, "end": 11.0, "tags": ["nudity"]},
             {"start": 19.0, "end": 21.0, "tags": ["nudity"]}],
        )
        self.assertEqual(out["review"][0]["reason"], "classifier_error")
        self.assertNotIn("category", out["review"][0])
        # classifier=None error review: tags present but empty.
        self.assertEqual(out["review"][0]["tags"], [])
        self.assertEqual(
            out["stats"], {"confirmed": 2, "rejected": 0, "review": 1}
        )


def _load_live_sample(testcase):
    try:
        return importlib.import_module("live_sample")
    except Exception as exc:  # CDP host tooling may be unavailable
        testcase.skipTest(f"live_sample import unavailable: {exc}")


class ShouldVlmTest(unittest.TestCase):
    def test_truth_table(self):
        ls = _load_live_sample(self)
        cases = [
            # (score, diff, shot_diff, vlm_on, audit_hit, expected)
            (0.99, 999.0, 12.0, "off", False, False),
            (0.99, 999.0, 12.0, "off", True, False),   # audit needs vlm on
            (0.0, 0.0, 12.0, "always", False, True),
            (0.0, 0.0, 12.0, "off", False, False),
            (0.08, 0.0, 12.0, "suspect", False, True),   # boundary
            (0.079, 0.0, 12.0, "suspect", False, False),
            (0.99, 0.0, 12.0, "suspect", False, True),
            (None, 0.0, 12.0, "suspect", False, False),
            (0.0, 999.0, 12.0, "suspect", False, False),  # shot ignores suspect mode
            (0.08, 0.0, 12.0, "shot", False, True),    # suspect triggers shot mode
            (0.0, 12.0, 12.0, "shot", False, True),    # diff boundary
            (0.0, 11.9, 12.0, "shot", False, False),
            (0.0, None, 12.0, "shot", False, True),    # None diff counts as shot
            (0.0, float("inf"), 12.0, "shot", False, True),
            (None, None, 12.0, "shot", False, True),
            (0.0, 0.0, 12.0, "suspect", True, True),   # audit hit, vlm on
            (0.0, 0.0, 12.0, "always", True, True),
            (0.0, 0.0, 12.0, "bogus", False, False),   # unknown mode: safe off
        ]
        for score, diff, shot_diff, on, audit, expected in cases:
            with self.subTest(score=score, diff=diff, on=on, audit=audit):
                self.assertIs(
                    ls.should_vlm(score, diff, shot_diff, on, audit),
                    expected,
                )

    def test_safety_trigger(self):
        ls = _load_live_sample(self)
        cases = [
            # (score, diff, shot_diff, vlm_on, audit_hit, safety, expected)
            (0.0, 0.0, 12.0, "suspect", False, 0.9, True),
            (0.0, 0.0, 12.0, "suspect", False, 0.5, True),   # boundary
            (0.0, 0.0, 12.0, "suspect", False, 0.49, False),
            (0.0, 0.0, 12.0, "shot", False, 0.9, True),
            (0.0, 0.0, 12.0, "suspect", False, None, False),
            (0.0, 0.0, 12.0, "suspect", False, float("nan"), False),
            (0.0, 0.0, 12.0, "suspect", False, float("inf"), False),
            (0.0, 0.0, 12.0, "off", False, 0.9, False),
            (0.0, 0.0, 12.0, "always", False, 0.0, True),
        ]
        for score, diff, shot_diff, on, audit, safety, expected in cases:
            with self.subTest(score=score, on=on, safety=safety):
                self.assertIs(
                    ls.should_vlm(score, diff, shot_diff, on, audit,
                                  safety_score=safety),
                    expected,
                )
        # A custom safety threshold is honoured.
        self.assertTrue(
            ls.should_vlm(0.0, 0.0, 12.0, "suspect", False,
                          safety_score=0.3, safety_threshold=0.3))
        self.assertFalse(
            ls.should_vlm(0.0, 0.0, 12.0, "suspect", False,
                          safety_score=0.29, safety_threshold=0.3))

    def test_normalize_safety_result_and_max(self):
        ls = _load_live_sample(self)
        plain = {"NSFW": 0.7, "NSFL": 0.1, "SFW": 0.2}
        # Plain scores dict.
        self.assertEqual(ls.normalize_safety_result(plain), (plain, None))
        self.assertEqual(ls.safety_max_score(plain), 0.7)
        # Classify-shaped (nested) result, rounded to 4dp.
        nested = {"scores": {"NSFW": 0.123456, "NSFL": 0.0, "SFW": 0.876544},
                  "error": None}
        scores, error = ls.normalize_safety_result(nested)
        self.assertEqual(
            scores, {"NSFW": 0.1235, "NSFL": 0.0, "SFW": 0.8765})
        self.assertIsNone(error)
        self.assertEqual(ls.safety_max_score(scores), 0.1235)
        # None.
        self.assertEqual(ls.normalize_safety_result(None), (None, None))
        self.assertIsNone(ls.safety_max_score(None))
        # Classify-shaped error propagates.
        self.assertEqual(
            ls.normalize_safety_result({"scores": None, "error": "boom"}),
            (None, "boom"),
        )
        # Invalid / missing values.
        for bad in (
            {"NSFW": "high", "NSFL": 0.1, "SFW": 0.2},
            {"NSFW": 0.7, "NSFL": 0.1},                      # missing SFW
            {"NSFW": float("nan"), "NSFL": 0.1, "SFW": 0.2},
            {"NSFW": float("inf"), "NSFL": 0.1, "SFW": 0.2},
            {"NSFW": True, "NSFL": 0.1, "SFW": 0.2},
            {},
            "nope",
        ):
            with self.subTest(bad=bad):
                scores, error = ls.normalize_safety_result(bad)
                self.assertIsNone(scores)
                self.assertIsInstance(error, str)
                self.assertTrue(error)
        self.assertIsNone(ls.safety_max_score({}))
        self.assertIsNone(
            ls.safety_max_score({"NSFW": "x", "NSFL": 0.1, "SFW": 0.2}))
        self.assertIsNone(
            ls.safety_max_score({"NSFW": float("nan"), "NSFL": 0.1}))

    def test_make_record_safety_shapes(self):
        ls = _load_live_sample(self)
        state = {"t": 10.0, "dur": 100.0}
        result = {"score": 0.42, "hits": [{"label": "FACE"}]}
        # Classify-shaped valid safety result.
        record = ls._make_record(
            state, 10.0, result, 1.0, None, False, "play",
            safety={"scores": {"NSFW": 0.7, "NSFL": 0.1, "SFW": 0.2},
                    "error": None},
        )
        self.assertEqual(
            record["safety"], {"NSFW": 0.7, "NSFL": 0.1, "SFW": 0.2})
        self.assertIsNone(record["safety_error"])
        # Plain scores dict.
        record = ls._make_record(
            state, 10.0, result, 1.0, None, False, "play",
            safety={"NSFW": 0.7, "NSFL": 0.1, "SFW": 0.2},
        )
        self.assertEqual(
            record["safety"], {"NSFW": 0.7, "NSFL": 0.1, "SFW": 0.2})
        self.assertIsNone(record["safety_error"])
        # Classify-shaped error.
        record = ls._make_record(
            state, 10.0, result, 1.0, None, False, "play",
            safety={"scores": None, "error": "boom"},
        )
        self.assertIsNone(record["safety"])
        self.assertEqual(record["safety_error"], "boom")
        # Explicit safety_error with no safety scores.
        record = ls._make_record(
            state, 10.0, result, 1.0, None, False, "play",
            safety=None, safety_error="boom",
        )
        self.assertIsNone(record["safety"])
        self.assertEqual(record["safety_error"], "boom")
        # Default (no safety arg).
        record = ls._make_record(
            state, 10.0, result, 1.0, None, False, "play")
        self.assertIsNone(record["safety"])
        self.assertIsNone(record["safety_error"])

    def test_make_record_play_and_step_shapes(self):
        ls = _load_live_sample(self)
        state = {"t": 10.0, "dur": 100.0}
        result = {"score": 0.42, "hits": [{"label": "FACE"}]}
        vlm = vlm_result({"nudity": 2}, confidence=2)
        record = ls._make_record(
            state, 10.0, result, float("inf"), vlm, True, "play"
        )
        self.assertEqual(record["t"], 10.0)
        self.assertEqual(record["classifier"], 0.42)
        self.assertIsNone(record["diff"])  # inf diff -> None, as before
        self.assertTrue(record["shot"])
        self.assertEqual(record["vlm"], vlm)
        self.assertEqual(record["categories"], {"nudity": 2})
        self.assertEqual(record["mode"], "play")
        self.assertNotIn("step_target", record)
        # Default (no safety arg): safety keys present and None.
        self.assertIsNone(record["safety"])
        self.assertIsNone(record["safety_error"])

        record = ls._make_record(
            state, 11.5, result, 3.0, None, False, "step", step_target=11.0
        )
        self.assertEqual(record["mode"], "step")
        self.assertEqual(record["step_target"], 11.0)
        self.assertEqual(record["seek_drift"], 0.5)
        self.assertIsNone(record["vlm"])
        self.assertIsNone(record["categories"])
        self.assertFalse(record["shot"])
        # chunk_roll is absent on ordinary step records...
        self.assertNotIn("chunk_roll", record)
        # ...and present-and-True on the first record after a roll.
        record = ls._make_record(
            state, 11.5, result, 3.0, None, False, "step",
            step_target=11.0, chunk_roll=True,
        )
        self.assertTrue(record["chunk_roll"])
        self.assertEqual(record["seek_drift"], 0.5)


class ChunkRolloverHelpersTest(unittest.TestCase):
    """Pure-helper contracts for step-mode chunk rollover.

    Note the probe this encodes: on Disney+ dur is chunk-local (a 35s
    chunk inside a continuing episode), so reaching dur must trigger a
    ROLL decision (should_roll), never a stop -- and chunk_rolled only
    fires once the player demonstrably moved to a new chunk.
    """

    def test_chunk_rolled_t_drop(self):
        ls = _load_live_sample(self)
        # Old chunk ran to ~35s, new chunk restarts near its own t=0.
        self.assertTrue(ls.chunk_rolled(35.0, 35.061, 9.5, 35.061))
        self.assertTrue(ls.chunk_rolled(35.0, 35.061, 29.9, 35.061))

    def test_chunk_rolled_dur_change(self):
        ls = _load_live_sample(self)
        self.assertTrue(ls.chunk_rolled(20.0, 35.061, 20.5, 300.123))
        self.assertTrue(ls.chunk_rolled(20.0, 300.0, 20.0, 35.061))

    def test_chunk_rolled_advance_past(self):
        ls = _load_live_sample(self)
        # Playback during rollover advanced >2s past pre-roll t (incl.
        # the late-landing-seek case).
        self.assertTrue(ls.chunk_rolled(20.0, 300.0, 22.5, 300.0))
        self.assertTrue(ls.chunk_rolled(20.0, 300.0, 22.1, 300.0))

    def test_chunk_rolled_no_change_and_boundaries(self):
        ls = _load_live_sample(self)
        self.assertFalse(ls.chunk_rolled(20.0, 300.0, 20.0, 300.0))
        self.assertFalse(ls.chunk_rolled(20.0, 300.0, 20.5, 300.0))
        # Boundaries are strict: drop of exactly 5s / advance of
        # exactly 2s do not count.
        self.assertFalse(ls.chunk_rolled(20.0, 300.0, 15.0, 300.0))
        self.assertFalse(ls.chunk_rolled(20.0, 300.0, 22.0, 300.0))
        # Sitting at a small chunk's end, unchanged, is not rolled yet.
        self.assertFalse(ls.chunk_rolled(35.0, 35.0, 35.0, 35.0))

    def test_chunk_rolled_invalid_t(self):
        ls = _load_live_sample(self)
        self.assertFalse(ls.chunk_rolled(20.0, 300.0, None, 999.0))
        self.assertFalse(ls.chunk_rolled(None, 300.0, 10.0, 999.0))
        self.assertFalse(ls.chunk_rolled(20.0, 300.0, float("nan"), 999.0))
        self.assertFalse(ls.chunk_rolled(20.0, 300.0, float("inf"), 999.0))

    def test_small_dur_chunk_end_is_roll_not_stop(self):
        ls = _load_live_sample(self)
        # Probe case: chunk dur=35, player stuck at t=35, target=36.
        # should_roll says roll (the loop no longer stops on dur);
        # chunk_rolled says not-yet-rolled until the player moves.
        self.assertTrue(ls.should_roll(35.0, 36.0, 35.0, 0.0))
        self.assertTrue(ls.should_roll(35.0, 36.0, 35.061, 0.0, 0.6))
        self.assertFalse(ls.chunk_rolled(35.0, 35.0, 35.0, 35.0))

    def test_should_roll_at_chunk_end_boundaries(self):
        ls = _load_live_sample(self)
        # Exactly dur-1.5 counts as at chunk end, even if t moved.
        self.assertTrue(ls.should_roll(33.5, 40.0, 35.0, 1.0))
        self.assertTrue(ls.should_roll(34.0, 37.0, 35.0, 1.5))
        # Just outside the 1.5s window and moving: no roll.
        self.assertFalse(ls.should_roll(33.4, 40.0, 35.0, 1.0))

    def test_should_roll_no_progress_midchunk(self):
        ls = _load_live_sample(self)
        self.assertTrue(ls.should_roll(20.0, 21.0, 300.0, 0.0))
        self.assertTrue(ls.should_roll(20.0, 21.0, 300.0, 0.1))
        self.assertTrue(ls.should_roll(20.0, 21.0, 300.0, -0.05))

    def test_should_roll_false_within_tolerance(self):
        ls = _load_live_sample(self)
        # Seek landed (within tolerance of target): never roll, even
        # at a chunk end / with no progress.
        self.assertFalse(ls.should_roll(20.5, 21.0, 21.0, 0.0, 0.6))
        self.assertFalse(ls.should_roll(20.5, 21.0, 300.0, 0.5, 0.6))
        self.assertFalse(ls.should_roll(20.0, 22.0, 300.0, 0.0, 2.0))

    def test_should_roll_false_when_moving_not_at_end(self):
        ls = _load_live_sample(self)
        self.assertFalse(ls.should_roll(20.0, 22.0, 300.0, 0.5))
        self.assertFalse(ls.should_roll(20.0, 22.0, None, 2.0))
        self.assertFalse(ls.should_roll(20.0, 21.0, 300.0, 0.11))

    def test_should_roll_invalid_inputs(self):
        ls = _load_live_sample(self)
        self.assertFalse(ls.should_roll(None, 21.0, 300.0, 0.0))
        self.assertFalse(ls.should_roll(20.0, None, 300.0, 0.0))
        self.assertFalse(ls.should_roll("x", 21.0, 300.0, 0.0))
        # Unknown/non-finite dur disables only the at-end branch;
        # no-progress can still fire.
        self.assertTrue(ls.should_roll(20.0, 21.0, None, 0.0))
        self.assertTrue(ls.should_roll(20.0, 21.0, float("inf"), 0.0))
        # Unknown movement + no chunk-end evidence: no roll.
        self.assertFalse(ls.should_roll(20.0, 22.0, None, None))

    def test_roll_play_expr_plays_at_rate_1(self):
        ls = _load_live_sample(self)
        self.assertIn("v.playbackRate = 1", ls.ROLL_PLAY_EXPR)
        self.assertIn("v.play()", ls.ROLL_PLAY_EXPR)


class EndedActionTest(unittest.TestCase):
    """ended_action contract: chunk-end ended rolls, other ended stops.

    Probe encoded: Disney+ chunk assets report ended=true at chunk end
    (t=35.061/dur=35.061), which is a routine transition to roll
    through -- not episode end.
    """

    def test_not_ended_continues(self):
        ls = _load_live_sample(self)
        cases = [
            (10.0, 100.0, False),
            (35.0, 35.0, False),
            (10.0, None, False),
            (None, None, False),
            (10.0, 100.0, None),
        ]
        for t, dur, ended in cases:
            with self.subTest(t=t, dur=dur, ended=ended):
                self.assertEqual(ls.ended_action(t, dur, ended), "continue")

    def test_ended_at_chunk_end_rolls_incl_boundary(self):
        ls = _load_live_sample(self)
        cases = [
            (35.061, 35.061, True),   # probe: t clamped at chunk end
            (35.0, 35.0, True),
            (33.5, 35.0, True),       # boundary t == dur - 1.5
            (34.9, 35.061, True),
            (28.0, 28.0, True),       # earlier chunk in the probe
        ]
        for t, dur, ended in cases:
            with self.subTest(t=t, dur=dur):
                self.assertEqual(ls.ended_action(t, dur, ended), "roll")

    def test_ended_midchunk_stops(self):
        ls = _load_live_sample(self)
        self.assertEqual(ls.ended_action(10.0, 100.0, True), "stop")
        # Just outside the 1.5s chunk-end window.
        self.assertEqual(ls.ended_action(33.4, 35.0, True), "stop")
        self.assertEqual(ls.ended_action(0.0, 35.0, True), "stop")

    def test_ended_invalid_dur_or_t_stops(self):
        ls = _load_live_sample(self)
        cases = [
            (35.0, None, True),
            (35.0, float("inf"), True),
            (35.0, float("nan"), True),
            (None, 35.0, True),
            ("35", 35.0, True),
            (float("nan"), 35.0, True),
            (float("inf"), 35.0, True),
            (True, 35.0, True),
        ]
        for t, dur, ended in cases:
            with self.subTest(t=t, dur=dur):
                self.assertEqual(ls.ended_action(t, dur, ended), "stop")

    def test_step_loop_wires_ended_action(self):
        # Pure wiring regression: run() must consult ended_action at
        # entry, loop top, and seek-poll exit, must share one rollover
        # helper between the loop-top and post-record paths, and must
        # not resurrect the old dur-based stop.
        ls = _load_live_sample(self)
        src = inspect.getsource(ls.run)
        self.assertGreaterEqual(src.count("ended_action("), 3)
        self.assertEqual(src.count("await attempt_rollover("), 2)
        self.assertNotIn(">= dur - 1", src)


if __name__ == "__main__":
    unittest.main()
