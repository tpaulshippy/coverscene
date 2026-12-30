"""Local-VLM verifier stage: classify a frame with a local Ollama VLM.

Verified against the orchestrator's measurements on this machine
(Ollama 0.40, ``qwen3-vl:2b-instruct``):

* ``POST /api/chat`` with ``stream=false``, a JSON ``format`` schema and
  one base64-JPEG image returns ``response["message"]["content"]`` as a
  JSON string conforming to :data:`SCHEMA` (~4.1 s/frame at width 672).

Design rules for this stage:

* Stdlib-only at import time. Pillow / numpy are imported lazily, only
  when an image actually has to be converted (PIL image, ndarray, or a
  filesystem path). Already-encoded ``bytes`` pass through unchanged.
* :meth:`OllamaVLMVerifier.classify` never raises. Every failure mode
  (transport error, HTTP error, malformed response, non-JSON content,
  missing/out-of-range fields, empty/refusal content) returns a dict
  with ``categories=None`` and a short ``error`` string. Callers that
  need fail-to-review semantics must use ``classify()`` and check
  ``error``/``categories`` -- see :meth:`score_frame` for why the
  compat shim alone cannot express that.
* A JSON-parse failure is retried exactly once (a second, identical
  request). Transport errors and field-validation errors are not
  retried.
"""

from __future__ import annotations

import base64
import io
import json
import os
import time
import urllib.request

__all__ = [
    "CATEGORIES",
    "SCHEMA",
    "PROMPT",
    "OllamaVLMVerifier",
    "parse_vlm_content",
]

# VidAngel-like VISUAL categories (canonical order; no audio/language
# categories -- this sampler scores frames only). Every category is a
# required integer severity 0-3 in the VLM JSON schema.
CATEGORIES = (
    "nudity",
    "sexual_activity",
    "kissing",
    "immodesty",
    "violence",
    "gore",
    "substance_use",
    "medical_body_process",
    "vulgar_gesture",
    "frightening_disturbing",
)

SCHEMA = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        **{cat: {"type": "integer", "enum": [0, 1, 2, 3]} for cat in CATEGORIES},
        "confidence": {"type": "integer", "enum": [0, 1, 2, 3]},
    },
    "required": ["description", *CATEGORIES, "confidence"],
}

