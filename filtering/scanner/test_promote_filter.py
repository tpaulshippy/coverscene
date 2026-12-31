"""Tests for promote_filter.py (eyes-free promotion).

Synthetic asset/template/refine dicts only: no CDP, no guest, no real
push (the push path is exercised with a fake update_intervals module
injected into sys.modules, and the CLI --apply path with
_promote's pusher monkeypatched at module level).

Run from the repo root:
    python3 -m unittest filtering.scanner.test_promote_filter -v
"""

import contextlib
import io
import json
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    from filtering.scanner import promote_filter
except ImportError:
    import promote_filter  # noqa: F401


def span(start, end, category, tags, **extra):
    out = {"start": start, "end": end, "category": category,
           "tags": list(tags)}
    out.update(extra)
    return out


def make_template():
    return {
        "format": "cleanstream-filter",
        "version": 1,
        "title": "My Show",
        "year": 2024,
        "season": 2,
        "episode": 3,
        "identifiers": {"disneyplus": "asset-uuid-1"},
        "offsets": {"disneyplus": 0},
        "anchors": [{"t": 1.0, "text": "anchor"}],
        "segments": [
            {"start": 0.0, "end": 1.0, "category": "sex", "level": 2,
             "action": "blank", "note": "nudity", "source": "syft-scanner",
             "tags": ["nudity"]},
        ],
    }


def asset_with(intervals):
    return {"asset_id": "asset-uuid-1", "intervals": intervals,
            "review": []}


def refine_report(intervals=(), review=()):
    return {"windows": [], "intervals": list(intervals),
            "review": list(review)}


