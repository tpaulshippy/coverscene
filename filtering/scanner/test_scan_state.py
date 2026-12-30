"""Unit tests for the live_sample scan-state payload builder + atomic
writer (synthetic records only, no CDP / guest / classifier).

Run from the repo root:
    python3 -m unittest discover -s filtering/scanner -p 'test_scan_state.py'
"""

import base64
import importlib
import json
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
            holder.dispatch(StubVerifier(), image, 42.0, on_result))
        thread = holder.thread
        self.assertIsNotNone(thread)
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        frame = frame_holder.holder
        self.assertIsNotNone(frame)
        self.assertEqual(frame["verdict"], "safe")
        self.assertEqual(frame["at_t"], 42.0)
        self.assertTrue(frame["data_uri"].startswith(
            "data:image/jpeg;base64,"))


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
    heuristic (tracker-style), chunk-local samples only."""

    def setUp(self):
        self.ls = _load_live_sample(self)

    def test_constant_short_dur_ad_from_second_sample(self):
        tracker = self.ls.ChunkAdTracker()
        self.assertFalse(tracker.update(20.0, 50.08))
        self.assertTrue(tracker.update(20.4, 50.08))
        self.assertTrue(tracker.update(20.8, 50.08))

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
        self.assertFalse(tracker.update(20.0, 50.0))
        self.assertTrue(tracker.update(30.0, 50.0))
        self.assertTrue(tracker.update(50.0, 50.0))
        # t_max 56 > dur_max + 5: the chunk grew, not still that ad.
        self.assertFalse(tracker.update(56.0, 50.0))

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


if __name__ == "__main__":
    unittest.main()
