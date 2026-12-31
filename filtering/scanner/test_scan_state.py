"""Unit tests for the live_sample scan-state payload builder + atomic
writer (synthetic records only, no CDP / guest / classifier).

Run from the repo root:
    python3 -m unittest discover -s filtering/scanner -p 'test_scan_state.py'
"""

import base64
import importlib
import inspect
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path


def _load_live_sample(testcase):
    try:
        return importlib.import_module("live_sample")
    except Exception as exc:  # CDP host tooling may be unavailable
        testcase.skipTest(f"live_sample import unavailable: {exc}")


def rec(t, classifier, hits=None, shot=False, vlm=None, categories=None):
    return {
        "t": float(t),
        "classifier": classifier,
        "verifier": None,
        "hits": hits or [],
        "diff": 1.0,
        "shot": shot,
        "vlm": vlm,
        "categories": categories,
        "mode": "step",
    }


class ScanStatePayloadTest(unittest.TestCase):
    def setUp(self):
        self.ls = _load_live_sample(self)

    def _records(self):
        # Scalar nudity confirm at t=10; rejected at t=30; multi-category
        # VLM confirm at t=20 (last record -> "current").
        return [
            rec(10.0, 0.9, hits=[{"label": "FEMALE_BREAST_EXPOSED",
                                  "score": 0.9}], shot=True),
            rec(30.0, 0.0),
            rec(20.0, 0.4,
                hits=[{"label": "BUTTOCKS_EXPOSED", "score": 0.5}],
                shot=False,
                vlm={"categories": {"nudity": 2, "gore": 3},
                     "confidence": 2, "description": "bad scene",
                     "error": None},
                categories={"nudity": 2, "gore": 3}),
        ]

    def test_payload_shape(self):
        payload = self.ls.build_scan_state_payload(
            self._records(),
            slug="my-slug",
            asset_id="602fd345-3ad6-33fd-a70d-a0e059b8d38a",
            phase="localize",
            mode="step",
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:12+00:00",
            elapsed_s=12.5,
            counts={"samples": 5, "scored": 3, "gated": 2,
                    "vlm_calls": 1, "vlm_errors": 0},
            position={"asset_t": 20.0, "dur": 100.0, "paused": True,
                      "ended": False, "tab_visible": True},
        )
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["slug"], "my-slug")
        self.assertIsNone(payload["service"])
        self.assertEqual(payload["asset_id"],
                         "602fd345-3ad6-33fd-a70d-a0e059b8d38a")
        self.assertEqual(payload["phase"], "localize")
        self.assertEqual(payload["mode"], "step")
        self.assertEqual(payload["started_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(payload["updated_at"], "2026-01-01T00:00:12+00:00")
        self.assertEqual(payload["elapsed_s"], 12.5)
        self.assertEqual(
            payload["position"],
            {"asset_t": 20.0, "dur": 100.0, "content_t": None,
             "paused": True, "ended": False, "tab_visible": True},
        )
        self.assertEqual(
            payload["counts"],
            {"samples": 5, "scored": 3, "gated": 2, "ad_skipped": 0,
             "vlm_calls": 1, "vlm_errors": 0},
        )
        self.assertEqual(
            payload["current"],
            {"classifier": 0.4,
             "top_hit": "BUTTOCKS_EXPOSED 0.50",
             "shot": False,
             "vlm": {"categories": {"nudity": 2, "gore": 3},
                     "confidence": 2, "description": "bad scene"},
             "description": {"text": "bad scene", "at_t": 20.0,
                             "updated_at": None,
                             "categories": {"nudity": 2, "gore": 3},
                             "confidence": 2},
             "frame": None},
        )
        self.assertEqual(
            payload["found"],
            [
                {"start": 9.0, "end": 11.0, "category": None,
                 "tags": ["nudity"], "peak_classifier": 0.9},
                {"start": 19.0, "end": 21.0, "category": "gore",
                 "tags": ["nudity", "gore"], "peak_classifier": 0.4,
                 "description": "bad scene"},
            ],
        )
        # flagged = found + review spans, tier-tagged, sorted by start
        # (this fixture has no review spans, so it mirrors found).
        self.assertEqual(
            payload["flagged"],
            [dict(item, tier="confirmed") for item in payload["found"]],
        )
        self.assertIsNone(payload["error"])

    def test_slug_derived_from_scan_state_path(self):
        payload = self.ls.build_scan_state_payload(
            [], scan_state_path="runs/foo-bar.scan-state.json")
        self.assertEqual(payload["slug"], "foo-bar")
        self.assertEqual(
            self.ls.slug_from_scan_state_path("runs/a.b.scan-state.json"),
            "a.b")
        self.assertEqual(
            self.ls.slug_from_scan_state_path("runs/plain.json"), "plain")

    def test_empty_records_payload(self):
        payload = self.ls.build_scan_state_payload(
            [], slug="empty", asset_id=None,
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00")
        self.assertEqual(payload["found"], [])
        self.assertEqual(payload["flagged"], [])
        self.assertEqual(
            payload["current"],
            {"classifier": None, "top_hit": None, "shot": None,
             "vlm": None, "description": None, "frame": None})
        self.assertEqual(
            payload["counts"],
            {"samples": 0, "scored": 0, "gated": 0, "ad_skipped": 0,
             "vlm_calls": 0, "vlm_errors": 0})
        self.assertIsNone(payload["asset_id"])
        self.assertEqual(payload["phase"], "localize")

    def _desc_record(self, t, text, confidence=3):
        return rec(t, 0.4,
                   vlm={"categories": {"kissing": 1},
                        "confidence": confidence,
                        "description": text, "error": None},
                   categories={"kissing": 1})

    def test_sticky_description_survives_later_record_without_vlm(self):
        payload = self.ls.build_scan_state_payload(
            [self._desc_record(10.0, "earlier scene"), rec(20.0, 0.1)],
            slug="s",
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:01+00:00")
        # current still describes the LAST sample...
        self.assertEqual(payload["current"]["classifier"], 0.1)
        self.assertIsNone(payload["current"]["vlm"])
        # ...but the description sticks to the earlier VLM record.
        self.assertEqual(
            payload["current"]["description"],
            {"text": "earlier scene", "at_t": 10.0, "updated_at": None,
             "categories": {"kissing": 1}, "confidence": 3})

    def test_description_holder_newer_wins_older_loses(self):
        records = [self._desc_record(20.0, "record scene")]
        base = dict(slug="s",
                    started_at="2026-01-01T00:00:00+00:00",
                    updated_at="2026-01-01T00:00:01+00:00")
        newer = {"description": "audit scene", "at_t": 25.0,
                 "updated_at": "2026-01-01T00:00:02+00:00",
                 "categories": {"nudity": 1}, "confidence": 2}
        payload = self.ls.build_scan_state_payload(
            records, description_holder=newer, **base)
        self.assertEqual(payload["current"]["description"]["text"],
                         "audit scene")
        self.assertEqual(payload["current"]["description"]["at_t"], 25.0)
        older = {"text": "stale audit", "at_t": 5.0,
                 "updated_at": "2026-01-01T00:00:02+00:00",
                 "categories": {}, "confidence": 1}
        payload = self.ls.build_scan_state_payload(
            records, description_holder=older, **base)
        self.assertEqual(payload["current"]["description"]["text"],
                         "record scene")

    def test_flagged_includes_review_tier_with_reason(self):
        confirmed = rec(
            10.0, 0.4,
            vlm={"categories": {"kissing": 2}, "confidence": 3,
                 "description": "kiss", "error": None},
            categories={"kissing": 2})
        scalar_review = rec(30.0, 0.4)  # verifier_missing review
        near_miss = rec(
            50.0, 0.4,
            vlm={"categories": {"violence": 2}, "confidence": 3,
                 "description": "fight?", "error": None},
            categories={"violence": 2})
        payload = self.ls.build_scan_state_payload(
            [confirmed, scalar_review, near_miss], slug="s",
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:01+00:00")
        flagged = payload["flagged"]
        self.assertEqual([f["tier"] for f in flagged],
                         ["confirmed", "review", "review"])
        self.assertEqual([f["start"] for f in flagged], [9.0, 29.0, 49.0])
        self.assertEqual(flagged[0]["tags"], ["kissing"])
        self.assertEqual(flagged[0]["category"], "kissing")
        self.assertEqual(flagged[1]["reason"], "verifier_missing")
        self.assertEqual(flagged[1]["tags"], ["nudity"])
        self.assertEqual(flagged[2]["reason"], "verifier_uncertain")
        self.assertEqual(flagged[2]["category"], "violence")
        self.assertEqual(flagged[2]["tags"], ["violence"])
        # found stays confirmed-only for compat.
        self.assertEqual(len(payload["found"]), 1)
        self.assertEqual(payload["found"][0]["tags"], ["kissing"])

    def test_counts_derived_from_records_when_omitted(self):
        payload = self.ls.build_scan_state_payload(
            self._records(), slug="s",
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:01+00:00")
        self.assertEqual(payload["counts"]["scored"], 3)
        self.assertEqual(payload["counts"]["samples"], 3)
        self.assertEqual(payload["counts"]["ad_skipped"], 0)
        self.assertEqual(payload["counts"]["vlm_calls"], 1)
        self.assertEqual(payload["counts"]["vlm_errors"], 0)

    def test_counts_ad_skipped_passthrough(self):
        payload = self.ls.build_scan_state_payload(
            self._records(), slug="s",
            counts={"samples": 10, "scored": 3, "gated": 2,
                    "ad_skipped": 4, "vlm_calls": 1, "vlm_errors": 0})
        self.assertEqual(payload["counts"]["ad_skipped"], 4)
        self.assertEqual(payload["counts"]["samples"], 10)
        self.assertEqual(payload["counts"]["scored"], 3)

    def _valid_frame(self):
        return {"verdict": "safe",
                "data_uri": "data:image/jpeg;base64,abc123",
                "at_t": 20.0,
                "chunk_t": 7.5,
                "updated_at": "2026-01-01T00:00:02+00:00",
                "categories": {"nudity": 0},
                "confidence": 3}

    def test_frame_holder_valid_roundtrip(self):
        frame = self._valid_frame()
        payload = self.ls.build_scan_state_payload(
            self._records(), slug="s", frame_holder=frame,
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:01+00:00")
        self.assertEqual(payload["current"]["frame"], frame)

    def test_frame_holder_invalid_variants_yield_none(self):
        valid = self._valid_frame()
        variants = [
            dict(valid, verdict="dirty"),
            {k: v for k, v in valid.items() if k != "data_uri"},
            dict(valid, data_uri="https://example.com/frame.jpg"),
            dict(valid,
                 data_uri="data:image/jpeg;base64," + "A" * 2_000_000),
            "not-a-dict",
            None,
        ]
        for variant in variants:
            with self.subTest(variant=str(variant)[:60]):
                payload = self.ls.build_scan_state_payload(
                    self._records(), slug="s", frame_holder=variant,
                    started_at="2026-01-01T00:00:00+00:00",
                    updated_at="2026-01-01T00:00:01+00:00")
                self.assertIsNone(payload["current"]["frame"])


class CleanVlmVerdictAndSafeFrameTest(unittest.TestCase):
    def setUp(self):
        self.ls = _load_live_sample(self)

    def _vlm(self, categories, confidence=3, error=None):
        return {"categories": categories, "confidence": confidence,
                "error": error, "description": "scene"}

    def test_is_clean_vlm_verdict_table(self):
        cases = [
            # (label, vlm_result, expected)
            ("all-zero conf3", self._vlm(
                {"nudity": 0, "violence": 0, "gore": 0}), True),
            ("nudity1 near bar2", self._vlm({"nudity": 1}), False),
            ("nudity2 at bar", self._vlm({"nudity": 2}), False),
            ("gore1 near bar2", self._vlm({"gore": 1}), False),
            ("violence1 below near bar3", self._vlm({"violence": 1}), True),
            ("violence2 near bar3", self._vlm({"violence": 2}), False),
            ("conf0", self._vlm({"nudity": 0}, confidence=0), False),
            ("conf None", self._vlm({"nudity": 0}, confidence=None), False),
            ("error present", self._vlm(
                {"nudity": 0}, error="boom"), False),
            ("categories None", self._vlm(None), False),
            ("categories empty", self._vlm({}), False),
            ("sev 99 out of range", self._vlm({"nudity": 99}), False),
            ("sev bool", self._vlm({"nudity": True}), False),
            ("unknown-only", self._vlm({"profanity": 3}), False),
        ]
        for label, result, expected in cases:
            with self.subTest(label=label):
                self.assertIs(
                    self.ls.is_clean_vlm_verdict(result), expected)

    def _pil_image(self, size=(32, 24)):
        try:
            from PIL import Image
        except Exception as exc:
            self.skipTest(f"PIL unavailable: {exc}")
        return Image.new("RGB", size, (10, 20, 30))

    def test_safe_frame_holder_publishes_clean_real_pil(self):
        holder = self.ls.SafeFrameHolder()
        result = self._vlm({"nudity": 0, "violence": 1})
        self.assertTrue(holder.publish(self._pil_image(), result, 12.5))
        frame = holder.holder
        self.assertIsNotNone(frame)
        self.assertEqual(frame["verdict"], "safe")
        self.assertEqual(frame["at_t"], 12.5)
        self.assertEqual(frame["categories"], {"nudity": 0, "violence": 1})
        self.assertEqual(frame["confidence"], 3)
        self.assertIsInstance(frame["updated_at"], str)
        prefix = "data:image/jpeg;base64,"
        self.assertTrue(frame["data_uri"].startswith(prefix))
        decoded = base64.b64decode(
            frame["data_uri"][len(prefix):], validate=True)
        self.assertGreater(len(decoded), 0)

    def test_safe_frame_holder_stores_chunk_t(self):
        holder = self.ls.SafeFrameHolder()
        result = self._vlm({"nudity": 0})
        self.assertTrue(holder.publish(
            self._pil_image(), result, 1680.0, chunk_t=215.0))
        frame = holder.holder
        self.assertEqual(frame["at_t"], 1680.0)
        self.assertEqual(frame["chunk_t"], 215.0)
        # Omitted chunk_t stores None (key always present).
        self.assertTrue(holder.publish(self._pil_image(), result, 1681.0))
        self.assertIsNone(holder.holder["chunk_t"])
        # Normalize: finite passthrough, invalid -> None.
        normalized = self.ls._normalize_frame_holder(
            dict(holder.holder, at_t=1680.0, chunk_t=215.0))
        self.assertEqual(normalized["chunk_t"], 215.0)
        normalized = self.ls._normalize_frame_holder(
            dict(holder.holder, chunk_t="soon"))
        self.assertIsNone(normalized["chunk_t"])

    def test_safe_frame_holder_dirty_does_not_publish(self):
        holder = self.ls.SafeFrameHolder()
        result = self._vlm({"nudity": 2})
        self.assertFalse(holder.publish(self._pil_image(), result, 12.5))
        self.assertIsNone(holder.holder)

    def test_safe_frame_holder_bogus_image_does_not_raise(self):
        holder = self.ls.SafeFrameHolder()
        result = self._vlm({"nudity": 0})
        self.assertFalse(holder.publish(object(), result, 12.5))
        self.assertIsNone(holder.holder)


class AsyncAuditDispatchTest(unittest.TestCase):
    """VLMDescriptionHolder.dispatch: audit classify runs on a daemon
    thread with a copied image; only one audit in flight; the holder
    populates on completion. Stub verifier gated on threading.Events
    (no sleeps; joins bounded at 2s)."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_dispatch_async_populates_holder_and_skips_while_in_flight(self):
        holder = self.ls.VLMDescriptionHolder()
        started = threading.Event()
        release = threading.Event()
        seen_images = []

        class StubVerifier:
            def classify(self, image):
                seen_images.append(image)
                started.set()
                release.wait(timeout=5)  # safety net; released below
                return {"description": "audit scene",
                        "categories": {"kissing": 1},
                        "confidence": 2, "error": None}

        class FakeImage:
            def copy(self):
                return "copied-image"

        results = []

        def on_result(result, at_t):
            results.append((result, at_t))
            holder.update(result, at_t)

        self.assertTrue(
            holder.dispatch(StubVerifier(), FakeImage(), 42.0, on_result))
        # Dispatch returned immediately; worker is blocked in classify.
        self.assertTrue(started.wait(timeout=2))
        self.assertIsNone(holder.holder)
        # A second dispatch while one is in flight is skipped.
        self.assertFalse(
            holder.dispatch(StubVerifier(), FakeImage(), 43.0, on_result))
        thread = holder.thread
        self.assertIsNotNone(thread)
        release.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        # The worker received the COPY, not the caller's image object.
        self.assertEqual(seen_images, ["copied-image"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][1], 42.0)
        self.assertEqual(results[0][0]["description"], "audit scene")
        stored = holder.holder
        self.assertEqual(stored["text"], "audit scene")
        self.assertEqual(stored["at_t"], 42.0)
        self.assertIsInstance(stored["updated_at"], str)
        self.assertEqual(stored["categories"], {"kissing": 1})
        self.assertEqual(stored["confidence"], 2)

    def test_dispatch_again_after_completion(self):
        holder = self.ls.VLMDescriptionHolder()

        class ImmediateVerifier:
            def classify(self, image):
                return {"description": "quick", "categories": {},
                        "confidence": 3, "error": None}

        results = []
        for at_t in (1.0, 2.0):
            def on_result(result, t):
                results.append(t)
                holder.update(result, t)

            self.assertTrue(holder.dispatch(
                ImmediateVerifier(), object(), at_t, on_result))
            thread = holder.thread
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results, [1.0, 2.0])
        self.assertEqual(holder.holder["text"], "quick")
        self.assertEqual(holder.holder["at_t"], 2.0)


    def test_dispatch_async_publishes_safe_frame(self):
        try:
            from PIL import Image
        except Exception as exc:
            self.skipTest(f"PIL unavailable: {exc}")
        frame_holder = self.ls.SafeFrameHolder()
        holder = self.ls.VLMDescriptionHolder(frame_holder=frame_holder)

        class StubVerifier:
            def classify(self, image):
                return {"description": "calm audit scene",
                        "categories": {"nudity": 0},
                        "confidence": 3, "error": None}

        def on_result(result, at_t):
            holder.update(result, at_t)

        image = Image.new("RGB", (16, 16), (0, 128, 0))
        self.assertTrue(
            holder.dispatch(StubVerifier(), image, 1042.0, on_result,
                            chunk_t=42.0))
        thread = holder.thread
        self.assertIsNotNone(thread)
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        frame = frame_holder.holder
        self.assertIsNotNone(frame)
        self.assertEqual(frame["verdict"], "safe")
        self.assertEqual(frame["at_t"], 1042.0)
        self.assertEqual(frame["chunk_t"], 42.0)
        self.assertTrue(frame["data_uri"].startswith(
            "data:image/jpeg;base64,"))


class AsyncVerdictAttachTest(unittest.TestCase):
    """C16: an async verdict completing before the caller appends
    its record must be queued and applied at the append site, not
    dropped by a bounds check."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_attaches_immediately_when_record_exists(self):
        records = [{"t": 1.0, "vlm": None, "categories": None}]
        pending = {}
        result = {"categories": {"kissing": 2}, "error": None}
        self.assertTrue(self.ls._queue_or_attach_async_verdict(
            records, pending, 0, result))
        self.assertEqual(records[0]["vlm"], result)
        self.assertEqual(records[0]["categories"], {"kissing": 2})
        self.assertEqual(pending, {})

    def test_queues_when_completion_beats_append_then_drains(self):
        records = []
        pending = {}
        result = {"categories": {"nudity": 0}, "error": None}
        # Worker finished first: seq 0 has no record yet.
        self.assertFalse(self.ls._queue_or_attach_async_verdict(
            records, pending, 0, result))
        self.assertEqual(pending, {0: result})
        # Still missing: drain applies nothing.
        self.assertEqual(
            self.ls._drain_pending_async_verdicts(records, pending), 0)
        records.append({"t": 1.0, "vlm": None, "categories": None})
        self.assertEqual(
            self.ls._drain_pending_async_verdicts(records, pending), 1)
        self.assertEqual(records[0]["vlm"], result)
        self.assertEqual(records[0]["categories"], {"nudity": 0})
        self.assertEqual(pending, {})

    def test_none_result_attaches_none_fields(self):
        records = [{"t": 1.0, "vlm": {"old": 1}, "categories": {"x": 1}}]
        pending = {}
        self.assertTrue(self.ls._queue_or_attach_async_verdict(
            records, pending, 0, None))
        self.assertIsNone(records[0]["vlm"])
        self.assertIsNone(records[0]["categories"])


class DetectAdSnapshotTest(unittest.TestCase):
    """detect_ad_snapshot: Python port of filter-extension core.js
    detectAd() (mirrors its test table; bare "Ad" is NOT a signal)."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_table(self):
        # (label, snapshot, is_ad, reason_or_"text:" prefix)
        cases = [
            ("ad 1 of 2", {"text": "Ad 1 of 2"}, True, "text:ad 1 of 2"),
            ("ad 1/3 countdown", {"text": "Ad 1/3 · 0:15"},
             True, "text:"),
            ("ad bullet countdown", {"text": "Ad • 0:07"},
             True, "text:"),
            ("will resume", {"text": "Your video will resume in 5"},
             True, "text:your video will resume"),
            ("ads remaining", {"text": "2 ads remaining"},
             True, "text:ads remaining"),
            ("title Ad Astra", {"text": "Ad Astra — now playing"},
             False, None),
            ("bare Ad", {"text": "Ad"}, False, None),
            ("player-ad class", {"classNames": "player-ad-container dark"},
             True, "class:ad"),
            ("benign classes", {"classNames": "loading header shadow"},
             False, None),
            ("selector hit", {"text": "a calm scene",
                              "adSelectorHit": True},
             True, "selector"),
            ("empty dict", {}, False, None),
            ("none snapshot", None, False, None),
        ]
        for label, snapshot, expected, reason in cases:
            with self.subTest(label=label):
                is_ad, got_reason = self.ls.detect_ad_snapshot(snapshot)
                self.assertIs(is_ad, expected)
                if reason is not None and reason.startswith("text:") \
                        and reason.endswith("text:"):
                    self.assertTrue(
                        got_reason is not None
                        and got_reason.startswith("text:"),
                        f"{label}: reason={got_reason!r}")
                else:
                    self.assertEqual(got_reason, reason)


class BudgetElapsedTest(unittest.TestCase):
    """_budget_elapsed: ad-skipped wall time must not count toward
    the --seconds sampling budget (a pod inside a refine window
    previously burned the whole window budget)."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_no_excluded_is_plain_wall_elapsed(self):
        self.assertEqual(self.ls._budget_elapsed(100.0, 40.0, 0.0), 60.0)

    def test_excluded_ad_time_subtracted(self):
        self.assertEqual(self.ls._budget_elapsed(100.0, 40.0, 45.0), 15.0)

    def test_never_negative(self):
        self.assertEqual(self.ls._budget_elapsed(50.0, 40.0, 99.0), 0.0)


class ChunkAdTrackerTest(unittest.TestCase):
    """ChunkAdTracker: provisional constant-short-duration chunk
    heuristic (tracker-style) gated on frozen-pres evidence, chunk-
    local samples only."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_constant_short_dur_ad_from_second_sample(self):
        # Constant short dur AND frozen pres_now: ad once the frozen
        # span reaches >=5 chunk-seconds with >=2 readings.
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(20.0, 50.08, pres_now=1000))
        self.assertFalse(tracker.update(22.0, 50.08, pres_now=1000))
        self.assertFalse(tracker.update(24.0, 50.08, pres_now=1000))
        self.assertTrue(tracker.update(25.5, 50.08, pres_now=1000))

    def test_constant_short_content_segment_advancing_pres_is_not_ad(self):
        # Regression (live bug): a legitimate short CONTENT segment
        # reports a constant ~80s asset duration from its first tick --
        # indistinguishable by (t, dur) from an ad spot -- but its
        # pres_now ADVANCES with t, so it must never be skipped.
        tracker = self.ls.ChunkAdTracker()
        for i in range(12):
            t = 21.0 + 5.0 * i
            pres_now = 1408.0 + (t - 21.0)
            self.assertFalse(
                tracker.update(t, 80.117, pres_now=pres_now),
                f"t={t} pres_now={pres_now}")

    def test_constant_short_dur_without_pres_now_is_not_ad(self):
        # Duration never votes alone: with no pres_now readings the
        # frozen-evidence requirement can never be met.
        tracker = self.ls.ChunkAdTracker()
        for t in (20.0, 22.0, 26.0, 30.0):
            self.assertFalse(
                tracker.update(t, 50.08, pres_now=None), f"t={t}")

    def test_frozen_pres_requires_current_tick_reading(self):
        # A stale anchor (slider unmounted this tick) is not frozen
        # evidence; a fresh equal reading at >=5 chunk-seconds is.
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(20.0, 50.08, pres_now=1000))
        self.assertFalse(tracker.update(22.0, 50.08, pres_now=1000))
        self.assertFalse(tracker.update(26.0, 50.08, pres_now=None))
        self.assertTrue(tracker.update(27.0, 50.08, pres_now=1000))

    def test_frozen_pres_but_growing_dur_is_content(self):
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(20.0, 50.0, pres_now=1000))
        self.assertFalse(tracker.update(22.0, 506.0, pres_now=1000))
        # Frozen span reached, but dur grew past the constant-short rule.
        self.assertFalse(tracker.update(26.0, 506.0, pres_now=1000))
        self.assertFalse(tracker.update(30.0, 506.0, pres_now=1000))
        self.assertEqual(tracker.chunk["dur_first"], 50.0)
        self.assertEqual(tracker.chunk["dur_max"], 506.0)

    def test_boundary_reset_clears_pres_anchor(self):
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(20.0, 50.08, pres_now=1000))
        self.assertTrue(tracker.update(26.0, 50.08, pres_now=1000))
        # t drop 26 -> 0 (>25s): new chunk; anchor reset even though
        # pres_now carries the same value, so frozen evidence must be
        # re-earned (>=5 chunk-seconds) in the new chunk.
        self.assertFalse(tracker.update(0.0, 50.08, pres_now=1000))
        self.assertEqual(tracker.chunk_index, 1)
        self.assertFalse(tracker.update(4.0, 50.08, pres_now=1000))
        self.assertTrue(tracker.update(5.5, 50.08, pres_now=1000))

    def test_growing_dur_is_content(self):
        tracker = self.ls.ChunkAdTracker()
        for t, dur in [(10.0, 30.0), (11.0, 100.0), (12.0, 300.0),
                       (13.0, 300.0)]:
            self.assertFalse(tracker.update(t, dur), f"t={t} dur={dur}")
        self.assertEqual(tracker.chunk["dur_first"], 30.0)
        self.assertEqual(tracker.chunk["dur_max"], 300.0)

    def test_none_dur_first_chunk_is_never_ad_by_duration(self):
        # Regression (live relaunch): episode-start content chunk 0
        # legitimately reports dur=None with t_min~=20 (swap-in), which
        # the broadcast tracker's mid-stream dur-None presumption
        # misclassifies as an ad and skips ~240s of real content. The
        # DOM probe is the dur-None ad signal; duration never votes
        # until finite.
        tracker = self.ls.ChunkAdTracker()
        for t in (22.0, 22.4, 22.8, 100.0, 241.0):
            self.assertFalse(tracker.update(t, None), f"t={t}")

    def test_none_dur_later_chunk_is_not_ad(self):
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(100.0, None))
        self.assertFalse(tracker.update(101.0, None))
        # t drop >25s -> chunk_index 1; dur-None never votes anyway.
        self.assertFalse(tracker.update(25.0, None))
        self.assertEqual(tracker.chunk_index, 1)
        self.assertFalse(tracker.update(26.0, None))
        self.assertFalse(tracker.update(27.0, None))

    def test_constant_dur_but_t_past_dur_is_content(self):
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(20.0, 50.0, pres_now=1000))
        self.assertTrue(tracker.update(30.0, 50.0, pres_now=1000))
        self.assertTrue(tracker.update(50.0, 50.0, pres_now=1000))
        # t_max 56 > dur_max + 5: the chunk grew, not still that ad.
        self.assertFalse(tracker.update(56.0, 50.0, pres_now=1000))

    def test_boundary_drop_resets_chunk(self):
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(100.0, 300.0))
        self.assertFalse(tracker.update(101.0, 300.0))
        self.assertEqual(tracker.chunk_index, 0)
        self.assertEqual(tracker.chunk["samples"], 2)
        self.assertFalse(tracker.update(50.0, 200.0))
        self.assertEqual(tracker.chunk_index, 1)
        self.assertEqual(tracker.chunk["samples"], 1)
        self.assertEqual(tracker.chunk["t_min"], 50.0)
        self.assertEqual(tracker.chunk["t_max"], 50.0)
        self.assertEqual(tracker.chunk["dur_first"], 200.0)
        self.assertEqual(tracker.chunk["dur_max"], 200.0)
        self.assertEqual(tracker.last_t, 50.0)

    def test_non_finite_t_does_not_update(self):
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(20.0, 50.0))
        self.assertFalse(tracker.update(None, 50.0))
        self.assertFalse(tracker.update(float("nan"), 50.0))
        self.assertEqual(tracker.chunk["samples"], 1)
        self.assertEqual(tracker.last_t, 20.0)


class EpisodeEndReachedTest(unittest.TestCase):
    """episode_end_reached: presentation-end only (pres slider), never
    a chunk end / missing slider / invalid fields."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_table(self):
        cases = [
            # (label, state, expected)
            ("final chunk at pres end",
             {"t": 30.0, "dur": 30.0, "ended": True,
              "pres_now": 2562.0, "pres_max": 2562.0}, True),
            ("mid chunk end (t~dur, pres far from max)",
             {"t": 300.0, "dur": 300.0, "ended": True,
              "pres_now": 900.0, "pres_max": 2562.0}, False),
            ("pres_now None",
             {"pres_now": None, "pres_max": 2562.0}, False),
            ("pres_max None",
             {"pres_now": 2562.0, "pres_max": None}, False),
            ("missing pres fields", {"t": 10.0, "ended": False}, False),
            ("within 5 of max",
             {"pres_now": 2558.0, "pres_max": 2562.0}, True),
            ("exactly 5 below max",
             {"pres_now": 2557.0, "pres_max": 2562.0}, True),
            ("10 below max",
             {"pres_now": 2552.0, "pres_max": 2562.0}, False),
            ("bool pres_now",
             {"pres_now": True, "pres_max": 2562.0}, False),
            ("bool pres_max",
             {"pres_now": 2562.0, "pres_max": True}, False),
            ("string pres_now",
             {"pres_now": "2562", "pres_max": 2562.0}, False),
            ("string pres_max",
             {"pres_now": 2562.0, "pres_max": "2562"}, False),
            ("nan pres_now",
             {"pres_now": float("nan"), "pres_max": 2562.0}, False),
            ("inf pres_max",
             {"pres_now": 2562.0, "pres_max": float("inf")}, False),
            ("zero pres_max",
             {"pres_now": 0.0, "pres_max": 0.0}, False),
            ("negative pres_max",
             {"pres_now": -1.0, "pres_max": -1.0}, False),
            ("none state", None, False),
            ("non-dict state", [2562.0, 2562.0], False),
        ]
        for label, state, expected in cases:
            with self.subTest(label=label):
                self.assertIs(self.ls.episode_end_reached(state), expected)


class EpisodeTransitionTest(unittest.TestCase):
    """_asset_uuid_from_url / episode_transition: a play-mode scan must
    stop when autoplay swaps to the next episode's asset (or the pres
    clock resets from episode end to the next episode's start), instead
    of rolling into and recording the next episode."""

    UUID_A = "1a2b3c4d-5e6f-4a5b-8c7d-9e0f1a2b3c4d"
    UUID_B = "00112233-4455-6677-8899-aabbccddeeff"
    PLAY_A = "https://www.disneyplus.com/play/" + UUID_A
    PLAY_B = "https://www.disneyplus.com/play/" + UUID_B

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_state_expr_carries_url(self):
        self.assertIn("url: location.href", self.ls.STATE_EXPR)

    def test_asset_uuid_from_url(self):
        cases = [
            ("play url", self.PLAY_A, self.UUID_A),
            ("browse entity url",
             "https://www.disneyplus.com/browse/entity/" + self.UUID_B,
             self.UUID_B),
            ("uuid with query/fragment",
             self.PLAY_A + "?x=1#frag", self.UUID_A),
            ("uppercase normalized lower",
             "https://www.disneyplus.com/play/" + self.UUID_A.upper(),
             self.UUID_A),
            ("no uuid",
             "https://www.disneyplus.com/play/some-slug", None),
            ("empty string", "", None),
            ("None", None, None),
            ("non-str int", 12345, None),
            ("non-str list", [self.PLAY_A], None),
            ("non-str dict", {"url": self.PLAY_A}, None),
            ("non-str bytes",
             ("https://www.disneyplus.com/play/" + self.UUID_A).encode(),
             None),
        ]
        for label, url, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(
                    self.ls._asset_uuid_from_url(url), expected)

    def test_episode_transition_table(self):
        cases = [
            # (label, prev_url, url, prev_pres_now, pres_now, pres_max,
            #  expected)
            ("same uuid, pres advancing",
             self.PLAY_A, self.PLAY_A, 1000.0, 1010.0, 2562.0, False),
            ("different uuid, pres fields None",
             self.PLAY_A, self.PLAY_B, None, None, None, True),
            ("different uuid, pres not reset",
             self.PLAY_A, self.PLAY_B, 2500.0, 2510.0, 2562.0, True),
            ("pres reset from near end, same asset",
             self.PLAY_A, self.PLAY_A, 2500.0, 30.0, 2562.0, True),
            ("pres reset, urls carry no uuid",
             None, None, 2500.0, 30.0, 2562.0, True),
            ("mid-episode seek back, same asset",
             self.PLAY_A, self.PLAY_A, 2000.0, 30.0, 2562.0, False),
            ("prev_pres None",
             self.PLAY_A, self.PLAY_A, None, 30.0, 2562.0, False),
            ("pres_now None",
             self.PLAY_A, self.PLAY_A, 2500.0, None, 2562.0, False),
            ("prev_pres and pres_now None",
             self.PLAY_A, self.PLAY_A, None, None, 2562.0, False),
            ("pres_max missing",
             self.PLAY_A, self.PLAY_A, 2500.0, 30.0, None, False),
            ("bool prev_pres_now",
             self.PLAY_A, self.PLAY_A, True, 30.0, 2562.0, False),
            ("bool pres_now",
             self.PLAY_A, self.PLAY_A, 2500.0, True, 2562.0, False),
            ("bool pres_max",
             self.PLAY_A, self.PLAY_A, 2500.0, 30.0, True, False),
            ("first tick: prev_url None",
             None, self.PLAY_A, None, None, None, False),
            ("uuid only in current url",
             "https://www.disneyplus.com/play/some-slug", self.PLAY_B,
             None, None, None, False),
            ("uuid only in prev url",
             self.PLAY_A, "https://www.disneyplus.com/play/some-slug",
             None, None, None, False),
            ("non-str urls, no pres reset",
             12345, 67890, 1000.0, 1010.0, 2562.0, False),
            ("nan pres_now",
             self.PLAY_A, self.PLAY_A, 2500.0, float("nan"), 2562.0,
             False),
            ("prev exactly pres_max-300, pres_now 299",
             self.PLAY_A, self.PLAY_A, 2262.0, 299.0, 2562.0, True),
            ("prev just below pres_max-300",
             self.PLAY_A, self.PLAY_A, 2261.0, 30.0, 2562.0, False),
            ("pres_now exactly 300 is not a reset",
             self.PLAY_A, self.PLAY_A, 2500.0, 300.0, 2562.0, False),
            # C5: short presentation (pres_max < 300): prev near its
            # "end" (max-300 < 0) and now < 300 both hold on ordinary
            # advancing ticks -- only a backward reset counts.
            ("short pres advancing normally is not a reset",
             self.PLAY_A, self.PLAY_A, 150.0, 160.0, 200.0, False),
            ("short pres backward reset",
             self.PLAY_A, self.PLAY_A, 150.0, 20.0, 200.0, True),
            ("short pres second tick from start",
             self.PLAY_A, self.PLAY_A, 2.0, 4.0, 200.0, False),
        ]
        for label, prev_url, url, prev_pres, pres_now, pres_max, \
                expected in cases:
            with self.subTest(label=label):
                self.assertIs(
                    self.ls.episode_transition(
                        prev_url, url, prev_pres, pres_now, pres_max),
                    expected)


class HideChromeExprTest(unittest.TestCase):
    """HIDE_CHROME_EXPR: player chrome must be hidden before every
    capture, or seek bar / icons / timestamps burn into safe-shot
    thumbnails and VLM/classifier input frames."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_hide_chrome_expr_rules(self):
        expr = self.ls.HIDE_CHROME_EXPR
        for needle in (".controls-footer", "pointer-events:none",
                       "cursor:none", "data-syft-hide",
                       "MAIN-APP-CONTROLS-OVERLAY"):
            with self.subTest(needle=needle):
                self.assertIn(needle, expr)
        # Overlay-host scrim rule lives in the host's shadow root.
        self.assertIn(":host::before", expr)
        self.assertIn(":host::after", expr)

    def test_run_hides_chrome_at_both_capture_sites(self):
        # C7: counting hides/captures does not prove ordering --
        # both hides could precede one capture while another stays
        # unprotected. Require a hide in the source segment between
        # each capture and the previous capture (or the top), i.e.
        # every capture site is preceded by its own hide.
        source = inspect.getsource(self.ls.run)
        hides = [m.start() for m in re.finditer(
            re.escape("await _hide_chrome(cdp)"), source)]
        captures = [m.start() for m in re.finditer(
            re.escape("Page.captureScreenshot"), source)]
        self.assertGreaterEqual(len(hides), 2)
        self.assertGreaterEqual(len(captures), 2)
        for i, cap in enumerate(captures):
            lo = captures[i - 1] if i else -1
            with self.subTest(capture_index=i):
                self.assertTrue(
                    any(lo < h < cap for h in hides),
                    "capture site %d has no _hide_chrome before it "
                    "since the previous capture" % i)


class SustainedEndedStopTest(unittest.TestCase):
    """C18: the play-mode sustained-ended fallback needs BOTH 60
    consecutive ticks AND >=30s wall-clock -- at --interval 0, 60
    ticks elapse in well under a second."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_table(self):
        cases = [
            # (label, streak, ended_since, now, expected)
            ("interval-0 burst: 60 ticks in 5s", 60, 100.0, 105.0, False),
            ("60 ticks over exactly 30s", 60, 100.0, 130.0, True),
            ("60 ticks over 45s", 60, 100.0, 145.0, True),
            ("59 ticks over 60s", 59, 100.0, 160.0, False),
            ("600 ticks over 29s", 600, 100.0, 129.0, False),
            ("zero streak", 0, 100.0, 200.0, False),
            ("no ended_since", 60, None, 200.0, False),
            ("now None", 60, 100.0, None, False),
            ("nan since", 60, float("nan"), 200.0, False),
            ("bool streak", True, 100.0, 200.0, False),
            ("string streak", "60", 100.0, 200.0, False),
        ]
        for label, streak, since, now, expected in cases:
            with self.subTest(label=label):
                self.assertIs(
                    self.ls.sustained_ended_stop(streak, since, now),
                    expected)


class PresOffsetTrackerTest(unittest.TestCase):
    """PresOffsetTracker: anchor pres_now - t, carry within a chunk,
    invalidate on a >25s t drop (chunk boundary) until re-anchored."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_anchors_from_pres_now_same_tick(self):
        tracker = self.ls.PresOffsetTracker()
        # Anchored same tick: pres estimate == pres_now exactly.
        self.assertEqual(tracker.update(198.0, 195.0), 195.0)

    def test_carries_within_chunk_when_pres_now_missing(self):
        tracker = self.ls.PresOffsetTracker()
        self.assertEqual(tracker.update(198.0, 195.0), 195.0)
        self.assertEqual(tracker.update(208.0, None), 205.0)
        self.assertEqual(tracker.update(210.0, float("nan")), 207.0)

    def test_within_chunk_backward_seek_keeps_offset(self):
        tracker = self.ls.PresOffsetTracker()
        self.assertEqual(tracker.update(198.0, 195.0), 195.0)
        self.assertEqual(tracker.update(208.0, None), 205.0)
        # Drop of 8s (<= 25s) is a within-chunk seek, not a boundary.
        self.assertEqual(tracker.update(200.0, None), 197.0)

    def test_drop_over_25_without_pres_now_invalidates_until_reanchor(self):
        tracker = self.ls.PresOffsetTracker()
        self.assertEqual(tracker.update(300.0, 1000.0), 1000.0)
        self.assertIsNone(tracker.update(200.0, None))
        self.assertIsNone(tracker.update(210.0, None))
        self.assertEqual(tracker.update(220.0, 1200.0), 1200.0)

    def test_drop_with_pres_now_reanchors_same_tick(self):
        tracker = self.ls.PresOffsetTracker()
        self.assertEqual(tracker.update(300.0, 1000.0), 1000.0)
        # New chunk start with pres_now present: re-anchor same tick.
        self.assertEqual(tracker.update(50.0, 800.0), 800.0)
        self.assertEqual(tracker.update(60.0, None), 810.0)

    def test_none_t_returns_none_and_does_not_change_state(self):
        tracker = self.ls.PresOffsetTracker()
        self.assertEqual(tracker.update(198.0, 195.0), 195.0)
        self.assertIsNone(tracker.update(None, 9999.0))
        self.assertIsNone(tracker.update(float("nan"), 9999.0))
        self.assertIsNone(tracker.update(True, 9999.0))
        # Offset/last_t untouched by the invalid ticks above.
        self.assertEqual(tracker.update(208.0, None), 205.0)

    def test_bool_pres_now_ignored(self):
        # _finite_number rejects bool, so True never anchors.
        tracker = self.ls.PresOffsetTracker()
        self.assertIsNone(tracker.update(100.0, True))
        self.assertEqual(tracker.update(100.0, 90.0), 90.0)
        self.assertEqual(tracker.update(110.0, True), 100.0)


class PresTimeRecordAndBuilderTest(unittest.TestCase):
    """pres_t on records + presentation-true scan-state display times."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_make_record_pres_t_rounded_and_default_none(self):
        state = {"t": 215.0, "dur": 300.0}
        result = {"score": 0.1, "hits": []}
        record = self.ls._make_record(
            state, 215.0, result, 1.0, None, False, "play",
            pres_t=1680.1234)
        self.assertEqual(record["t"], 215.0)  # chunk-local, unchanged
        self.assertEqual(record["pres_t"], 1680.123)
        default = self.ls._make_record(
            state, 215.0, result, 1.0, None, False, "play")
        self.assertIn("pres_t", default)
        self.assertIsNone(default["pres_t"])
        for bad in ("1680", True, float("nan"), float("inf"), None):
            with self.subTest(pres_t=bad):
                record = self.ls._make_record(
                    state, 215.0, result, 1.0, None, False, "play",
                    pres_t=bad)
                self.assertIsNone(record["pres_t"])

    def _pres_records(self, pres_values):
        scalar = rec(215.0, 0.9,
                     hits=[{"label": "FEMALE_BREAST_EXPOSED",
                            "score": 0.9}], shot=True)
        vlm_rec = rec(225.0, 0.4,
                      hits=[{"label": "BUTTOCKS_EXPOSED", "score": 0.5}],
                      vlm={"categories": {"nudity": 2, "gore": 3},
                           "confidence": 2, "description": "bad scene",
                           "error": None},
                      categories={"nudity": 2, "gore": 3})
        records = [scalar, vlm_rec]
        for record, pres_t in zip(records, pres_values):
            if pres_t is not None:
                record["pres_t"] = pres_t
        return records

    def test_builder_spans_and_description_use_pres_t(self):
        records = self._pres_records([1680.0, 1690.0])
        payload = self.ls.build_scan_state_payload(
            records, slug="s",
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:01+00:00")
        self.assertEqual(
            [(f["start"], f["end"]) for f in payload["found"]],
            [(1679.0, 1681.0), (1689.0, 1691.0)])
        self.assertEqual(
            [(f["start"], f["end"]) for f in payload["flagged"]],
            [(1679.0, 1681.0), (1689.0, 1691.0)])
        self.assertEqual(
            payload["current"]["description"]["at_t"], 1690.0)
        # Display copies only: originals keep chunk-local t.
        self.assertEqual([r["t"] for r in records], [215.0, 225.0])

    def test_builder_without_pres_t_falls_back_to_chunk_t(self):
        records = self._pres_records([None, None])
        payload = self.ls.build_scan_state_payload(
            records, slug="s",
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:01+00:00")
        self.assertEqual(
            [(f["start"], f["end"]) for f in payload["found"]],
            [(214.0, 216.0), (224.0, 226.0)])
        self.assertEqual(
            payload["current"]["description"]["at_t"], 225.0)

    def test_builder_invalid_pres_t_falls_back_to_chunk_t(self):
        records = self._pres_records([float("nan"), True])
        payload = self.ls.build_scan_state_payload(
            records, slug="s",
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:01+00:00")
        self.assertEqual(payload["found"][0]["start"], 214.0)
        self.assertEqual(
            payload["current"]["description"]["at_t"], 225.0)


class ScanStateWriterTest(unittest.TestCase):
    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_atomic_write_roundtrip_and_no_tmp_left(self):
        payload = self.ls.build_scan_state_payload(
            [rec(10.0, 0.9)], slug="w",
            started_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:01+00:00")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "nested" / "w.scan-state.json"
            self.ls.write_scan_state(path, payload)
            self.assertTrue(path.exists())
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             payload)
            self.assertFalse(Path(str(path) + ".tmp").exists())
            # Second write replaces cleanly (os.replace semantics).
            payload2 = dict(payload, phase="localize")
            self.ls.write_scan_state(path, payload2)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8"))["phase"],
                "localize")


class VlmAsyncSourceTest(unittest.TestCase):
    """--vlm-async wiring (source-level: a behavioral test would need
    run() against a live CDP session). Contract: opt-in store_true flag,
    SIGTERM/SIGINT drain via stop_event, per-tick writes skipped only
    in async mode, and a post-loop join+flush of buffered records."""

    def test_vlm_async_flag_and_drain_wiring(self):
        source = (Path(__file__).resolve().parent
                  / "live_sample.py").read_text(encoding="utf-8")
        self.assertIn('"--vlm-async", action="store_true"', source)
        self.assertIn('getattr(args, "vlm_async", False)', source)
        self.assertIn("add_signal_handler(_sig, stop_event.set)", source)
        self.assertIn("signal.SIGTERM", source)
        self.assertIn("signal.SIGINT", source)
        self.assertIn("stop_event.is_set()", source)
        # Deferred writes: both record sites guard the per-tick write.
        self.assertEqual(source.count("if not vlm_async:"), 2)
        self.assertIn("_worker.join(timeout=30)", source)
        # C16: completions queue-or-attach under vlm_lock; both
        # append sites + the post-loop drain apply queued verdicts.
        self.assertIn("_queue_or_attach_async_verdict(", source)
        self.assertGreaterEqual(
            source.count("_drain_pending_async_verdicts("), 3)
        # C17: scan-state is rewritten after the worker join (final
        # safe-frame verdict) using the last tick's snapshot, which
        # both loops maintain.
        self.assertEqual(source.count("last_tick_state = state"), 2)
        join_at = source.index("_worker.join(timeout=30)")
        rewrite_at = source.index("write_state(last_tick_state)")
        self.assertGreater(rewrite_at, join_at)


class ScanTitleRefineWiringTest(unittest.TestCase):
    """scan_title.sh auto-refine wiring (source-level, like the
    vlm_async wiring test -- the script itself needs a guest VM):
    C6 passes the resolved ASSET_ID so refine_window's URL guard
    is active; C8 tracks refine+summary success before the refine
    report is advertised."""

    def setUp(self):
        self.source = (Path(__file__).resolve().parent
                       / "scan_title.sh").read_text(encoding="utf-8")

    def test_refine_passes_asset_uuid(self):
        self.assertIn('--asset-uuid "$ASSET_ID"', self.source)

    def test_refine_report_only_advertised_on_success(self):
        self.assertIn("REFINE_OK=0", self.source)
        self.assertIn("REFINE_OK=1", self.source)
        # Both the in-branch report log and the final summary gate
        # on REFINE_OK.
        self.assertGreaterEqual(
            self.source.count('[ "$REFINE_OK" = 1 ]'), 2)
        self.assertIn("no refine report advertised", self.source)
        self.assertIn("no refine report", self.source)


if __name__ == "__main__":
    unittest.main()
