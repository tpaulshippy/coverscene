"""Unit tests for the POC pipeline (synthetic records only, stdlib only).

Run from the repo root:
    python3 -m unittest filtering.scanner.test_pipeline -v
"""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    from filtering.scanner import detect, evaluate, rules, run_pipeline
except ImportError:  # imported as a top-level test module inside filtering/scanner
    import detect
    import evaluate
    import rules
    import run_pipeline

ASSET = "602fd345-3ad6-33fd-a70d-a0e059b8d38a"


def rec(t, classifier=None, verifier=None, error=None, **extra):
    r = {"t": t, "classifier": classifier, "verifier": verifier, "error": error}
    r.update(extra)
    return r


class RulesDecisionTest(unittest.TestCase):
    def build(self, records):
        return rules.build_intervals(records, ASSET)

    def test_schema_and_asset(self):
        out = self.build([rec(10.0, classifier=0.9)])
        self.assertEqual(out["schema"], 1)
        self.assertEqual(out["asset_id"], ASSET)

    def test_auto_tier_ignores_verifier(self):
        out = self.build([rec(10.0, classifier=0.92, verifier=0.0)])
        self.assertEqual(out["intervals"], [{"start": 9.0, "end": 11.0, "tags": ["nudity"]}])
        self.assertEqual(out["stats"], {"confirmed": 1, "rejected": 0, "review": 0})

    def test_auto_boundary(self):
        out = self.build([rec(10.0, classifier=0.60, verifier=None)])
        self.assertEqual(len(out["intervals"]), 1)

    def test_suspect_verifier_accept(self):
        out = self.build([rec(10.0, classifier=0.40, verifier=0.85)])
        self.assertEqual(out["intervals"], [{"start": 9.0, "end": 11.0, "tags": ["nudity"]}])

    def test_suspect_verifier_accept_boundary(self):
        out = self.build([rec(10.0, classifier=0.08, verifier=0.70)])
        self.assertEqual(len(out["intervals"]), 1)

    def test_suspect_verifier_reject(self):
        out = self.build([rec(10.0, classifier=0.40, verifier=0.10)])
        self.assertEqual(out["intervals"], [])
        self.assertEqual(out["stats"]["rejected"], 1)

    def test_suspect_verifier_reject_boundary(self):
        out = self.build([rec(10.0, classifier=0.40, verifier=0.30)])
        self.assertEqual(out["intervals"], [])
        self.assertEqual(out["stats"]["rejected"], 1)

    def test_below_suspect_ignores_verifier(self):
        out = self.build([rec(10.0, classifier=0.05, verifier=0.99)])
        self.assertEqual(out["intervals"], [])
        self.assertEqual(out["stats"]["rejected"], 1)

    def test_review_verifier_missing(self):
        out = self.build([rec(10.0, classifier=0.40, verifier=None)])
        self.assertEqual(out["intervals"], [])
        self.assertEqual(out["review"][0]["reason"], "verifier_missing")
        self.assertEqual(out["stats"]["review"], 1)
        # Suspect-classifier review (no error): nudity tag from the
        # classifier's exposed-label score.
        self.assertEqual(out["review"][0]["tags"], ["nudity"])

    def test_review_verifier_uncertain(self):
        out = self.build([rec(10.0, classifier=0.40, verifier=0.50)])
        self.assertEqual(out["review"][0]["reason"], "verifier_uncertain")

    def test_review_verifier_error(self):
        out = self.build(
            [rec(10.0, classifier=0.40, verifier=None, verifier_error="kaboom")]
        )
        self.assertEqual(out["review"][0]["reason"], "verifier_error")

    def test_review_generic_error_on_suspect_gives_verifier_error(self):
        out = self.build([rec(10.0, classifier=0.40, verifier=None, error="vlm down")])
        self.assertEqual(out["review"][0]["reason"], "verifier_error")

    def test_review_classifier_error_none_score(self):
        out = self.build([rec(10.0, classifier=None, error="model crashed")])
        self.assertEqual(out["review"][0]["reason"], "classifier_error")
        self.assertEqual(out["intervals"], [])
        # Error review: no tags invented.
        self.assertEqual(out["review"][0]["tags"], [])

    def test_review_classifier_error_even_when_score_high(self):
        # Error present -> never silently auto-confirmed.
        out = self.build([rec(10.0, classifier=0.92, verifier=0.9, error="boom")])
        self.assertEqual(out["intervals"], [])
        self.assertEqual(out["review"][0]["reason"], "classifier_error")

    def test_stats_counts(self):
        out = self.build(
            [
                rec(10.0, classifier=0.9),                     # confirmed
                rec(20.0, classifier=0.1, verifier=0.1),       # rejected
                rec(30.0, classifier=0.01),                    # rejected
                rec(40.0, classifier=None),                    # review
            ]
        )
        self.assertEqual(
            out["stats"], {"confirmed": 1, "rejected": 2, "review": 1}
        )

    def test_custom_config(self):
        cfg = rules.RulesConfig(auto_threshold=0.95, point_span_s=4.0)
        out = rules.build_intervals(
            [rec(10.0, classifier=0.9, verifier=0.9)], ASSET, cfg
        )
        # 0.9 < 0.95 -> suspect tier, verifier accepts; span 4s -> [8, 12]
        self.assertEqual(out["intervals"], [{"start": 8.0, "end": 12.0, "tags": ["nudity"]}])


