"""Tests for summarize_refine.py + refine_window helpers.

Synthetic records/files only (no CDP, no guest, no classifier).

Run from the repo root:
    python3 -m unittest filtering.scanner.test_summarize_refine -v
"""

import asyncio
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    from filtering.scanner import summarize_refine
except ImportError:
    import summarize_refine  # noqa: F401


def rec(t, clf=0.0, cats=None, desc=""):
    vlm = None
    if cats is not None:
        vlm = {"description": desc, "categories": cats, "confidence": 3,
               "error": None, "model": "fake", "latency_s": 0.1}
    return {"t": t, "classifier": clf, "verifier": None,
            "hits": [], "vlm": vlm, "categories": cats}


class AlignWindowRecordsTest(unittest.TestCase):
    def test_basic_alignment_arithmetic(self):
        records = [rec(100.0), rec(102.5), rec(104.0)]
        aligned, truncated = summarize_refine.align_window_records(
            records, 1150.0)
        self.assertFalse(truncated)
        self.assertEqual([r["t"] for r in aligned], [1150.0, 1152.5, 1154.0])
        # Originals untouched; other keys preserved on the copies.
        self.assertEqual([r["t"] for r in records], [100.0, 102.5, 104.0])
        self.assertEqual(aligned[1]["classifier"], 0.0)

    def test_truncation_at_first_large_drop(self):
        records = [rec(100.0), rec(102.0), rec(50.0), rec(52.0)]
        aligned, truncated = summarize_refine.align_window_records(
            records, 1000.0)
        self.assertTrue(truncated)
        self.assertEqual([r["t"] for r in aligned], [1000.0, 1002.0])

    def test_drop_of_exactly_25s_does_not_truncate(self):
        records = [rec(100.0), rec(75.0)]
        aligned, truncated = summarize_refine.align_window_records(
            records, 1000.0)
        self.assertFalse(truncated)
        self.assertEqual([r["t"] for r in aligned], [1000.0, 975.0])

    def test_nonfinite_t_skipped_not_crashing(self):
        records = [
            {"t": float("nan"), "classifier": 9.9},
            {"t": float("inf"), "classifier": 9.9},
            {"t": None},
            {"t": "soon"},
            {"classifier": 0.5},
            "not-a-dict",
            rec(200.0),
            {"t": float("-inf")},
            rec(201.0),
        ]
        aligned, truncated = summarize_refine.align_window_records(
            records, 500.0)
        self.assertFalse(truncated)
        self.assertEqual([r["t"] for r in aligned], [500.0, 501.0])

    def test_pres_t_preferred_over_trigger_relative_pre_drop(self):
        # Finite pres_t wins over trigger-relative alignment even
        # before any drop: aligned t == pres_t, not trigger+(t-first).
        records = [dict(rec(100.0), pres_t=1100.0),
                   dict(rec(102.0), pres_t=1102.0)]
        aligned, truncated = summarize_refine.align_window_records(
            records, 1150.0)
        self.assertFalse(truncated)
        self.assertEqual([r["t"] for r in aligned], [1100.0, 1102.0])

    def test_crossover_drop_then_pres_t_records_kept_aligned(self):
        # >25s drop without pres_t: skipped (truncated), but later
        # pres_t records resume alignment at their pres_t.
        records = [dict(rec(100.0), pres_t=1100.0),
                   dict(rec(102.0), pres_t=1102.0),
                   rec(50.0),
                   rec(52.0),
                   dict(rec(54.0), pres_t=1110.0),
                   dict(rec(56.0), pres_t=1112.0)]
        aligned, truncated = summarize_refine.align_window_records(
            records, 1150.0)
        self.assertTrue(truncated)
        self.assertEqual([r["t"] for r in aligned],
                         [1100.0, 1102.0, 1110.0, 1112.0])
        for aligned_rec in aligned:
            self.assertNotIn("pres_t", aligned_rec)

    def test_pres_t_record_at_drop_does_not_truncate(self):
        records = [rec(100.0), dict(rec(50.0), pres_t=1050.0),
                   dict(rec(52.0), pres_t=1052.0)]
        aligned, truncated = summarize_refine.align_window_records(
            records, 1000.0)
        self.assertFalse(truncated)
        self.assertEqual([r["t"] for r in aligned], [1000.0, 1050.0, 1052.0])

    def test_pres_t_stripped_from_aligned_copies(self):
        records = [dict(rec(100.0), pres_t=9999.0),
                   dict(rec(102.0), pres_t=10001.0)]
        aligned, truncated = summarize_refine.align_window_records(
            records, 1150.0)
        self.assertFalse(truncated)
        self.assertEqual([r["t"] for r in aligned], [9999.0, 10001.0])
        for aligned_rec in aligned:
            self.assertNotIn("pres_t", aligned_rec)
        # Originals untouched (strip applies to the copies only).
        self.assertEqual([r["pres_t"] for r in records], [9999.0, 10001.0])

    def test_empty_and_all_invalid(self):
        self.assertEqual(
            summarize_refine.align_window_records([], 100.0), ([], False))
        self.assertEqual(
            summarize_refine.align_window_records(
                [{"t": float("nan")}], 100.0), ([], False))


