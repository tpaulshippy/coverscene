"""Unit tests for the VLM verifier + ONNX safety classifier stages.

Synthetic records only: fake transports, fake PIL-like objects, fake
ONNX sessions. No network, no real model, no downloads.

Run from the repo root:
    python3 -m unittest filtering.scanner.test_vlm_verifier -v
"""

import base64
import importlib.util
import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    from filtering.scanner import safety_classifier, vlm_verifier
except ImportError:  # imported as a top-level test module inside filtering/scanner
    import safety_classifier
    import vlm_verifier


ALL_CATEGORIES = (
    "nudity", "sexual_activity", "kissing", "immodesty", "violence",
    "gore", "substance_use", "medical_body_process", "vulgar_gesture",
    "frightening_disturbing",
)


def content_dict(**over):
    data = {
        "description": "A person standing in a kitchen.",
        "nudity": 0,
        "sexual_activity": 0,
        "kissing": 0,
        "immodesty": 0,
        "violence": 0,
        "gore": 0,
        "substance_use": 0,
        "medical_body_process": 0,
        "vulgar_gesture": 0,
        "frightening_disturbing": 0,
        "confidence": 3,
    }
    data.update(over)
    return data


def content_str(**over):
    return json.dumps(content_dict(**over))


def response_of(content):
    return {"model": "qwen3-vl:2b-instruct", "message": {"role": "assistant", "content": content}}


class FakeTransport:
    """Queued fake transport: payloads recorded, items returned/raised."""

    def __init__(self, *items):
        self.items = list(items)
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(payload)
        if not self.items:
            raise AssertionError("FakeTransport called more times than queued")
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakePILImage:
    """Minimal PIL-like stub: size/mode/convert/resize/save."""

    def __init__(self, size=(100, 50), mode="RGB", payload=None):
        self.size = size
        self.mode = mode
        self.payload = payload if payload is not None else b"fake-jpeg:" + str(size).encode()
        self.converted_to = None
        self.resized_to = None
        self.resized_image = None
        self.saved_with = None

    def convert(self, mode):
        self.converted_to = mode
        return FakePILImage(size=self.size, mode=mode, payload=self.payload)

    def resize(self, size, resample=None):
        self.resized_to = size
        self.resized_image = FakePILImage(size=size, mode=self.mode)
        return self.resized_image

    def save(self, fp, format=None, quality=None):
        self.saved_with = {"format": format, "quality": quality}
        fp.write(self.payload)


