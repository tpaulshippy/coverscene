"""Unit tests for caption_pull.py's pure helpers (no CDP/player).

Synthetic WebVTT/cues only. Run from the repo root:

    python3 -m pytest filtering/scanner/test_caption_pull.py -q
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import caption_pull

ASSET = "11111111-2222-3333-4444-555555555555"

# Hamilton-like opening cue (profanity: bastard L2 + whore L2; whore
# is one of the Hamilton-observed lexicon additions mirrored from core.js).
HAMILTON_CUE = {
    "start": 92.0,
    "end": 95.0,
    "text": "How does a bastard orphan son of a whore and a Scotsman",
}


class TestParseVtt(unittest.TestCase):
    def test_style_settings_tags_multiline_and_srt_comma(self):
        text = (
            "WEBVTT - Hamilton\n"
            "\n"
            "STYLE\n"
            "::cue { color: lime; }\n"
            "00:00:00.000 --> 00:00:01.000 fake style timing\n"
            "\n"
            "00:01:32.000 --> 00:01:35.000 align:start line:90%\n"
            "<i>How does a <c>bastard</c> orphan</i>\n"
            "son of a whore\n"
            "\n"
            "00:00:02,500 --> 00:00:04,000\n"
            "hello   world\n"
        )
        self.assertEqual(caption_pull.parse_vtt(text), [
            {"start": 92.0, "end": 95.0,
             "text": "How does a bastard orphan son of a whore"},
            {"start": 2.5, "end": 4.0, "text": "hello world"},
        ])

    def test_mm_ss_timestamps_and_invalid_cues_dropped(self):
        text = (
            "WEBVTT\n\n"
            "02:03.250 --> 02:05.500\nfirst\n\n"
            "00:10.000 --> 00:09.000\nbackwards\n\n"
            "not-a-cue\n"
        )
        self.assertEqual(caption_pull.parse_vtt(text), [
            {"start": 123.25, "end": 125.5, "text": "first"},
        ])

    def test_non_string_is_empty(self):
        self.assertEqual(caption_pull.parse_vtt(None), [])
        self.assertEqual(caption_pull.parse_vtt(b"WEBVTT"), [])


class TestMergeCues(unittest.TestCase):
    def test_dedupes_by_time_and_normalized_text_and_sorts(self):
        cue_a = {"start": 10.0, "end": 12.0, "text": "hello   world"}
        cue_dup = {"start": 10.0, "end": 12.0, "text": "hello world"}
        cue_b = {"start": 1.0, "end": 2.0, "text": "earlier"}
        cue_bad = {"start": 5.0, "end": 5.0, "text": "empty span"}
        merged = caption_pull.merge_cues([[cue_a, cue_bad],
                                          [cue_dup, cue_b]])
        self.assertEqual(merged, [
            {"start": 1.0, "end": 2.0, "text": "earlier"},
            {"start": 10.0, "end": 12.0, "text": "hello world"},
        ])

    def test_flat_list_and_garbage(self):
        cue = {"start": 0.0, "end": 1.0, "text": "x"}
        self.assertEqual(caption_pull.merge_cues([cue, None, "junk"]),
                         [cue])
        self.assertEqual(caption_pull.merge_cues(None), [])


class TestWindowCoverage(unittest.TestCase):
    def test_gaps_between_and_after_windows(self):
        gaps = caption_pull.window_coverage(
            [(0, 10), (12, 20), (20, 30)], 35)
        self.assertEqual(gaps, [[10.0, 12.0], [30.0, 35.0]])

    def test_overlaps_merge_and_subsecond_gaps_ignored(self):
        self.assertEqual(caption_pull.window_coverage(
            [{"start": 0, "end": 15}, {"start": 10, "end": 20}], 20), [])
        self.assertEqual(caption_pull.window_coverage([(0, 39.5)], 40), [])

    def test_leading_gap_and_tuple_with_cues(self):
        gaps = caption_pull.window_coverage([(5, 10, [])], 12)
        self.assertEqual(gaps, [[0.0, 5.0], [10.0, 12.0]])


class TestProfanityWordsInText(unittest.TestCase):
    def test_whole_token_never_substring(self):
        self.assertEqual(
            caption_pull.profanity_words_in_text("pass the class, hello"),
            [])

    def test_hyphen_split_and_trailing_apostrophe(self):
        self.assertEqual(
            caption_pull.profanity_words_in_text("mother-fucker"),
            [("fucker", 7, "fucker")])
        self.assertEqual(
            caption_pull.profanity_words_in_text("say fuckin' now"),
            [("fuckin", 4, "fuckin'")])

    def test_scoped_word_list(self):
        find = caption_pull.profanity_words_in_text
        self.assertEqual(find("hello world damn", words=["hello"]),
                         [("hello", 0, "hello")])
        self.assertEqual(find("hello damn", words=[]), [])
        # Caller words normalized like tokens (case + trailing ').
        self.assertEqual(find("say fuckin' now", words=["Fuckin'"]),
                         [("fuckin", 4, "fuckin'")])

    def test_non_string(self):
        self.assertEqual(caption_pull.profanity_words_in_text(None), [])


class TestCuesToLanguageSegments(unittest.TestCase):
    def test_hamilton_cue_tags_level_note_and_bounds(self):
        segs = caption_pull.cues_to_language_segments([HAMILTON_CUE])
        self.assertEqual(len(segs), 1)
        seg = segs[0]
        self.assertEqual(seg["tags"],
                         ["profanity:bastard", "profanity:whore"])
        self.assertEqual(seg["level"], 2)
        # note is the words only -- never lyric text.
        self.assertEqual(seg["note"], "bastard, whore")
        self.assertEqual(seg["category"], "language")
        self.assertEqual(seg["action"], "mute")
        self.assertEqual(seg["source"], "caption-harvest")
        self.assertEqual(seg["pad"], 0.5)
        self.assertGreaterEqual(seg["start"], HAMILTON_CUE["start"])
        self.assertLessEqual(seg["end"], HAMILTON_CUE["end"])
        self.assertLess(seg["start"], seg["end"])

    def test_hamilton_observed_lexicon_additions(self):
        # Synced from core.js PROFANITY_WORDS (observed in real Hamilton
        # VTT windows): shittin:3, whore:2, whoreson:2, jesus:1, christ:1.
        cases = [
            ("Son of a whore and a Scotsman",
             ["profanity:whore"], 2, "whore"),
            ("Bastard whoreson",
             ["profanity:bastard", "profanity:whoreson"], 2,
             "bastard, whoreson"),
            ("Keeps shittin' on us",
             ["profanity:shittin"], 3, "shittin"),
            ("Jesus Christ, this will be fun",
             ["profanity:jesus", "profanity:christ"], 1, "jesus, christ"),
        ]
        for text, tags, level, note in cases:
            with self.subTest(text=text):
                segs = caption_pull.cues_to_language_segments([
                    {"start": 0.0, "end": 3.0, "text": text},
                ])
                self.assertEqual(len(segs), 1)
                self.assertEqual(segs[0]["tags"], tags)
                self.assertEqual(segs[0]["level"], level)
                self.assertEqual(segs[0]["note"], note)

    def test_god_and_lord_deliberately_not_in_lexicon(self):
        # Referential in cues, so deliberately excluded (see core.js).
        self.assertEqual(
            caption_pull.profanity_words_in_text("oh my god, lord help us"),
            [])

    def test_clean_cues_skipped(self):
        self.assertEqual(caption_pull.cues_to_language_segments([
            {"start": 0.0, "end": 2.0, "text": "a perfectly clean cue"},
        ]), [])
        segs = caption_pull.cues_to_language_segments([
            {"start": 0.0, "end": 2.0, "text": "nothing here"},
            {"start": 5.0, "end": 7.0, "text": "damn it"},
        ])
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["tags"], ["profanity:damn"])

    def test_windows_clamped_to_cue_bounds(self):
        start_seg = caption_pull.cues_to_language_segments([
            {"start": 10.0, "end": 11.0, "text": "shit happens"},
        ])[0]
        self.assertEqual(start_seg["start"], 10.0)
        end_seg = caption_pull.cues_to_language_segments([
            {"start": 10.0, "end": 11.0, "text": "hello shit"},
        ])[0]
        self.assertEqual(end_seg["end"], 11.0)

    def test_multiword_level_is_max_and_tags_encounter_order(self):
        segs = caption_pull.cues_to_language_segments([
            {"start": 0.0, "end": 4.0, "text": "damn that fucker hell"},
        ])
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["level"], 3)
        self.assertEqual(segs[0]["tags"], ["profanity:damn",
                                           "profanity:fucker",
                                           "profanity:hell"])
        self.assertEqual(segs[0]["note"], "damn, fucker, hell")

    def test_adjacent_segments_merge(self):
        segs = caption_pull.cues_to_language_segments([
            {"start": 0.0, "end": 3.0, "text": "some words then damn"},
            {"start": 3.1, "end": 6.0, "text": "hell yeah sure"},
        ])
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["tags"],
                         ["profanity:damn", "profanity:hell"])
        self.assertEqual(segs[0]["note"], "damn, hell")
        self.assertEqual(segs[0]["level"], 1)
        self.assertEqual(segs[0]["start"], 1.7)
        self.assertAlmostEqual(segs[0]["end"], 5.843, places=3)

    def test_identical_overlapping_cues_merged_first(self):
        segs = caption_pull.cues_to_language_segments([
            {"start": 0.0, "end": 2.0, "text": "damn it"},
            {"start": 1.0, "end": 3.0, "text": "damn it"},
        ])
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["note"], "damn")


class TestBuildFilter(unittest.TestCase):
    def test_identifiers_and_pad_preserved_through_normalize(self):
        segments = caption_pull.cues_to_language_segments([HAMILTON_CUE])
        flt = caption_pull.build_filter("Hamilton", "disneyplus", ASSET,
                                        segments, year=2016)
        self.assertEqual(flt["format"], "cleanstream-filter")
        self.assertEqual(flt["identifiers"], {"disneyplus": ASSET})
        self.assertEqual(flt["year"], 2016)
        self.assertEqual(len(flt["segments"]), 1)
        seg = flt["segments"][0]
        self.assertEqual(seg["pad"], 0.5)
        self.assertEqual(seg["category"], "language")
        self.assertEqual(seg["action"], "mute")
        self.assertEqual(seg["tags"],
                         ["profanity:bastard", "profanity:whore"])

    def test_no_asset_id_no_identifiers(self):
        flt = caption_pull.build_filter("Hamilton", "disneyplus", None, [])
        self.assertNotIn("identifiers", flt)
        self.assertEqual(flt["segments"], [])


class TestWriteState(unittest.TestCase):
    def test_atomic_round_trip_and_overwrite(self):
        data = {
            "schema": 1, "slug": "hamilton", "service": "disneyplus",
            "asset_id": ASSET, "phase": "sweep",
            "updated_at": "2026-12-31T00:00:00Z", "pres_max": 9000,
            "windows_done": 3, "windows_total": 38, "cues": 120,
            "current_pres": 840, "gaps": [], "segments": 0,
            "error": None, "outputs": {},
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sub" / "hamilton.captions-state.json"
            caption_pull._write_state(path, data)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")), data)
            # Atomic tmp sibling is consumed by os.replace.
            self.assertFalse(
                path.with_name(path.name + ".tmp").exists())
            updated = dict(data, phase="done", cues=500, segments=4)
            caption_pull._write_state(path, updated)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")), updated)

    def test_state_file_arg_parses(self):
        parser = caption_pull._build_parser()
        args = parser.parse_args(
            ["--slug", "hamilton", "--state-file", "/tmp/state.json"])
        self.assertEqual(args.state_file, "/tmp/state.json")
        args = parser.parse_args(["--slug", "hamilton"])
        self.assertIsNone(args.state_file)


def _lang_items():
    return caption_pull.language_flagged_items([{
        "start": 92.0, "end": 93.5, "level": 2,
        "tags": ["profanity:bastard", "profanity:whore"],
        "note": "bastard, whore",
    }])


def test_language_flagged_items_mapping_order_tags_severity_description():
    segments = [
        {"start": 92.0, "end": 93.5, "level": 2,
         "tags": ["profanity:bastard", "profanity:whore"],
         "note": "bastard, whore"},
        # Severity is the SEGMENT level for every tag (locked
        # contract), not the per-word lexicon level: damn is L1 in
        # the lexicon but rides the merged segment's level 3 here.
        {"start": 200.0, "end": 201.25, "level": 3,
         "tags": ["profanity:damn", "profanity:fucker"],
         "note": "damn, fucker"},
    ]
    assert caption_pull.language_flagged_items(segments) == [
        {"start": 92.0, "end": 93.5, "tier": "confirmed",
         "category": "language",
         "tags": [{"name": "profanity:bastard", "severity": 2},
                  {"name": "profanity:whore", "severity": 2}],
         "description": "bastard, whore"},
        {"start": 200.0, "end": 201.25, "tier": "confirmed",
         "category": "language",
         "tags": [{"name": "profanity:damn", "severity": 3},
                  {"name": "profanity:fucker", "severity": 3}],
         "description": "damn, fucker"},
    ]
    # Real segments (from cues) map the same way, times carried over.
    seg = caption_pull.cues_to_language_segments([HAMILTON_CUE])[0]
    (item,) = caption_pull.language_flagged_items([seg])
    assert item["start"] == seg["start"] and item["end"] == seg["end"]
    assert item["tags"] == [{"name": "profanity:bastard", "severity": 2},
                            {"name": "profanity:whore", "severity": 2}]
    assert item["description"] == "bastard, whore"


def test_language_flagged_items_without_profanity_tags():
    items = caption_pull.language_flagged_items([
        {"start": 5.0, "end": 6.0, "level": 1, "tags": [], "note": "damn"},
        {"start": 7.0, "end": 8.0, "level": 2, "tags": ["other:x"],
         "note": "hell"},
        {"start": 9.0, "end": 10.0, "level": 2, "note": "shit"},
    ])
    assert items == [
        {"start": 5.0, "end": 6.0, "tier": "confirmed",
         "category": "language", "tags": [], "description": "damn"},
        {"start": 7.0, "end": 8.0, "tier": "confirmed",
         "category": "language", "tags": [], "description": "hell"},
        {"start": 9.0, "end": 10.0, "tier": "confirmed",
         "category": "language", "tags": [], "description": "shit"},
    ]
    assert caption_pull.language_flagged_items(None) == []


def test_write_language_scan_state_fresh_file(tmp_path):
    items = _lang_items()
    caption_pull.write_language_scan_state(
        tmp_path, "hamilton", "disneyplus", ASSET, items,
        now_iso="2026-12-31T00:00:00Z")
    loaded = json.loads(
        (tmp_path / "hamilton.scan-state.json").read_text(encoding="utf-8"))
    assert loaded == {
        "schema": 1, "slug": "hamilton", "service": "disneyplus",
        "asset_id": ASSET, "phase": "done", "flagged": items,
        "found": [], "counts": {}, "current": {}, "error": None,
        "updated_at": "2026-12-31T00:00:00Z",
    }


def test_write_language_scan_state_merge_done_replaces_flagged(tmp_path):
    items = _lang_items()
    path = tmp_path / "hamilton.scan-state.json"
    path.write_text(json.dumps({
        "schema": 1, "slug": "hamilton", "service": "disneyplus",
        "asset_id": ASSET, "phase": "done",
        "flagged": [{"start": 1.0, "end": 2.0, "tier": "confirmed",
                     "category": "visual", "tags": [], "description": "old"}],
        "found": [{"start": 1.0, "end": 2.0}],
        "counts": {"samples": 42, "scored": 7},
        "current": {"classifier": "x"},
        "keep_me": 123,
        "updated_at": "2026-01-01T00:00:00Z",
    }), encoding="utf-8")
    caption_pull.write_language_scan_state(
        tmp_path, "hamilton", "disneyplus", ASSET, items,
        now_iso="2026-12-31T00:00:00Z")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    # Unrelated fields preserved; flagged replaced, found cleared.
    assert loaded["counts"] == {"samples": 42, "scored": 7}
    assert loaded["current"] == {"classifier": "x"}
    assert loaded["keep_me"] == 123
    assert loaded["phase"] == "done"
    assert loaded["flagged"] == items
    assert loaded["found"] == []
    assert loaded["updated_at"] == "2026-12-31T00:00:00Z"


def test_write_language_scan_state_merge_active_replaces_stale_language(tmp_path):
    visual = {"start": 10.0, "end": 11.0, "tier": "confirmed",
              "category": "visual",
              "tags": [{"name": "nudity", "severity": 3}],
              "description": "visual hit"}
    stale_lang = {"start": 92.0, "end": 93.5, "tier": "confirmed",
                  "category": "language",
                  "tags": [{"name": "profanity:bastard", "severity": 2}],
                  "description": "bastard"}
    # Language by tag alone (no language category) is dropped too.
    tag_only_lang = {"start": 50.0, "end": 51.0, "tier": "confirmed",
                     "category": "other",
                     "tags": [{"name": "profanity:shit", "severity": 3}],
                     "description": "shit"}
    path = tmp_path / "hamilton.scan-state.json"
    path.write_text(json.dumps({
        "schema": 1, "slug": "hamilton", "service": "disneyplus",
        "asset_id": ASSET, "phase": "localize",
        "flagged": [visual, stale_lang, tag_only_lang],
        "found": [{"start": 10.0, "end": 11.0}],
        "counts": {"samples": 9},
        "updated_at": "2026-01-01T00:00:00Z",
    }), encoding="utf-8")

    def lang_item(start, end, word, severity):
        return {"start": start, "end": end, "tier": "confirmed",
                "category": "language",
                "tags": [{"name": f"profanity:{word}",
                          "severity": severity}],
                "description": word}

    # First live write: stale language items replaced, visual kept.
    first = [lang_item(92.5, 94.0, "bastard", 2),
             lang_item(300.0, 301.0, "damn", 1)]
    caption_pull.write_language_scan_state(
        tmp_path, "hamilton", "disneyplus", ASSET, first,
        now_iso="2026-12-31T00:00:00Z", phase_hint="captions")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["flagged"] == [visual] + first
    assert loaded["found"] == [{"start": 10.0, "end": 11.0}]
    assert loaded["counts"] == {"samples": 9}
    assert loaded["phase"] == "localize"

    # Second write with shifted segment times: no stale/duplicated
    # language windows survive from the first write.
    second = [lang_item(95.0, 96.5, "bastard", 2),
              lang_item(300.5, 301.5, "damn", 1)]
    caption_pull.write_language_scan_state(
        tmp_path, "hamilton", "disneyplus", ASSET, second,
        now_iso="2026-12-31T00:01:00Z", phase_hint="captions")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["flagged"] == [visual] + second
    assert loaded["phase"] == "localize"
    assert loaded["updated_at"] == "2026-12-31T00:01:00Z"


def test_write_language_scan_state_corrupt_existing_file(tmp_path):
    items = _lang_items()
    path = tmp_path / "hamilton.scan-state.json"
    path.write_text("{not json", encoding="utf-8")
    caption_pull.write_language_scan_state(
        tmp_path, "hamilton", "disneyplus", ASSET, items,
        now_iso="2026-12-31T00:00:00Z")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["schema"] == 1
    assert loaded["phase"] == "done"
    assert loaded["flagged"] == items
    assert loaded["found"] == []
    # Valid JSON but not an object -> also a fresh minimal state.
    other = tmp_path / "other.scan-state.json"
    other.write_text("[1, 2, 3]", encoding="utf-8")
    caption_pull.write_language_scan_state(
        tmp_path, "other", "disneyplus", ASSET, items,
        now_iso="2026-12-31T00:00:00Z")
    loaded_other = json.loads(other.read_text(encoding="utf-8"))
    assert loaded_other["slug"] == "other"
    assert loaded_other["phase"] == "done"
    assert loaded_other["flagged"] == items


def test_write_language_scan_state_phase_hints(tmp_path):
    items = _lang_items()
    # Fresh live write: phase 'captions', not 'done'.
    caption_pull.write_language_scan_state(
        tmp_path, "hamilton", "disneyplus", ASSET, items,
        now_iso="2026-12-31T00:00:00Z", phase_hint="captions")
    path = tmp_path / "hamilton.scan-state.json"
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["phase"] == "captions"
    assert loaded["flagged"] == items
    # Final write flips our own 'captions' phase to 'done'.
    caption_pull.write_language_scan_state(
        tmp_path, "hamilton", "disneyplus", ASSET, items,
        now_iso="2026-12-31T00:05:00Z", phase_hint="done")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["phase"] == "done"
    assert loaded["flagged"] == items

    # A pre-existing in-progress phase is preserved even on a
    # phase_hint='done' write (only 'captions' flips).
    visual = {"start": 10.0, "end": 11.0, "tier": "confirmed",
              "category": "visual",
              "tags": [{"name": "nudity", "severity": 3}],
              "description": "visual hit"}
    other = tmp_path / "other.scan-state.json"
    other.write_text(json.dumps({
        "schema": 1, "slug": "other", "service": "disneyplus",
        "asset_id": ASSET, "phase": "localize", "flagged": [visual],
        "found": [], "counts": {}, "current": {}, "error": None,
        "updated_at": "2026-01-01T00:00:00Z",
    }), encoding="utf-8")
    caption_pull.write_language_scan_state(
        tmp_path, "other", "disneyplus", ASSET, items,
        now_iso="2026-12-31T00:05:00Z", phase_hint="done")
    loaded_other = json.loads(other.read_text(encoding="utf-8"))
    assert loaded_other["phase"] == "localize"
    assert loaded_other["flagged"] == [visual] + items


def test_live_flagged_writer_throttle_and_disabled(tmp_path):
    calls = []

    def fake_writer(out_dir, slug, service, asset_id, items,
                    phase_hint=None):
        calls.append((out_dir, slug, service, asset_id, items,
                      phase_hint))
        return {}

    now = [0.0]
    writer = caption_pull._LiveFlaggedWriter(
        tmp_path, "hamilton", "disneyplus", ASSET,
        clock=lambda: now[0], writer=fake_writer)
    cues = [{"start": 0.0, "end": 3.0, "text": "damn it"}]
    # First write always allowed (t=0), suppressed at t=3 (<5s
    # throttle), allowed again at t=6.
    assert writer.update(cues) is True
    now[0] = 3.0
    assert writer.update(cues) is False
    now[0] = 6.0
    assert writer.update(cues) is True
    assert len(calls) == 2
    for _out, _slug, _svc, _asset, items, hint in calls:
        assert hint == "captions"
        assert items and items[0]["category"] == "language"
        assert items[0]["description"] == "damn"
    # Empty cues never write (and do not consume the throttle slot).
    now[0] = 100.0
    assert writer.update([]) is False
    assert len(calls) == 2
    # Disabled (--no-scan-state) never writes, whatever the clock.
    disabled = caption_pull._LiveFlaggedWriter(
        tmp_path, "hamilton", "disneyplus", ASSET, enabled=False,
        clock=lambda: now[0], writer=fake_writer)
    assert disabled.update(cues) is False
    assert len(calls) == 2


def test_live_flagged_writer_failure_warns_once(tmp_path, capsys):
    def boom(*_args, **_kwargs):
        raise RuntimeError("disk full")

    now = [0.0]
    writer = caption_pull._LiveFlaggedWriter(
        tmp_path, "hamilton", "disneyplus", ASSET,
        clock=lambda: now[0], writer=boom)
    cues = [{"start": 0.0, "end": 3.0, "text": "damn it"}]
    # Failure never propagates; warning emitted once despite retries.
    assert writer.update(cues) is False
    now[0] = 10.0
    assert writer.update(cues) is False
    err = capsys.readouterr().err
    assert err.count("failed to write live language scan-state") == 1


def test_no_scan_state_flag_parses():
    parser = caption_pull._build_parser()
    args = parser.parse_args(["--slug", "hamilton"])
    assert args.no_scan_state is False
    args = parser.parse_args(["--slug", "hamilton", "--no-scan-state"])
    assert args.no_scan_state is True


if __name__ == "__main__":
    unittest.main()