class SummarizeTest(unittest.TestCase):
    def _write_frames(self, runs, name, records):
        path = runs / name
        path.write_text(
            "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def test_summarize_aligns_computes_spans_notes_missing(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            (runs / "myshow.asset.json").write_text(json.dumps(
                {"schema": 1, "asset_id": "asset-xyz",
                 "intervals": [], "review": []}), encoding="utf-8")
            # Chunk-local t anchored at trigger_pres=1000.0 below.
            self._write_frames(runs, "myshow-refine-w00.frames.jsonl", [
                rec(10.0, 0.0),
                rec(12.0, 0.69, {"nudity": 2}, "exposed breasts"),
                rec(14.0, 0.0),
            ])
            # Near-bar (bar-1) sample -> review span in w01 at pres 2000.
            self._write_frames(runs, "myshow-refine-w01.frames.jsonl", [
                rec(0.0, 0.0),
                rec(2.0, 0.5, {"nudity": 1}, "maybe"),
            ])
            log_text = (
                "[10:00:00] w00: trigger_pres=1000.0 sampling 90s at 0.5x "
                "-> runs/myshow-refine-w00.frames.jsonl\n"
                "w01: trigger_pres=2000.0 sampling 90s at 0.5x -> x\n"
                "[10:05:00] w02: trigger_pres=3000.0 sampling 90s at 0.5x "
                "-> runs/myshow-refine-w02.frames.jsonl\n"
                "unrelated log line\n"
            )
            result = summarize_refine.summarize("myshow", runs, log_text)
            self.assertEqual([w["name"] for w in result["windows"]],
                             ["w00", "w01", "w02"])
            w00, w01, w02 = result["windows"]
            self.assertEqual(w00["trigger_pres"], 1000.0)
            self.assertEqual([r["t"] for r in w00["records"]],
                             [1000.0, 1002.0, 1004.0])
            self.assertFalse(w00["truncated"])
            self.assertNotIn("missing", w00)
            self.assertEqual([r["t"] for r in w01["records"]],
                             [2000.0, 2002.0])
            # Missing frames file: still listed, flagged, no records.
            self.assertTrue(w02["missing"])
            self.assertTrue(w02["error"])
            self.assertEqual(w02["records"], [])
            # Rules spans over the aligned records (span/2 = 1s padding).
            self.assertEqual(len(result["intervals"]), 1)
            iv = result["intervals"][0]
            self.assertAlmostEqual(iv["start"], 1001.0)
            self.assertAlmostEqual(iv["end"], 1003.0)
            self.assertEqual(iv.get("category"), "nudity")
            self.assertEqual(len(result["review"]), 1)
            self.assertAlmostEqual(result["review"][0]["start"], 2001.0)

    def test_summarize_warns_on_malformed_frames_lines(self):
        # C9: malformed frames lines are reported to stderr (not
        # silently dropped) while the valid records still align.
        with TemporaryDirectory() as td:
            runs = Path(td)
            path = runs / "myshow-refine-w00.frames.jsonl"
            path.write_text(
                json.dumps(rec(10.0, 0.0)) + "\n"
                "{not json\n"
                + json.dumps(rec(12.0, 0.0)) + "\n"
                + json.dumps({"no_t": 1}) + "\n",
                encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = summarize_refine.summarize(
                    "myshow", runs,
                    "w00: trigger_pres=1000.0 sampling 10s at 0.5x\n")
            warnings = stderr.getvalue()
            self.assertIn("warning", warnings)
            self.assertIn("frames.jsonl:2", warnings)
            self.assertIn("frames.jsonl:4", warnings)
            self.assertEqual([r["t"] for r in result["windows"][0]["records"]],
                             [1000.0, 1002.0])

    def test_summarize_no_triggers_and_no_asset_file(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            result = summarize_refine.summarize("myshow", runs, "no triggers\n")
            self.assertEqual(result["windows"], [])
            self.assertEqual(result["intervals"], [])
            self.assertEqual(result["review"], [])


class LoadWindowsFileTest(unittest.TestCase):
    def test_loads_name_pres_secs_tuples(self):
        import refine_window
        with TemporaryDirectory() as td:
            path = Path(td) / "windows.json"
            path.write_text(json.dumps([
                {"name": "w00", "pres": 1000.0, "secs": 90,
                 "start": 1000.0, "end": 1045.0, "coords": "presentation"},
                {"name": "w01", "pres": 2000, "secs": 120,
                 "coords": "presentation"},
            ]), encoding="utf-8")
            self.assertEqual(
                refine_window.load_windows_file(path),
                [("w00", 1000.0, 90, 1045.0), ("w01", 2000.0, 120, None)])

    def test_rejects_bad_entries(self):
        import refine_window
        bad_payloads = [
            {"name": "w00", "pres": 1.0, "secs": 90},          # not a list
            [{"name": 3, "pres": 1.0, "secs": 90}],            # bad name
            [{"name": "w00", "pres": "soon", "secs": 90}],     # bad pres
            [{"name": "w00", "pres": 1.0, "secs": 90.5}],      # bad secs
            [{"name": "w00", "pres": 1.0}],                    # missing secs
            [{"name": "w00", "pres": 1.0, "secs": 90,
              "end": "soon"}],                                  # bad end
            ["w00:1:90"],                                      # not an object
            [{"name": "w00", "pres": 1.0, "secs": 90}],          # unstamped coords
            [{"name": "w00", "pres": 1.0, "secs": 90,
              "coords": "content"}],                           # content-time plan
        ]
        with TemporaryDirectory() as td:
            for idx, payload in enumerate(bad_payloads):
                path = Path(td) / f"bad{idx}.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ValueError):
                    refine_window.load_windows_file(path)

    def test_allow_content_accepts_unstamped_entries(self):
        import refine_window
        with TemporaryDirectory() as td:
            path = Path(td) / "windows.json"
            path.write_text(json.dumps([
                {"name": "w00", "pres": 1000.0, "secs": 90,
                 "coords": "content"},
            ]), encoding="utf-8")
            self.assertEqual(
                refine_window.load_windows_file(path, allow_content=True),
                [("w00", 1000.0, 90, None)])
            with self.assertRaises(ValueError):
                refine_window.load_windows_file(path)


class WindowEndPresTest(unittest.TestCase):
    def test_end_computation_at_half_speed(self):
        import refine_window
        # 110 nominal secs at 0.5x span 55 presentation seconds.
        self.assertEqual(
            refine_window.window_end_pres(1435, 110, 0.5), 1490.0)

    def test_explicit_end_wins_over_secs_sizing(self):
        import refine_window
        self.assertEqual(
            refine_window.window_end_pres(1435, 110, 0.1, 1500.0), 1500.0)
        self.assertEqual(
            refine_window.window_end_pres(1435, 110, 0.1, end=1500.0), 1500.0)
        # No explicit end: secs * rate (550 nominal secs at the new
        # 0.1x measurement default span 55 presentation seconds).
        self.assertAlmostEqual(
            refine_window.window_end_pres(1000, 550, 0.1), 1055.0)

    def test_none_pres_never_reaches_end(self):
        import refine_window
        self.assertFalse(refine_window.reached_window_end(None, 1490.0))

    def test_pres_equal_to_end_stops(self):
        import refine_window
        self.assertTrue(refine_window.reached_window_end(1490.0, 1490.0))

    def test_pres_below_end_continues_and_above_stops(self):
        import refine_window
        self.assertFalse(refine_window.reached_window_end(1489.9, 1490.0))
        self.assertTrue(refine_window.reached_window_end(1490.1, 1490.0))


class PickSeedPresTest(unittest.TestCase):
    def test_progress_slider_wins_over_volume(self):
        import refine_window
        self.assertEqual(
            refine_window._pick_seed_pres([["70", "100"], ["1447", "2562"]]),
            1447.0)

    def test_no_usable_pair_returns_none(self):
        import refine_window
        self.assertIsNone(refine_window._pick_seed_pres([]))
        self.assertIsNone(refine_window._pick_seed_pres(None))
        self.assertIsNone(refine_window._pick_seed_pres([["70", "100"]]))
        self.assertIsNone(
            refine_window._pick_seed_pres([["x", "2562"], [None, None]]))

    def test_largest_max_then_largest_now(self):
        import refine_window
        self.assertEqual(
            refine_window._pick_seed_pres(
                [["100", "2562"], ["200", "2562"], ["900", "2000"]]),
            200.0)


class SamplingWedgeRecoveryTest(unittest.TestCase):
    """C3: the sampling loop applies traverse's ~90s AX-wedge
    recovery (one-shot reload) instead of polling a missing clock
    through the rest of the episode."""

    def test_due_only_after_full_streak_and_once(self):
        import refine_window
        self.assertFalse(refine_window.sampling_wedge_recovery_due(29, False))
        self.assertTrue(refine_window.sampling_wedge_recovery_due(30, False))
        self.assertTrue(refine_window.sampling_wedge_recovery_due(45, False))
        # One-shot: already recovered never re-fires.
        self.assertFalse(refine_window.sampling_wedge_recovery_due(30, True))
        self.assertFalse(refine_window.sampling_wedge_recovery_due(0, False))
        self.assertFalse(
            refine_window.sampling_wedge_recovery_due("30", False))

    def test_sampling_loop_wires_reload_recover(self):
        source = (Path(__file__).resolve().parent
                  / "refine_window.py").read_text(encoding="utf-8")
        self.assertIn(
            "sampling_wedge_recovery_due(none_streak, recovered)", source)
        # traverse + sampling loop both recover.
        self.assertGreaterEqual(source.count("await reload_recover(cdp)"), 2)


class TraverseSeedPresTest(unittest.TestCase):
    """C13: traverse seeded with a carried live pres reading must
    not re-seed continuity from the (frozen) slider value."""

    def test_seed_pres_disambiguates_without_slider_seed(self):
        import refine_window

        class StubCDP:
            """AX tree offers remaining-time candidates 1362 and
            1962 (smax 2562); the frozen slider reads 1000. Seeded
            live at 1900, ax_pres picks 1962 and triggers at once;
            seeded from the slider it would pick 1362 and loop
            (stub raises after 3 polls so a regression terminates)."""

            def __init__(self):
                self.polls = 0
                self.eval_exprs = []

            async def call(self, method, **kwargs):
                if method == "Accessibility.getFullAXTree":
                    self.polls += 1
                    if self.polls > 3:
                        raise AssertionError(
                            "traverse did not trigger: wrong seed")
                    return {"nodes": [
                        {"role": {"value": "slider"},
                         "properties": [{"name": "valuemax",
                                         "value": {"value": 2562}}],
                         "value": {"value": 1000}},
                        {"name": {"value": "10:00"}},
                        {"name": {"value": "20:00"}},
                    ]}
                return {}

            async def eval(self, expr, **kwargs):
                self.eval_exprs.append(expr)
                if "role=slider" in expr:
                    return json.dumps([["1000", "2562"]])
                return "ok"

        cdp = StubCDP()
        name, pres = asyncio.run(refine_window.traverse(
            cdp, [("w00", 1950.0)], "", 2.0, seed_pres=1900.0))
        self.assertEqual(name, "w00")
        self.assertEqual(pres, 1962.0)
        # The slider-seed expression was never evaluated.
        self.assertFalse(any("role=slider" in e for e in cdp.eval_exprs))


class TouchScanStateTest(unittest.TestCase):
    def test_updates_phase_and_updated_at_preserving_other_fields(self):
        import refine_window
        with TemporaryDirectory() as td:
            path = Path(td) / "myshow.scan-state.json"
            path.write_text(json.dumps({
                "slug": "myshow", "phase": "localize",
                "updated_at": "2026-12-30T00:00:00+00:00",
                "counts": {"frames": 3}, "service": "disney"}),
                encoding="utf-8")
            self.assertTrue(refine_window._touch_scan_state(path))
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["phase"], "refine")
            self.assertNotEqual(data["updated_at"],
                                "2026-12-30T00:00:00+00:00")
            self.assertEqual(data["counts"], {"frames": 3})
            self.assertEqual(data["service"], "disney")
            # Atomic write leaves no tmp behind.
            self.assertEqual([p.name for p in Path(td).iterdir()],
                             ["myshow.scan-state.json"])

    def test_missing_or_corrupt_file_is_noop_never_raises(self):
        import refine_window
        with TemporaryDirectory() as td:
            missing = Path(td) / "nosuch.scan-state.json"
            self.assertFalse(refine_window._touch_scan_state(missing))
            self.assertFalse(missing.exists())
            self.assertFalse(refine_window._touch_scan_state(None))
            corrupt = Path(td) / "bad.scan-state.json"
            corrupt.write_text("{nope", encoding="utf-8")
            self.assertFalse(refine_window._touch_scan_state(corrupt))
            self.assertEqual(corrupt.read_text(encoding="utf-8"), "{nope")
            nondict = Path(td) / "list.scan-state.json"
            nondict.write_text("[1, 2]", encoding="utf-8")
            self.assertFalse(refine_window._touch_scan_state(nondict))


class CliTest(unittest.TestCase):
    def test_main_writes_report_and_exit_zero_with_missing_window(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            (runs / "myshow-refine-w00.frames.jsonl").write_text(
                json.dumps(rec(5.0, 0.0)) + "\n", encoding="utf-8")
            log_path = runs / "myshow-refine.log"
            log_path.write_text(
                "w00: trigger_pres=100.0 sampling 10s at 0.5x\n"
                "w01: trigger_pres=200.0 sampling 10s at 0.5x\n",
                encoding="utf-8")
            out_path = runs / "myshow-refine-report.md"
            rc = summarize_refine.main([
                "--slug", "myshow", "--runs-dir", str(runs),
                "--log", str(log_path), "--out", str(out_path)])
            self.assertEqual(rc, 0)
            text = out_path.read_text(encoding="utf-8")
            self.assertIn("w00", text)
            self.assertIn("MISSING", text)

    def test_main_json_out_writes_summarize_dict_sidecar(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            (runs / "myshow-refine-w00.frames.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in [
                    rec(10.0, 0.0),
                    rec(12.0, 0.69, {"nudity": 2}, "exposed"),
                    rec(14.0, 0.0),
                ]), encoding="utf-8")
            log_path = runs / "myshow-refine.log"
            log_path.write_text(
                "w00: trigger_pres=1000.0 sampling 10s at 0.5x\n",
                encoding="utf-8")
            out_path = runs / "myshow-refine-report.md"
            json_path = runs / "myshow-refine.json"
            rc = summarize_refine.main([
                "--slug", "myshow", "--runs-dir", str(runs),
                "--log", str(log_path), "--out", str(out_path),
                "--json-out", str(json_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_path.exists())
            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(sorted(data.keys()),
                             ["intervals", "review", "windows"])
            self.assertEqual([w["name"] for w in data["windows"]], ["w00"])
            self.assertEqual(len(data["intervals"]), 1)
            self.assertAlmostEqual(data["intervals"][0]["start"], 1001.0)
            self.assertEqual(data["intervals"][0].get("category"), "nudity")
            self.assertEqual(data["review"], [])

    def test_main_exit2_when_frames_exist_but_no_triggers(self):
        # C10: frame files without trigger lines cannot be aligned;
        # that is an error (rc 2, no report), not an empty success.
        with TemporaryDirectory() as td:
            runs = Path(td)
            (runs / "myshow-refine-w00.frames.jsonl").write_text(
                json.dumps(rec(5.0, 0.0)) + "\n", encoding="utf-8")
            (runs / "myshow-refine.log").write_text(
                "refine crashed before any window\n", encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = summarize_refine.main([
                    "--slug", "myshow", "--runs-dir", str(runs)])
            self.assertEqual(rc, 2)
            self.assertIn("error", stderr.getvalue())
            self.assertFalse((runs / "myshow-refine-report.md").exists())

    def test_main_exit2_when_no_triggers_and_no_frames(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            rc = summarize_refine.main([
                "--slug", "myshow", "--runs-dir", str(runs)])
            self.assertEqual(rc, 2)
            self.assertFalse((runs / "myshow-refine-report.md").exists())


if __name__ == "__main__":
    unittest.main()
