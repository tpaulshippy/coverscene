#!/usr/bin/env python3
"""Caption pull: harvest a title's captions and emit a language filter.

Host-side CDP tool in the ``live_sample.py`` mould: it assumes the
guest Chrome CDP endpoint is reachable at ``$CDP_PORT`` (default
9224, via the windows-vm tunnel) and drives the *already playing*
guest session -- it never handles credentials and never records
video.  The playbook (proved live on Disney+ Hamilton, 2026-12-31):

1. Enable English CC through the player settings modal (the
   ``aria-label`` of the "Subtitles, ..." nav item is ground truth;
   an already-on label just closes the modal again).
2. Seek-sweep: Disney+ fetches a ~290s ``text/vtt`` window around
   every seek target, so seeking every ``--step`` presentation
   seconds (default 240, safely inside one window) and capturing
   the ``Network.responseReceived`` VTT bodies reconstructs most
   of the caption track without playing the title through.  Bodies
   live in memory only and are parsed/discarded window by window
   (``--keep-windows`` is the deliberate exception); ``runs/`` is
   gitignored, but caption-text retention is still minimised.
3. DOM gap-fill: any presentation range the VTT windows did not
   cover is played through at ``--rate`` with an injected in-page
   harvester (200ms poll of the caption DOM, presentation time
   seeded from the remaining-time readout / seek-slider fresh
   change, close-on-seek) -- best effort, time-boxed, never fatal.
4. Merge cues, map profane words to language segments, and write
   ``<slug>-captions.json``, ``<slug>.captions.vtt`` and the
   canonical filter ``<slug>-language.json`` into ``--out-dir``.

The pure helpers (:func:`parse_vtt`, :func:`merge_cues`,
:func:`window_coverage`, :func:`profanity_words_in_text`,
:func:`cues_to_language_segments`, :func:`build_filter`) mirror the
extension's ``core.js`` semantics and are unit-tested in
``test_caption_pull.py`` with no player involved.

Usage::

    CDP_PORT=9224 python3 caption_pull.py --slug hamilton \
        --service disneyplus --asset-id <uuid> --title Hamilton \
        --url 'https://www.disneyplus.com/play/<uuid>'

See SCAN-TITLE.md ("Caption pull (--captions)") for when to use it.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Reuse the proven CDP host tooling (same pattern as live_sample.py /
# control_server.py).  The import itself is deferred to _page_ws() so
# the pure helpers stay importable (and unit-testable) without the
# websockets stack installed.
_HOST_DIR = Path(__file__).resolve().parent.parent / "windows-vm"
sys.path.insert(0, str(_HOST_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

__all__ = [
    "PROFANITY_WORDS",
    "parse_vtt",
    "merge_cues",
    "merge_caption_cues",
    "window_coverage",
    "profanity_words_in_text",
    "cues_to_language_segments",
    "build_filter",
    "language_flagged_items",
    "write_language_scan_state",
    "_LiveFlaggedWriter",
    "EventCDP",
    "enable_cc",
    "slider_rect",
    "seek_pres",
    "sweep_windows",
    "dom_harvest",
    "pull",
    "main",
    "_write_state",
]


# ---------------------------------------------------------------------------
# Profanity lexicon + caption -> language-segment mapping.
# KEEP IN SYNC with filtering/filter-extension/core.js (PROFANITY_WORDS,
# profanityWordsInText, mergeCaptionCues, cuesToLanguageSegments):
# same words/levels, same whole-token regex and normalization, same
# per-word window estimation and segment merging.  The Hamilton-
# observed additions (shittin/whore/whoreson/jesus/christ) are mirrored
# here exactly as in core.js -- god/lord are deliberately NOT in the
# lexicon (referential in cues).  The fuck family stays for other
# titles even though no fuck-token appears in the Disney+ Hamilton cut.
# ---------------------------------------------------------------------------

PROFANITY_WORDS = {
    # level 3 (strong)
    "fuck": 3, "fucks": 3, "fucked": 3, "fucking": 3, "fuckin": 3,
    "fucker": 3, "fuckers": 3, "motherfucker": 3, "motherfuckers": 3,
    "motherfuckin": 3, "motherfuck": 3, "shit": 3, "shits": 3,
    "shittin": 3, "shitty": 3, "bullshit": 3,
    # level 2 (moderate)
    "bitch": 2, "bitches": 2, "asshole": 2, "assholes": 2,
    "bastard": 2, "bastards": 2, "cocksucker": 2, "cocksuckers": 2,
    "goddamn": 2, "goddammit": 2, "goddamned": 2, "piss": 2,
    "pissed": 2, "whore": 2, "whoreson": 2,
    # level 1 (mild)
    "damn": 1, "dammit": 1, "damned": 1, "hell": 1, "ass": 1,
    "crap": 1, "jesus": 1, "christ": 1,
}

_TOKEN_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]*)?")


def _finite_number(value):
    """float(value) for real finite numbers (bool excluded), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(float(value)) else None


def _round_ms(value):
    rounded = round(float(value) * 1000) / 1000
    return 0.0 if rounded == 0 else rounded  # normalize -0.0


def _normalize_word(word):
    """Lowercase + strip ONE trailing apostrophe ("fuckin'" -> "fuckin")."""
    return re.sub(r"'$", "", word.lower())


def profanity_words_in_text(text, words=None):
    """``[(word, index, token), ...]`` in encounter order; mirror of
    core.js ``profanityWordsInText``.

    Tokens match ``[A-Za-z]+(?:'[A-Za-z]*)?`` (hyphenated compounds
    split: "mother-fucker" yields "fucker"; a trailing apostrophe
    tokenizes: "fuckin'").  ``word`` is the normalized token, else the
    match is whole-token only against :data:`PROFANITY_WORDS` -- or
    against ``words`` (normalized the same way) when provided, where
    an explicitly empty collection matches nothing.  Non-string
    text -> ``[]``.
    """
    if not isinstance(text, str):
        return []
    if words is None:
        custom = None
    else:
        custom = set()
        for w in words:
            if isinstance(w, str):
                normalized = _normalize_word(w)
                if normalized:
                    custom.add(normalized)
    out = []
    for m in _TOKEN_RE.finditer(text):
        token = m.group(0)
        word = _normalize_word(token)
        if not word:
            continue
        matched = word in custom if custom is not None \
            else word in PROFANITY_WORDS
        if matched:
            out.append((word, m.start(), token))
    return out


def _clean_cue(cue):
    """One normalized ``{start, end, text}`` cue, or None when invalid
    (mirrors the entry filter in core.js ``mergeCaptionCues``)."""
    if not isinstance(cue, dict):
        return None
    start = _finite_number(cue.get("start"))
    end = _finite_number(cue.get("end"))
    if start is None or end is None or start < 0 or not end > start:
        return None
    if not isinstance(cue.get("text"), str):
        return None
    text = " ".join(cue["text"].split())
    if not text:
        return None
    start, end = _round_ms(start), _round_ms(end)
    if not end > start:
        return None
    return {"start": start, "end": end, "text": text}


def merge_caption_cues(cues):
    """Mirror of core.js ``mergeCaptionCues``: clean every cue,
    sort by (start, end), then merge identical-text ranges that
    overlap or sit within 0.05s of each other.  Non-list -> ``[]``."""
    if not isinstance(cues, (list, tuple)):
        return []
    cleaned = [c for c in (_clean_cue(c) for c in cues) if c is not None]
    cleaned.sort(key=lambda c: (c["start"], c["end"]))
    groups = []
    by_text = {}
    for cue in cleaned:
        group = by_text.get(cue["text"])
        if group is None:
            group = by_text[cue["text"]] = []
            groups.append(group)
        group.append(cue)
    out = []
    for group in groups:  # each group is already (start, end) sorted
        cur = None
        for item in group:
            if cur is not None and item["start"] - cur["end"] <= 0.05 + 1e-9:
                if item["end"] > cur["end"]:
                    cur["end"] = item["end"]
            else:
                if cur is not None:
                    out.append(cur)
                cur = dict(item)
        if cur is not None:
            out.append(cur)
    out.sort(key=lambda c: (c["start"], c["end"]))
    return out