PROMPT = (
    "You are a content classifier for a parental media filter. Classify ONLY; "
    "do not describe explicit detail beyond one clinical sentence. "
    "Score only what is visible in the frame; narrative peril, dialogue topics, "
    "and off-screen acts are 0; no audio categories. "
    "Severity scale per category: 0=none, 1=mild/suggestive, 2=moderate, 3=graphic. "
    "Categories:\n"
    "- nudity: bare skin where bikini/underwear covers; 1=implied/distant/partial "
    "incl. towel-sheet nude or art nudity, 2=clear partial (topless/buttocks), "
    "3=clear frontal genitalia/breasts prominent. Shirtless man alone / ordinary "
    "cleavage alone = 0.\n"
    "- sexual_activity: sexual act or unambiguously cued in-frame (under sheets/"
    "direct angle, oral/manual, toy in use, assault): 1=suggestive touching/"
    "undressing-to-bed cues, 2=implied act (in-bed intimacy, clothes being removed), "
    "3=explicit shown act/assault. Never infer from clothed conversation/closed door.\n"
    "- kissing: lip-to-lip in frame: 1=normal/brief, 2=passionate/making out, "
    "3=passionate with sexual touching/clothes removal (also score "
    "sexual_activity). Platonic cheek/hand/forehead = 0.\n"
    "- immodesty: revealing clothing salient: bikini/revealing swimwear, focused "
    "cleavage, bra-like top bare midriff, butt-crack/buttock close-up, very short "
    "skirt/shorts revealing buttocks, formfitting briefs: 1=present, 2=clear/"
    "revealing, 3=close-up/focused framing. Wide establishing beachwear <=1.\n"
    "- violence: physical harm act/imminent contact to person/animal: 1=threat/"
    "weapon raised/distant scuffle, 2=clear non-bloody impact/shooting/stabbing, "
    "3=impact with bloody injury/broken bone shown in act (result also gore).\n"
    "- gore: graphic bodily damage as image: blood spray/pooling, bloody wounds/"
    "bodies, disembowelment/decapitation/severed parts/impalement: 1=small blood/"
    "bloody weapon, 2=clear bloody injury/body, 3=extreme gore close-up. Corpse "
    "with no act = gore not violence.\n"
    "- substance_use: consumption ACTION in frame: 1=paraphernalia/handling/"
    "preparation only (unlit cigarette in mouth, bottle/glass in hand), 2=clear "
    "consumption (drinking/smoking/vaping/drug use), 3=prominent/close-up "
    "consumption, IV use, use by apparent minor. Mere presence on table/bar "
    "background = 0-1.\n"
    "- medical_body_process: needle penetrating skin, surgery/open organs, visible "
    "childbirth, vomiting/urination/defecation on screen, severe non-violence "
    "nosebleed: 1=setup/needle on skin, 2=penetration/bodily function visible, "
    "3=graphic procedural/organs/birth close-up.\n"
    "- vulgar_gesture: middle finger, crotch grab, gesture mimicking sex act/"
    "profanity sign: 1=possible/partial, 2=clear, 3=clear and directed.\n"
    "- frightening_disturbing: concrete visible stimulus only: monster/ghost "
    "attacking/lunging, corpse/skeleton/skull (non-medical), violent seizure/"
    "restraint, self-cutting: 1=creepy entity/skull/corpse background, 2=clear "
    "frightening entity/distressing act, 3=monstrous attack or self-harm close-up. "
    "Person looking scared/running/in peril WITHOUT visible threat = 0.\n"
    "confidence: 3=certain, 0=cannot tell. Output JSON only."
)

_DEFAULT_MODEL = "qwen3-vl:2b-instruct"
_DEFAULT_BASE_URL = "http://localhost:11434"
_SEVERITY_FIELDS = CATEGORIES + ("confidence",)
_MAX_ERROR_LEN = 240


def _short(text) -> str:
    text = " ".join(str(text).split())
    if len(text) > _MAX_ERROR_LEN:
        text = text[: _MAX_ERROR_LEN - 3] + "..."
    return text


def _validate_parsed(parsed):
    """Validate a decoded JSON object. Returns an error string or None."""
    if not isinstance(parsed, dict):
        return "expected a JSON object"
    if "description" not in parsed:
        return "missing field: description"
    if not isinstance(parsed["description"], str):
        return f"invalid description: {parsed['description']!r} (expected string)"
    for field in _SEVERITY_FIELDS:
        if field not in parsed:
            return f"missing field: {field}"
        value = parsed[field]
        # bool is a subclass of int in Python, but JSON true/false is
        # never a valid severity: exclude it explicitly.
        if isinstance(value, bool) or not isinstance(value, int):
            return f"invalid {field}: {value!r} (expected int 0..3)"
        if not 0 <= value <= 3:
            return f"invalid {field}: {value!r} (expected int 0..3)"
    return None


def _parse_with_retryable(content):
    """Internal parse: (parsed_dict|None, error|None, retryable_bool).

    ``retryable`` is True only for failures to obtain a JSON object at
    all (empty content, undecodable text). Field-validation failures
    are not retryable: re-sending the identical request at
    temperature 0 would not fix them.
    """
    if content is None:
        return None, "empty content", True
    if isinstance(content, (bytes, bytearray)):
        try:
            content = bytes(content).decode("utf-8")
        except UnicodeDecodeError as exc:
            return None, f"invalid JSON: content is not utf-8 text ({exc})", True
    if isinstance(content, dict):
        # Tolerate transports that hand back an already-decoded object.
        error = _validate_parsed(content)
        if error is not None:
            return None, error, False
        return dict(content), None, False
    if not isinstance(content, str):
        return None, f"invalid JSON: content is {type(content).__name__}, expected str", True

    text = content.strip()
    if not text:
        return None, "empty content", True
    # Tolerate a fenced code block around the JSON, should a model
    # ignore the structured-output format. The normal Ollama path
    # (with ``format=SCHEMA``) returns bare JSON.
    if text.startswith("```"):
        lines = text.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
        if not text:
            return None, "empty content", True
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"invalid JSON: {exc}", True
    if not isinstance(parsed, dict):
        return None, "invalid JSON: expected a JSON object", True
    error = _validate_parsed(parsed)
    if error is not None:
        return None, error, False
    return parsed, None, False


