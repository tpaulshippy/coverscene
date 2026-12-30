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
            "title": "Tell Me Lies", "year": 2022, "season": 1, "episode": 3,
            "identifiers": {"disneyplus": "336aa7ca-7546-4dcc-8cb8-e5ca3e3128b9"},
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
        back = parse_filter_text(text, "Tell Me Lies.skp")
        self.assertEqual(seg_triples(back, 2), seg_triples(self.flt, 2))
        self.assertEqual(back["offsets"], {"disneyplus": 0})
        self.assertEqual(back["segments"][0]["action"], "blank")

    def test_mcf_roundtrip(self):
        text = serialize_filter(self.flt, "mcf")
        self.assertTrue(text.startswith("WEBVTT MovieContentFilter 1.1.0"))
        back = parse_filter_text(text, "x.mcf")
        self.assertEqual(seg_triples(back, 2), seg_triples(self.flt, 2))
        self.assertEqual(back["title"], "Tell Me Lies")
        self.assertEqual(back["year"], 2022)

    def test_intervals_by_asset(self):
        m = intervals_by_asset(self.flt)
        self.assertEqual(m["336aa7ca-7546-4dcc-8cb8-e5ca3e3128b9"],
                         [{"start": 2602.165, "end": 2618.257},
                          {"start": 3204.446, "end": 3206.446}])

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


class TestExamplesContract(unittest.TestCase):
    """examples/ are the shared fixtures the JS mirror is tested against."""

    def test_all_examples_parse_in_all_syntaxes(self):
        jsons = sorted(EXAMPLES.glob("*.syft.json"))
        self.assertTrue(jsons, "examples/ missing; run make_examples.py")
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
