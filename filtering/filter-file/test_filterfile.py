"""Tests for filterfile.py: round-trips + examples/ contract fixtures.

Run: python3 filtering/filter-file/test_filterfile.py  (from repo
root, after adding filtering/filter-file to PYTHONPATH) or simply
python3 filtering/filter-file/test_filterfile.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from filterfile import (  # noqa: E402
    ACTIONS,
    asset_to_filter,
    intervals_by_asset,
    normalize_filter,
    parse_filter_text,
    serialize_filter,
)

EXAMPLES = Path(__file__).resolve().parent / "examples"


def seg_triples(flt, precision=3):
    # .skp/.mcf clocks carry centiseconds; compare at that precision
    # unless the caller wants exact JSON equality.
    return [(round(s["start"], precision), round(s["end"], precision),
             s["category"], s["level"]) for s in flt["segments"]]


class TestRoundTrips(unittest.TestCase):
    def setUp(self):
        self.flt = normalize_filter({
            "title": "Example Show", "year": 2022, "season": 1, "episode": 3,
            "identifiers": {"disneyplus": "11111111-2222-3333-4444-555555555555"},
            "offsets": {"disneyplus": 0},
            "segments": [
                {"start": 2602.165, "end": 2618.257, "category": "sex", "level": 2,
                 "action": "blank", "note": "scanner confirmed tier", "source": "syft-scanner"},
                {"start": 3204.446, "end": 3206.446, "category": "sex", "level": 3,
                 "action": "blank", "note": "second hit", "source": "syft-scanner"},
            ],
        })

    def test_json_roundtrip(self):
        back = parse_filter_text(serialize_filter(self.flt, "json"), "x.json")
        self.assertEqual(seg_triples(back), seg_triples(self.flt))  # exact (ms kept in JSON)
        self.assertEqual(back["identifiers"], self.flt["identifiers"])
        self.assertEqual(back["episode"], 3)

    def test_skp_roundtrip(self):
        text = serialize_filter(self.flt, "skp")
        self.assertIn("sex video 2 (scanner confirmed tier)", text)
        back = parse_filter_text(text, "Example Show.skp")
        self.assertEqual(seg_triples(back, 2), seg_triples(self.flt, 2))
        self.assertEqual(back["offsets"], {"disneyplus": 0})
        self.assertEqual(back["segments"][0]["action"], "blank")

    def test_mcf_roundtrip(self):
        text = serialize_filter(self.flt, "mcf")
        self.assertTrue(text.startswith("WEBVTT MovieContentFilter 1.1.0"))
        back = parse_filter_text(text, "x.mcf")
        self.assertEqual(seg_triples(back, 2), seg_triples(self.flt, 2))
        self.assertEqual(back["title"], "Example Show")
        self.assertEqual(back["year"], 2022)

    def test_intervals_by_asset(self):
        m = intervals_by_asset(self.flt)
        self.assertEqual(m["11111111-2222-3333-4444-555555555555"],
                         [{"start": 2602.165, "end": 2618.257, "action": "blank"},
                          {"start": 3204.446, "end": 3206.446, "action": "blank"}])

    def test_rejects_non_filter_json(self):
        with self.assertRaises(Exception):
            parse_filter_text('{"hello": 1}', "x.json")


class TestScannerAssetMapping(unittest.TestCase):
    def test_asset_to_filter_maps_categories(self):
        asset = {
            "asset_id": "602fd345-3ad6-33fd-a70d-a0e059b8d38a",
            "intervals": [
                {"start": 10.0, "end": 12.0, "category": "nudity"},
                {"start": 20.0, "end": 22.0, "category": "gore"},
                {"start": 30.0, "end": 32.0},
            ],
        }
        flt = asset_to_filter(asset, service="peacock", title="Example")
        self.assertEqual(flt["identifiers"],
                         {"peacock": "602fd345-3ad6-33fd-a70d-a0e059b8d38a"})
        self.assertEqual([s["category"] for s in flt["segments"]],
                         ["sex", "violence", "sex"])
        self.assertEqual(flt["segments"][0]["source"], "syft-scanner")
        # No interval tags: single tag from the scanner category via the
        # identity mapping; untagged legacy interval -> [] (unknown).
        self.assertEqual([s["tags"] for s in flt["segments"]],
                         [["nudity"], ["gore"], []])

    def test_asset_to_filter_tags_passthrough_no_cmn_collapse(self):
        asset = {
            "asset_id": "602fd345-3ad6-33fd-a70d-a0e059b8d38a",
            "intervals": [
                {"start": 10.0, "end": 12.0, "category": "nudity",
                 "tags": ["nudity", "sexual_activity", "gore"]},
                {"start": 20.0, "end": 22.0, "category": "sexual_activity"},
                {"start": 30.0, "end": 32.0, "category": "nudity",
                 "tags": []},
            ],
        }
        flt = asset_to_filter(asset, service="peacock", title="Example")
        # CMN category still collapses nudity/sexual_activity -> sex ...
        self.assertEqual([s["category"] for s in flt["segments"]],
                         ["sex", "sex", "sex"])
        # ... but tags keep scanner names verbatim; an explicitly empty
        # tags list stays empty (present wins over identity fallback).
        self.assertEqual([s["tags"] for s in flt["segments"]],
                         [["nudity", "sexual_activity", "gore"],
                          ["sexual_activity"], []])


    def test_asset_to_filter_new_visual_categories(self):
        # VidAngel-like visual taxonomy additions: CMN mapping collapses
        # into category, identity tags pass through verbatim.
        asset = {
            "asset_id": "602fd345-3ad6-33fd-a70d-a0e059b8d38a",
            "intervals": [
                {"start": 10.0, "end": 12.0, "category": "kissing"},
                {"start": 20.0, "end": 22.0, "category": "immodesty",
                 "tags": ["immodesty", "nudity"]},
                {"start": 30.0, "end": 32.0, "category": "substance_use"},
                {"start": 40.0, "end": 42.0,
                 "category": "medical_body_process"},
                {"start": 50.0, "end": 52.0, "category": "vulgar_gesture"},
                {"start": 60.0, "end": 62.0,
                 "category": "frightening_disturbing"},
            ],
        }
        flt = asset_to_filter(asset, service="peacock", title="Example")
        self.assertEqual(
            [s["category"] for s in flt["segments"]],
            ["sex", "sex", "substance", "other", "other", "intense"])
        self.assertEqual(
            [s["tags"] for s in flt["segments"]],
            [["kissing"], ["immodesty", "nudity"], ["substance_use"],
             ["medical_body_process"], ["vulgar_gesture"],
             ["frightening_disturbing"]])
        # Non-empty tags ride along into guest storage.
        by_asset = intervals_by_asset(flt)
        stored = by_asset["602fd345-3ad6-33fd-a70d-a0e059b8d38a"]
        self.assertEqual(stored[2]["tags"], ["substance_use"])
        self.assertEqual(stored[5]["tags"], ["frightening_disturbing"])


class TestTags(unittest.TestCase):
    def test_normalize_preserves_valid_tags_drops_invalid(self):
        flt = normalize_filter({
            "segments": [
                {"start": 1.0, "end": 2.0, "category": "sex",
                 "tags": ["nudity", 3, None, "gore"]},
                {"start": 3.0, "end": 4.0, "category": "sex"},
                {"start": 5.0, "end": 6.0, "category": "sex",
                 "tags": "nudity"},
            ],
        })
        # List: invalid entries dropped, strings preserved.
        self.assertEqual(flt["segments"][0]["tags"], ["nudity", "gore"])
        # Absent stays absent; a non-list tags value drops the field.
        self.assertNotIn("tags", flt["segments"][1])
        self.assertNotIn("tags", flt["segments"][2])

    def test_json_roundtrip_preserves_tags_lossless(self):
        flt = normalize_filter({
            "title": "Tags",
            "segments": [
                {"start": 10.0, "end": 12.0, "category": "sex",
                 "note": "hit", "tags": ["nudity", "gore"]},
            ],
        })
        back = parse_filter_text(serialize_filter(flt, "json"), "x.json")
        self.assertEqual(back["segments"][0]["tags"], ["nudity", "gore"])

    def test_skp_mcf_append_tags_to_note(self):
        flt = normalize_filter({
            "title": "Tags",
            "segments": [
                {"start": 10.0, "end": 12.0, "category": "sex", "level": 2,
                 "action": "blank", "note": "hit",
                 "tags": ["nudity", "gore"]},
                {"start": 20.0, "end": 22.0, "category": "violence",
                 "level": 3, "action": "blank", "tags": ["violence"]},
            ],
        })
        skp = serialize_filter(flt, "skp")
        self.assertIn("(hit (tags: nudity,gore))", skp)
        self.assertIn("(tags: violence)", skp)
        mcf = serialize_filter(flt, "mcf")
        self.assertIn("sex=medium hit (tags: nudity,gore)", mcf)
        self.assertIn("violence=high (tags: violence)", mcf)

    def test_intervals_by_asset_includes_nonempty_tags_only(self):
        flt = normalize_filter({
            "identifiers": {"peacock": "602fd345-3ad6-33fd-a70d-a0e059b8d38a"},
            "segments": [
                {"start": 10.0, "end": 12.0, "category": "sex",
                 "tags": ["nudity", "gore"]},
                {"start": 20.0, "end": 22.0, "category": "sex", "tags": []},
                {"start": 30.0, "end": 32.0, "category": "sex"},
            ],
        })
        m = intervals_by_asset(flt)
        # normalize_filter stamps the default action ("blank") on every
        # segment, so intervals carry it alongside any non-empty tags.
        self.assertEqual(
            m["602fd345-3ad6-33fd-a70d-a0e059b8d38a"],
            [{"start": 10.0, "end": 12.0, "action": "blank",
              "tags": ["nudity", "gore"]},
             {"start": 20.0, "end": 22.0, "action": "blank"},
             {"start": 30.0, "end": 32.0, "action": "blank"}])

    def test_intervals_by_asset_includes_valid_action_only(self):
        # Raw (un-normalized) filter, mirroring the JS intervalsByAsset
        # test: valid actions ride along, missing/invalid keep the
        # legacy {start, end} shape; tags behavior is unchanged.
        m = intervals_by_asset({
            "identifiers": {"peacock": "asset-1"},
            "segments": [
                {"start": 1.0, "end": 2.0, "action": "skip"},
                {"start": 3.0, "end": 4.0, "action": "mute",
                 "tags": ["nudity"]},
                {"start": 5.0, "end": 6.0, "action": "blank", "tags": []},
                {"start": 7.0, "end": 8.0},
                {"start": 9.0, "end": 10.0, "action": "bogus"},
                {"start": 11.0, "end": 12.0, "action": 42},
                {"start": 13.0, "end": 14.0, "action": None},
            ],
        })
        self.assertEqual(m["asset-1"], [
            {"start": 1.0, "end": 2.0, "action": "skip"},
            {"start": 3.0, "end": 4.0, "action": "mute", "tags": ["nudity"]},
            {"start": 5.0, "end": 6.0, "action": "blank"},
            {"start": 7.0, "end": 8.0},
            {"start": 9.0, "end": 10.0},
            {"start": 11.0, "end": 12.0},
            {"start": 13.0, "end": 14.0},
        ])
        for i in (3, 4, 5, 6):
            self.assertNotIn("action", m["asset-1"][i])
        # Every valid ACTIONS entry is carried through.
        for action in ACTIONS:
            one = intervals_by_asset({
                "identifiers": {"peacock": "asset-1"},
                "segments": [{"start": 1.0, "end": 2.0, "action": action}],
            })
            self.assertEqual(one["asset-1"],
                             [{"start": 1.0, "end": 2.0, "action": action}],
                             action)


class TestExamplesContract(unittest.TestCase):
    """examples/ are the shared fixtures the JS mirror is tested against."""

    def test_all_examples_parse_in_all_syntaxes(self):
        jsons = sorted(EXAMPLES.glob("*.syft.json"))
        self.assertTrue(jsons, "examples/ missing; run generate_bundled.py")
        for jf in jsons:
            flt = parse_filter_text(jf.read_text(encoding="utf-8"), jf.name)
            for ext in ("skp", "mcf"):
                other = jf.with_suffix("").with_suffix(f".{ext}")
                # *.syft.json -> stem split below handles the double suffix
                other = EXAMPLES / (jf.name.replace(".syft.json", f".{ext}"))
                self.assertTrue(other.exists(), f"missing {other}")
                back = parse_filter_text(other.read_text(encoding="utf-8"), other.name)
                self.assertEqual(seg_triples(back, 2), seg_triples(flt, 2),
                                 f"{jf.name} vs {other.name}")


if __name__ == "__main__":
    unittest.main()
