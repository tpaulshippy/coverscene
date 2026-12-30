"""Synthetic tests for qa_frames pure helpers (no playback, no frames)."""

import unittest

try:
    from filtering.scanner.qa_frames import (build_qa_summary, certainty_fields,
                                        estimate_content_t, is_clean,
                                        manifest_payload, nearest_capture,
                                        qa_targets)
except ImportError:  # run as a plain script directory
    from qa_frames import (build_qa_summary, certainty_fields,
                           estimate_content_t, is_clean, manifest_payload,
                           nearest_capture, qa_targets)


def rec(t, dur, classifier=0.0):
    return {"t": t, "dur": dur, "classifier": classifier, "verifier": None}


class TestQaFrames(unittest.TestCase):
    def test_targets_are_outside_windows(self):
        windows = [{"start": 100.0, "end": 110.0, "kinds": {"review"}},
                   {"start": 3.0, "end": 5.0, "kinds": {"confirmed"}}]
        targets = qa_targets(windows)
        # Window 1's before-target (3-6 < 0) is clamped away.
        self.assertEqual(
            [(t["window"], t["kind"], t["t"]) for t in targets],
            [(1, "after", 11.0), (0, "before", 94.0), (0, "after", 116.0)])
        for target in targets:
            win = windows[target["window"]]
            if target["kind"] == "before":
                self.assertLess(target["t"], win["start"])
            else:
                self.assertGreater(target["t"], win["end"])

    def test_manifest_payload_is_serializable(self):
        import json

        payload = manifest_payload(
            {"asset_id": "x"},
            [{"start": 1.0, "end": 2.0, "kinds": {"review", "confirmed"}}],
            [{"window": 0, "kind": "before", "t": 0.5}],
        )
        decoded = json.loads(json.dumps(payload))
        self.assertEqual(decoded["windows"][0]["kinds"],
                         ["confirmed", "review"])

    def test_nearest_capture_jump_over(self):
        # Ad-gap jump: prev tick 11s before target, current 39s after.
        self.assertEqual(nearest_capture(1480.0, 1530.0, 1491.7),
                         ("prev", 1480.0))
        # Current tick nearer.
        self.assertEqual(nearest_capture(1470.0, 1500.0, 1491.7),
                         ("cur", 1500.0))
        # No prev candidate (jump straight out of an ad chunk).
        self.assertEqual(nearest_capture(None, 1500.0, 1491.7),
                         ("cur", 1500.0))
        # Both too far: missed.
        self.assertIsNone(nearest_capture(1400.0, 1600.0, 1491.7))

    def test_certainty_fields(self):
        self.assertEqual(certainty_fields(0.0),
                         {"exposed_pct": 0.0, "clean_pct": 100.0})
        self.assertEqual(certainty_fields(0.2816),
                         {"exposed_pct": 28.2, "clean_pct": 71.8})
        self.assertEqual(certainty_fields(None),
                         {"exposed_pct": None, "clean_pct": None})

    def test_build_qa_summary_shows_certainty(self):
        windows = [{"start": 100.0, "end": 110.0, "kinds": {"review"}}]
        captures = [
            {"window": 0, "kind": "before", "t": 94.0, "captured_t": 93.5,
             "score": 0.0, "exposed_pct": 0.0, "clean_pct": 100.0,
             "file": "w00-before.jpg", "saved_frame": True},
            {"window": 0, "kind": "after", "t": 116.0, "captured_t": 116.5,
             "score": 0.28, "exposed_pct": 28.0, "clean_pct": 72.0,
             "file": "w00-after.jpg", "saved_frame": False},
        ]
        md = build_qa_summary("asset-x", windows, captures)
        self.assertIn("clean certainty 100.0%", md)
        self.assertIn("exposed 28.0%", md)
        self.assertIn("clean certainty 72.0%", md)
        self.assertIn("BLACK PLACEHOLDER", md)

    def test_is_clean_gate(self):
        self.assertTrue(is_clean(0.0))
        self.assertTrue(is_clean(0.079))
        self.assertFalse(is_clean(0.08))
        self.assertFalse(is_clean(0.9))
        self.assertFalse(is_clean(None))

    def test_estimate_none_during_ad(self):
        records = [rec(t, 50.0 + t * 0.5) for t in (0, 50, 100)]  # content
        records += [rec(t, 50.0) for t in (0, 25, 49)]            # ad
        self.assertIsNone(estimate_content_t(records))
        records += [rec(t, 50.0 + t) for t in (0, 10)]            # content 2
        # Offset after chunk 1 (dur_max 100) + local t 10.
        self.assertEqual(estimate_content_t(records), 110.0)


if __name__ == "__main__":
    unittest.main()
