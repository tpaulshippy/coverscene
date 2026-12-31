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
        self.assertEqual(iv.get("tags"), ["nudity"])


class ScanStateFinalTest(unittest.TestCase):
    """build_final_scan_state: phase done + content-time found (with
    tags), preserving started_at/counts/current from the live state."""

    def _asset_out(self):
        records = [
            rec(1673.0, 0.69, {"nudity": 2, "sexual_activity": 0,
                               "gore": 0, "violence": 0}, "exposed breasts"),
        ]
        shifted = scan_report.shift_records(records, 194.8)
        return records, shifted, scan_report.build_intervals(shifted, "asset-1")

    def test_final_state_preserves_started_counts_current(self):
        records, shifted, asset_out = self._asset_out()
        existing = {
            "schema": 1, "slug": "slug", "service": "peacock",
            "asset_id": "asset-1", "phase": "localize", "mode": "step",
            "started_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:05:00+00:00", "elapsed_s": 300.0,
            "position": {"asset_t": 1673.0, "dur": 2000.0,
                         "content_t": None, "paused": True,
                         "ended": False, "tab_visible": True},
            "counts": {"samples": 99, "scored": 90, "gated": 9,
                       "vlm_calls": 7, "vlm_errors": 1},
            "current": {"classifier": 0.69, "top_hit": "X 0.69",
                        "shot": True, "vlm": None},
            "found": [], "error": None,
        }
        review = [{"start": 1000.0, "end": 1002.0,
                   "reason": "verifier_missing", "tags": ["nudity"]}]
        final = scan_report.build_final_scan_state(
            existing, slug="slug", service="peacock", asset_id="asset-1",
            intervals=asset_out["intervals"], records=shifted,
            raw_records=records, review=review,
            now_iso="2026-01-01T00:06:00+00:00")
        self.assertEqual(final["phase"], "done")
        self.assertIsNone(final["error"])
        self.assertEqual(final["started_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(final["counts"], existing["counts"])
        self.assertEqual(final["current"], existing["current"])
        self.assertEqual(final["updated_at"], "2026-01-01T00:06:00+00:00")
        self.assertEqual(len(final["found"]), 1)
        self.assertEqual(final["found"][0]["category"], "nudity")
        self.assertEqual(final["found"][0]["tags"], ["nudity"])
        self.assertEqual(final["found"][0]["peak_classifier"], 0.69)
        self.assertEqual(final["found"][0]["description"], "exposed breasts")
        # flagged merges confirmed + review by start, tier-tagged.
        self.assertEqual(len(final["flagged"]), 2)
        self.assertEqual(final["flagged"][0]["tier"], "review")
        self.assertEqual(final["flagged"][0]["reason"], "verifier_missing")
        self.assertEqual(final["flagged"][0]["tags"], ["nudity"])
        self.assertAlmostEqual(final["flagged"][0]["start"], 1000.0)
        self.assertEqual(final["flagged"][1]["tier"], "confirmed")
        self.assertEqual(final["flagged"][1]["tags"], ["nudity"])
        self.assertEqual(final["flagged"][1]["description"],
                         "exposed breasts")
        # Existing dict not mutated by the merge.
        self.assertEqual(existing["phase"], "localize")

    def test_final_state_without_existing_derives_counts(self):
        records, shifted, asset_out = self._asset_out()
        final = scan_report.build_final_scan_state(
            {}, slug="slug", service="disney", asset_id="asset-1",
            intervals=asset_out["intervals"], records=shifted,
            raw_records=records, now_iso="2026-01-01T00:06:00+00:00")
        self.assertEqual(final["phase"], "done")
        self.assertEqual(final["service"], "disneyplus")
        self.assertEqual(final["counts"]["samples"], 1)
        self.assertEqual(final["counts"]["vlm_calls"], 1)
        self.assertEqual(final["counts"]["vlm_errors"], 0)
        self.assertEqual(final["found"][0]["tags"], ["nudity"])
        self.assertEqual(final["flagged"][0]["tier"], "confirmed")
        # Fresh current derives the sticky description from records.
        self.assertEqual(final["current"]["description"]["text"],
                         "exposed breasts")


class BuildRefineWindowsTest(unittest.TestCase):
    def test_margin_expands_and_clamps_at_zero(self):
        windows = scan_report.build_refine_windows(
            {"intervals": [{"start": 10.0, "end": 20.0}], "review": []})
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["name"], "w00")
        self.assertEqual(windows[0]["pres"], 0.0)  # 10 - 25 clamped
        self.assertEqual(windows[0]["start"], 0.0)
        self.assertEqual(windows[0]["end"], 45.0)
        self.assertEqual(windows[0]["secs"], 90)  # 45 content-s at 0.5x

    def test_overlapping_and_touching_merge(self):
        windows = scan_report.build_refine_windows({
            "intervals": [{"start": 100.0, "end": 120.0}],
            "review": [{"start": 150.0, "end": 160.0},   # expanded overlaps
                       {"start": 211.0, "end": 220.0}],  # expanded touches
        })
        # Expanded: [75,145], [125,185], [186,245] -> first two merge,
        # third is 1s clear of 185? 211-25=186 > 185: separate window.
        self.assertEqual(
            [(w["start"], w["end"]) for w in windows],
            [(75.0, 185.0), (186.0, 245.0)])
        self.assertEqual([w["name"] for w in windows], ["w00", "w01"])

    def test_touching_expanded_windows_merge(self):
        windows = scan_report.build_refine_windows({
            "intervals": [{"start": 100.0, "end": 100.0},
                          {"start": 150.0, "end": 150.0}],
            "review": [],
        }, margin_s=25.0)
        # Expanded [75,125] and [125,175] touch at 125 -> one window.
        self.assertEqual(len(windows), 1)
        self.assertEqual((windows[0]["start"], windows[0]["end"]),
                         (75.0, 175.0))

    def test_split_longer_than_max_content(self):
        windows = scan_report.build_refine_windows(
            {"intervals": [{"start": 0.0, "end": 400.0}], "review": []},
            margin_s=0.0, max_content_s=180.0, sample_rate=0.5)
        self.assertEqual(
            [(w["start"], w["end"], w["secs"]) for w in windows],
            [(0.0, 180.0, 360), (180.0, 360.0, 360), (360.0, 400.0, 80)])
        self.assertEqual([w["name"] for w in windows],
                         ["w00", "w01", "w02"])
        self.assertEqual([w["pres"] for w in windows], [0.0, 180.0, 360.0])

    def test_include_review_false_and_empty(self):
        asset = {"intervals": [{"start": 100.0, "end": 110.0}],
                 "review": [{"start": 500.0, "end": 510.0}]}
        confirmed = scan_report.build_refine_windows(
            asset, include_review=False)
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[0]["start"], 75.0)
        both = scan_report.build_refine_windows(asset)
        self.assertEqual(len(both), 2)
        self.assertEqual(scan_report.build_refine_windows(
            {"intervals": [], "review": []}), [])
        self.assertEqual(scan_report.build_refine_windows({}), [])

    def test_pres_records_convert_plan_to_presentation_coords(self):
        # C4: content-time plan windows are converted to AX
        # presentation coordinates via localize pres_t anchors
        # (content 1000 == pres 1060 in this session), secs
        # recomputed from the converted span.
        pres_records = [
            {"t": 0.0, "pres_t": 0.0},
            {"t": 1000.0, "pres_t": 1060.0},
            {"t": 2000.0, "pres_t": 2060.0},
            {"t": 3000.0, "pres_t": None},  # unanchored: ignored
        ]
        windows = scan_report.build_refine_windows(
            {"intervals": [{"start": 1000.0, "end": 1010.0}],
             "review": []},
            margin_s=0.0, sample_rate=0.5, pres_records=pres_records)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["pres"], 1060.0)
        self.assertEqual(windows[0]["start"], 1060.0)
        self.assertAlmostEqual(windows[0]["end"], 1070.0)
        self.assertEqual(windows[0]["secs"], 20)
        # Converted windows carry the coordinate stamp refine_window
        # enforces before traverse/seek.
        self.assertEqual(windows[0]["coords"], "presentation")
        # Beyond the last anchor the nearest offset carries.
        windows = scan_report.build_refine_windows(
            {"intervals": [{"start": 2100.0, "end": 2110.0}],
             "review": []},
            margin_s=0.0, sample_rate=0.5, pres_records=pres_records)
        self.assertEqual(windows[0]["pres"], 2160.0)
        # No anchors: plan stays in content coordinates (unchanged).
        windows = scan_report.build_refine_windows(
            {"intervals": [{"start": 1000.0, "end": 1010.0}],
             "review": []},
            margin_s=0.0, sample_rate=0.5)
        self.assertEqual(windows[0]["pres"], 1000.0)

    def test_pres_records_without_anchors_fail_closed(self):
        # pres_records supplied but none carry a usable pres_t: emitting
        # the content-time plan labeled as presentation time is the
        # wrong-scene bug, so the builder returns [] (fail-closed).
        # (pres_records=None above keeps the legacy unconverted plan.)
        asset = {"intervals": [{"start": 1000.0, "end": 1010.0}],
                 "review": []}
        for records in ([{"t": 0.0, "pres_t": None},
                         {"t": 1000.0, "pres_t": None}],
                        [{"t": 0.0}, {"t": 1000.0}],
                        []):
            self.assertEqual(
                scan_report.build_refine_windows(
                    asset, margin_s=0.0, sample_rate=0.5,
                    pres_records=records),
                [])

    def test_secs_ceils_wall_seconds(self):
        windows = scan_report.build_refine_windows(
            {"intervals": [{"start": 100.0, "end": 101.0}], "review": []},
            margin_s=0.0, sample_rate=0.5)
        self.assertEqual(windows[0]["secs"], 2)
        windows = scan_report.build_refine_windows(
            {"intervals": [{"start": 100.0, "end": 101.5}], "review": []},
            margin_s=0.0, sample_rate=0.5)
        self.assertEqual(windows[0]["secs"], 3)


if __name__ == "__main__":
    unittest.main()