class ParseVlmContentTest(unittest.TestCase):
    def test_valid_content(self):
        parsed, error = vlm_verifier.parse_vlm_content(
            content_str(nudity=2, violence=1, kissing=2,
                        substance_use=1, frightening_disturbing=3,
                        confidence=2)
        )
        self.assertIsNone(error)
        self.assertEqual(parsed["description"], "A person standing in a kitchen.")
        self.assertEqual(parsed["nudity"], 2)
        self.assertEqual(parsed["sexual_activity"], 0)
        self.assertEqual(parsed["kissing"], 2)
        self.assertEqual(parsed["immodesty"], 0)
        self.assertEqual(parsed["gore"], 0)
        self.assertEqual(parsed["violence"], 1)
        self.assertEqual(parsed["substance_use"], 1)
        self.assertEqual(parsed["medical_body_process"], 0)
        self.assertEqual(parsed["vulgar_gesture"], 0)
        self.assertEqual(parsed["frightening_disturbing"], 3)
        self.assertEqual(parsed["confidence"], 2)

    def test_invalid_json(self):
        parsed, error = vlm_verifier.parse_vlm_content("this is not json")
        self.assertIsNone(parsed)
        self.assertIn("invalid JSON", error)

    def test_empty_content(self):
        for content in ("", "   ", None):
            parsed, error = vlm_verifier.parse_vlm_content(content)
            self.assertIsNone(parsed)
            self.assertIn("empty", error)

    def test_non_object_json(self):
        parsed, error = vlm_verifier.parse_vlm_content("[1, 2, 3]")
        self.assertIsNone(parsed)
        self.assertIsNotNone(error)

    def test_missing_field(self):
        data = content_dict()
        del data["gore"]
        parsed, error = vlm_verifier.parse_vlm_content(json.dumps(data))
        self.assertIsNone(parsed)
        self.assertIn("gore", error)

    def test_out_of_range_severity(self):
        for bad in (-1, 4, 99):
            parsed, error = vlm_verifier.parse_vlm_content(content_str(nudity=bad))
            self.assertIsNone(parsed, bad)
            self.assertIn("nudity", error)

    def test_non_integer_severity(self):
        parsed, error = vlm_verifier.parse_vlm_content(content_str(violence=1.0))
        self.assertIsNone(parsed)
        self.assertIn("violence", error)
        parsed, error = vlm_verifier.parse_vlm_content(content_str(gore="2"))
        self.assertIsNone(parsed)
        self.assertIn("gore", error)

    def test_bool_severity_excluded(self):
        # JSON true parses to Python True, which subclasses int.
        parsed, error = vlm_verifier.parse_vlm_content(content_str(sexual_activity=True))
        self.assertIsNone(parsed)
        self.assertIn("sexual_activity", error)
        parsed, error = vlm_verifier.parse_vlm_content(content_str(confidence=False))
        self.assertIsNone(parsed)
        self.assertIn("confidence", error)

    def test_constants_match_spec(self):
        self.assertEqual(vlm_verifier.CATEGORIES, ALL_CATEGORIES)
        self.assertEqual(
            vlm_verifier.SCHEMA["required"],
            ["description", *ALL_CATEGORIES, "confidence"],
        )
        # Every category is defined in the prompt; visual-only scoring.
        for cat in ALL_CATEGORIES:
            self.assertIn(cat, vlm_verifier.PROMPT)
        self.assertIn("Score only what is visible in the frame",
                      vlm_verifier.PROMPT)
        self.assertIn("no audio categories", vlm_verifier.PROMPT)
        for cat in vlm_verifier.CATEGORIES + ("confidence",):
            self.assertEqual(
                vlm_verifier.SCHEMA["properties"][cat],
                {"type": "integer", "enum": [0, 1, 2, 3]},
            )
        self.assertEqual(
            vlm_verifier.SCHEMA["properties"]["description"], {"type": "string"}
        )
        self.assertTrue(vlm_verifier.PROMPT.startswith("You are a content classifier"))
        self.assertTrue(vlm_verifier.PROMPT.endswith("Output JSON only."))