def merge_cues(cue_lists):
    """Flatten cue lists, drop invalid cues and exact duplicates.

    Deduped by ``(round(start, 3), round(end, 3), normalized text)``
    (whitespace collapsed), returned sorted by (start, end, text).  A
    flat list of cue dicts is also accepted.  None/garbage -> ``[]``
    pieces are skipped.
    """
    if cue_lists is None:
        return []
    flat = []
    for item in cue_lists:
        if isinstance(item, dict):
            flat.append(item)
        elif isinstance(item, (list, tuple)):
            flat.extend(item)
    seen = {}
    for cue in flat:
        cleaned = _clean_cue(cue)
        if cleaned is None:
            continue
        key = (_round_ms(cleaned["start"]), _round_ms(cleaned["end"]),
               cleaned["text"])
        seen.setdefault(key, cleaned)
    return sorted(seen.values(),
                  key=lambda c: (c["start"], c["end"], c["text"]))


def _profanity_tag_words(seg):
    """Words from ``profanity:<word>`` tags, deduped in encounter
    order (mirror of core.js ``profanityTagWords``)."""
    out = []
    for tag in (seg.get("tags") or []) if isinstance(seg, dict) else []:
        if not isinstance(tag, str):
            continue
        m = re.match(r"^profanity:(.+)$", tag, re.IGNORECASE)
        if not m:
            continue
        word = _normalize_word(m.group(1))
        if word and word not in out:
            out.append(word)
    return out


def cues_to_language_segments(cues, pad=0.5, before=1.0, after=1.5):
    """Map caption cues to profanity (language/mute) segments.

    Mirror of core.js ``cuesToLanguageSegments``: input first passes
    :func:`merge_caption_cues`; ``pad`` sanitizes to finite 0..5 else
    0.5, ``before``/``after`` to finite >= 0 else 1.0/1.5.  Per cue each
    profane word gets a window around its estimated time (by char
    position within the cue), clamped to the cue; one segment per cue
    unions those windows with ``category="language"``,
    ``action="mute"``, ``level`` = max word level (default 2),
    ``tags`` = ``profanity:<word>`` (unique, encounter order), ``note``
    = unique words joined ``', '`` (never lyric text) and
    ``source="caption-harvest"``.  Segments overlapping or with a gap
    < 0.25s then merge (union range/tags, level = max).  Times are
    rounded to ms.
    """
    pad_f = _finite_number(pad)
    pad = pad_f if pad_f is not None and 0 <= pad_f <= 5 else 0.5
    before_f = _finite_number(before)
    before = before_f if before_f is not None and before_f >= 0 else 1.0
    after_f = _finite_number(after)
    after = after_f if after_f is not None and after_f >= 0 else 1.5

    per_cue = []
    for cue in merge_caption_cues(cues):
        finds = profanity_words_in_text(cue["text"])
        if not finds:
            continue
        text_len = max(1, len(cue["text"]))
        cue_dur = cue["end"] - cue["start"]
        win_start, win_end = math.inf, -math.inf
        words, level = [], 0
        for word, index, token in finds:
            if word not in words:
                words.append(word)
            level = max(level, PROFANITY_WORDS.get(word, 2))
            frac = (index + len(token) / 2) / text_len
            word_t = cue["start"] + frac * cue_dur
            word_dur = max(0.25, (len(token) / text_len) * cue_dur)
            w_start = max(cue["start"], word_t - before)
            w_end = min(cue["end"], word_t + word_dur + after)
            if not w_end > w_start:  # expand within the cue if possible
                w_end = min(cue["end"], w_start + 0.5)
                if not w_end > w_start:
                    w_end = w_start + 0.5
            win_start, win_end = min(win_start, w_start), max(win_end, w_end)
        if not level:
            level = 2
        start = _round_ms(win_start)
        end = _round_ms(win_end)
        if not end > start:
            end = _round_ms(start + 0.001)
        per_cue.append({
            "start": start,
            "end": end,
            "category": "language",
            "level": level,
            "action": "mute",
            "note": ", ".join(words),
            "source": "caption-harvest",
            "tags": [f"profanity:{w}" for w in words],
            "pad": pad,
        })

    per_cue.sort(key=lambda s: (s["start"], s["end"]))
    merged = []
    for seg in per_cue:
        last = merged[-1] if merged else None
        if last is not None and seg["start"] - last["end"] < 0.25 - 1e-9:
            if seg["end"] > last["end"]:
                last["end"] = seg["end"]
            for tag in seg["tags"]:
                if tag not in last["tags"]:
                    last["tags"].append(tag)
            if seg["level"] > last["level"]:
                last["level"] = seg["level"]
            last["note"] = ", ".join(_profanity_tag_words(last))
        else:
            merged.append(seg)
    merged.sort(key=lambda s: (s["start"], s["end"]))
    return merged


def language_flagged_items(segments):
    """Map language segments to scanner-monitor flagged items (pure).

    Each segment ``{start, end, level, tags: ['profanity:<word>', ...],
    note}`` becomes ``{start, end, tier: 'confirmed',
    category: 'language', tags: [{name: 'profanity:<word>',
    severity: <segment level>}, ...], description: <note>}`` -- the
    shape ``scan_monitor.html``'s ``renderFlagged`` consumes
    (``severity`` is the segment level applied to every tag; levels
    sanitize to 1..3, defaulting to 2).  A segment without
    ``profanity:`` tags maps to ``tags=[]`` with ``description`` still
    its note (falling back to the bare profanity words joined
    ``', '`` when the note is missing/empty).  Input order is
    preserved; non-dict segments and segments without finite
    start/end are skipped.  Non-list input -> ``[]``.
    """
    if not isinstance(segments, (list, tuple)):
        return []
    items = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        start = _finite_number(seg.get("start"))
        end = _finite_number(seg.get("end"))
        if start is None or end is None:
            continue
        level_f = _finite_number(seg.get("level"))
        severity = min(3, max(1, int(round(level_f)))) \
            if level_f is not None else 2
        tags = []
        raw_tags = seg.get("tags")
        if isinstance(raw_tags, (list, tuple)):
            for tag in raw_tags:
                if isinstance(tag, str) and re.match(
                        r"^profanity:.+$", tag, re.IGNORECASE):
                    tags.append({"name": tag, "severity": severity})
        note = seg.get("note")
        description = note if isinstance(note, str) and note \
            else ", ".join(_profanity_tag_words(seg))
        items.append({
            "start": start,
            "end": end,
            "tier": "confirmed",
            "category": "language",
            "tags": tags,
            "description": description,
        })
    return items


# ---------------------------------------------------------------------------
# VTT parsing
# ---------------------------------------------------------------------------

_TS_RE = re.compile(
    r"^(?:(\d+):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?$")


def _parse_timestamp(token):
    """Seconds from ``HH:MM:SS.mmm`` / ``MM:SS.mmm`` (SRT comma ok)."""
    m = _TS_RE.match(str(token).strip())
    if not m:
        return None
    hours = int(m.group(1)) if m.group(1) is not None else 0
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    frac = float("0." + (m.group(4) or "0"))
    return hours * 3600 + minutes * 60 + seconds + frac


