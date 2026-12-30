"""Detection-stage adapters: interface-only, honestly stubbed (stdlib only).

This module must stay importable with the Python standard library alone.
Nothing here guesses third-party APIs:

* ``extract_keyframes_ffmpeg`` is fully implemented against the ``ffmpeg``
  CLI (scene-select filter). It raises ``RuntimeError`` if ffmpeg is absent.
* ``NudeNetClassifier`` is implemented and verified against the installed
  ``nudenet`` package (``NudeDetector.detect`` accepts a path, bytes, or
  an ``np.ndarray`` and returns ``[{"class", "score", "box"}]``). Scoring
  works fully in memory -- live sampling never writes frames to disk.
* ``PySceneDetectKeyframeExtractor`` still only try-imports and raises:
  its call surface is not verified in this POC yet (ffmpeg extraction
  covers offline files; the live sampler gates on frame diff instead).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable, Protocol, Union

__all__ = [
    "Classifier",
    "Verifier",
    "extract_keyframes_ffmpeg",
    "PySceneDetectKeyframeExtractor",
    "SceneDetectExtractor",
    "NudeNetClassifier",
    "NudeNetDetector",
    "EXPOSED_LABELS",
    "exposed_score",
]

FrameRef = Union[str, Path]


class Classifier(Protocol):
    """Cheap first-stage scorer: frame -> probability in [0, 1]."""

    def __call__(self, frame: FrameRef) -> float: ...


class Verifier(Protocol):
    """Second-stage scorer consulted only on suspicious frames."""

    def __call__(self, frame: FrameRef) -> float: ...


# Plain-callable forms of the same contracts, for lightweight adapters.
ClassifierFn = Callable[[FrameRef], float]
VerifierFn = Callable[[FrameRef], float]


def extract_keyframes_ffmpeg(
    video_path: Union[str, Path],
    out_dir: Union[str, Path],
    threshold: float = 0.4,
) -> list:
    """Extract scene-change keyframes with ffmpeg's scene-select filter.

    Runs (in ``out_dir``)::

        ffmpeg -hide_banner -i <video> \
          -vf "select='gt(scene\\,<threshold>)',metadata=print:file='timestamps.txt'" \
          frame_%06d.png

    Writes ``frame_000001.png``, ... plus ``timestamps.txt`` (frame
    metadata incl. pts_time for each selected frame, via the metadata
    print filter). Returns the sorted list of extracted frame Paths.
    Raises ``RuntimeError`` if ffmpeg is missing or exits non-zero.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "ffmpeg not found on PATH; install ffmpeg to extract keyframes"
        )
    if not (0.0 <= float(threshold) <= 1.0):
        raise ValueError(f"scene threshold must be in [0, 1], got {threshold!r}")

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    video = Path(video_path).resolve()

    scene_filter = (
        f"select='gt(scene\\,{float(threshold)})',"
        "metadata=print:file='timestamps.txt'"
    )
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "info",
        "-i", str(video),
        "-vf", scene_filter,
        # No -vsync/-fps_mode: the select filter drops frames before the
        # encoder, and newer ffmpeg removed -vsync.
        "frame_%06d.png",
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(out),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-5:]
        raise RuntimeError(
            f"ffmpeg keyframe extraction failed (exit {proc.returncode}): "
            + " | ".join(tail)
        )
    return sorted(out.glob("frame_*.png"))


class PySceneDetectKeyframeExtractor:
    """TODO(POC): verify the PySceneDetect API before use. Do not guess.

    Intent once verified: scene-detect ``video_path`` and return keyframe
    image paths + content-time timestamps, replacing
    ``extract_keyframes_ffmpeg`` as the keyframe source.
    """

    def __init__(self, *args, **kwargs) -> None:
        try:
            import scenedetect  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "PySceneDetect is not installed; install it (e.g. "
                "'pip install scenedetect[opencv]') and verify its current "
                "API before wiring this adapter -- the call surface is "
                "deliberately not guessed here"
            ) from exc
        raise RuntimeError(
            "PySceneDetect is installed but this adapter's API usage is "
            "unverified in the POC; TODO: verify the scenedetect API "
            "against the installed version, then implement __call__"
        )

    def __call__(self, video_path: Union[str, Path], out_dir: Union[str, Path]) -> list:
        raise RuntimeError("PySceneDetect adapter is not implemented (see TODO above)")


SceneDetectExtractor = PySceneDetectKeyframeExtractor


# Labels whose exposure counts toward the pipeline classifier score.
# Deliberately narrow for a kid-safety filter: sexual nudity classes only.
# Feet/belly/armpits/male-breast exposure are common in ordinary content
# (swimwear, sports) and are reported in hits but do not raise the score;
# calibration against a labeled set may revise this (see README).
EXPOSED_LABELS = frozenset({
    "FEMALE_BREAST_EXPOSED",
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "ANUS_EXPOSED",
    "BUTTOCKS_EXPOSED",
})


def exposed_score(detections, exposed_labels=EXPOSED_LABELS):
    """Aggregate NudeNet detections -> (score, hits).

    ``score`` is the max score among exposed-class detections (0.0 if
    none); ``hits`` is a compact [{"label", "score"}] list of *all*
    detections, sorted by score desc, for the record/audit trail.
    Pure function -- unit-testable without the model.
    """
    hits = []
    score = 0.0
    for det in detections or []:
        label = str(det.get("class", ""))
        det_score = float(det.get("score", 0.0))
        hits.append({"label": label, "score": round(det_score, 4)})
        if label in exposed_labels and det_score > score:
            score = det_score
    hits.sort(key=lambda h: h["score"], reverse=True)
    return round(score, 4), hits


class NudeNetClassifier:
    """Cheap local ONNX classifier (first stage of the pipeline).

    Verified API (installed nudenet): ``NudeDetector().detect(image)``
    accepts a path, bytes, or ``np.ndarray`` (RGB) and returns a list of
    ``{"class": label, "score": float, "box": [x, y, w, h]}`` dicts.
    Frames are scored in memory; nothing here writes image files.
    ``detector`` may be injected (tests use a fake with a ``detect``).
    """

    def __init__(self, detector=None) -> None:
        if detector is None:
            try:
                from nudenet import NudeDetector
            except ImportError as exc:
                raise RuntimeError(
                    "NudeNet is not installed; install it with "
                    "'pip install nudenet' to run the classifier stage"
                ) from exc
            detector = NudeDetector()
        self._detector = detector

    def classify(self, image):
        """Score one frame -> {"score": float, "hits": [...]}.

        ``image``: path/str/bytes (passed through to NudeNet), a PIL
        Image (converted to an RGB ndarray), or an ``np.ndarray``.
        """
        probe = image
        # PIL Image without importing PIL unconditionally: duck-type on
        # the convert/size attributes nudenet itself would not accept.
        if hasattr(image, "convert") and hasattr(image, "size") and not isinstance(image, (str, Path, bytes)):
            import numpy as np

            probe = np.asarray(image.convert("RGB"))
        detections = self._detector.detect(probe)
        score, hits = exposed_score(detections)
        return {"score": score, "hits": hits}

    def score_frame(self, image) -> float:
        return self.classify(image)["score"]

    def __call__(self, frame: FrameRef) -> float:
        return self.score_frame(frame)


NudeNetDetector = NudeNetClassifier