class RulesMergeClampTest(unittest.TestCase):
    def build(self, records):
        return rules.build_intervals(records, ASSET)

    def test_gap_merge(self):
        # [9,11] and [15,17]: gap 4 <= 5 -> merged
        out = self.build([rec(10.0, classifier=0.9), rec(16.0, classifier=0.9)])
        self.assertEqual(out["intervals"], [{"start": 9.0, "end": 17.0, "tags": ["nudity"]}])

    def test_gap_merge_boundary_exact(self):
        # [9,11] and [16,18]: gap exactly 5 -> merged (<=)
        out = self.build([rec(10.0, classifier=0.9), rec(17.0, classifier=0.9)])
        self.assertEqual(out["intervals"], [{"start": 9.0, "end": 18.0, "tags": ["nudity"]}])

    def test_no_merge_when_gap_too_large(self):
        # [9,11] and [19,21]: gap 8 > 5 -> separate
        out = self.build([rec(10.0, classifier=0.9), rec(20.0, classifier=0.9)])
        self.assertEqual(
            out["intervals"],
            [{"start": 9.0, "end": 11.0, "tags": ["nudity"]},
             {"start": 19.0, "end": 21.0, "tags": ["nudity"]}],
        )

    def test_clamp_and_sort(self):
        out = self.build(
            [
                rec(100.0, classifier=0.9),
                rec(10.0, classifier=0.9),
                rec(0.0, classifier=0.9),
            ]
        )
        starts = [iv["start"] for iv in out["intervals"]]
        self.assertEqual(starts, [0.0, 9.0, 99.0])
        self.assertEqual(out["intervals"][0],
                         {"start": 0.0, "end": 1.0, "tags": ["nudity"]})

    def test_review_merges_separately_not_with_confirmed(self):
        out = self.build(
            [
                rec(10.0, classifier=0.9),                    # confirmed [9,11]
                rec(13.0, classifier=None),                   # review [12,14]
                rec(21.0, classifier=None),                   # review [20,22]
                rec(23.0, classifier=0.4, verifier=0.5),      # review [22,24]
            ]
        )
        self.assertEqual(out["intervals"], [{"start": 9.0, "end": 11.0, "tags": ["nudity"]}])
        # [12,14] stays separate (gap 6 > 5); [20,22]+[22,24] merge.
        self.assertEqual(len(out["review"]), 2)
        self.assertEqual(out["review"][0]["reason"], "classifier_error")
        self.assertEqual(out["review"][1]["start"], 20.0)
        self.assertEqual(out["review"][1]["end"], 24.0)