def _format_timestamp(seconds):
    """``HH:MM:SS.mmm`` rendering for merged VTT output."""
    total_ms = int(round(float(seconds) * 1000))
    total_ms = max(0, total_ms)
    hours, rem = divmod(total_ms, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


_TAG_RE = re.compile(r"<[^>]+>")


def parse_vtt(text):
    """Parse a WebVTT (or SRT-flavoured) body into cue dicts.

    Skips the ``WEBVTT`` header and ``STYLE``/``NOTE`` blocks (all
    lines until the blank line after them), takes only the two
    timestamps off a timing line (cue settings after ``--> end`` are
    dropped), strips HTML-ish tags keeping their inner text,
    collapses whitespace, and tolerates SRT comma decimals.  Cues
    keep file order; invalid/empty cues are dropped.
    """
    if not isinstance(text, str):
        return []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line:
            continue
        if line.startswith(("STYLE", "NOTE")) and "-->" not in line:
            while i < len(lines) and lines[i].strip():
                i += 1
            continue
        if "-->" not in line:
            continue  # WEBVTT header / cue identifier / stray text
        left, _, right = line.partition("-->")
        start_tok = left.split()[-1] if left.split() else ""
        end_tok = right.split()[0] if right.split() else ""
        start, end = _parse_timestamp(start_tok), _parse_timestamp(end_tok)
        if start is None or end is None or not end > start:
            continue
        text_lines = []
        while i < len(lines) and lines[i].strip():
            text_lines.append(lines[i])
            i += 1
        clean = " ".join(_TAG_RE.sub(" ", " ".join(text_lines)).split())
        if clean:
            cues.append({"start": _round_ms(start), "end": _round_ms(end),
                         "text": clean})
    return cues


def _window_span(window):
    """``(start, end)`` floats from a dict / 2-, 3- or 5-tuple window."""
    start = end = None
    if isinstance(window, dict):
        start, end = window.get("start"), window.get("end")
    elif isinstance(window, (list, tuple)) and len(window) >= 2:
        if len(window) >= 5 and isinstance(window[3], list):
            start, end = window[1], window[2]  # (seek, start, end, cues, body)
        else:
            start, end = window[0], window[1]  # (start, end[, cues[, body]])
    start, end = _finite_number(start), _finite_number(end)
    if start is None or end is None or not end > start:
        return None
    return start, end


def window_coverage(windows, pres_max):
    """Uncovered ``[start, end]`` ranges of ``[0, pres_max]``.

    ``windows`` items may be ``{"start", "end"}`` dicts or
    ``(start, end[, cues[, body]])`` tuples (see :func:`_window_span`).
    Spans are clamped to the range and union-merged; gaps narrower
    than 1s are ignored.  Invalid ``pres_max`` -> ``[]``.
    """
    hi = _finite_number(pres_max)
    if hi is None or hi <= 0:
        return []
    spans = []
    for window in windows or []:
        span = _window_span(window)
        if span is None:
            continue
        lo = max(0.0, span[0])
        up = min(hi, span[1])
        if up > lo:
            spans.append((lo, up))
    spans.sort()
    merged = []
    for lo, up in spans:
        if merged and lo <= merged[-1][1]:
            if up > merged[-1][1]:
                merged[-1][1] = up
        else:
            merged.append([lo, up])
    gaps, cursor = [], 0.0
    for lo, up in merged:
        if lo - cursor >= 1.0:
            gaps.append([_round_ms(cursor), _round_ms(lo)])
        cursor = max(cursor, up)
    if hi - cursor >= 1.0:
        gaps.append([_round_ms(cursor), _round_ms(hi)])
    return gaps


# ---------------------------------------------------------------------------
# Filter-file construction (loader copied from run_pipeline.py)
# ---------------------------------------------------------------------------

def _load_filterfile():
    """Import filtering/filter-file/filterfile.py (sibling product's contract lib)."""
    ff_dir = Path(__file__).resolve().parent.parent / "filter-file"
    sys.path.insert(0, str(ff_dir))
    import filterfile  # noqa: E402

    return filterfile


def build_filter(title, service, asset_id, segments, year=None):
    """Canonical cleanstream-filter dict for ``segments`` via
    ``filterfile.normalize_filter`` (identifiers ``{service: asset_id}``
    only when an asset id is given; ``year`` only when given)."""
    obj = {
        "format": "cleanstream-filter",
        "title": title or "",
        "segments": list(segments or []),
    }
    if year is not None:
        obj["year"] = year
    if asset_id and service:
        obj["identifiers"] = {service: asset_id}
    return _load_filterfile().normalize_filter(obj)


# ---------------------------------------------------------------------------
# CDP transport.  cdp_nav_host.CDP deliberately discards every message
# that is not the awaited response, which is fine for one-shot evals
# but fatal here: Network.responseReceived events carry the VTT
# request ids we must harvest.  EventCDP therefore owns a background
# pump that retains events (bounded) for inspection between calls --
# the same shape as the temp hamilton_* scripts this replaces.
# ---------------------------------------------------------------------------

class EventCDP:
    """Minimal CDP client with an event pump (see module note above)."""

    def __init__(self, url):
        self.url = url
        self.mid = 0
        self.events = []
        self.ws = None
        self._task = None

    async def __aenter__(self):
        import websockets

        self.ws = await websockets.connect(self.url,
                                           max_size=64 * 1024 * 1024)
        self._task = asyncio.ensure_future(self._pump())
        return self

    async def __aexit__(self, *exc):
        if self._task is not None:
            self._task.cancel()
        if self.ws is not None:
            await self.ws.close()

    async def _pump(self):
        try:
            async for raw in self.ws:
                try:
                    self.events.append(json.loads(raw))
                except Exception:
                    continue
                if len(self.events) > 12000:
                    del self.events[:3000]
        except Exception:
            pass

    async def call(self, method, timeout=90, **params):
        self.mid += 1
        mid = self.mid
        await self.ws.send(json.dumps({"id": mid, "method": method,
                                       "params": params}))
        t0 = time.time()
        while time.time() - t0 < timeout:
            for i, msg in enumerate(self.events):
                if msg.get("id") == mid:
                    del self.events[i]
                    return msg.get("result", {})
            await asyncio.sleep(0.02)
        raise TimeoutError(method)

    async def eval(self, expr):
        res = await self.call("Runtime.evaluate", expression=expr,
                              returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in res:
            return f"<err {res.get('exceptionDetails')}>"
        r = res.get("result", {})
        if r.get("subtype") == "error":
            return f"<err {r.get('description', res)}>"
        return r.get("value", f"<no value {r.get('description', res)}>")

    def discard_events(self):
        """Drop buffered notifications, keeping in-flight responses."""
        self.events = [m for m in self.events if m.get("id") is not None]


def _page_ws():
    """Guest page websocket URL via cdp_nav_host.page_ws (sys.path
    pattern as in live_sample.py/control_server.py).  CDP_PORT
    defaults to 9224 here (the scanner tunnel port) when unset."""
    os.environ.setdefault("CDP_PORT", "9224")
    from cdp_nav_host import page_ws  # noqa: E402

    return page_ws()


# --- CC settings-modal expressions -----------------------------------------
# KEEP IN SYNC with filtering/broadcast/control_server.py (~lines
# 300-355): _CC_WALK/_CC_GEAR_EXPR/_CC_LABEL_EXPR/_CC_SUBSNAV_EXPR/
# _cc_option_expr, verified live 2026-12-28.  Copied (not imported)
# so the scanner stays standalone, like live_sample.py's chrome-hide.
# _cc_option_expr matches trimmed textContent.startsWith(target)
# (no children-count check): real option labels may carry a badge
# suffix (e.g. "English [CC]\n…cc") and child nodes.
_CC_WALK = ("function* walk(root){ for(const el of root.querySelectorAll('*'))"
             "{ yield el; if(el.shadowRoot) yield* walk(el.shadowRoot); } }")
_CC_GEAR_EXPR = ("(() => { " + _CC_WALK +
                 " for(const el of walk(document)){"
                 " if(el.tagName==='BUTTON' && (typeof el.className==='string')"
                 " && el.className.includes('settings-modal-control-button'))"
                 "{ el.click(); return 'gear'; } } return 'no-gear'; })()")
_CC_LABEL_EXPR = ("(() => { " + _CC_WALK +
                  " for(const el of walk(document)){"
                  " if(el.tagName==='BUTTON'"
                  " && (el.getAttribute('aria-label')||'').startsWith('Subtitles,'))"
                  " return el.getAttribute('aria-label'); } return ''; })()")
_CC_SUBSNAV_EXPR = ("(() => { " + _CC_WALK +
                    " for(const el of walk(document)){"
                    " if(el.tagName==='BUTTON'"
                    " && (el.getAttribute('aria-label')||'').startsWith('Subtitles,'))"
                    "{ el.click(); return 'subs-nav'; } } return 'no-nav'; })()")


def _cc_option_expr(text):
    return ("(() => { " + _CC_WALK +
            " for(const el of walk(document)){"
            " if((el.textContent||'').trim().startsWith("
            + repr(text) + ")"
            " && (typeof el.className==='string')"
            " && el.className.includes('subtitles-selection-list__label')){"
            " let t=el; for(let i=0;i<4&&t;i++){"
            " const role=(t.getAttribute&&t.getAttribute('role'))||'';"
            " if(t.tagName==='BUTTON'||/option|menuitem|radio/.test(role))"
            "{ t.click(); return 'clicked'; } t=t.parentElement; }"
            " el.click(); return 'clicked-span'; } }"
            " return 'not-found'; })()")


_SLIDER_RECT_EXPR = r"""(() => {
  function* walk(root){ for(const el of root.querySelectorAll('*')){ yield el; if(el.shadowRoot) yield* walk(el.shadowRoot); } }
  let fb = null;
  for (const el of walk(document)) {
    if (el.getAttribute && el.getAttribute('role') === 'slider') {
      const r = el.getBoundingClientRect();
      const info = {x: r.x, y: r.y, w: r.width, h: r.height, now: el.getAttribute('aria-valuenow'), max: el.getAttribute('aria-valuemax'), qa: el.getAttribute('data-qa')};
      if (el.getAttribute('data-qa') === 'progress-bar.seekableRange' && r.width > 50) return JSON.stringify(info);
      if (!fb && r.width > 50 && parseFloat(el.getAttribute('aria-valuemax')) > 600) fb = info;
    }
  }
  return fb ? JSON.stringify(fb) : 'no-slider';
})()"""

_DURATION_EXPR = """(() => { const vids = [...document.querySelectorAll('video')];
  let v = null, best = -1;
  for (const c of vids) { const r = c.getBoundingClientRect();
    const a = r.width * r.height; if (a > best) { best = a; v = c; } }
  return v ? v.duration : null;
})()"""


def _set_rate_expr(rate):
    return ("(() => { const vids = [...document.querySelectorAll('video')];"
            " const v = vids.sort((a,b)=>{const x=e=>e.getBoundingClientRect();"
            "return x(b).width*x(b).height-x(a).width*x(a).height;})[0];"
            f" if(!v) return 'no-video'; v.playbackRate={float(rate)!r};"
            " return String(v.playbackRate); }})()")


async def _esc(cdp):
    for typ in ("keyDown", "keyUp"):
        await cdp.call("Input.dispatchKeyEvent", type=typ, key="Escape",
                       code="Escape", windowsVirtualKeyCode=27)


async def enable_cc(cdp):
    """Turn English CC on via the settings modal; return the
    ``"Subtitles, <language>"`` aria-label.  Already-on (label does
    not end ``", Off"``) just closes the modal and returns it."""
    await cdp.call("Input.dispatchMouseEvent", type="mouseMoved",
                   x=640, y=360)
    await asyncio.sleep(0.8)
    label = ""
    for _ in range(3):
        await cdp.eval(_CC_GEAR_EXPR)
        await asyncio.sleep(1.0)
        label = await cdp.eval(_CC_LABEL_EXPR)
        if label:
            break
        await asyncio.sleep(0.8)
    print("CC label before:", label, flush=True)
    if label and not label.rstrip().endswith(", Off"):
        await _esc(cdp)
        return label
    if not label:
        print("CC: no subtitles label found; continuing", flush=True)
        return label
    print("subs-nav:", await cdp.eval(_CC_SUBSNAV_EXPR), flush=True)
    await asyncio.sleep(1.0)
    print("option English:", await cdp.eval(_cc_option_expr("English")),
          flush=True)
    await asyncio.sleep(1.5)
    await _esc(cdp)
    await asyncio.sleep(0.5)
    await cdp.eval(_CC_GEAR_EXPR)
    await asyncio.sleep(1.0)
    label2 = await cdp.eval(_CC_LABEL_EXPR)
    await _esc(cdp)
    print("CC label after:", label2, flush=True)
    return label2


async def slider_rect(cdp):
    """``{x, y, w, h, max, now}`` of the seek slider, or None.

    Shadow-walks for ``data-qa=progress-bar.seekableRange`` (with a
    wide-slider fallback in the JS), waking the mouse first and
    retrying ~10 times while the player chrome mounts.
    """
    for _ in range(10):
        await cdp.call("Input.dispatchMouseEvent", type="mouseMoved",
                       x=640, y=500)
        await asyncio.sleep(0.7)
        out = await cdp.eval(_SLIDER_RECT_EXPR)
        if out != "no-slider":
            try:
                info = json.loads(out)
            except Exception:
                info = None
            if isinstance(info, dict):
                # aria-* come back as strings; parse leniently:
                try:
                    rect_max = float(info.get("max"))
                except (TypeError, ValueError):
                    rect_max = None
                if rect_max is not None and math.isfinite(rect_max) \
                        and rect_max > 0:
                    def _f(key):
                        try:
                            return float(info.get(key))
                        except (TypeError, ValueError):
                            return None
                    return {"x": _f("x"), "y": _f("y"), "w": _f("w"),
                            "h": _f("h"), "max": rect_max, "now": _f("now")}
        await asyncio.sleep(1)
    return None


async def seek_pres(cdp, pres):
    """Click the seek slider at ``pres / max``; True when clicked."""
    rect = await slider_rect(cdp)
    if not rect or not rect.get("max"):
        print(f"seek_pres({pres}): no slider", flush=True)
        return False
    frac = min(1.0, max(0.0, float(pres) / float(rect["max"])))
    x = rect["x"] + frac * rect["w"]
    y = rect["y"] + rect["h"] / 2
    await cdp.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
    await asyncio.sleep(0.3)
    for typ in ("mousePressed", "mouseReleased"):
        await cdp.call("Input.dispatchMouseEvent", type=typ, x=x, y=y,
                       button="left", buttons=1, clickCount=1)
        await asyncio.sleep(0.2)
    return True


async def _collect_vtt_window(cdp, wait_s):
    """Sleep ``wait_s``, then keep the earliest-span VTT body (>20
    cues) among the buffered ``text/vtt`` responses.

    Returns ``(span_start, span_end, cues, body)`` or None.  The
    caller decides retention (see _sweep_windows_detailed)."""
    await asyncio.sleep(wait_s)
    request_ids = []
    for msg in list(cdp.events):
        if msg.get("method") != "Network.responseReceived":
            continue
        resp = msg.get("params", {}).get("response", {})
        if "text/vtt" in (resp.get("mimeType") or ""):
            request_ids.append(msg["params"].get("requestId"))
    best = None
    for rid in request_ids:
        try:
            body = await cdp.call("Network.getResponseBody", requestId=rid)
        except Exception:
            continue
        text = body.get("body", "")
        if body.get("base64Encoded"):
            try:
                text = base64.b64decode(text).decode("utf-8", "replace")
            except Exception:
                continue
        if not text:
            continue
        cues = parse_vtt(text)
        if len(cues) <= 20:
            continue
        span_start = min(c["start"] for c in cues)
        span_end = max(c["end"] for c in cues)
        if best is None or span_start < best[0]:
            best = (span_start, span_end, cues, text)
    return best


async def _sweep_windows_detailed(cdp, pres_max, step=240, wait_s=10,
                                  keep_bodies=False, progress_cb=None):
    """Seek-sweep returning ``{seek, start, end, cues, body}`` dicts.

    Verified behaviour (Hamilton 2026-12-31): a seek fetches a
    ~290s text/vtt window containing the target, so step 240
    overlaps safely.  Each failed target retries once at 25s.  Bodies
    are dropped right after parsing unless ``keep_bodies``.

    ``progress_cb(windows_so_far, current_pres, windows_done)`` (when
    given) is called best-effort before each window and after each
    window finishes (``windows_done`` counts targets attempted);
    callback errors are swallowed.
    """
    step_f = _finite_number(step)
    if step_f is None or step_f <= 0:
        raise ValueError("step must be a positive number")
    step = int(step_f)
    windows = []

    def _notify(current_pres, windows_done):
        if progress_cb is None:
            return
        try:
            progress_cb(list(windows), current_pres, windows_done)
        except Exception:
            pass

    for _idx, pres in enumerate(
            range(step // 2, int(float(pres_max)), step)):
        _notify(pres, _idx)
        got = None
        for attempt, cur_wait in enumerate((wait_s, 25), start=1):
            try:
                if not await seek_pres(cdp, pres):
                    raise RuntimeError("no slider")
                got = await _collect_vtt_window(cdp, cur_wait)
            except Exception as exc:
                print(f"pres={pres} attempt {attempt} failed: {exc}",
                      flush=True)
                got = None
            finally:
                cdp.discard_events()
            if got:
                break
            if attempt == 1:
                print(f"pres={pres} no VTT body; retrying with 25s wait",
                      flush=True)
        if got:
            span_start, span_end, cues, body = got
            windows.append({
                "seek": pres,
                "start": span_start,
                "end": span_end,
                "cues": cues,
                # Not retained by default: only the --keep-windows
                # path keeps the raw body (in memory until written).
                "body": body if keep_bodies else None,
            })
            print(f"pres={pres} window span=({span_start}, {span_end}) "
                  f"cues={len(cues)}", flush=True)
        else:
            print(f"pres={pres} NO BODY after retry", flush=True)
        _notify(pres, _idx + 1)
    return windows


async def sweep_windows(cdp, pres_max, step=240, wait_s=10):
    """Seek-sweep VTT capture; returns ``[(span_start, span_end,
    cues), ...]`` (bodies are never retained here -- use
    ``_sweep_windows_detailed(..., keep_bodies=True)`` for them)."""
    detailed = await _sweep_windows_detailed(cdp, pres_max, step=step,
                                             wait_s=wait_s)
    return [(w["start"], w["end"], w["cues"]) for w in detailed]


# --- In-page DOM harvester (adapted from hamilton_pull.py INJECT_JS) -----
# 200ms poll: caption text from the hive subtitle boxes; presentation
# ("content") time seeded from the remaining-time readout (primary)
# and from seek-slider fresh changes, close-on-seek, so a chunked
# player's chunk-local currentTime never leaks into cue times.
_INJECT_JS = r"""
(() => {
  if (window.__syftCap && window.__syftCap._timer) {
    try { clearInterval(window.__syftCap._timer); } catch (e) {}
  }
  const H = window.__syftCap = {cues: [], open: null, lastSeen: null, offset: null,
    contentT: null, presMax: null, lastSliderVal: null, lastRemainText: null,
    lastPollPlayerT: null, lastPollWallT: null, polls: 0};
  function* walk(root){ for(const el of root.querySelectorAll('*')){ yield el; if(el.shadowRoot) yield* walk(el.shadowRoot); } }
  function findSlider(){
    let fb = null;
    for (const el of walk(document)) {
      if (el.getAttribute && el.getAttribute('role') === 'slider') {
        const r = el.getBoundingClientRect();
        if (r.width < 100) continue;
        if (el.getAttribute('data-qa') === 'progress-bar.seekableRange') return el;
        if (!fb) fb = el;
      }
    }
    return fb;
  }
  function findRemain(){
    for (const el of walk(document)) {
      if (el.children && el.children.length === 0 && typeof el.className === 'string'
          && el.className.includes('time-remaining-indicator')) return el;
    }
    return null;
  }
  function capText(){
    const boxes = []; const wraps = [];
    for (const el of walk(document)) {
      if (typeof el.className !== 'string') continue;
      const parts = el.className.split(/\s+/);
      if (parts.includes('hive-subtitle-renderer-cue-positioning-box')) boxes.push(el);
      else if (parts.includes('hive-subtitle-renderer-wrapper')) wraps.push(el);
    }
    const pool = boxes.length ? boxes : wraps;
    const seen = new Set(); const parts = [];
    for (const el of pool) {
      const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
      if (t && !seen.has(t)) { seen.add(t); parts.push(t); }
    }
    return parts.join('\n');
  }
  function bestVideo(){
    const vids = [...document.querySelectorAll('video')];
    return vids.sort((a,b)=>{const r=x=>x.getBoundingClientRect();return r(b).width*r(b).height-r(a).width*r(a).height;})[0] || null;
  }
  function closeOpen(endT){
    if (!H.open) return;
    const end = (typeof endT === 'number' && isFinite(endT)) ? endT : H.lastSeen;
    if (H.open.text && end !== null && end > H.open.startT)
      H.cues.push({start: Math.round(H.open.startT*1000)/1000, end: Math.round(end*1000)/1000, text: H.open.text});
    H.open = null; H.lastSeen = null;
  }
  H._timer = setInterval(() => {
    try {
      const v = bestVideo(); if (!v || !isFinite(v.currentTime)) return;
      const playerT = v.currentTime;
      const prevPollPlayerT = H.lastPollPlayerT, prevPollWallT = H.lastPollWallT;
      H.lastPollPlayerT = playerT; H.lastPollWallT = performance.now();
      const slider = findSlider();
      const sMax = slider ? parseFloat(slider.getAttribute('aria-valuemax')) : NaN;
      if (isFinite(sMax) && sMax > 0) H.presMax = sMax;
      const remain = findRemain();
      if (remain && isFinite(sMax)) {
        const rtxt = (remain.textContent || '').trim();
        const rm = rtxt.match(/^(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
        if (rm && rtxt !== H.lastRemainText) {
          H.lastRemainText = rtxt;
          const rem = rm[3] ? (+rm[1])*3600 + (+rm[2])*60 + (+rm[3]) : (+rm[1])*60 + (+rm[2]);
          const pos = sMax - rem + 0.5;
          if (H.contentT === null || Math.abs(pos - H.contentT) > 2) {
            H.offset = playerT - pos; H.contentT = pos;
          }
        }
      }
      if (slider) {
        const now = parseFloat(slider.getAttribute('aria-valuenow'));
        if (isFinite(now) && now !== H.lastSliderVal) {
          const prevVal = H.lastSliderVal; H.lastSliderVal = now;
          const seekBack = prevVal !== null && (prevVal - now) >= 8;
          if (H.contentT === null || (now - H.contentT) > 5 || seekBack) {
            let comp = 0;
            if (prevPollPlayerT !== null && prevPollWallT !== null && (performance.now() - prevPollWallT) <= 1500)
              comp = Math.min(2, Math.max(0, playerT - prevPollPlayerT));
            const seedT = now + comp;
            H.offset = playerT - seedT; H.contentT = seedT;
            if (H.open) closeOpen(H.lastSeen);
          }
        }
      }
      if (H.offset === null) H.offset = 0;
      const contentT = playerT - H.offset;
      H.contentT = contentT;
      H.polls++;
      const txt = capText();
      if (txt) {
        if (H.open && H.open.text === txt) H.lastSeen = contentT;
        else {
          if (H.open) closeOpen(H.lastSeen !== null ? H.lastSeen : contentT);
          if (!H.open || H.open.text !== txt) { H.open = {text: txt, startT: contentT}; H.lastSeen = contentT; }
        }
      } else if (H.open) closeOpen(H.lastSeen);
    } catch (e) { /* never throw */ }
  }, 200);
  return 'injected';
})()
"""

_SNAPSHOT_JS = r"""(() => { const H = window.__syftCap; if (!H) return 'no-cap';
  const v = [...document.querySelectorAll('video')].sort((a,b)=>{const r=x=>x.getBoundingClientRect();return r(b).width*r(b).height-r(a).width*r(a).height;})[0];
  return JSON.stringify({cues: H.cues.length, open: H.open ? H.open.text.slice(0,60) : null,
    contentT: H.contentT, presMax: H.presMax, offset: H.offset,
    t: v ? v.currentTime : null, dur: v ? v.duration : null,
    rate: v ? v.playbackRate : null, paused: v ? v.paused : null}); })()"""

_DUMP_JS = r"""(() => { const H = window.__syftCap; if (!H) return 'no-cap';
  if (H.open && H.lastSeen !== null && H.lastSeen > H.open.startT)
    H.cues.push({start: Math.round(H.open.startT*1000)/1000, end: Math.round(H.lastSeen*1000)/1000, text: H.open.text});
  return JSON.stringify(H.cues); })()"""


async def dom_harvest(cdp, start_pres, end_pres, rate=8.0, max_wall_s=600):
    """Best-effort gap-fill: play ``[start_pres, end_pres]`` at
    ``rate`` while the injected harvester collects DOM captions.

    Seeks to ``start_pres``, pins ``playbackRate``, polls a host
    snapshot every 10s (re-pinning the rate if the player resets it
    at a chunk swap) until content time reaches ``end_pres`` or the
    wall budget -- ``(span / rate) * 1.5 + 60``s, capped at
    ``max_wall_s`` -- expires.  Always resets the rate to 1 and dumps
    the cues; failures are logged and yield whatever was collected
    (possibly ``[]``), never a hang.
    """
    rate_f = _finite_number(rate)
    rate = rate_f if rate_f is not None and rate_f > 0 else 8.0
    cap_f = _finite_number(max_wall_s)
    cap = cap_f if cap_f is not None and cap_f > 0 else 600.0
    span = max(0.0, float(end_pres) - float(start_pres))
    budget = min(cap, max(30.0, (span / rate) * 1.5 + 60.0))
    print(f"dom_harvest [{start_pres}..{end_pres}] rate={rate} "
          f"budget={budget:.0f}s", flush=True)
    dumped = False
    try:
        print("inject:", await cdp.eval(_INJECT_JS), flush=True)
        if not await seek_pres(cdp, start_pres):
            print("dom_harvest: seek failed; giving up on this gap",
                  flush=True)
            return []
        await asyncio.sleep(2)
        print("rate:", await cdp.eval(_set_rate_expr(rate)), flush=True)
        deadline = time.time() + budget
        while time.time() < deadline:
            await asyncio.sleep(10)
            snap_raw = await cdp.eval(_SNAPSHOT_JS)
            try:
                snap = json.loads(snap_raw)
            except Exception:
                snap = {}
            print(f"dom_harvest snapshot: {snap_raw}", flush=True)
            if snap.get("rate") and abs(snap["rate"] - rate) > 0.01 \
                    and not snap.get("paused"):
                await cdp.eval(_set_rate_expr(rate))
            content_t = _finite_number(snap.get("contentT"))
            if content_t is not None and content_t >= float(end_pres):
                break
    except Exception as exc:
        print(f"dom_harvest failed ({exc}); dumping partial cues",
              flush=True)
    finally:
        try:
            await cdp.eval(_set_rate_expr(1.0))
        except Exception as exc:
            print(f"dom_harvest: rate reset failed: {exc}", flush=True)
        try:
            dump = await cdp.eval(_DUMP_JS)
            dumped = True
        except Exception as exc:
            print(f"dom_harvest: dump failed: {exc}", flush=True)
            dump = "[]"
    if not dumped or not isinstance(dump, str):
        return []
    try:
        raw = json.loads(dump)
    except Exception:
        return []
    return merge_cues([raw]) if isinstance(raw, list) else []


def _merged_vtt(cues):
    lines = ["WEBVTT", ""]
    for cue in cues:
        lines.append(f"{_format_timestamp(cue['start'])} --> "
                     f"{_format_timestamp(cue['end'])}")
        lines.append(cue["text"])
        lines.append("")
    return "\n".join(lines)


_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE)


def _now_iso():
    """Current UTC time as ISO8601 with a ``Z`` suffix."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_state(path, data):
    """Atomically write ``data`` as JSON to ``path`` (tmp sibling +
    ``os.replace``).  Raises on failure; ``pull()`` treats state
    writes as best-effort and swallows errors there."""
    path = Path(path)
    parent = path.parent
    if str(parent):
        parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _is_language_flagged_item(item):
    """True for a flagged item that is a language item: ``category``
    ``'language'`` or any tag whose name starts with ``profanity:``
    (tags may be ``{name, ...}`` dicts or bare strings)."""
    if not isinstance(item, dict):
        return False
    category = item.get("category")
    if isinstance(category, str) and category.strip().lower() == "language":
        return True
    tags = item.get("tags")
    if isinstance(tags, (list, tuple)):
        for tag in tags:
            if isinstance(tag, str):
                name = tag
            elif isinstance(tag, dict):
                name = tag.get("name")
            else:
                continue
            if isinstance(name, str) \
                    and name.strip().lower().startswith("profanity:"):
                return True
    return False


def write_language_scan_state(out_dir, slug, service, asset_id, items,
                              now_iso=None, phase_hint=None):
    """Write language flagged ``items`` to ``<out_dir>/<slug>.scan-state.json``
    for the scanner monitor (atomic, via :func:`_write_state`); return
    the state dict written.

    ``now_iso`` may be an ISO timestamp string, a callable returning
    one, or None (current UTC).  ``phase_hint`` is the caller's phase
    for a FRESH file: ``'captions'`` for live in-progress writes
    during a pull (the monitor must not show the pull as finished),
    ``'done'`` for the final end-of-pull write; None (or anything
    unusable) defaults to ``'done'``, the historical behavior.  When
    no usable state file exists (missing, unparseable, or not a JSON
    object), a minimal monitor-compatible state is written:
    ``{schema: 1, slug, service, asset_id, phase: <hint or 'done'>,
    flagged: items, found: [], counts: {}, current: {}, error: None,
    updated_at}``.

    Merge into an existing dict state, keeping every other field and
    updating only ``updated_at`` (plus the fields below).  Existing
    phases are preserved, with one exception: an existing phase of
    ``'captions'`` (a file created by this pull's live writes) flips
    to ``'done'`` when ``phase_hint='done'``.

    * phase absent/empty, ``done`` or ``error`` -> language items
      REPLACE ``flagged`` wholesale and ``found`` is cleared to
      ``[]`` (unchanged full-replace branch).
    * any other (in-progress) phase -> existing LANGUAGE flagged
      items are dropped (see :func:`_is_language_flagged_item`) and
      the current ``items`` are appended after the preserved
      non-language (visual) items, so repeated live writes as cues
      merge/refine never leave stale or duplicate language windows;
      ``found`` is left untouched.
    """
    if callable(now_iso):
        stamp = str(now_iso())
    elif now_iso is not None:
        stamp = str(now_iso)
    else:
        stamp = _now_iso()
    hint = phase_hint.strip().lower() if isinstance(phase_hint, str) else ""
    items_list = list(items) if isinstance(items, (list, tuple)) else []
    path = Path(out_dir) / f"{slug}.scan-state.json"
    state = None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        loaded = None
    if isinstance(loaded, dict):
        state = loaded
    if state is None:
        state = {
            "schema": 1,
            "slug": slug,
            "service": service,
            "asset_id": asset_id,
            "phase": hint or "done",
            "flagged": items_list,
            "found": [],
            "counts": {},
            "current": {},
            "error": None,
            "updated_at": stamp,
        }
    else:
        phase_raw = state.get("phase")
        phase = phase_raw.strip().lower() \
            if isinstance(phase_raw, str) else ""
        if not phase or phase in ("done", "error"):
            state["flagged"] = items_list
            state["found"] = []
        else:
            existing = state.get("flagged")
            preserved = [item for item in existing
                         if not _is_language_flagged_item(item)] \
                if isinstance(existing, (list, tuple)) else []
            state["flagged"] = preserved + items_list
        if phase == "captions" and hint == "done":
            state["phase"] = "done"
        state["updated_at"] = stamp
    _write_state(path, state)
    return state


class _LiveFlaggedWriter:
    """Throttled live scan-state writer used during a pull.

    ``update(cues)`` maps (already-merged) cues-so-far to language
    flagged items and rewrites ``<out>/<slug>.scan-state.json`` with
    ``phase_hint='captions'`` -- at most once per ``min_interval_s``
    (default 5s; the first non-empty update always writes).  The
    monitor polls the file every 2s, so a 5s throttle keeps language
    items appearing live without a rewrite per sweep window.  Empty
    cue lists never write (and never consume the first-write slot).
    ``enabled=False`` (``--no-scan-state``) disables all writes.
    Failures warn to stderr once, are throttled like attempts, and
    never propagate -- a live-write failure must not fail the pull.

    ``clock`` (default ``time.monotonic``) and ``writer`` (default
    :func:`write_language_scan_state`, called as
    ``writer(out_dir, slug, service, asset_id, items,
    phase_hint='captions')``) are injectable for tests.
    """

    def __init__(self, out_dir, slug, service, asset_id, enabled=True,
                 min_interval_s=5.0, clock=None, writer=None):
        self._out_dir = out_dir
        self._slug = slug
        self._service = service
        self._asset_id = asset_id
        self._enabled = bool(enabled)
        interval = _finite_number(min_interval_s)
        self._min_interval = interval \
            if interval is not None and interval >= 0 else 5.0
        self._clock = clock if callable(clock) else time.monotonic
        self._writer = writer if callable(writer) \
            else write_language_scan_state
        self._last_write = None
        self._warned = False

    def update(self, cues):
        """Write flagged items for ``cues`` if due; True when written."""
        if not self._enabled or not cues:
            return False
        now = self._clock()
        if self._last_write is not None \
                and now - self._last_write < self._min_interval:
            return False
        # Record the attempt up front so failures throttle retries too.
        self._last_write = now
        try:
            items = language_flagged_items(
                cues_to_language_segments(cues))
            self._writer(self._out_dir, self._slug, self._service,
                         self._asset_id, items, phase_hint="captions")
        except Exception as exc:
            if not self._warned:
                self._warned = True
                print(f"warning: failed to write live language "
                      f"scan-state: {exc}", file=sys.stderr, flush=True)
            return False
        return True


async def pull(cdp, args):
    """Run the full pull against the attached player; 0 on success.

    Raises RuntimeError (message -> nonzero CLI exit) when no
    presentation length can be found or zero cues were harvested.

    When ``args.state_file`` is set, progress state is written
    best-effort (atomically, via :func:`_write_state`) through the
    ``starting`` -> ``sweep`` -> ``dom_fill`` -> ``done``/``error``
    phases; a failed state write never fails the pull.  With no
    ``--state-file`` there is no state file and no behavior change.
    """
    state_file = getattr(args, "state_file", None)
    asset_id = getattr(args, "asset_id", None)
    if not asset_id and getattr(args, "url", None):
        m = _UUID_RE.search(str(args.url))
        if m:
            asset_id = m.group(0).lower()
    state = {
        "schema": 1,
        "slug": getattr(args, "slug", None) or "",
        "service": getattr(args, "service", None) or "disneyplus",
        "asset_id": asset_id,
        "phase": "starting",
        "updated_at": _now_iso(),
        "pres_max": None,
        "windows_done": 0,
        "windows_total": 0,
        "cues": 0,
        "current_pres": None,
        "gaps": [],
        "segments": 0,
        "error": None,
        "outputs": {},
    }

    def emit():
        if not state_file:
            return
        state["updated_at"] = _now_iso()
        try:
            _write_state(state_file, dict(state))
        except Exception:
            pass

    emit()
    try:
        return await _pull_body(cdp, args, state, emit)
    except Exception as exc:
        state.update({"phase": "error", "error": str(exc)})
        state.pop("gap", None)
        emit()
        raise


async def _pull_body(cdp, args, state, emit):
    """Run the full pull against the attached player; 0 on success.

    Raises RuntimeError (message -> nonzero CLI exit) when no
    presentation length can be found or zero cues were harvested.
    """
    live_flagged = _LiveFlaggedWriter(
        Path(getattr(args, "out_dir", ".")),
        getattr(args, "slug", None) or state.get("slug") or "",
        getattr(args, "service", None) or state.get("service")
        or "disneyplus",
        state.get("asset_id") or getattr(args, "asset_id", None),
        enabled=not getattr(args, "no_scan_state", False))

    cc_label = await enable_cc(cdp)
    if getattr(args, "url", None):
        await cdp.call("Page.navigate", url=args.url)
        await asyncio.sleep(12)
        cc_label = await enable_cc(cdp)

    rect = await slider_rect(cdp)
    pres_max = rect["max"] if rect else None
    if pres_max is None:
        # Chunk-local duration is NOT presentation length on Disney+;
        # only a long-form duration is trusted as a fallback.
        try:
            dur = await cdp.eval(_DURATION_EXPR)
            dur_f = float(dur)
        except Exception:
            dur_f = None
        if dur_f is not None and math.isfinite(dur_f) and dur_f > 3600:
            pres_max = dur_f
            print(f"pres_max fallback: video.duration={dur_f}", flush=True)
    if pres_max is None:
        raise RuntimeError(
            "no seek slider / pres_max found in the player; "
            "is a title playing in the guest session?")

    _step_f = _finite_number(getattr(args, "step", 240))
    _windows_total = int(math.ceil(float(pres_max) / _step_f)) \
        if _step_f is not None and _step_f > 0 else 0
    state.update({"phase": "sweep", "pres_max": pres_max,
                  "windows_total": _windows_total, "windows_done": 0})
    emit()

    def _progress(windows_so_far, current_pres, windows_done):
        try:
            merged_so_far = merge_cues([w["cues"] for w in windows_so_far]) \
                if windows_so_far else []
            so_far = len(merged_so_far)
        except Exception:
            merged_so_far = []
            so_far = 0
        state.pop("gap", None)
        state.update({"phase": "sweep", "pres_max": pres_max,
                      "windows_total": _windows_total,
                      "windows_done": int(windows_done),
                      "current_pres": current_pres, "cues": so_far})
        emit()
        # Live monitor feed: reuse this merged snapshot (throttled
        # inside the writer; never fails the pull).
        live_flagged.update(merged_so_far)

    detailed = await _sweep_windows_detailed(
        cdp, pres_max, step=args.step, wait_s=args.wait,
        keep_bodies=bool(getattr(args, "keep_windows", False)),
        progress_cb=_progress)
    cues = merge_cues([w["cues"] for w in detailed])
    gaps = window_coverage(detailed, pres_max)
    state.update({"pres_max": pres_max, "cues": len(cues), "gaps": gaps})
    print(f"vtt sweep: {len(detailed)} window(s), {len(cues)} cue(s), "
          f"gaps={gaps}", flush=True)

    if gaps and not getattr(args, "skip_dom_fill", False):
        for gap_start, gap_end in gaps:
            if gap_end - gap_start <= 5:
                continue
            state.update({"phase": "dom_fill", "current_pres": gap_start,
                          "gap": [gap_start, gap_end], "gaps": gaps,
                          "cues": len(cues)})
            emit()
            harvested = await dom_harvest(cdp, gap_start, gap_end,
                                          rate=args.rate)
            print(f"dom fill [{gap_start}..{gap_end}]: "
                  f"{len(harvested)} cue(s)", flush=True)
            if harvested:
                cues = merge_cues([cues, harvested])
                live_flagged.update(cues)
            state.update({"cues": len(cues)})
            emit()
        state.pop("gap", None)

    if not cues:
        raise RuntimeError(
            "zero captions harvested (no VTT windows and no DOM cues); "
            "check CC is on and the title is playing")

    segments = cues_to_language_segments(cues)
    state.update({"segments": len(segments), "cues": len(cues),
                  "gaps": gaps})
    if not segments:
        print("warning: no profanity in harvested captions; writing an "
              "empty language filter", file=sys.stderr, flush=True)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = args.slug

    (out_dir / f"{slug}-captions.json").write_text(json.dumps({
        "slug": slug,
        "asset_id": getattr(args, "asset_id", None),
        "service": args.service,
        "pres_max": pres_max,
        "cc_label": cc_label,
        "windows": [{"start": w["start"], "end": w["end"]}
                    for w in detailed],
        "gaps": gaps,
        "cues": cues,
    }, indent=2) + "\n", encoding="utf-8")

    (out_dir / f"{slug}.captions.vtt").write_text(_merged_vtt(cues),
                                                  encoding="utf-8")

    flt = build_filter(getattr(args, "title", None) or "", args.service,
                       getattr(args, "asset_id", None), segments,
                       year=getattr(args, "year", None))
    filterfile = _load_filterfile()
    (out_dir / f"{slug}-language.json").write_text(
        filterfile.serialize_filter(flt, "json"), encoding="utf-8")

    if getattr(args, "keep_windows", False):
        win_dir = out_dir / f"{slug}-vtt-windows"
        win_dir.mkdir(parents=True, exist_ok=True)
        for w in detailed:
            if w.get("body"):
                body = w["body"]
                if not body.endswith("\n"):
                    body += "\n"
                (win_dir / f"seek-{w['seek']}.vtt").write_text(
                    body, encoding="utf-8")

    print(f"captions: {len(cues)} cue(s) -> "
          f"{out_dir / f'{slug}-captions.json'}", flush=True)
    print(f"merged VTT -> {out_dir / f'{slug}.captions.vtt'}", flush=True)
    print(f"language filter: {len(segments)} segment(s) -> "
          f"{out_dir / f'{slug}-language.json'}", flush=True)

    if not getattr(args, "no_scan_state", False):
        try:
            write_language_scan_state(
                out_dir, slug, args.service,
                state.get("asset_id") or getattr(args, "asset_id", None),
                language_flagged_items(segments), phase_hint="done")
        except Exception as exc:
            print(f"warning: failed to write language scan-state: {exc}",
                  file=sys.stderr, flush=True)

    state.pop("gap", None)
    state.update({
        "phase": "done", "pres_max": pres_max, "cues": len(cues),
        "segments": len(segments), "gaps": gaps, "error": None,
        "outputs": {
            "captions_json": f"{slug}-captions.json",
            "vtt": f"{slug}.captions.vtt",
            "filter": f"{slug}-language.json",
        },
    })
    emit()
    return 0


def _build_parser():
    parser = argparse.ArgumentParser(
        description="Harvest a playing title's captions (VTT seek-sweep "
                    "+ DOM gap-fill) and emit a language filter.")
    parser.add_argument("--slug", required=True,
                        help="output slug, e.g. hamilton")
    parser.add_argument("--url", default=None,
                        help="playback URL to navigate to first "
                             "(CC is re-enabled after navigating)")
    parser.add_argument("--service", default="disneyplus",
                        help="playback service for the asset id "
                             "(default disneyplus)")
    parser.add_argument("--asset-id", default=None,
                        help="playback asset UUID (default: first UUID "
                             "in --url)")
    parser.add_argument("--title", default=None,
                        help="title stamped on the filter file")
    parser.add_argument("--year", type=int, default=None)
    parser.add_argument("--out-dir",
                        default=str(Path(__file__).resolve().parent.parent
                                    .parent / "filtering" / "scanner"
                                    / "runs"),
                        help="output directory (default: "
                             "filtering/scanner/runs, repo-relative)")
    parser.add_argument("--step", type=int, default=240,
                        help="seek-sweep step in presentation seconds "
                             "(VTT windows are ~290s, so 240 overlaps)")
    parser.add_argument("--wait", type=float, default=10,
                        help="seconds to wait for each VTT window "
                             "after seeking (a failed seek retries "
                             "once at 25s)")
    parser.add_argument("--rate", type=float, default=8,
                        help="playbackRate for DOM gap-fill harvests")
    parser.add_argument("--skip-dom-fill", action="store_true",
                        help="do not play through uncovered gaps to "
                             "harvest cues from the caption DOM")
    parser.add_argument("--state-file", default=None,
                        help="atomically write pull progress state "
                             "JSON here throughout the pull "
                             "(starting/sweep/dom_fill/done/error)")
    parser.add_argument("--no-scan-state", action="store_true",
                        help="do not write <out>/<slug>.scan-state.json "
                             "with the language flagged items for the "
                             "scanner monitor")
    parser.add_argument("--keep-windows", action="store_true",
                        help="also write each raw VTT window body to "
                             "<out>/<slug>-vtt-windows/seek-<pres>.vtt "
                             "(bodies are otherwise never retained)")
    return parser


async def _run(args):
    async with EventCDP(_page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        await cdp.call("Page.enable")
        await cdp.call("Network.enable")
        return await pull(cdp, args)


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.asset_id and args.url:
        m = _UUID_RE.search(args.url)
        if m:
            args.asset_id = m.group(0).lower()
    try:
        return asyncio.run(_run(args))
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