class BuildPromotedFilterTest(unittest.TestCase):
    def test_confirmed_confirmed_match_bounds_category_tags(self):
        asset = asset_with([span(1000.0, 1010.0, "kissing", ["kissing"])])
        refine = [refine_report(
            intervals=[span(1005.0, 1012.0, "kissing", ["kissing"])])]
        template = make_template()
        flt, report = promote_filter.build_promoted_filter(
            asset, refine, template)
        # Bounds = refine span widened +-2s.
        self.assertEqual(len(flt["segments"]), 1)
        seg = flt["segments"][0]
        self.assertEqual(seg["start"], 1003.0)
        self.assertEqual(seg["end"], 1014.0)
        self.assertEqual(seg["category"], "sex")
        self.assertEqual(seg["tags"], ["kissing"])
        self.assertEqual(seg["level"], 2)
        self.assertEqual(seg["action"], "blank")
        self.assertEqual(seg["note"], "kissing")
        self.assertEqual(seg["source"], "syft-promotion")
        # Report mirrors the segment and records the pairing.
        self.assertEqual(len(report["promoted"]), 1)
        self.assertEqual(report["promoted"][0]["start"], 1003.0)
        self.assertEqual(report["promoted"][0]["end"], 1014.0)
        self.assertEqual(report["promoted"][0]["localize"],
                         [span(1000.0, 1010.0, "kissing", ["kissing"])])
        self.assertEqual(len(report["promoted"][0]["refine"]), 1)
        self.assertEqual(report["promoted"][0]["refine"][0]["tier"],
                         "confirmed")
        self.assertEqual(report["excluded_unreproduced"], [])
        self.assertEqual(report["candidates_refine_only"], [])
        # Template metadata preserved exactly; template itself untouched.
        for key in ("format", "version", "title", "year", "season",
                    "episode", "identifiers", "offsets", "anchors"):
            self.assertEqual(flt[key], template[key])
        self.assertEqual(template["segments"],
                         make_template()["segments"])

    def test_category_precedence_sex_over_violence(self):
        # Union tags carry both violence and sex buckets: sex wins.
        asset = asset_with([
            span(100.0, 110.0, "gore", ["gore", "kissing"])])
        refine = [refine_report(intervals=[
            span(102.0, 108.0, "gore", ["gore", "kissing"])])]
        flt, _report = promote_filter.build_promoted_filter(
            asset, refine, make_template())
        self.assertEqual(flt["segments"][0]["category"], "sex")
        # Tags keep the refine span's (first-seen) order.
        self.assertEqual(flt["segments"][0]["tags"], ["gore", "kissing"])
        self.assertEqual(flt["segments"][0]["note"], "gore")

    def test_localize_confirmed_plus_refine_review_promoted(self):
        # Photo-style case: localize sev3-confirmed kissing, refine only
        # near-bar review kissing, 22s past the localize end.
        asset = asset_with([span(2000.0, 2010.0, "kissing", ["kissing"])])
        refine = [refine_report(review=[
            span(2032.0, 2040.0, "kissing", ["kissing"],
                 reason="verifier_uncertain")])]
        flt, report = promote_filter.build_promoted_filter(
            asset, refine, make_template())
        self.assertEqual(len(flt["segments"]), 1)
        seg = flt["segments"][0]
        self.assertEqual(seg["start"], 2030.0)
        self.assertEqual(seg["end"], 2042.0)
        self.assertEqual(seg["category"], "sex")
        self.assertEqual(seg["tags"], ["kissing"])
        self.assertEqual(report["promoted"][0]["refine"][0]["tier"],
                         "review")
        self.assertEqual(report["candidates_refine_only"], [])

    def test_confirmed_preferred_over_review(self):
        asset = asset_with([span(500.0, 520.0, "kissing", ["kissing"])])
        # A nearby review span also matches, but must be ignored because
        # a confirmed span matched this localize span.
        refine = [refine_report(
            intervals=[span(505.0, 510.0, "kissing", ["kissing"])],
            review=[span(515.0, 518.0, "kissing", ["kissing"],
                          reason="verifier_uncertain")])]
        flt, _report = promote_filter.build_promoted_filter(
            asset, refine, make_template())
        self.assertEqual(len(flt["segments"]), 1)
        self.assertEqual(flt["segments"][0]["start"], 503.0)
        self.assertEqual(flt["segments"][0]["end"], 512.0)

    def test_localize_only_excluded_unreproduced(self):
        asset = asset_with([span(3000.0, 3010.0, "nudity", ["nudity"])])
        flt, report = promote_filter.build_promoted_filter(
            asset, [refine_report()], make_template())
        self.assertEqual(flt["segments"], [])
        self.assertEqual(report["promoted"], [])
        self.assertEqual(report["excluded_unreproduced"],
                         [span(3000.0, 3010.0, "nudity", ["nudity"])])

    def test_refine_only_confirmed_is_candidate_not_promoted(self):
        asset = asset_with([span(100.0, 110.0, "kissing", ["kissing"])])
        refine = [refine_report(intervals=[
            span(102.0, 108.0, "kissing", ["kissing"]),
            span(5000.0, 5010.0, "violence", ["violence"]),
        ])]
        flt, report = promote_filter.build_promoted_filter(
            asset, refine, make_template())
        self.assertEqual(len(flt["segments"]), 1)
        self.assertEqual(flt["segments"][0]["start"], 100.0)
        self.assertEqual(
            report["candidates_refine_only"],
            [span(5000.0, 5010.0, "violence", ["violence"])])

    def test_tag_mismatch_within_tolerance_not_matched(self):
        asset = asset_with([span(1000.0, 1010.0, "kissing", ["kissing"])])
        refine = [refine_report(intervals=[
            span(1005.0, 1015.0, "violence", ["violence"])])]
        flt, report = promote_filter.build_promoted_filter(
            asset, refine, make_template())
        self.assertEqual(flt["segments"], [])
        self.assertEqual(report["excluded_unreproduced"],
                         [span(1000.0, 1010.0, "kissing", ["kissing"])])
        self.assertEqual(report["candidates_refine_only"],
                         [span(1005.0, 1015.0, "violence", ["violence"])])

    def test_distance_over_40s_not_matched_but_exactly_40_matches(self):
        asset = asset_with([span(1000.0, 1010.0, "kissing", ["kissing"])])
        far = [refine_report(intervals=[
            span(1051.0, 1060.0, "kissing", ["kissing"])])]
        flt, report = promote_filter.build_promoted_filter(
            asset, far, make_template())
        self.assertEqual(flt["segments"], [])
        self.assertEqual(len(report["excluded_unreproduced"]), 1)
        self.assertEqual(len(report["candidates_refine_only"]), 1)

        edge = [refine_report(intervals=[
            span(1050.0, 1060.0, "kissing", ["kissing"])])]
        flt2, _report2 = promote_filter.build_promoted_filter(
            asset, edge, make_template())
        self.assertEqual(len(flt2["segments"]), 1)
        self.assertEqual(flt2["segments"][0]["start"], 1048.0)

    def test_merge_segments_gap_at_most_10s(self):
        asset = asset_with([span(2050.0, 2080.0, "kissing", ["kissing"])])
        refine = [refine_report(intervals=[
            span(2056.0, 2065.0, "kissing", ["kissing"]),
            span(2074.0, 2076.0, "kissing", ["kissing"]),
        ])]
        flt, _report = promote_filter.build_promoted_filter(
            asset, refine, make_template())
        # Padded: 2054-2067 and 2072-2078, gap 5s <= 10s -> one segment.
        self.assertEqual(len(flt["segments"]), 1)
        self.assertEqual(flt["segments"][0]["start"], 2054.0)
        self.assertEqual(flt["segments"][0]["end"], 2078.0)

    def test_clamp_start_at_zero(self):
        asset = asset_with([span(0.0, 10.0, "nudity", ["nudity"])])
        refine = [refine_report(intervals=[
            span(0.5, 5.0, "nudity", ["nudity"])])]
        flt, _report = promote_filter.build_promoted_filter(
            asset, refine, make_template())
        self.assertEqual(flt["segments"][0]["start"], 0.0)
        self.assertEqual(flt["segments"][0]["end"], 7.0)
        self.assertEqual(flt["segments"][0]["category"], "sex")