class OllamaVLMVerifierTest(unittest.TestCase):
    def make(self, *items, **kwargs):
        transport = FakeTransport(*items)
        return vlm_verifier.OllamaVLMVerifier(transport=transport, **kwargs), transport

    def test_valid_response(self):
        verifier, transport = self.make(
            response_of(content_str(nudity=1, confidence=2))
        )
        out = verifier.classify(b"\xff\xd8raw-jpeg-bytes")
        self.assertIsNone(out["error"])
        self.assertEqual(out["description"], "A person standing in a kitchen.")
        self.assertEqual(
            out["categories"],
            {"nudity": 1, "sexual_activity": 0, "kissing": 0,
             "immodesty": 0, "violence": 0, "gore": 0, "substance_use": 0,
             "medical_body_process": 0, "vulgar_gesture": 0,
             "frightening_disturbing": 0},
        )
        self.assertEqual(out["confidence"], 2)
        self.assertEqual(out["model"], "qwen3-vl:2b-instruct")
        self.assertIsInstance(out["latency_s"], float)
        self.assertGreaterEqual(out["latency_s"], 0.0)
        self.assertEqual(len(transport.payloads), 1)

    def test_payload_shape_and_bytes_pass_through(self):
        verifier, transport = self.make(response_of(content_str()))
        verifier.classify(b"already-encoded\x00bytes")
        payload = transport.payloads[0]
        self.assertEqual(payload["model"], "qwen3-vl:2b-instruct")
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["format"], vlm_verifier.SCHEMA)
        self.assertEqual(payload["options"], {"temperature": 0, "num_ctx": 4096})
        message = payload["messages"][0]
        self.assertEqual(message["role"], "user")
        self.assertEqual(message["content"], vlm_verifier.PROMPT)
        # Bytes pass through unchanged (only base64-encoded).
        self.assertEqual(
            base64.b64decode(message["images"][0]), b"already-encoded\x00bytes"
        )

    def test_invalid_json_retried_once_then_error(self):
        verifier, transport = self.make(
            response_of("not json"), response_of("still not json")
        )
        out = verifier.classify(b"x")
        self.assertIsNone(out["categories"])
        self.assertIsNone(out["confidence"])
        self.assertIsNone(out["description"])
        self.assertIn("invalid JSON", out["error"])
        self.assertEqual(len(transport.payloads), 2)  # initial + one retry

    def test_invalid_json_then_valid_on_retry(self):
        verifier, transport = self.make(
            response_of("oops"), response_of(content_str(violence=3))
        )
        out = verifier.classify(b"x")
        self.assertIsNone(out["error"])
        self.assertEqual(out["categories"]["violence"], 3)
        self.assertEqual(len(transport.payloads), 2)

    def test_transport_exception_no_retry_no_raise(self):
        verifier, transport = self.make(RuntimeError("connection refused"))
        out = verifier.classify(b"x")
        self.assertIsNone(out["categories"])
        self.assertIn("transport error", out["error"])
        self.assertIn("connection refused", out["error"])
        self.assertEqual(len(transport.payloads), 1)

    def test_out_of_range_not_retried(self):
        verifier, transport = self.make(response_of(content_str(gore=7)))
        out = verifier.classify(b"x")
        self.assertIsNone(out["categories"])
        self.assertIn("gore", out["error"])
        self.assertEqual(len(transport.payloads), 1)

    def test_bool_severity_rejected(self):
        verifier, _transport = self.make(response_of(content_str(nudity=True)))
        out = verifier.classify(b"x")
        self.assertIsNone(out["categories"])
        self.assertIn("nudity", out["error"])

    def test_empty_content_error(self):
        verifier, transport = self.make(response_of(""), response_of(""))
        out = verifier.classify(b"x")
        self.assertIsNone(out["categories"])
        self.assertIn("empty", out["error"])
        self.assertEqual(len(transport.payloads), 2)

    def test_refusal_text_error(self):
        refusal = "I cannot classify this image."
        verifier, _t = self.make(response_of(refusal), response_of(refusal))
        out = verifier.classify(b"x")
        self.assertIsNone(out["categories"])
        self.assertIn("invalid JSON", out["error"])

    def test_malformed_response_no_raise(self):
        for bad in ({}, {"message": {}}, {"error": "model not found"}, ["nope"], None):
            verifier, _t = self.make(bad)
            out = verifier.classify(b"x")
            self.assertIsNone(out["categories"], bad)
            self.assertIsNotNone(out["error"], bad)

    def test_unsupported_image_type_error(self):
        verifier, transport = self.make(response_of(content_str()))
        out = verifier.classify(12345)
        self.assertIsNone(out["categories"])
        self.assertIn("image conversion failed", out["error"])
        self.assertEqual(len(transport.payloads), 0)

    def test_missing_file_path_error(self):
        verifier, transport = self.make(response_of(content_str()))
        out = verifier.classify("/nonexistent/definitely-not-here.jpg")
        self.assertIsNone(out["categories"])
        self.assertIn("image conversion failed", out["error"])
        self.assertEqual(len(transport.payloads), 0)

    def test_score_frame_shim(self):
        verifier, _t = self.make(
            response_of(content_str(nudity=3, violence=1)),
            response_of(content_str()),
        )
        self.assertAlmostEqual(verifier.score_frame(b"x"), 1.0)
        self.assertAlmostEqual(verifier(b"x"), 0.0)  # __call__ == score_frame

    def test_score_frame_error_is_zero_but_classify_says_error(self):
        # Documents the shim trap: error and clean both score 0.0, so
        # fail-to-review callers must use classify().
        verifier, _t = self.make(RuntimeError("down"))
        self.assertEqual(verifier.score_frame(b"x"), 0.0)
        verifier2, _t2 = self.make(RuntimeError("down"))
        self.assertIsNotNone(verifier2.classify(b"x")["error"])

    def test_fake_pil_image_resized_and_jpeg_encoded(self):
        verifier, transport = self.make(response_of(content_str()))
        fake = FakePILImage(size=(100, 50))
        out = verifier.classify(fake)
        self.assertIsNone(out["error"])
        # Width 672, aspect preserved: 50 * 672 / 100 == 336.
        self.assertEqual(fake.resized_to, (672, 336))
        resized = fake.resized_image
        self.assertEqual(resized.saved_with, {"format": "JPEG", "quality": 80})
        image_b64 = transport.payloads[0]["messages"][0]["images"][0]
        self.assertEqual(base64.b64decode(image_b64), resized.payload)

    def test_custom_width_and_model(self):
        verifier, transport = self.make(
            response_of(content_str()), width=320, model="other:1b", num_ctx=2048
        )
        fake = FakePILImage(size=(640, 480))
        verifier.classify(fake)
        self.assertEqual(fake.resized_to, (320, 240))
        payload = transport.payloads[0]
        self.assertEqual(payload["model"], "other:1b")
        self.assertEqual(payload["options"]["num_ctx"], 2048)


