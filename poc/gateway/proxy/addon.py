"""Phase-0 mitmproxy addon for the BloodClone spike.

Role in the architecture (PLAN.md §8): mitmproxy on the Mac terminates TLS
and intercepts HLS playlists; the separate Blood engine (loopback API on
127.0.0.1:8765) owns the actual playlist-rewriting logic. This addon is only
the interception / forwarding shim.

Modes (env ``BLOODCLONE_MODE``, default ``observe``):
  * ``observe`` (default): pass-through. Log every playlist-ish response
    (URL path, content-type, EXTINF segment count/total) to stdout. That log
    is the Phase-0 spike data collection. Never modifies anything.
  * ``rewrite``: additionally, for ``.m3u8`` responses, POST the playlist +
    intervals to the Blood engine and, on HTTP 200, swap in the rewritten
    playlist. On ANY error/timeout/non-200 the original response is left
    untouched (fail-open — deliberate for the scaffold: a broken engine must
    never break playback while we are learning).

Hard never-modify rule (both modes): license/key traffic and anything whose
URL contains ``.lic``, ``license``/``licence``, ``widevine``, ``fairplay``,
``skd://`` or ``primefacade`` (case-insensitive) is passed through untouched.
DRM license exchanges breaking would be both useless and dangerous here.

This module must import cleanly on a machine without mitmproxy installed:
the mitmproxy import is guarded and all helpers are pure stdlib functions
operating on strings / duck-typed flow objects.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

# Guarded import: mitmdump provides mitmproxy at runtime; unit tests / the
# status tooling import this file without it installed.
try:  # pragma: no cover - exercised only when mitmproxy is present
    from mitmproxy import ctx  # noqa: F401  (kept for future mitmproxy hooks)
except Exception:  # ImportError or any optional-dep weirdness
    ctx = None

DEFAULT_MODE = "observe"
# Fixed contract (PLAN.md §8 / scaffold spec). Overridable only via env for
# local testing; the default must stay exactly this URL.
DEFAULT_REWRITE_URL = "http://127.0.0.1:8765/rewrite"
DEFAULT_TIMEOUT_SECONDS = 2.0  # short: a slow engine must not stall playback

NEVER_MODIFY_RE = re.compile(
    r"(\.lic\b|licen[cs]e|widevine|fairplay|skd://|primefacade)",
    re.IGNORECASE,
)


def _log(message: str) -> None:
    print(f"[bloodclone] {message}", flush=True)


def get_mode() -> str:
    """Current mode: env BLOODCLONE_MODE, defaulting to ``observe``."""
    return (os.environ.get("BLOODCLONE_MODE") or DEFAULT_MODE).strip().lower() or DEFAULT_MODE


def _get_timeout() -> float:
    raw = os.environ.get("BLOODCLONE_ENGINE_TIMEOUT")
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return DEFAULT_TIMEOUT_SECONDS
        if value > 0:
            return value
    return DEFAULT_TIMEOUT_SECONDS


def _rewrite_url() -> str:
    return (os.environ.get("BLOODCLONE_REWRITE_URL") or DEFAULT_REWRITE_URL).strip() or DEFAULT_REWRITE_URL


def _flow_url(flow_or_url) -> str:
    """Accept a plain URL string or a duck-typed mitmproxy flow."""
    if isinstance(flow_or_url, str):
        return flow_or_url
    request = getattr(flow_or_url, "request", None)
    if request is not None:
        url = getattr(request, "url", None) or getattr(request, "pretty_url", None)
        if url:
            return str(url)
    # Last resort: the object itself stringifies to something URL-ish.
    return str(flow_or_url) if flow_or_url is not None else ""


def _flow_content_type(flow_or_url, content_type=None) -> str:
    if content_type is not None:
        return str(content_type)
    response = getattr(flow_or_url, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            value = headers.get("content-type", "") or ""
        except Exception:
            value = ""
        if value:
            return str(value)
        # Fallback for plain-dict header mocks with non-lowercase keys
        # (real mitmproxy headers are already case-insensitive).
        try:
            for key, item_value in headers.items():
                if str(key).lower() == "content-type":
                    return str(item_value or "")
        except Exception:
            pass
    return ""


def is_never_modify_url(url_or_flow) -> bool:
    """True for license/key URLs that must never be touched (any mode)."""
    return bool(NEVER_MODIFY_RE.search(_flow_url(url_or_flow)))


# Alias with a verb-style name, convenient at call sites.
should_never_modify = is_never_modify_url


def is_m3u8_url(url_or_flow) -> bool:
    """True if the URL path (query/fragment stripped) ends in ``.m3u8``."""
    path = urllib.parse.urlparse(_flow_url(url_or_flow)).path
    return path.lower().endswith(".m3u8")


def is_playlist_response(url_or_flow, content_type=None) -> bool:
    """True if this looks like an HLS playlist response.

    Accepts a URL string (+ optional content-type) or a mitmproxy flow.
    Playlist-ish = ``.m3u8`` path OR an MPEGURL content-type. Note that in
    ``rewrite`` mode we still only *modify* ``.m3u8`` URLs (see
    ``BloodCloneAddon.response``) — content-type-only matches are logged in
    observe mode but left alone, because rewriting a playlist we cannot
    confidently identify as one is not worth the risk in the spike.
    """
    if is_m3u8_url(url_or_flow):
        return True
    ct = _flow_content_type(url_or_flow, content_type).lower()
    return "mpegurl" in ct  # application/vnd.apple.mpegurl, application/x-mpegURL, ...


def extract_asset_id(url_or_flow):
    """Best-effort asset id: last URL path component before ``.m3u8``.

    >>> extract_asset_id("https://cdn.example.com/a/b/movie1.m3u8?tok=x")
    'movie1'

    Returns ``None`` when the path does not end in ``.m3u8`` (or the stem is
    empty).

    TODO(spike heuristic): real asset ids are probably in a query param, a
    cookie, or the engine's own session state — not the filename (which is
    often literally ``master``/``index``). Replace this once Phase-0 logs
    show what Peacock URLs actually look like. Deliberately kept trivial.
    """
    path = urllib.parse.urlparse(_flow_url(url_or_flow)).path
    if not path.lower().endswith(".m3u8"):
        return None
    filename = path.rsplit("/", 1)[-1]
    stem = urllib.parse.unquote(filename[: -len(".m3u8")])
    return stem or None


def parse_playlist_stats(text):
    """Return ``(segment_count, extinf_total_seconds)`` for playlist text.

    ``segment_count`` counts ``#EXTINF`` lines (one per media segment in a
    media playlist; a master playlist will report 0 — that itself is useful
    spike signal). Unparseable durations count the segment but add 0.0s.
    Returns ``(0, 0.0)`` for empty/None text.
    """
    if not text:
        return (0, 0.0)
    segments = 0
    total = 0.0
    for line in str(text).splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXTINF:"):
            segments += 1
            duration_text = stripped[len("#EXTINF:"):].split(",", 1)[0].strip()
            try:
                total += float(duration_text)
            except ValueError:
                pass  # segment still counted; duration treated as unknown
    return (segments, total)


def default_intervals_path() -> Path:
    """``intervals.json`` next to this addon file (not the CWD)."""
    return Path(__file__).resolve().parent / "intervals.json"


def _intervals_path(path=None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    env_path = os.environ.get("BLOODCLONE_INTERVALS_FILE")
    if env_path:
        # Relative env paths resolve against the CWD, per normal convention.
        return Path(env_path).expanduser()
    return default_intervals_path()


def load_intervals(path=None):
    """Load and normalise the intervals file.

    File shape: ``{"asset_id": "...", "intervals": [{"start": f, "end": f}]}``
    (see ``intervals.example.json`` — copy it to ``intervals.json``).

    Returns ``{"asset_id": str|None, "intervals": [{"start": float,
    "end": float}, ...]}``. Missing/unreadable/invalid file yields
    ``{"asset_id": None, "intervals": []}`` (and logs why) rather than
    raising: in rewrite mode an empty interval list means "leave the
    playlist alone", which is the safe scaffold behaviour. Invalid entries
    (non-dict, non-numeric, or end <= start) are skipped individually.
    """
    intervals_path = _intervals_path(path)
    try:
        raw_text = intervals_path.read_text(encoding="utf-8")
    except OSError as exc:
        _log(f"intervals file not readable ({intervals_path}: {exc}); treating as no intervals")
        return {"asset_id": None, "intervals": []}
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        _log(f"intervals file is not valid JSON ({intervals_path}: {exc}); treating as no intervals")
        return {"asset_id": None, "intervals": []}
    if not isinstance(data, dict):
        _log(f"intervals file must be a JSON object ({intervals_path}); treating as no intervals")
        return {"asset_id": None, "intervals": []}

    asset_id = data.get("asset_id")
    if not isinstance(asset_id, str) or not asset_id:
        asset_id = None

    intervals = []
    raw_intervals = data.get("intervals")
    if isinstance(raw_intervals, list):
        for entry in raw_intervals:
            if not isinstance(entry, dict):
                continue
            try:
                start = float(entry["start"])
                end = float(entry["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if end <= start:
                continue
            intervals.append({"start": start, "end": end})
    return {"asset_id": asset_id, "intervals": intervals}


def _post_rewrite(payload, url=None, timeout=None):
    """POST ``payload`` to the Blood rewrite contract; return parsed JSON.

    Raises on any transport error, timeout, non-2xx status (urllib raises
    ``HTTPError``), or invalid JSON body — callers treat every raise as
    "leave the original response untouched".
    """
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url or _rewrite_url(),
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout or _get_timeout()) as response:
        response_text = response.read().decode("utf-8", errors="replace")
    return json.loads(response_text)


class BloodCloneAddon:
    """mitmproxy addon: observe playlists, optionally rewrite ``.m3u8``.

    Uses the modern mitmproxy API: a ``response(flow)`` hook that runs after
    the full response has been received.
    """

    def response(self, flow) -> None:
        # Decision: NEVER let an addon bug break playback. Any unexpected
        # error anywhere below logs and leaves the flow untouched (fail-open).
        try:
            self._response(flow)
        except Exception as exc:  # noqa: BLE001 - deliberate catch-all for scaffold
            _log(f"unexpected error, leaving response untouched: {exc!r}")

    def _response(self, flow) -> None:
        response = getattr(flow, "response", None)
        if response is None:
            return
        url = _flow_url(flow)
        content_type = _flow_content_type(flow)

        # Decision: never-modify check FIRST, before logging-as-playlist and
        # before any rewrite consideration. License/key traffic (and anything
        # matching the never-modify pattern) is sacred.
        if is_never_modify_url(url):
            return

        if not is_playlist_response(url, content_type):
            return  # ordinary traffic: pass through silently (too noisy to log)

        text = self._response_text(response)
        segments, extinf_total = parse_playlist_stats(text)
        path = urllib.parse.urlparse(url).path or url
        _log(
            f"playlist path={path} content_type={content_type or '-'} "
            f"segments={segments} extinf_total={extinf_total:.3f}s "
            f"mode={get_mode()} url={url}"
        )

        if get_mode() != "rewrite":
            return  # observe is the default and the Phase-0 point: learn, don't touch

        # Rewrite mode: only modify confidently-identified .m3u8 URLs.
        if not is_m3u8_url(url):
            _log("rewrite mode but URL is not .m3u8; leaving response untouched")
            return
        if not text:
            _log("rewrite mode but playlist body is empty/unreadable; leaving response untouched")
            return

        loaded = load_intervals()
        intervals = loaded["intervals"]
        if not intervals:
            # Decision: no intervals configured => no engine call. Posting an
            # empty list could only ever echo the playlist back; skipping keeps
            # observe->rewrite experiments honest about what was configured.
            _log("rewrite mode but no intervals loaded; leaving response untouched")
            return

        # Decision: an asset_id explicitly written in intervals.json wins over
        # the URL heuristic (operator intent beats guesswork); the heuristic
        # is the fallback when the file has no asset_id.
        asset_id = loaded.get("asset_id") or extract_asset_id(url)
        payload = {
            "asset_id": asset_id,
            "url": url,
            "playlist": text,
            "intervals": intervals,
        }
        try:
            result = _post_rewrite(payload)
        except Exception as exc:  # timeout, connection refused, HTTP non-200, bad JSON...
            _log(f"rewrite POST to {_rewrite_url()} failed ({exc!r}); leaving original untouched")
            return

        new_playlist = result.get("playlist") if isinstance(result, dict) else None
        if not isinstance(new_playlist, str) or not new_playlist:
            _log("rewrite response missing a usable 'playlist'; leaving original untouched")
            return

        try:
            response.text = new_playlist
        except Exception as exc:
            _log(f"failed to apply rewritten playlist ({exc!r}); original may be partially applied")
            return
        # Decision: fix Content-Length ourselves (spec-mandated). mitmproxy
        # usually maintains it when .text is set, but be explicit. Failure to
        # set the header alone should not undo a good rewrite.
        try:
            response.headers["Content-Length"] = str(len(new_playlist.encode("utf-8")))
        except Exception as exc:
            _log(f"rewrote playlist but could not set Content-Length: {exc!r}")
        _log(
            "rewrote playlist "
            f"dropped_segments={result.get('dropped_segments')} "
            f"dropped_seconds={result.get('dropped_seconds')}"
        )

    @staticmethod
    def _response_text(response):
        """Best-effort decoded body text; ``None``/``""`` if unavailable."""
        try:
            text = response.text
        except Exception:
            text = None
        if text is not None:
            return str(text)
        try:
            content = response.content
        except Exception:
            return None
        if not content:
            return ""
        if isinstance(content, bytes):
            return content.decode("utf-8", errors="replace")
        return str(content)


# mitmdump loads the `addons` list from the -s script module.
addons = [BloodCloneAddon()]