class PushPromotedTest(unittest.TestCase):
    def _install_fake_update_intervals(self, amain_result=0,
                                       registry_result=True):
        calls = {"intervals": None, "registry_flt": None,
                 "registry_calls": 0}
        fake = types.ModuleType("update_intervals")

        async def amain(intervals, dry_run):
            calls["intervals"] = intervals
            calls["dry_run"] = dry_run
            return amain_result

        def update_library_registry(flt):
            calls["registry_calls"] += 1
            calls["registry_flt"] = flt
            return registry_result

        fake.amain = amain
        fake.update_library_registry = update_library_registry
        return fake, calls

    def test_push_promoted_uses_fake_update_intervals(self):
        fake, calls = self._install_fake_update_intervals()
        flt = make_template()
        flt["segments"] = [
            {"start": 10.0, "end": 20.0, "category": "sex", "level": 2,
             "action": "blank", "note": "kissing",
             "source": "syft-promotion", "tags": ["kissing"]},
        ]
        orig = sys.modules.get("update_intervals")
        sys.modules["update_intervals"] = fake
        try:
            pushed, registry = promote_filter._push_promoted(flt)
        finally:
            if orig is None:
                sys.modules.pop("update_intervals", None)
            else:
                sys.modules["update_intervals"] = orig
        self.assertTrue(pushed)
        self.assertTrue(registry)
        self.assertEqual(calls["intervals"],
                         {"asset-uuid-1": [{"start": 10.0, "end": 20.0,
                                             "action": "blank",
                                             "tags": ["kissing"]}]})
        self.assertFalse(calls["dry_run"])
        self.assertEqual(calls["registry_calls"], 1)

    def test_push_promoted_refuses_empty_intervals_map(self):
        # C1: a template without playback identifiers yields
        # intervals_by_asset == {}; pushing it would store an empty
        # intervalsByAsset map (clearing other guest overrides) yet
        # report success. _push_promoted must refuse before amain.
        fake, calls = self._install_fake_update_intervals()
        flt = make_template()
        flt["identifiers"] = {}
        orig = sys.modules.get("update_intervals")
        sys.modules["update_intervals"] = fake
        stderr = io.StringIO()
        try:
            with contextlib.redirect_stderr(stderr):
                pushed, registry = promote_filter._push_promoted(flt)
        finally:
            if orig is None:
                sys.modules.pop("update_intervals", None)
            else:
                sys.modules["update_intervals"] = orig
        self.assertFalse(pushed)
        self.assertFalse(registry)
        self.assertIsNone(calls["intervals"])  # amain never called
        self.assertEqual(calls["registry_calls"], 0)
        self.assertIn("no playback identifiers", stderr.getvalue())

    def test_push_promoted_amain_failure_skips_registry(self):
        fake, calls = self._install_fake_update_intervals(amain_result=2)
        orig = sys.modules.get("update_intervals")
        sys.modules["update_intervals"] = fake
        try:
            pushed, registry = promote_filter._push_promoted(make_template())
        finally:
            if orig is None:
                sys.modules.pop("update_intervals", None)
            else:
                sys.modules["update_intervals"] = orig
        self.assertFalse(pushed)
        self.assertFalse(registry)
        self.assertEqual(calls["registry_calls"], 0)