@unittest.skipUnless(
    importlib.util.find_spec("PIL") and importlib.util.find_spec("numpy"),
    "Pillow/numpy not installed",
)
class RealImageConversionTest(unittest.TestCase):
    def test_path_input_resized_to_width(self):
        from PIL import Image

        verifier = vlm_verifier.OllamaVLMVerifier(
            transport=FakeTransport(response_of(content_str()))
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "frame.png"
            Image.new("RGB", (1344, 100), (10, 20, 30)).save(path)
            out = verifier.classify(path)
        self.assertIsNone(out["error"], out["error"])

    def test_ndarray_input(self):
        import numpy as np
        from PIL import Image

        transport = FakeTransport(response_of(content_str()))
        verifier = vlm_verifier.OllamaVLMVerifier(transport=transport)
        arr = np.zeros((50, 100, 3), dtype=np.uint8)
        arr[:] = (200, 100, 50)
        out = verifier.classify(arr)
        self.assertIsNone(out["error"], out["error"])
        image_b64 = transport.payloads[0]["messages"][0]["images"][0]
        decoded = Image.open(__import__("io").BytesIO(base64.b64decode(image_b64)))
        self.assertEqual(decoded.format, "JPEG")
        self.assertEqual(decoded.size, (672, 336))


class _FakeInput:
    name = "image"
    shape = [1, 3, 224, 224]
    type = "tensor(float)"


class FakeSession:
    """Fake onnxruntime session. Outputs default to [[NSFL, NSFW, SFW]]."""

    def __init__(self, outputs=None, exc=None):
        self.outputs = outputs if outputs is not None else [[0.10, 0.70, 0.20]]
        self.exc = exc
        self.calls = []

    def get_inputs(self):
        return [_FakeInput()]

    def run(self, output_names, feed):
        self.calls.append((output_names, feed))
        if self.exc is not None:
            raise self.exc
        return self.outputs


@unittest.skipUnless(
    importlib.util.find_spec("PIL") and importlib.util.find_spec("numpy"),
    "Pillow/numpy not installed",
)
class SafetyClassifierFakeSessionTest(unittest.TestCase):
    def white_image(self):
        from PIL import Image

        return Image.new("RGB", (10, 10), (255, 255, 255))

    def test_scores_mapping_order(self):
        # Model output order is [NSFL, NSFW, SFW] (verified from the
        # HF README/config): index 0 is NSFL, index 1 is NSFW.
        session = FakeSession(outputs=[[0.10, 0.70, 0.20]])
        clf = safety_classifier.SafetyClassifier(session=session)
        out = clf.classify(self.white_image())
        self.assertIsNone(out["error"])
        self.assertEqual(
            out["scores"], {"NSFW": 0.70, "NSFL": 0.10, "SFW": 0.20}
        )

    def test_feed_is_documented_baked_in_spec(self):
        session = FakeSession()
        clf = safety_classifier.SafetyClassifier(session=session)
        clf.classify(self.white_image())
        _outputs, feed = session.calls[0]
        self.assertIn("image", feed)
        pixels = feed["image"]
        self.assertEqual(pixels.shape, (1, 3, 224, 224))
        self.assertEqual(str(pixels.dtype), "float32")
        # Preprocessing is baked into the ONNX graph: values stay in
        # the 0-255 range (white image -> 255), NOT normalized to 0-1.
        self.assertAlmostEqual(float(pixels.max()), 255.0)

    def test_score_frame_is_max_nsfw_nsfl(self):
        session = FakeSession(outputs=[[0.85, 0.10, 0.05]])
        clf = safety_classifier.SafetyClassifier(session=session)
        self.assertAlmostEqual(clf.score_frame(self.white_image()), 0.85)
        session2 = FakeSession(outputs=[[0.10, 0.70, 0.20]])
        clf2 = safety_classifier.SafetyClassifier(session=session2)
        self.assertAlmostEqual(clf2(self.white_image()), 0.70)  # __call__

    def test_session_exception_is_error_dict(self):
        session = FakeSession(exc=RuntimeError("ort boom"))
        clf = safety_classifier.SafetyClassifier(session=session)
        out = clf.classify(self.white_image())
        self.assertIsNone(out["scores"])
        self.assertIn("ort boom", out["error"])
        self.assertEqual(clf.score_frame(self.white_image()), 0.0)

    def test_wrong_output_length_is_error(self):
        session = FakeSession(outputs=[[0.5, 0.5]])
        clf = safety_classifier.SafetyClassifier(session=session)
        out = clf.classify(self.white_image())
        self.assertIsNone(out["scores"])
        self.assertIsNotNone(out["error"])

    def test_class_names_constant_is_verified_order(self):
        self.assertEqual(
            safety_classifier.CLASS_NAMES, ("NSFL", "NSFW", "SFW")
        )
        self.assertEqual(
            safety_classifier.ONNX_REPO_PATH,
            "onnx/image-safety-classifier-m.onnx",
        )
        self.assertEqual(
            safety_classifier.DOWNLOAD_URL,
            "https://huggingface.co/OwenElliott/image-safety-classifier-m/"
            "resolve/main/onnx/image-safety-classifier-m.onnx",
        )

    def test_fake_session_never_downloads(self):
        with tempfile.TemporaryDirectory() as td:
            session = FakeSession()
            clf = safety_classifier.SafetyClassifier(
                session=session, cache_dir=Path(td) / "cache"
            )
            out = clf.classify(self.white_image())
            self.assertIsNone(out["error"])
            self.assertFalse((Path(td) / "cache").exists())

    def test_default_cache_resolution(self):
        clf = safety_classifier.SafetyClassifier()
        path = clf.resolve_model_path()
        self.assertEqual(path.name, "image-safety-classifier-m.onnx")
        self.assertEqual(path.parent.name, "syft-safety")
        self.assertEqual(path.parent.parent.name, ".cache")


class SafetyClassifierErrorPathTest(unittest.TestCase):
    def test_missing_onnxruntime_is_error_not_raise(self):
        clf = safety_classifier.SafetyClassifier(model_path="/nonexistent/m.onnx")
        with mock.patch.dict(sys.modules, {"onnxruntime": None}):
            out = clf.classify(b"not an image")
        self.assertIsNone(out["scores"])
        self.assertIn("onnxruntime", out["error"].lower())

    def test_missing_model_file_is_error_not_raise(self):
        # onnxruntime may be installed here; a bogus explicit path
        # must still surface as an error dict, never an exception,
        # and must not trigger a download to that path.
        clf = safety_classifier.SafetyClassifier(
            model_path="/nonexistent/definitely/missing-model.onnx"
        )
        out = clf.classify(b"not an image")
        self.assertIsNone(out["scores"])
        self.assertIsNotNone(out["error"])

    def test_env_override_resolution(self):
        with mock.patch.dict("os.environ", {"SYFT_SAFETY_ONNX": "/tmp/env-model.onnx"}):
            clf = safety_classifier.SafetyClassifier()
            self.assertEqual(str(clf.resolve_model_path()), "/tmp/env-model.onnx")


class LazyImportTest(unittest.TestCase):
    def test_import_without_pil_numpy_onnxruntime(self):
        # Fresh interpreter: block the optional deps *before* import
        # and prove both modules import, the VLM classifies bytes via
        # a fake transport, and SafetyClassifier construction does
        # not import onnxruntime. Nothing is uninstalled.
        code = textwrap.dedent(
            """
            import json
            import sys

            sys.path.insert(0, sys.argv[1])
            for name in ("PIL", "numpy", "onnxruntime"):
                sys.modules[name] = None

            import safety_classifier
            import vlm_verifier

            content = json.dumps({
                "description": "clean frame",
                "nudity": 0, "sexual_activity": 0, "kissing": 0,
                "immodesty": 0, "violence": 0, "gore": 0,
                "substance_use": 0, "medical_body_process": 0,
                "vulgar_gesture": 0, "frightening_disturbing": 0,
                "confidence": 3,
            })
            verifier = vlm_verifier.OllamaVLMVerifier(
                transport=lambda payload: {"message": {"content": content}}
            )
            out = verifier.classify(b"raw-encoded-bytes")
            assert out["error"] is None, out
            assert out["categories"]["nudity"] == 0, out

            # Construction must be lazy: no onnxruntime import, no download.
            clf = safety_classifier.SafetyClassifier(session=object())
            assert clf.resolve_model_path().name == "image-safety-classifier-m.onnx"
            print("lazy-ok")
            """
        )
        proc = subprocess.run(
            [sys.executable, "-c", code, str(_HERE)],
            capture_output=True,
            text=True,
            cwd=str(_HERE),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("lazy-ok", proc.stdout)


if __name__ == "__main__":
    unittest.main()
