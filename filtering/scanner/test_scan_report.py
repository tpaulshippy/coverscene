"""Tests for scan_report.py (synthetic records only, stdlib only).

Run from the repo root:
    python3 -m unittest filtering.scanner.test_scan_report -v
"""

import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    from filtering.scanner import scan_report
except ImportError:
    import scan_report  # noqa: F401


def rec(t, clf=0.0, cats=None, desc="", err=None):
    vlm = None
    if cats is not None or err:
        vlm = {"description": desc, "categories": cats, "confidence": 3,
               "error": err, "model": "fake", "latency_s": 0.1}
    return {"t": float(t), "classifier": clf, "verifier": None,
            "hits": [], "vlm": vlm, "categories": cats}


class ShiftRecordsTest(unittest.TestCase):
    def test_offset_subtracted_and_asset_t_kept(self):
        out = scan_report.shift_records([rec(1673.0)], 194.8)
        self.assertAlmostEqual(out[0]["t"], 1478.2, places=3)
        self.assertEqual(out[0]["asset_t"], 1673.0)

    def test_zero_offset_is_identity(self):
        out = scan_report.shift_records([rec(100.0)], 0.0)
        self.assertEqual(out[0]["t"], 100.0)


class SummarizeTest(unittest.TestCase):
    def test_counts_hits_maxima_and_rejects(self):
        records = [
            rec(10, 0.0),
            rec(20, 0.72, {"nudity": 2, "sexual_activity": 0,
                           "gore": 0, "violence": 0}, "exposed"),
            rec(30, 0.58, {"nudity": 0, "sexual_activity": 0,
                           "gore": 0, "violence": 0}, "eye close-up"),
            rec(40, 0.9, None, err="vlm down"),
            rec(50, 0.0, {"nudity": 0, "sexual_activity": 1,
                          "gore": 3, "violence": 3}, "bad"),
        ]
        s = scan_report.summarize(records)
        self.assertEqual(s["samples"], 5)
        self.assertEqual(s["vlm_calls"], 4)
        self.assertEqual(s["vlm_errors"], 1)
        self.assertEqual(s["hits_at_bar"]["nudity"], 1)
        self.assertEqual(s["hits_at_bar"]["gore"], 1)
        self.assertEqual(s["hits_at_bar"]["violence"], 1)  # sev3 >= bar3
        self.assertEqual(s["max_severity"]["gore"], 3)
        self.assertEqual(s["verifier_rejected_suspects"], 1)


class AssetIdTest(unittest.TestCase):
    def test_uuid_extracted_from_url(self):
        url = "https://www.peacocktv.com/watch/playback/vod/_/602fd345-3ad6-33fd-a70d-a0e059b8d38a"
        self.assertEqual(scan_report.asset_id_from_url(url, "FB"),
                         "602fd345-3ad6-33fd-a70d-a0e059b8d38a")

    def test_fallback_when_no_uuid(self):
        self.assertEqual(scan_report.asset_id_from_url("https://x/", "FB"), "FB")


class ReportTest(unittest.TestCase):
    def test_report_and_intervals_use_content_time(self):
        records = [
            rec(1671.0, 0.0),
            rec(1673.0, 0.69, {"nudity": 2, "sexual_activity": 0,
                               "gore": 0, "violence": 0}, "exposed breasts"),
            rec(1677.0, 0.0),
        ]
        shifted = scan_report.shift_records(records, 194.8)
        from filtering.scanner import rules as _r  # noqa: F401  (import sanity)
        asset_out = scan_report.build_intervals(shifted, "asset-1")
        text = scan_report.build_report("slug", "peacock", "asset-1", 194.8,
                                        records, asset_out)
        self.assertIn("1673.0", text)  # asset seconds column
        self.assertIn("24:38", text)  # content clock column: fmt_ts(1478.2)
        self.assertEqual(len(asset_out["intervals"]), 1)
        iv = asset_out["intervals"][0]
        self.assertAlmostEqual(iv["start"], 1477.2, places=3)  # 1673-194.8-1 (span/2)
        self.assertEqual(iv.get("category"), "nudity")


if __name__ == "__main__":
    unittest.main()