class EvaluateTest(unittest.TestCase):
    def test_perfect_overlap(self):
        gt = [
            {"start": 0.0, "end": 10.0, "category": "nudity"},
            {"start": 20.0, "end": 30.0, "category": "violence"},
        ]
        pred = [dict(iv) for iv in gt]
        m = evaluate.evaluate(pred, gt)
        self.assertAlmostEqual(m["tp_seconds"], 20.0)
        self.assertAlmostEqual(m["fp_seconds"], 0.0)
        self.assertAlmostEqual(m["fn_seconds"], 0.0)
        self.assertAlmostEqual(m["precision"], 1.0)
        self.assertAlmostEqual(m["recall"], 1.0)
        self.assertAlmostEqual(m["f1"], 1.0)
        self.assertAlmostEqual(m["event_hit_rate"], 1.0)
        self.assertEqual(m["per_category"]["nudity"]["fn_seconds"], 0.0)
        self.assertEqual(m["per_category"]["violence"]["fp_seconds"], 0.0)

    def test_both_empty(self):
        m = evaluate.evaluate([], [])
        self.assertAlmostEqual(m["tp_seconds"], 0.0)
        self.assertAlmostEqual(m["precision"], 1.0)
        self.assertAlmostEqual(m["recall"], 1.0)
        self.assertAlmostEqual(m["f1"], 1.0)
        self.assertAlmostEqual(m["event_hit_rate"], 1.0)

    def test_empty_prediction(self):
        gt = [{"start": 0.0, "end": 10.0, "category": "nudity"}]
        m = evaluate.evaluate([], gt)
        self.assertAlmostEqual(m["fn_seconds"], 10.0)
        self.assertAlmostEqual(m["precision"], 0.0)
        self.assertAlmostEqual(m["recall"], 0.0)
        self.assertAlmostEqual(m["f1"], 0.0)
        self.assertAlmostEqual(m["event_hit_rate"], 0.0)
        self.assertAlmostEqual(m["per_category"]["nudity"]["fn_seconds"], 10.0)

    def test_partial_overlap(self):
        gt = [
            {"start": 0.0, "end": 10.0, "category": "nudity"},
            {"start": 20.0, "end": 30.0, "category": "violence"},
        ]
        pred = [{"start": 5.0, "end": 15.0}, {"start": 22.0, "end": 25.0}]
        m = evaluate.evaluate(pred, gt)
        self.assertAlmostEqual(m["tp_seconds"], 8.0)
        self.assertAlmostEqual(m["fp_seconds"], 5.0)
        self.assertAlmostEqual(m["fn_seconds"], 12.0)
        self.assertAlmostEqual(m["precision"], 8.0 / 13.0)
        self.assertAlmostEqual(m["recall"], 0.4)
        self.assertAlmostEqual(m["f1"], 2 * (8 / 13) * 0.4 / (8 / 13 + 0.4))
        self.assertAlmostEqual(m["event_hit_rate"], 1.0)
        self.assertAlmostEqual(m["per_category"]["nudity"]["fn_seconds"], 5.0)
        self.assertAlmostEqual(m["per_category"]["violence"]["fn_seconds"], 7.0)
        # Predicted intervals carry no category -> FP attributed to "unknown".
        self.assertAlmostEqual(m["per_category"]["unknown"]["fp_seconds"], 5.0)

    def test_per_category_fp_from_predicted_category(self):
        gt = [{"start": 0.0, "end": 10.0, "category": "nudity"}]
        pred = [
            {"start": 0.0, "end": 10.0, "category": "nudity"},
            {"start": 20.0, "end": 24.0, "category": "violence"},
        ]
        m = evaluate.evaluate(pred, gt)
        self.assertAlmostEqual(m["fp_seconds"], 4.0)
        self.assertAlmostEqual(m["per_category"]["violence"]["fp_seconds"], 4.0)
        self.assertAlmostEqual(m["per_category"]["violence"]["fn_seconds"], 0.0)

    def test_per_tag_attribution_explodes_gt_and_pred_tags(self):
        # GT interval tagged nudity+gore, predicted tagged nudity only:
        # TP/FN credit every GT tag in full, FP credits pred tags.
        gt = [{"start": 0.0, "end": 10.0, "tags": ["nudity", "gore"]}]
        pred = [{"start": 5.0, "end": 15.0, "tags": ["nudity"]}]
        m = evaluate.evaluate(pred, gt)
        self.assertAlmostEqual(m["tp_seconds"], 5.0)
        self.assertAlmostEqual(m["fp_seconds"], 5.0)
        self.assertAlmostEqual(m["fn_seconds"], 5.0)
        self.assertAlmostEqual(m["per_category"]["nudity"]["tp_seconds"], 5.0)
        self.assertAlmostEqual(m["per_category"]["nudity"]["fp_seconds"], 5.0)
        self.assertAlmostEqual(m["per_category"]["nudity"]["fn_seconds"], 5.0)
        self.assertAlmostEqual(m["per_category"]["gore"]["fn_seconds"], 5.0)
        self.assertAlmostEqual(m["per_category"]["gore"]["tp_seconds"], 5.0)
        self.assertAlmostEqual(m["per_category"]["gore"]["fp_seconds"], 0.0)

    def test_per_tag_fp_explodes_pred_tags(self):
        gt = []
        pred = [{"start": 0.0, "end": 6.0, "tags": ["nudity", "violence"]}]
        m = evaluate.evaluate(pred, gt)
        self.assertAlmostEqual(m["fp_seconds"], 6.0)
        self.assertAlmostEqual(m["per_category"]["nudity"]["fp_seconds"], 6.0)
        self.assertAlmostEqual(m["per_category"]["violence"]["fp_seconds"], 6.0)

    def test_event_miss(self):
        gt = [
            {"start": 0.0, "end": 10.0, "category": "nudity"},
            {"start": 20.0, "end": 30.0, "category": "violence"},
        ]
        m = evaluate.evaluate([{"start": 5.0, "end": 6.0}], gt)
        self.assertAlmostEqual(m["event_hit_rate"], 0.5)
        self.assertEqual(m["event_hits"], 1)
        self.assertEqual(m["event_total"], 2)


