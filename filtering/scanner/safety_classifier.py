"""Cheap ONNX safety classifier (first-stage scorer).

Model: ``OwenElliott/image-safety-classifier-m`` on Hugging Face.

Verified spec (checked 2026-12-29 against the HF API
``GET /api/models/OwenElliott/image-safety-classifier-m?blobs=true``,
the repo README, and ``config.json`` -- nothing here is guessed):

* ONNX file (the only ``.onnx`` in the repo): ``onnx/image-safety-classifier-m.onnx``
  (46,308,944 bytes). Download URL is
  ``https://huggingface.co/OwenElliott/image-safety-classifier-m/resolve/main/onnx/image-safety-classifier-m.onnx``.
* Preprocessing is *baked into the ONNX graph* -- normalization and
  softmax included. Per the README example, the caller only resizes
  to 224x224 RGB and passes ``[1, 3, 224, 224]`` float32 pixel values
  in the 0-255 range (input name ``"image"``). Do NOT normalize to
  0-1 and do NOT apply the timm mean/std: that would double-process.
* Output order is ``["NSFL", "NSFW", "SFW"]`` (README example and
  ``config.json`` ``label_names`` agree) -- NSFL is index 0, not
  NSFW. :data:`CLASS_NAMES` pins this order.

Runtime behaviour: the session's first input (name, shape, type) is
inspected and logged at load. Feed layout/size are adapted from that
shape (NCHW is the documented default; NHWC/CHW/HWC shapes are
honoured if a future export uses them). One residual uncertainty: the
README example resizes with ``Image.BILINEAR`` -- this module does
the same when Pillow is available, falling back to Pillow's default
resampling for duck-typed stub images.

Stdlib-only at import time; ``onnxruntime``, Pillow and numpy are
imported lazily on first use. :meth:`SafetyClassifier.classify`
never raises: a missing onnxruntime, a missing model, a failed
download, an undecodable image, or a malformed model output all
produce ``{"scores": None, "error": <short reason>}``.
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

__all__ = [
    "SafetyClassifier",
    "CLASS_NAMES",
    "HF_REPO",
    "ONNX_FILENAME",
    "ONNX_REPO_PATH",
    "DOWNLOAD_URL",
    "ENV_VAR",
]

logger = logging.getLogger(__name__)

HF_REPO = "OwenElliott/image-safety-classifier-m"
ONNX_REPO_PATH = "onnx/image-safety-classifier-m.onnx"
ONNX_FILENAME = "image-safety-classifier-m.onnx"
DOWNLOAD_URL = (
    "https://huggingface.co/" + HF_REPO + "/resolve/main/" + ONNX_REPO_PATH
)
ENV_VAR = "SYFT_SAFETY_ONNX"

# Output-index order of the model, verified from the README example
# and config.json label_names.
CLASS_NAMES = ("NSFL", "NSFW", "SFW")

_DEFAULT_INPUT_NAME = "image"
_DEFAULT_SHAPE = [1, 3, 224, 224]
_DEFAULT_SIZE = 224
_MAX_ERROR_LEN = 240


def _short(text) -> str:
    text = " ".join(str(text).split())
    if len(text) > _MAX_ERROR_LEN:
        text = text[: _MAX_ERROR_LEN - 3] + "..."
    return text


def _default_cache_dir() -> Path:
    return Path.home() / ".cache" / "syft-safety"


def _download(url, dest: Path) -> None:
    """Download ``url`` to ``dest`` via a temp file + atomic rename."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent), prefix=dest.name + ".", suffix=".part"
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with urllib.request.urlopen(url, timeout=300) as response:
            with open(tmp, "wb") as fh:
                shutil.copyfileobj(response, fh)
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _int_or_none(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except Exception:
        return None


def _layout_from_shape(shape):
    """Return (layout, height, width) for a session input shape.

    Handles the documented ``[1, 3, 224, 224]`` (NCHW) as well as
    NHWC / CHW / HWC shapes and dynamic (non-int) batch sizes.
    """
    shape = list(shape) if shape else list(_DEFAULT_SHAPE)
    size = _DEFAULT_SIZE
    if len(shape) == 4:
        last = _int_or_none(shape[3])
        second = _int_or_none(shape[1])
        if last == 3 and second != 3:
            return "NHWC", _int_or_none(shape[1]) or size, _int_or_none(shape[2]) or size
        return "NCHW", _int_or_none(shape[2]) or size, _int_or_none(shape[3]) or size
    if len(shape) == 3:
        last = _int_or_none(shape[2])
        first = _int_or_none(shape[0])
        if last == 3 and first != 3:
            return "HWC", _int_or_none(shape[0]) or size, _int_or_none(shape[1]) or size
        return "CHW", _int_or_none(shape[1]) or size, _int_or_none(shape[2]) or size
    return "NCHW", size, size


def _is_pil_like(image) -> bool:
    return (
        hasattr(image, "convert")
        and hasattr(image, "resize")
        and not isinstance(image, (str, os.PathLike, bytes, bytearray))
    )


def _is_array_like(image) -> bool:
    return hasattr(image, "shape") and hasattr(image, "dtype") and not _is_pil_like(image)


def _resize(image, size):
    """Resize a PIL-like image, preferring BILINEAR (README example)."""
    resample = None
    try:
        from PIL import Image as _PILImage

        resampling = getattr(_PILImage, "Resampling", _PILImage)
        resample = getattr(resampling, "BILINEAR", None)
    except Exception:
        resample = None
    if resample is not None:
        try:
            return image.resize(size, resample)
        except TypeError:
            pass
    return image.resize(size)


def _to_pil_rgb(image):
    """Convert any supported input to a PIL RGB image (lazy Pillow)."""
    if isinstance(image, (bytes, bytearray, memoryview)):
        import io

        from PIL import Image

        with Image.open(io.BytesIO(bytes(image))) as opened:
            return opened.convert("RGB")
    if isinstance(image, (str, os.PathLike)):
        from PIL import Image

        with Image.open(image) as opened:
            return opened.convert("RGB")
    if _is_pil_like(image):
        converted = image.convert("RGB")
        return converted if converted is not None else image
    if _is_array_like(image) or hasattr(image, "__array__"):
        import numpy as np
        from PIL import Image

        return Image.fromarray(np.asarray(image)).convert("RGB")
    raise TypeError(f"unsupported image type: {type(image).__name__}")


def _output_scores(outputs):
    """Map raw session output to {"NSFW","NSFL","SFW"} probabilities.

    Raises ValueError on anything that is not three finite numbers.
    Output order is CLASS_NAMES == ("NSFL", "NSFW", "SFW").
    """
    if outputs is None:
        raise ValueError("session returned no outputs")
    try:
        row = outputs[0]
    except Exception as exc:
        raise ValueError(f"unexpected session output: {outputs!r}") from exc
    # Unwrap a [[p0, p1, p2]] batch row.
    try:
        if len(row) == 1:
            inner = row[0]
            if hasattr(inner, "__len__") and len(inner) == 3:
                row = inner
    except Exception:
        pass
    try:
        values = [float(row[i]) for i in range(3)]
    except Exception as exc:
        raise ValueError(f"expected 3 probability values, got {row!r}") from exc
    for value in values:
        if not math.isfinite(value):
            raise ValueError(f"non-finite probability value: {value!r}")
    by_label = dict(zip(CLASS_NAMES, values))
    return {
        "NSFW": by_label["NSFW"],
        "NSFL": by_label["NSFL"],
        "SFW": by_label["SFW"],
    }


class SafetyClassifier:
    """Cheap ONNX NSFW/NSFL/SFW scorer (OwenElliott/image-safety-classifier-m).

    Args:
        model_path: Explicit ONNX file path. When omitted, the
            ``SYFT_SAFETY_ONNX`` environment variable wins, else the
            model is cached at ``~/.cache/syft-safety/<filename>``
            and downloaded from Hugging Face on first use.
        session: An already-created onnxruntime-like session
            (``get_inputs()`` / ``run(outputs, feed)``). Injecting
            one skips model-file resolution entirely -- tests use a
            fake session. Lazy: no onnxruntime import, no download
            happens at construction either way.
        cache_dir: Override for the download cache directory.
        download: Allow downloading the default-cached model on
            first use (explicit/env paths are never downloaded to).
    """

    def __init__(self, model_path=None, session=None, cache_dir=None, download=True, **kwargs):
        # Forgiving aliases for callers guessing a parameter name.
        for alias in ("onnx_path", "path"):
            if alias in kwargs:
                if model_path is None:
                    model_path = kwargs.pop(alias)
                else:
                    kwargs.pop(alias)
        if kwargs:
            raise TypeError(
                "SafetyClassifier got unexpected keyword argument(s): "
                + ", ".join(sorted(kwargs))
            )
        self._model_path = Path(model_path) if model_path is not None else None
        self._session = session
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.download = download
        self._input_name = None
        self._input_shape = None
        self._inspected = False

    # -- model location / download -------------------------------------

    def _cache_directory(self) -> Path:
        return self._cache_dir if self._cache_dir is not None else _default_cache_dir()

    def resolve_model_path(self) -> Path:
        """Where the ONNX file is (or would be) expected. No I/O."""
        if self._model_path is not None:
            return self._model_path
        env_path = os.environ.get(ENV_VAR)
        if env_path:
            return Path(env_path).expanduser()
        return self._cache_directory() / ONNX_FILENAME

    def _ensure_model_file(self) -> Path:
        path = self.resolve_model_path()
        if path.is_file():
            return path
        may_download = (
            self._model_path is None
            and not os.environ.get(ENV_VAR)
            and self.download
        )
        if may_download:
            _download(DOWNLOAD_URL, path)
            if path.is_file():
                return path
        raise FileNotFoundError(
            f"safety model not found at {path} "
            f"(set {ENV_VAR} or download from {DOWNLOAD_URL})"
        )

    # -- session handling ----------------------------------------------

    def _inspect_session(self, session):
        name = _DEFAULT_INPUT_NAME
        shape = list(_DEFAULT_SHAPE)
        input_type = None
        try:
            inputs = session.get_inputs()
        except Exception:
            inputs = None
        if inputs:
            try:
                first = inputs[0]
                name = getattr(first, "name", None) or name
                shape = list(getattr(first, "shape", None) or shape)
                input_type = getattr(first, "type", None)
            except Exception:
                pass
        logger.info(
            "image-safety-classifier session input: name=%r shape=%r type=%r",
            name,
            shape,
            input_type,
        )
        self._input_name = name
        self._input_shape = shape
        self._inspected = True
        return name, shape

    def _ensure_session(self):
        if self._session is not None:
            if not self._inspected:
                self._inspect_session(self._session)
            return self._session
        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise RuntimeError(
                "onnxruntime is not installed; install it with "
                "'pip install onnxruntime pillow numpy' to run the "
                "safety classifier stage"
            ) from exc
        path = self._ensure_model_file()
        session = ort.InferenceSession(
            str(path), providers=["CPUExecutionProvider"]
        )
        self._session = session
        self._inspect_session(session)
        return session

    # -- preprocessing ---------------------------------------------------

    def _prepare_input(self, image, shape):
        """Image -> float32 feed array per the verified baked-in spec.

        RGB, resized to the session's spatial size, 0-255 range (the
        graph contains normalization + softmax), laid out per the
        session input shape (NCHW by default).
        """
        import numpy as np

        layout, height, width = _layout_from_shape(shape)
        pil_image = _to_pil_rgb(image)
        resized = _resize(pil_image, (int(width), int(height)))
        if resized is not None:
            pil_image = resized
        arr = np.asarray(pil_image)
        if arr.dtype == object or arr.ndim not in (2, 3):
            raise ValueError(
                f"unexpected image array shape/dtype: shape={getattr(arr, 'shape', None)!r}"
            )
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        if arr.shape[2] == 4:
            arr = arr[:, :, :3]
        if arr.shape[2] != 3:
            raise ValueError(f"expected 3-channel image, got shape {arr.shape!r}")
        arr = np.ascontiguousarray(arr, dtype=np.float32)
        if layout == "NHWC":
            feed = arr[np.newaxis, :, :, :]
        elif layout == "CHW":
            feed = arr.transpose(2, 0, 1)
        elif layout == "HWC":
            feed = arr
        else:  # NCHW, the documented layout
            feed = arr.transpose(2, 0, 1)[np.newaxis, :, :, :]
        return np.ascontiguousarray(feed, dtype=np.float32)

    # -- public API ------------------------------------------------------

    def classify(self, image):
        """Score one frame. Never raises.

        Returns ``{"scores": {"NSFW":..,"NSFL":..,"SFW":..}|None,
        "error": str|None}``. ``image`` may be a PIL.Image, bytes, a
        str/Path path, or an ndarray (duck-typed).
        """
        try:
            session = self._ensure_session()
            feed = self._prepare_input(image, self._input_shape)
            try:
                outputs = session.run(None, {self._input_name: feed})
            except TypeError:
                # Tolerate minimal fake sessions whose run() takes
                # only the input feed (real onnxruntime takes
                # (output_names, input_feed) as above).
                outputs = session.run({self._input_name: feed})
            scores = _output_scores(outputs)
        except Exception as exc:
            return {
                "scores": None,
                "error": _short(f"{type(exc).__name__}: {exc}"),
            }
        return {"scores": scores, "error": None}

    def score_frame(self, image) -> float:
        """max(NSFW, NSFL), or 0.0 when the model could not run.

        Like the VLM shim, an error scores 0.0 here: callers that
        need fail-to-review semantics must use :meth:`classify` and
        inspect ``error``/``scores``.
        """
        try:
            scores = self.classify(image)["scores"]
        except Exception:
            return 0.0
        if not scores:
            return 0.0
        return max(scores["NSFW"], scores["NSFL"])

    __call__ = score_frame
