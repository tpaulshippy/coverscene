"""Synthetic tests for report.py (no real frames or assets)."""

import unittest

try:
    from filtering.scanner.report import build_report, mmss, suggested_windows
except ImportError:  # run as a plain script directory
    from report import build_report, mmss, suggested_windows


def rec(t, score, labels=()):
    return {"t": t, "classifier": score, "verifier": None,
            "hits": [{"label": label, "score": score} for label in labels]}


class TestReport(unittest.TestCase):
    def test_mmss(self):
        self.assertEqual(mmss(0), "0:00")
        self.assertEqual(mmss(65), "1:05")
        self.assertEqual(mmss(3600), "60:00")

    def test_suggested_windows_merge_gap_20(self):
        asset = {
            "intervals": [{"start": 100.0, "end": 102.0, "tags": ["gore"]}],
            "review": [{"start": 115.0, "end": 117.0,
                        "tags": ["nudity", "gore"]},
                       {"start": 200.0, "end": 202.0, "tags": []}],
        }
        windows = suggested_windows(asset)
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0]["kinds"], {"confirmed", "review"})
        self.assertEqual(windows[0]["start"], 97.0)   # pad 3
        self.assertEqual(windows[0]["end"], 120.0)
        self.assertEqual(windows[1]["kinds"], {"review"})
        # Tags are the union across merged spans, canonical order.
        self.assertEqual(windows[0]["tags"], ["nudity", "gore"])
        self.assertEqual(windows[1]["tags"], [])

    def test_suggested_windows_legacy_category_fallback(self):
        # Spans without a tags list fall back to their singular category.
        asset = {
            "intervals": [{"start": 100.0, "end": 102.0,
                           "category": "violence"}],
            "review": [],
        }
        windows = suggested_windows(asset)
        self.assertEqual(windows[0]["tags"], ["violence"])

    def test_context_labels_exclude_exposed(self):
        records = [
            rec(100.0, 0.9, ("FACE_FEMALE", "FEMALE_BREAST_COVERED")),
            rec(110.0, 0.9, ("FEMALE_BREAST_EXPOSED",)),
            rec(160.0, 0.8, ("FACE_MALE",)),
        ]
        asset = {"asset_id": "x", "stats": {},
                 "intervals": [{"start": 130.0, "end": 132.0}], "review": []}
        report = build_report("T", asset, records)
        confirmed_section = report.split("Confirmed intervals")[1].split("Review suspects")[0]
        self.assertIn("FACE_FEMALE", confirmed_section)
        self.assertIn("FACE_MALE", confirmed_section)
        # The exposed label from the before-context record is filtered out.
        self.assertNotIn("FEMALE_BREAST_EXPOSED", confirmed_section)

    def test_build_report_lists_labels(self):
        asset = {
            "asset_id": "test-uuid",
            "stats": {"confirmed": 1, "review": 1, "rejected": 5},
            "intervals": [{"start": 738.954, "end": 740.954}],
            "review": [{"start": 580.0, "end": 582.0, "reason": "verifier_missing"}],
        }
        records = [
            rec(740.0, 0.72, ("FEMALE_BREAST_EXPOSED", "FACE_FEMALE")),
            rec(581.0, 0.30, ("BUTTOCKS_EXPOSED",)),
        ]
        report = build_report("Example S1EX", asset, records, note="test")
        self.assertIn("12:19", report)  # 739s -> mm:ss within rounding
        self.assertIn("FEMALE_BREAST_EXPOSED", report)
        self.assertIn("BUTTOCKS_EXPOSED", report)
        self.assertIn("Suggested blank windows", report)
        self.assertNotIn("FACE_FEMALE", report.split("Suggested")[0]
                         .split("Confirmed intervals")[1].split("Review")[0])


if __name__ == "__main__":
    unittest.main()
