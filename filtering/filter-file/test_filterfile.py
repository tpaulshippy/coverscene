"""Tests for filterfile.py: round-trips + examples/ contract fixtures.

Run: python3 filtering/filter-file/test_filterfile.py  (from repo
root, after adding filtering/filter-file to PYTHONPATH) or simply
python3 filtering/filter-file/test_filterfile.py
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
                         [{"start": 2602.165, "end": 2618.257, "action": "blank",
                           "category": "sex"},
                          {"start": 3204.446, "end": 3206.446, "action": "blank",
                           "category": "sex"}])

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

    def test_skp_mcf_parsers_reconstruct_tags_from_note_suffix(self):
        # The (tags: ...) suffix the serializers append to notes must
        # come back as segment tags on import, or per-word language
        # controls cannot affect segments imported via .skp/.mcf.
        flt = normalize_filter({
            "title": "Tags",
            "segments": [
                {"start": 10.0, "end": 12.0, "category": "language",
                 "level": 1, "action": "mute", "note": "christ",
                 "tags": ["profanity:christ"]},
                {"start": 20.0, "end": 22.0, "category": "sex",
                 "level": 2, "action": "blank", "tags": ["nudity"]},
            ],
        })
        for fmt in ("skp", "mcf"):
            back = parse_filter_text(
                serialize_filter(flt, fmt), f"roundtrip.{fmt}")
            self.assertEqual(
                [s.get("tags") for s in back["segments"]],
                [["profanity:christ"], ["nudity"]], fmt)
            self.assertEqual(back["segments"][0]["note"], "christ", fmt)
            self.assertEqual(back["segments"][1]["note"], "", fmt)
        # Ordinary notes ending in 'tags: x' are not metadata.
        ordinary = parse_filter_text("\n".join([
            "WEBVTT MovieContentFilter 1.1.0", "NOTE", "TITLE T",
            "TYPE movie", "",
            "0:00:01.00 --> 0:00:02.00",
            "profanity audio 1 (contains tags: violence)", "",
            "0:00:03.00 --> 0:00:04.00",
            "sex 2 (notags: x)", "",
        ]), "ordinary.mcf")
        self.assertEqual(
            [(s["note"], s.get("tags", [])) for s in ordinary["segments"]],
            [("contains tags: violence", []), ("notags: x", [])])
        # Whitespace-bearing tags round-trip whole; comma-bearing tags
        # are omitted at serialize time (delimiter-breaking).
        odd = normalize_filter({
            "title": "Odd",
            "segments": [
                {"start": 1.0, "end": 2.0, "category": "sex",
                 "level": 2, "action": "blank",
                 "tags": ["foo bar", "a,b", "nudity"]},
            ],
        })
        for fmt in ("skp", "mcf"):
            back = parse_filter_text(
                serialize_filter(odd, fmt), f"odd.{fmt}")
            self.assertEqual(back["segments"][0].get("tags"),
                             ["foo bar", "nudity"], fmt)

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
            [{"start": 10.0, "end": 12.0, "action": "blank", "category": "sex",
              "tags": ["nudity", "gore"]},
             {"start": 20.0, "end": 22.0, "action": "blank", "category": "sex"},
             {"start": 30.0, "end": 32.0, "action": "blank", "category": "sex"}])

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


    def test_intervals_by_asset_includes_mapped_category_only(self):
        # Raw (un-normalized) filter, mirroring the JS intervalsByAsset
        # test: scanner categories collapse through SCANNER_CATEGORY_MAP,
        # CMN categories pass through, bogus/missing are omitted (legacy
        # {start, end} shape), and field order is
        # start,end,action,category,tags,pad.
        m = intervals_by_asset({
            "identifiers": {"peacock": "asset-1"},
            "segments": [
                {"start": 1.0, "end": 2.0, "category": "nudity"},
                {"start": 3.0, "end": 4.0, "category": "sex"},
                {"start": 5.0, "end": 6.0, "category": "bogus"},
                {"start": 7.0, "end": 8.0},
                {"start": 9.0, "end": 10.0, "category": "substance_use",
                 "action": "mute", "tags": ["substance_use"], "pad": 0.5},
            ],
        })
        self.assertEqual(m["asset-1"], [
            {"start": 1.0, "end": 2.0, "category": "sex"},
            {"start": 3.0, "end": 4.0, "category": "sex"},
            {"start": 5.0, "end": 6.0},
            {"start": 7.0, "end": 8.0},
            {"start": 9.0, "end": 10.0, "action": "mute",
             "category": "substance", "tags": ["substance_use"], "pad": 0.5},
        ])
        self.assertEqual(list(m["asset-1"][4].keys()),
                         ["start", "end", "action", "category", "tags", "pad"])
        self.assertNotIn("category", m["asset-1"][2])
        self.assertNotIn("category", m["asset-1"][3])


class TestPad(unittest.TestCase):
    def test_normalize_preserves_valid_pad_including_zero(self):
        flt = normalize_filter({
            "segments": [
                {"start": 1.0, "end": 2.0, "category": "language",
                 "action": "mute", "pad": 0.35},
                {"start": 3.0, "end": 4.0, "category": "language",
                 "action": "mute", "pad": 0},
                {"start": 5.0, "end": 6.0, "category": "language",
                 "action": "mute", "pad": 5},
                {"start": 7.0, "end": 8.0, "category": "language",
                 "action": "mute", "pad": 1.23456},
                {"start": 9.0, "end": 10.0, "category": "language",
                 "action": "mute"},
            ],
        })
        # Rounded to 3 decimals (ms); 0 and the 5s upper bound are valid;
        # an absent pad stays absent.
        self.assertEqual([s.get("pad", "<absent>") for s in flt["segments"]],
                         [0.35, 0.0, 5.0, 1.235, "<absent>"])
        self.assertIn("pad", flt["segments"][1])  # pad 0 preserved, not dropped
        # JSON is lossless for pad (unlike .skp/.mcf).
        back = parse_filter_text(serialize_filter(flt, "json"), "x.json")
        self.assertEqual([s.get("pad", "<absent>") for s in back["segments"]],
                         [0.35, 0.0, 5.0, 1.235, "<absent>"])

    def test_normalize_and_intervals_drop_invalid_pads(self):
        for bad in (-1, 6, "1", None, True):
            with self.subTest(pad=bad):
                flt = normalize_filter({
                    "segments": [
                        {"start": 1.0, "end": 2.0, "category": "language",
                         "action": "mute", "pad": bad},
                    ],
                })
                self.assertNotIn("pad", flt["segments"][0])
                # intervals_by_asset applies the same validation to a raw
                # (un-normalized) segment.
                m = intervals_by_asset({
                    "identifiers": {"peacock": "asset-1"},
                    "segments": [{"start": 1.0, "end": 2.0, "pad": bad}],
                })
                self.assertNotIn("pad", m["asset-1"][0])

    def test_intervals_by_asset_includes_valid_pad_only(self):
        flt = normalize_filter({
            "identifiers": {"peacock": "602fd345-3ad6-33fd-a70d-a0e059b8d38a"},
            "segments": [
                {"start": 10.0, "end": 10.35, "category": "language",
                 "action": "mute", "pad": 0.35},
                {"start": 20.0, "end": 20.35, "category": "language",
                 "action": "mute", "pad": 0},
                {"start": 30.0, "end": 32.0, "category": "sex"},
            ],
        })
        m = intervals_by_asset(flt)
        self.assertEqual(
            m["602fd345-3ad6-33fd-a70d-a0e059b8d38a"],
            [{"start": 10.0, "end": 10.35, "action": "mute",
              "category": "language", "pad": 0.35},
             {"start": 20.0, "end": 20.35, "action": "mute",
              "category": "language", "pad": 0.0},
             {"start": 30.0, "end": 32.0, "action": "blank", "category": "sex"}])
        self.assertIn("pad", m["602fd345-3ad6-33fd-a70d-a0e059b8d38a"][1])
        # Raw segment: a valid pad rides along even without an action
        # (legacy-shape segments gain only the pad field).
        raw = intervals_by_asset({
            "identifiers": {"peacock": "asset-1"},
            "segments": [{"start": 1.0, "end": 2.0, "pad": 0.35}],
        })
        self.assertEqual(raw["asset-1"],
                         [{"start": 1.0, "end": 2.0, "pad": 0.35}])

    def test_caption_harvest_language_segment_roundtrips_normalize(self):
        # profanity:<word> tags (one per distinct word), category language,
        # action mute, level = word severity, source caption-harvest,
        # note = bare words joined ", " (never lyric text), tighter pad.
        seg = {"start": 10.0, "end": 10.4, "category": "language", "level": 3,
               "action": "mute", "note": "fuck, shit",
               "source": "caption-harvest",
               "tags": ["profanity:fuck", "profanity:shit"], "pad": 0.35}
        flt = normalize_filter({"segments": [dict(seg)]})
        self.assertEqual(flt["segments"][0], seg)


class TestMcfActionsIdentifiersUnderscore(unittest.TestCase):
    def test_skp_roundtrip_every_action(self):
        expected = {"skip": "sex 2", "mute": "sex audio 2", "blank": "sex video 2",
                    "blur": "sex blur 2", "fast": "sex fast 2"}
        for action in ACTIONS:
            flt = normalize_filter({
                "title": "Example",
                "segments": [{"start": 61.5, "end": 64.0, "category": "sex",
                              "level": 2, "action": action, "note": "hit"}],
            })
            text = serialize_filter(flt, "skp")
            self.assertIn(expected[action] + " (hit)", text, action)
            back = parse_filter_text(text, "Example.skp")
            self.assertEqual(seg_triples(back, 2), seg_triples(flt, 2), action)
            self.assertEqual(back["segments"][0]["action"], action)
        # Bare "substance" word (categorize() cannot map it) survives SKP.
        flt = normalize_filter({
            "title": "Example",
            "segments": [{"start": 1.0, "end": 2.0, "category": "substance",
                          "level": 2, "action": "mute"}],
        })
        back = parse_filter_text(serialize_filter(flt, "skp"), "Example.skp")
        self.assertEqual(seg_triples(back, 2), seg_triples(flt, 2))
        self.assertEqual(back["segments"][0]["action"], "mute")

    def test_mcf_roundtrip_preserves_identifiers_and_every_action(self):
        flt = normalize_filter({
            "title": "Example",
            "identifiers": {"disneyplus": "11111111-2222-3333-4444-555555555555"},
            "segments": [
                {"start": 1.0, "end": 2.0, "category": "sex", "level": 3,
                 "action": "skip"},
                {"start": 3.0, "end": 4.0, "category": "language", "level": 3,
                 "action": "mute", "note": "profanity"},
                {"start": 5.0, "end": 6.0, "category": "sex", "level": 2,
                 "action": "blank", "note": "hit"},
                {"start": 7.0, "end": 8.0, "category": "substance", "level": 2,
                 "action": "blur"},
                {"start": 9.0, "end": 10.0, "category": "violence", "level": 1,
                 "action": "fast"},
            ],
        })
        text = serialize_filter(flt, "mcf")
        self.assertIn("NOTE DISNEYPLUS 11111111-2222-3333-4444-555555555555", text)
        back = parse_filter_text(text, "x.mcf")
        self.assertEqual(back.get("identifiers"), flt["identifiers"])
        self.assertEqual([s["action"] for s in back["segments"]],
                         [s["action"] for s in flt["segments"]])
        self.assertEqual(seg_triples(back, 2), seg_triples(flt, 2))
        self.assertEqual(list(intervals_by_asset(back)),
                         ["11111111-2222-3333-4444-555555555555"])

    def test_parse_mcf_service_note_language_audio_underscore_categories(self):
        text = "\n".join([
            "WEBVTT MovieContentFilter 1.1.0", "NOTE", "TITLE Example",
            "YEAR 2000", "TYPE movie",
            "NOTE DISNEYPLUS efc8250c-aeed-4ab7-a492-07064c826bc1", "",
            "0:00:01.00 --> 0:00:02.00", "language audio 3", "",
            "0:00:03.00 --> 0:00:04.00", "substance_use=high", "",
            "0:00:05.00 --> 0:00:06.00", "medical_body_process=high", "",
            "0:00:07.00 --> 0:00:08.00", "vulgar_gesture=medium", "",
        ])
        flt = parse_filter_text(text, "x.mcf")
        self.assertEqual(flt.get("identifiers"),
                         {"disneyplus": "efc8250c-aeed-4ab7-a492-07064c826bc1"})
        self.assertEqual(
            [(s["category"], s["level"], s["action"]) for s in flt["segments"]],
            [("language", 3, "mute"), ("substance", 3, "blank"),
             ("other", 3, "blank"), ("other", 2, "blank")])


class TestGeneratorValidation(unittest.TestCase):
    def _load_with_files(self, files):
        import generate_bundled
        with tempfile.TemporaryDirectory() as td:
            for name, payload in files.items():
                Path(td, name).write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.object(generate_bundled, "FILTERS_DIR", Path(td)), \
                    mock.patch.object(generate_bundled, "ASSET_COMMENTS", {}):
                return generate_bundled._load_canonical()

    def test_invalid_canonical_segment_aborts_with_filename_and_index(self):
        good = {"start": 1.0, "end": 2.0, "category": "sex"}
        bad_variants = [
            {"start": 5.0, "end": 4.0, "category": "sex"},      # reversed
            {"start": -1.0, "end": 2.0, "category": "sex"},     # negative
            {"start": "nope", "end": 2.0, "category": "sex"},   # non-numeric
            "not-an-object",
        ]
        for bad in bad_variants:
            with self.subTest(bad=bad):
                with self.assertRaises(SystemExit) as cm:
                    self._load_with_files({"bad.json": {
                        "title": "Bad",
                        "identifiers": {
                            "peacock": "602fd345-3ad6-33fd-a70d-a0e059b8d38a"},
                        "segments": [good, bad],
                    }})
                msg = str(cm.exception)
                self.assertIn("bad.json", msg)
                self.assertIn("segment 1", msg)

    def test_valid_canonical_segments_load(self):
        loaded = self._load_with_files({"good.json": {
            "title": "Good",
            "identifiers": {"peacock": "602fd345-3ad6-33fd-a70d-a0e059b8d38a"},
            "segments": [{"start": 1.0, "end": 2.0, "category": "sex"}],
        }})
        self.assertEqual(len(loaded), 1)
        self.assertEqual(len(loaded[0][1]["segments"]), 1)


class TestExamplesContract(unittest.TestCase):
    """examples/ are the shared fixtures the JS mirror is tested against."""

    def test_all_examples_parse_in_all_syntaxes(self):
        jsons = sorted(EXAMPLES.glob("*.json"))
        self.assertTrue(jsons, "examples/ missing; run generate_bundled.py")
        for jf in jsons:
            flt = parse_filter_text(jf.read_text(encoding="utf-8"), jf.name)
            for ext in ("skp", "mcf"):
                other = jf.with_suffix("").with_suffix(f".{ext}")
                # *.json -> stem split below handles the double suffix
                other = EXAMPLES / (jf.name.replace(".json", f".{ext}"))
                self.assertTrue(other.exists(), f"missing {other}")
                back = parse_filter_text(other.read_text(encoding="utf-8"), other.name)
                self.assertEqual(seg_triples(back, 2), seg_triples(flt, 2),
                                 f"{jf.name} vs {other.name}")

    def test_mcf_examples_carry_json_identifiers_and_actions(self):
        for jf in sorted(EXAMPLES.glob("*.json")):
            flt = parse_filter_text(jf.read_text(encoding="utf-8"), jf.name)
            mcf = EXAMPLES / jf.name.replace(".json", ".mcf")
            back = parse_filter_text(mcf.read_text(encoding="utf-8"), mcf.name)
            self.assertEqual(back.get("identifiers") or {},
                             flt.get("identifiers") or {},
                             f"{mcf.name} identifiers")
            self.assertEqual([s["action"] for s in back["segments"]],
                             [s["action"] for s in flt["segments"]],
                             f"{mcf.name} actions")


if __name__ == "__main__":
    unittest.main()
