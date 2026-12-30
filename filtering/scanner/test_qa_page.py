"""Synthetic tests for qa_page builder (no real frames or assets)."""

import unittest

try:
    from filtering.scanner.qa_page import build_qa_page
except ImportError:  # run as a plain script directory
    from qa_page import build_qa_page


class TestQaPage(unittest.TestCase):
    def test_page_contains_certainty_length_and_frames(self):
        asset = {
            "asset_id": "x",
            "intervals": [{"start": 100.0, "end": 102.0}],
            "review": [{"start": 200.0, "end": 202.0}],
        }
        records = [
            {"t": 101.0, "classifier": 0.72,
             "hits": [{"label": "FEMALE_BREAST_EXPOSED", "score": 0.72}]},
            {"t": 201.0, "classifier": 0.30,
             "hits": [{"label": "BUTTOCKS_EXPOSED", "score": 0.30}]},
        ]
        manifest = {
            "asset_id": "x",
            "windows": [{"start": 97.0, "end": 105.0, "kinds": ["confirmed"]},
                        {"start": 197.0, "end": 205.0, "kinds": ["review"]}],
            "captures": [
                {"window": 0, "kind": "before", "t": 91.0,
                 "captured_t": 90.5, "score": 0.0, "exposed_pct": 0.0,
                 "clean_pct": 100.0, "file": "w00-before.jpg",
                 "saved_frame": True},
                {"window": 0, "kind": "after", "t": 111.0,
                 "captured_t": 111.5, "score": 0.28, "exposed_pct": 28.0,
                 "clean_pct": 72.0, "file": "w00-after.jpg",
                 "saved_frame": False},
                {"window": 1, "kind": "before", "t": 191.0,
                 "captured_t": None, "score": None, "file": None,
                 "saved_frame": False},
            ],
        }
        page = build_qa_page([{"num": 1, "asset": asset, "records": records,
                               "qa_manifest": manifest}])
        self.assertIn("72.0%", page)          # peak exposed, confirmed window
        self.assertIn("30.0%", page)          # peak exposed, review window
        self.assertIn("clean certainty 100.0%", page)
        self.assertIn("qa/s1e1/w00-before.jpg", page)
        self.assertIn("WITHHELD placeholder", page)
        self.assertIn("missed", page)
        self.assertIn("8.0s", page)           # suggested window length


if __name__ == "__main__":
    unittest.main()