class DetectStubTest(unittest.TestCase):
    def test_ffmpeg_missing_raises(self):
        with mock.patch.object(detect.shutil, "which", return_value=None):
            with self.assertRaises(RuntimeError):
                detect.extract_keyframes_ffmpeg("in.mp4", "out")

    def test_stubs_raise_honestly(self):
        with self.assertRaises(RuntimeError):
            detect.PySceneDetectKeyframeExtractor()

    def test_nudenet_missing_raises_install_hint(self):
        with mock.patch.dict(sys.modules, {"nudenet": None}):
            with self.assertRaises(RuntimeError):
                detect.NudeNetClassifier()


class CliEndToEndTest(unittest.TestCase):
    def test_run_pipeline_and_evaluate_cli(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            frames = td / "frames.jsonl"
            frames.write_text(
                "\n".join(
                    [
                        json.dumps(rec(10.0, classifier=0.92)),
                        json.dumps(rec(20.0, classifier=0.40, verifier=0.85)),
                        "this is not json",
                        json.dumps(rec(30.0, classifier=None, error="boom")),
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            out_json = td / "asset.json"
            frag = td / "out.js"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(_HERE / "run_pipeline.py"),
                    str(frames),
                    "--asset", ASSET,
                    "--out", str(out_json),
                    "--js-fragment", str(frag),
                ],
                capture_output=True,
                text=True,
                cwd=str(_HERE),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("invalid", proc.stderr.lower())

            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(data["asset_id"], ASSET)
            self.assertEqual(
                data["intervals"],
                [{"start": 9.0, "end": 11.0, "tags": ["nudity"]},
                 {"start": 19.0, "end": 21.0, "tags": ["nudity"]}],
            )
            self.assertEqual(data["review"][0]["reason"], "classifier_error")

            fragment = frag.read_text(encoding="utf-8")
            self.assertIn(f'"{ASSET}": [', fragment)
            self.assertIn('"start"', fragment)
            # Wrapping in braces must be valid JSON (hence valid JS syntax here).
            wrapped = json.loads("{" + fragment.strip().rstrip(",") + "}")
            self.assertEqual(wrapped, {ASSET: data["intervals"]})

            # evaluate.py CLI: ground_truth.json predicted.json
            gt_file = td / "gt.json"
            pred_file = td / "pred.json"
            gt_file.write_text(
                json.dumps([{"start": 9.0, "end": 21.0, "category": "nudity"}]),
                encoding="utf-8",
            )
            pred_file.write_text(json.dumps(data), encoding="utf-8")
            proc2 = subprocess.run(
                [sys.executable, str(_HERE / "evaluate.py"), str(gt_file), str(pred_file)],
                capture_output=True,
                text=True,
                cwd=str(_HERE),
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            metrics = json.loads(proc2.stdout)
            self.assertAlmostEqual(metrics["tp_seconds"], 4.0)
            self.assertAlmostEqual(metrics["recall"], 4.0 / 12.0)

    def test_missing_asset_exits_2(self):
        with tempfile.TemporaryDirectory() as td:
            frames = Path(td) / "frames.jsonl"
            frames.write_text(json.dumps(rec(1.0, classifier=0.9)), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(_HERE / "run_pipeline.py"),
                    str(frames),
                    "--out", str(Path(td) / "x.json"),
                ],
                capture_output=True,
                text=True,
                cwd=str(_HERE),
            )
            self.assertEqual(proc.returncode, 2)


class ExposedScoreTest(unittest.TestCase):
    def test_narrow_set_ignores_belly_armpits(self):
        score, hits = detect.exposed_score([
            {"class": "BELLY_EXPOSED", "score": 0.91},
            {"class": "ARMPITS_EXPOSED", "score": 0.86},
            {"class": "FEMALE_BREAST_EXPOSED", "score": 0.42},
        ])
        self.assertEqual(score, 0.42)
        self.assertEqual(hits[0]["label"], "BELLY_EXPOSED")  # hits keep all, sorted

    def test_no_exposed_is_zero(self):
        score, _ = detect.exposed_score([{"class": "FACE_MALE", "score": 0.99}])
        self.assertEqual(score, 0.0)
        self.assertEqual(detect.exposed_score([]), (0.0, []))
        self.assertEqual(detect.exposed_score(None), (0.0, []))


class NudeNetClassifierFakeTest(unittest.TestCase):
    class FakeDetector:
        def __init__(self):
            self.seen = None

        def detect(self, image):
            self.seen = image
            return [{"class": "BUTTOCKS_EXPOSED", "score": 0.77, "box": [0, 0, 3, 3]}]

    def test_classify_and_call_with_fake_detector(self):
        fake = self.FakeDetector()
        clf = detect.NudeNetClassifier(detector=fake)
        out = clf.classify("frame.png")
        self.assertEqual(fake.seen, "frame.png")  # path passed through untouched
        self.assertEqual(out["score"], 0.77)
        self.assertEqual(clf("frame.png"), 0.77)


@unittest.skipUnless(importlib.util.find_spec("PIL") and importlib.util.find_spec("numpy"),
                     "Pillow/numpy not installed")
class LiveSampleHelpersTest(unittest.TestCase):
    def test_frame_diff(self):
        import numpy as np

        try:
            import live_sample
        except ImportError as exc:  # CDP host tooling may be unavailable
            self.skipTest(f"live_sample import unavailable: {exc}")
        a = np.zeros((98, 160), dtype="uint8")
        b = np.full((98, 160), 255, dtype="uint8")
        self.assertEqual(live_sample.frame_diff(a, a.copy()), 0.0)
        self.assertEqual(live_sample.frame_diff(a, b), 255.0)
        self.assertEqual(live_sample.frame_diff(None, b), float("inf"))


if __name__ == "__main__":
    unittest.main()