class CliTest(unittest.TestCase):
    def _write_inputs(self, runs):
        asset = asset_with([span(1000.0, 1010.0, "kissing", ["kissing"]),
                            span(3000.0, 3010.0, "nudity", ["nudity"])])
        (runs / "myshow.asset.json").write_text(
            json.dumps(asset), encoding="utf-8")
        (runs / "myshow.syft.json").write_text(
            json.dumps(make_template()), encoding="utf-8")
        (runs / "myshow-refine.json").write_text(json.dumps(refine_report(
            intervals=[span(1005.0, 1012.0, "kissing", ["kissing"])])),
            encoding="utf-8")
        # The windows plan file (different schema) must be excluded from
        # the default refine glob, not parsed as a refine report.
        (runs / "myshow-refine-windows.json").write_text(
            json.dumps([{"name": "w00", "pres": 1000.0, "secs": 90}]),
            encoding="utf-8")
        # Also a suffixed plan file (live bug: the default glob used
        # to choke on <slug>-refine-confirmed-windows.json).
        (runs / "myshow-refine-confirmed-windows.json").write_text(
            json.dumps([{"name": "w00", "pres": 1000.0, "secs": 90}]),
            encoding="utf-8")

    def _run_main(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = promote_filter.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_main_dry_run_writes_files_and_json_summary(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            self._write_inputs(runs)
            rc, out, _err = self._run_main(
                ["--slug", "myshow", "--runs-dir", str(runs)])
            self.assertEqual(rc, 0)
            lines = [ln for ln in out.splitlines() if ln.strip()]
            summary = json.loads(lines[-1])
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["slug"], "myshow")
            self.assertEqual(summary["cuts"], 1)
            self.assertEqual(summary["segments"], [
                {"start": 1003.0, "end": 1014.0, "category": "sex",
                 "tags": ["kissing"]}])
            self.assertFalse(summary["pushed"])
            self.assertFalse(summary["registry"])
            self.assertTrue(summary["promoted_file"].endswith(
                "myshow.promoted.syft.json"))
            promoted = json.loads(
                (runs / "myshow.promoted.syft.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(len(promoted["segments"]), 1)
            self.assertEqual(promoted["title"], "My Show")
            self.assertEqual(promoted["identifiers"],
                             {"disneyplus": "asset-uuid-1"})
            report_text = (runs / "myshow-promotion-report.md").read_text(
                encoding="utf-8")
            self.assertIn("## Promoted", report_text)
            self.assertIn("1003-1014s", report_text)
            self.assertIn("## Excluded unreproduced", report_text)
            self.assertIn("3000-3010s", report_text)
            self.assertIn("## Candidates refine-only", report_text)
            # Atomic writes leave no tmp files behind.
            self.assertEqual(list(runs.glob("*.tmp")), [])

    def test_main_apply_pushes_via_patched_pusher(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            self._write_inputs(runs)
            calls = []
            orig_push = promote_filter._push_promoted

            def fake_push(flt):
                calls.append(flt)
                return True, True

            promote_filter._push_promoted = fake_push
            try:
                rc, out, _err = self._run_main(
                    ["--slug", "myshow", "--runs-dir", str(runs), "--apply"])
            finally:
                promote_filter._push_promoted = orig_push
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            summary = json.loads(
                [ln for ln in out.splitlines() if ln.strip()][-1])
            self.assertTrue(summary["ok"])
            self.assertTrue(summary["pushed"])
            self.assertTrue(summary["registry"])

    def test_main_apply_zero_segments_still_pushes(self):
        # C2: promotion producing zero segments must still push the
        # empty per-asset list ("checked, no cuts"), replacing any
        # stale intervals stored for the title.
        with TemporaryDirectory() as td:
            runs = Path(td)
            (runs / "myshow.asset.json").write_text(json.dumps(
                asset_with([span(1000.0, 1010.0, "kissing", ["kissing"])])),
                encoding="utf-8")
            (runs / "myshow.syft.json").write_text(
                json.dumps(make_template()), encoding="utf-8")
            (runs / "myshow-refine.json").write_text(
                json.dumps(refine_report()), encoding="utf-8")
            calls = []
            orig_push = promote_filter._push_promoted

            def fake_push(flt):
                calls.append(flt)
                return True, False

            promote_filter._push_promoted = fake_push
            try:
                rc, out, _err = self._run_main(
                    ["--slug", "myshow", "--runs-dir", str(runs), "--apply"])
            finally:
                promote_filter._push_promoted = orig_push
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["segments"], [])
            summary = json.loads(
                [ln for ln in out.splitlines() if ln.strip()][-1])
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["cuts"], 0)
            self.assertTrue(summary["pushed"])

    def test_main_apply_without_identifiers_exits_2(self):
        # C1 at CLI level: --apply on an identifiers-less template
        # must fail (rc 2, ok:false) without ever calling amain.
        with TemporaryDirectory() as td:
            runs = Path(td)
            self._write_inputs(runs)
            template = json.loads(
                (runs / "myshow.syft.json").read_text(encoding="utf-8"))
            template["identifiers"] = {}
            (runs / "myshow.syft.json").write_text(
                json.dumps(template), encoding="utf-8")
            calls = {"intervals": "unset"}
            fake = types.ModuleType("update_intervals")

            async def amain(intervals, dry_run):
                calls["intervals"] = intervals
                return 0

            fake.amain = amain
            fake.update_library_registry = lambda flt: True
            orig = sys.modules.get("update_intervals")
            sys.modules["update_intervals"] = fake
            try:
                rc, out, _err = self._run_main(
                    ["--slug", "myshow", "--runs-dir", str(runs), "--apply"])
            finally:
                if orig is None:
                    sys.modules.pop("update_intervals", None)
                else:
                    sys.modules["update_intervals"] = orig
            self.assertEqual(rc, 2)
            self.assertEqual(calls["intervals"], "unset")
            summary = json.loads(
                [ln for ln in out.splitlines() if ln.strip()][-1])
            self.assertFalse(summary["ok"])

    def test_main_missing_files_exits_2_with_json_error_line(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            rc, out, err = self._run_main(
                ["--slug", "myshow", "--runs-dir", str(runs)])
            self.assertEqual(rc, 2)
            summary = json.loads(
                [ln for ln in out.splitlines() if ln.strip()][-1])
            self.assertFalse(summary["ok"])
            self.assertIn("myshow.asset.json", summary["error"])
            self.assertFalse(
                (runs / "myshow.promoted.syft.json").exists())

    def test_main_missing_refine_json_exits_2(self):
        with TemporaryDirectory() as td:
            runs = Path(td)
            (runs / "myshow.asset.json").write_text(
                json.dumps(asset_with([])), encoding="utf-8")
            (runs / "myshow.syft.json").write_text(
                json.dumps(make_template()), encoding="utf-8")
            rc, out, _err = self._run_main(
                ["--slug", "myshow", "--runs-dir", str(runs)])
            self.assertEqual(rc, 2)
            summary = json.loads(
                [ln for ln in out.splitlines() if ln.strip()][-1])
            self.assertFalse(summary["ok"])
            self.assertIn("refine", summary["error"])


if __name__ == "__main__":
    unittest.main()