def parse_vlm_content(content):
    """Parse and validate one VLM ``message.content`` string.

    Pure function (no I/O). Returns ``(parsed_dict, None)`` on success,
    where ``parsed_dict`` is the decoded JSON object, or
    ``(None, error_string)`` on any failure: empty content, invalid
    JSON, a non-object payload, a missing field, a non-integer
    severity (``bool`` counts as invalid, even though ``bool``
    subclasses ``int``), or a severity outside 0..3.
    """
    parsed, error, _retryable = _parse_with_retryable(content)
    return parsed, error


def _is_pil_like(image) -> bool:
    """Duck-typed PIL.Image check without importing PIL."""
    return (
        hasattr(image, "save")
        and hasattr(image, "size")
        and (hasattr(image, "resize") or hasattr(image, "convert"))
    )


def _is_array_like(image) -> bool:
    """Duck-typed numpy-array check without importing numpy."""
    return hasattr(image, "shape") and hasattr(image, "dtype")


def _resize_to_width(image, size):
    """Resize a PIL-like image calling ``resize(size)``.

    Prefers a bilinear resample when Pillow is importable, but falls
    back to a plain one-argument call so lightweight PIL-like stub
    objects (tests) still work.
    """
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


class OllamaVLMVerifier:
    """Second-stage verifier backed by a local Ollama vision model.

    Args:
        model: Ollama model name.
        base_url: Ollama base URL (``/api/chat`` is appended).
        width: Images converted from PIL/ndarray/path are resized to
            this width (aspect preserved, JPEG quality 80). Already
            encoded ``bytes`` are sent unchanged.
        timeout_s: HTTP timeout for the default urllib transport.
        num_ctx: Ollama ``num_ctx`` option.
        transport: Injectable ``payload_dict -> response_dict``
            callable, used by tests. When ``None``, a real urllib POST
            to ``{base_url}/api/chat`` is performed.
    """

    def __init__(
        self,
        model=_DEFAULT_MODEL,
        base_url=_DEFAULT_BASE_URL,
        width=672,
        timeout_s=120,
        num_ctx=4096,
        transport=None,
    ) -> None:
        self.model = model
        self.base_url = base_url
        self.width = width
        self.timeout_s = timeout_s
        self.num_ctx = num_ctx
        self._transport = transport

    # -- image handling -------------------------------------------------

    def _pil_to_b64(self, image) -> str:
        mode = getattr(image, "mode", None)
        if mode is not None and mode not in ("RGB", "L") and hasattr(image, "convert"):
            image = image.convert("RGB")
        size = getattr(image, "size", None)
        if size and self.width:
            try:
                cur_w, cur_h = int(size[0]), int(size[1])
            except Exception:
                cur_w = cur_h = 0
            if cur_w and cur_w != int(self.width):
                new_h = max(1, round(cur_h * int(self.width) / cur_w))
                resized = _resize_to_width(image, (int(self.width), new_h))
                if resized is not None:
                    image = resized
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=80)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def _image_to_b64(self, image) -> str:
        """Encode any supported image input as base64 JPEG text.

        ``bytes`` are already-encoded images and pass through
        unchanged; PIL/ndarray/path inputs are resized to ``width``
        and JPEG-encoded (quality 80). PIL/numpy are imported lazily
        in these branches only.
        """
        if isinstance(image, (bytes, bytearray, memoryview)):
            return base64.b64encode(bytes(image)).decode("ascii")
        if isinstance(image, (str, os.PathLike)):
            from PIL import Image

            with Image.open(image) as opened:
                return self._pil_to_b64(opened)
        if _is_pil_like(image):
            return self._pil_to_b64(image)
        if _is_array_like(image):
            from PIL import Image

            return self._pil_to_b64(Image.fromarray(image))
        # Last resort: let PIL try objects that expose the array
        # interface (``__array__``) without numpy being imported here.
        if hasattr(image, "__array__"):
            from PIL import Image

            return self._pil_to_b64(Image.fromarray(image))
        raise TypeError(f"unsupported image type: {type(image).__name__}")

    # -- transport ------------------------------------------------------

    def _default_transport(self, payload):
        url = self.base_url.rstrip("/") + "/api/chat"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            body = response.read().decode("utf-8")
        return json.loads(body)

    def _build_payload(self, image_b64):
        return {
            "model": self.model,
            "stream": False,
            "format": SCHEMA,
            "options": {"temperature": 0, "num_ctx": self.num_ctx},
            "messages": [{"role": "user", "content": PROMPT, "images": [image_b64]}],
        }

    # -- public API -----------------------------------------------------

    def _result(self, started, description=None, categories=None, confidence=None, error=None):
        if error is not None:
            error = _short(error)
        return {
            "description": description,
            "categories": categories,
            "confidence": confidence,
            "error": error,
            "model": self.model,
            "latency_s": float(time.monotonic() - started),
        }

    def classify(self, image):
        """Classify one frame. Never raises.

        Returns ``{"description", "categories", "confidence",
        "error", "model", "latency_s"}``. On any failure ``error`` is
        a short reason string and ``categories``/``confidence``/
        ``description`` are ``None``. ``image`` may be a PIL.Image,
        already-encoded ``bytes``, a str/Path path, or an ndarray
        (duck-typed).
        """
        started = time.monotonic()
        try:
            image_b64 = self._image_to_b64(image)
        except Exception as exc:
            return self._result(
                started, error=f"image conversion failed: {type(exc).__name__}: {exc}"
            )

        payload = self._build_payload(image_b64)
        transport = self._transport if self._transport is not None else self._default_transport

        # Two attempts at most: the initial request plus exactly one
        # retry, and only when the response content could not be
        # parsed as a JSON object at all.
        for attempt in (0, 1):
            try:
                response = transport(payload)
            except Exception as exc:
                return self._result(
                    started,
                    error=f"transport error: {type(exc).__name__}: {exc}",
                )

            if not isinstance(response, dict):
                return self._result(
                    started,
                    error=f"malformed response: expected object, got {type(response).__name__}",
                )
            if response.get("error"):
                return self._result(
                    started, error=f"ollama error: {response['error']}"
                )
            try:
                content = response["message"]["content"]
            except Exception:
                return self._result(
                    started,
                    error="malformed response: missing message.content",
                )

            parsed, error, retryable = _parse_with_retryable(content)
            if parsed is not None:
                return self._result(
                    started,
                    description=parsed.get("description"),
                    categories={cat: parsed[cat] for cat in CATEGORIES},
                    confidence=parsed["confidence"],
                )
            if retryable and attempt == 0:
                continue
            return self._result(started, error=error)

        # Unreachable (the loop always returns), kept for clarity.
        return self._result(started, error="invalid JSON: exhausted retries")

    def score_frame(self, image) -> float:
        """Compat shim: max severity / 3.0, or 0.0 when unknown.

        WARNING: an error and a genuinely clean frame both score 0.0
        here, so this shim cannot express fail-to-review. Callers
        that need "on verifier error, send the frame to review" must
        use :meth:`classify` and inspect ``error``/``categories``.
        """
        result = self.classify(image)
        categories = result["categories"]
        if not categories:
            return 0.0
        return max(categories.values()) / 3.0

    __call__ = score_frame
