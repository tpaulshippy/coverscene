"""Syft filter-file parsing/serialization (see SPEC.md in this directory).

The canonical format is the Clean Movie Night native JSON filter
(``"format": "cleanstream-filter"``, version 1) as a superset: same
``segments``/``offsets``/``anchors`` shapes Clean Movie Night imports,
plus Syft ``identifiers`` (per-service playback asset UUIDs), per-segment
scanner ``tags`` (scanner category names preserved verbatim, unlike the
CMN-collapsed ``category``), and
``title``/``year``/``season``/``episode`` metadata that CMN preserves
untouched on import. Converters cover the two interchange syntaxes of
the surrounding ecosystem:

- ``.skp``  VideoSkip Exchange skip files (CMN's built-in tags are
  derived from these; CMN imports them by filename/title).
- ``.mcf``  MovieContentFilter (WebVTT) files for other tools
  (Kodi addon, CleanStream, ...).

Pure stdlib. The extension carries a JS mirror of the parsers
(``filtering/filter-extension/filterfile.js``); both are tested against the
same examples in ``examples/``.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

CATEGORIES = ["sex", "violence", "language", "substance", "intense", "other"]
ACTIONS = ["skip", "mute", "blank", "blur", "fast"]

# Scanner/VLM category names kept verbatim in segment "tags" (canonical
# order; mirrors rules.KNOWN_CATEGORIES). Unlike "category"
# (CMN-collapsed), tags preserve the scanner taxonomy: nudity and
# sexual_activity both map to CMN "sex" but stay distinct tags, so a
# future player preference can act on them.
SCANNER_TAGS = [
    "nudity", "sexual_activity", "kissing", "immodesty", "violence",
    "gore", "substance_use", "medical_body_process", "vulgar_gesture",
    "frightening_disturbing",
]

# Scanner (rules.py VLM tier) category names -> CMN categories.
SCANNER_CATEGORY_MAP = {
    "nudity": "sex",
    "sexual_activity": "sex",
    "kissing": "sex",
    "immodesty": "sex",
    "sex": "sex",
    "violence": "violence",
    "gore": "violence",
    "substance_use": "substance",
    "medical_body_process": "other",
    "vulgar_gesture": "other",
    "frightening_disturbing": "intense",
    "language": "language",
    "profanity": "language",
    "substance": "substance",
    "drugs": "substance",
    "intense": "intense",
    "other": "other",
}

_SKP_CATEGORY_WORD = {
    "sex": "sex",
    "violence": "violence",
    "language": "profanity",
    "substance": "substance",
    "intense": "intense",
    "other": "other",
}
_SKP_ACTION_WORD = {
    "skip": "",
    "mute": " audio",
    "blank": " video",
    "blur": " blur",
    "fast": " fast",
}
_MCF_LEVEL_WORD = {1: "low", 2: "medium", 3: "high"}
_MCF_LEVEL_FROM_WORD = {v: k for k, v in _MCF_LEVEL_WORD.items()}
# Service NOTE lines in .mcf headers carry identifiers (the serializer
# emits "NOTE <SERVICE> <uuid>"); a NOTE line counts as an identifier
# when its service is known or its value is a playback UUID.
_MCF_IDENTIFIER_SERVICES = {"peacock", "disneyplus", "hulu"}
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

ARROW_RE = re.compile(
    r"^\s*((?:\d+:)?\d{1,2}:\d{2}(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"\s*-+>\s*((?:\d+:)?\d{1,2}:\d{2}(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
)


def parse_clock(s):
    """'01:02:03.456', '02:03,4', '3.5' -> seconds (float)."""
    s = str(s).strip().replace(",", ".")
    parts = s.split(":")
    vals = [float(p) for p in parts]
    total = 0.0
    for v in vals:
        total = total * 60 + v
    return total


def format_clock(seconds):
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds - h * 3600 - m * 60
    return f"{h}:{m:02d}:{s:05.2f}"


def categorize(label):
    """Free-text label -> CMN category (mirrors the documented rules)."""
    l = str(label or "").lower()
    if re.search(r"sex|nud|kiss|sensual|nake", l):
        return "sex"
    if re.search(r"vio|gor|blood|kill|murder|fight", l):
        return "violence"
    if re.search(r"pro|cur|hat|swear|lang|slur|blasph", l):
        return "language"
    if re.search(r"alc|dru|smo|booze", l):
        return "substance"
    if re.search(r"fri|sca|int|horror|jump", l):
        return "intense"
    if re.search(r"oth|bor", l):
        return "other"
    return None


def _category_from_label(core):
    """Category for a label whose first token is the category word: exact
    scanner-map hit wins (underscore names like substance_use), then the
    free-text categorize over the whole label / the token. Covers the
    bare CMN word "substance", which categorize() alone cannot map."""
    parts = str(core or "").strip().split()
    first = parts[0].lower() if parts else ""
    return SCANNER_CATEGORY_MAP.get(first) or categorize(core) or categorize(first)


def _action_from_label(label):
    l = str(label or "").lower()
    if re.search(r"aud|sou|spe|wor|mut", l):
        return "mute"
    if re.search(r"vid|ima|img|bla", l):
        return "blank"
    if re.search(r"blu", l):
        return "blur"
    if re.search(r"fas", l):
        return "fast"
    return "skip"


def _valid_tags(raw):
    """String-only tags list from ``raw``, or None when raw is not a list.

    Used by normalize_filter: a list keeps only its string entries
    (invalid entries dropped, list preserved even if it empties); any
    non-list value drops the field entirely.
    """
    if not isinstance(raw, list):
        return None
    return [t for t in raw if isinstance(t, str)]


def _valid_pad(raw):
    """Optional per-segment playback pad (seconds) from ``raw``, or None.

    Valid only when a real number (not bool), finite, 0 <= pad <= 5;
    returned rounded to 3 decimals (ms). Used by normalize_filter (an
    invalid/absent pad drops the field entirely) and intervals_by_asset
    (``pad`` included only when present/valid). Mirrors the JS
    validPad in filtering/filter-extension/filterfile.js.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    pad = float(raw)
    if not math.isfinite(pad) or pad < 0 or pad > 5:
        return None
    rounded = round(pad, 3)
    return 0.0 if rounded == 0 else rounded


def _tags_suffix(tags):
    """`` (tags: a,b)`` for a non-empty string tags list, else "".

    Tags containing ``,`` or parens cannot survive the suffix
    delimiters and are omitted; whitespace-bearing tags round-trip
    whole (extraction keeps them)."""
    valid = [t for t in (tags or [])
             if isinstance(t, str) and t and not re.search(r"[(),]", t)]
    return f" (tags: {','.join(valid)})" if valid else ""


def _extract_tags_from_note(note):
    """Inverse of _tags_suffix for the lossy .skp/.mcf interchanges.

    Pull a trailing ``tags: a,b`` suffix out of a parsed note back
    into a tags list, so per-word language controls survive an
    export/import round-trip. Only the GENERATED forms count: a
    parenthesized ``(tags: a,b)`` at the end of the note (preceded by
    start/whitespace), or a bare ``tags: a,b`` as the whole note —
    ordinary note text ending in ``tags: x`` (or a word like
    ``notags: x``) is left untouched. Tokens keep internal whitespace.
    Returns (cleaned_note, tags). Mirrors extractTagsFromNote in
    filterfile.js.
    """
    text = note or ""
    m = re.search(r"(?:^|\s)\(tags:\s*([^()]*?)\)\s*$|^\s*tags:\s*([^()]*?)\s*$",
                  text)
    if not m:
        return text, []
    captured = m.group(1) if m.group(1) is not None else m.group(2)
    tags = [t.strip() for t in captured.split(",")]
    tags = [t for t in tags if t]
    if not tags:
        return text, []
    return text[:m.start()].strip(), tags


def _clamp_level(level, default=2):
    try:
        level = int(level)
    except (TypeError, ValueError):
        return default
    return min(3, max(1, level))


def normalize_filter(obj, default_action="blank"):
    """Validate/normalize a filter dict into canonical cleanstream-filter shape."""
    if not isinstance(obj, dict) or not isinstance(obj.get("segments"), list):
        raise ValueError('Not a filter file (no "segments" array).')
    segments = []
    for s in obj["segments"]:
        if not isinstance(s, dict):
            continue
        try:
            start, end = float(s.get("start")), float(s.get("end"))
        except (TypeError, ValueError):
            continue
        if not (start == start and end == end) or end <= start or start < 0:
            continue
        cat = s.get("category")
        if cat in SCANNER_CATEGORY_MAP:
            cat = SCANNER_CATEGORY_MAP[cat]
        elif cat not in CATEGORIES:
            cat = categorize(cat) or "other"
        action = s.get("action") if s.get("action") in ACTIONS else default_action
        seg = {
            "start": round(start, 3),
            "end": round(end, 3),
            "category": cat,
            "level": _clamp_level(s.get("level")),
            "action": action,
            "note": str(s.get("note") or ""),
            "source": str(s.get("source") or "syft"),
        }
        tags = _valid_tags(s.get("tags"))
        if tags is not None:
            seg["tags"] = tags
        pad = _valid_pad(s.get("pad"))
        if pad is not None:
            seg["pad"] = pad
        segments.append(seg)
    segments.sort(key=lambda s: s["start"])
    out = {
        "format": "cleanstream-filter",
        "version": 1,
        "title": str(obj.get("title") or ""),
        "segments": segments,
        "offsets": dict(obj.get("offsets") or {}),
        "anchors": list(obj.get("anchors") or []),
    }
    for key in ("year", "season", "episode"):
        if obj.get(key) is not None:
            out[key] = obj[key]
    if isinstance(obj.get("identifiers"), dict) and obj["identifiers"]:
        out["identifiers"] = {str(k): str(v) for k, v in obj["identifiers"].items()}
    return out


def intervals_by_asset(flt):
    """{playback asset UUID: [{start,end[,action][,category][,tags][,pad]}, ...]}.

    From identifiers. A segment's ``action`` is included only when it is
    in ACTIONS (segments straight from normalize_filter always carry a
    valid action, so panel-saved filters carry it into playback storage);
    its ``category`` is included only when mappable (scanner category
    names collapse through SCANNER_CATEGORY_MAP, CMN categories pass
    through; unmappable/missing categories are omitted so the playback
    settings panel can fall back to tags); its ``tags`` are included
    only when non-empty (guest storage carries them for a future player
    preference); its ``pad`` is included only when present/valid on the
    (normalized) segment (0 is valid and preserved).
    Actionless/categoryless/untagged/padless segments keep the legacy
    {start, end} shape exactly. Mirrors the JS intervalsByAsset in
    filtering/filter-extension/filterfile.js.
    """
    out = {}
    for _service, asset_id in (flt.get("identifiers") or {}).items():
        items = []
        for s in flt.get("segments", []):
            item = {"start": s["start"], "end": s["end"]}
            if s.get("action") in ACTIONS:
                item["action"] = s["action"]
            raw_category = s.get("category")
            cat = SCANNER_CATEGORY_MAP.get(raw_category) \
                if isinstance(raw_category, str) else None
            if not cat and raw_category in CATEGORIES:
                cat = raw_category
            if cat:
                item["category"] = cat
            tags = _valid_tags(s.get("tags")) or []
            if tags:
                item["tags"] = list(tags)
            pad = _valid_pad(s.get("pad"))
            if pad is not None:
                item["pad"] = pad
            items.append(item)
        out[asset_id] = items
    return out


def asset_to_filter(asset, service=None, title="", year=None, season=None, episode=None):
    """Scanner asset.json ({asset_id, intervals[]}) -> canonical filter dict."""
    intervals = asset.get("intervals") or []
    segments = []
    for iv in intervals:
        cat = SCANNER_CATEGORY_MAP.get(iv.get("category"), "sex")
        seg = dict(iv)
        seg["category"] = cat
        # Tags keep scanner names verbatim (no CMN collapse): interval
        # tags when present, else a single tag from the scanner category
        # via the identity mapping, else [] for untagged legacy intervals
        # (unknown -- do not invent).
        if "tags" in iv:
            seg["tags"] = _valid_tags(iv.get("tags")) or []
        elif iv.get("category") in SCANNER_TAGS:
            seg["tags"] = [iv["category"]]
        else:
            seg["tags"] = []
        seg.setdefault("action", "blank")
        seg.setdefault("source", "syft-scanner")
        if iv.get("category"):
            seg["note"] = str(iv["category"])
        segments.append(seg)
    flt = {
        "title": title,
        "segments": segments,
        "identifiers": {},
    }
    if asset.get("asset_id") and service:
        flt["identifiers"][service] = asset["asset_id"]
    for key, val in (("year", year), ("season", season), ("episode", episode)):
        if val is not None:
            flt[key] = val
    return normalize_filter(flt)


# --------------------------------------------------------------- .skp (VideoSkip)
# Format: [screenshot clock '\n' caption '\n\n'] then per segment
#   H:MM:SS.cc --> H:MM:SS.cc '\n' "<category>[ action] <level> [(note)]" '\n\n'
# then a JSON offsets line {"netflix":0,...} and an optional screenshot data URI.

def parse_skp(text, filename=""):
    raw = str(text).replace("\r\n", "\n").replace("\r", "\n")
    no_img = raw.split("data:image/")[0]
    brace = no_img.find("{")
    body = no_img[:brace] if brace >= 0 else no_img
    offsets = {}
    if brace >= 0:
        part = no_img[brace:].strip()
        end = part.rfind("}")
        try:
            offsets = json.loads(part[: end + 1])
        except (ValueError, json.JSONDecodeError):
            offsets = {}
    anchors = []
    first = body.strip().split("\n")
    if first and re.match(r"^\s*[\d:.]+\s*$", first[0]) and not ARROW_RE.match(first[0]):
        anchors.append({
            "t": parse_clock(first[0]),
            "text": (first[1].strip() if len(first) > 1 else ""),
            "kind": "screenshot",
        })
    segments = []
    lines = body.split("\n")
    i = 0
    while i < len(lines):
        m = ARROW_RE.match(lines[i])
        if not m:
            i += 1
            continue
        label_lines = []
        j = i + 1
        while j < len(lines) and lines[j].strip() != "" and not ARROW_RE.match(lines[j]):
            label_lines.append(lines[j])
            j += 1
        label = " ".join(label_lines).strip()
        i = j
        if not label or "//" in label:
            continue
        core = re.sub(r"\(.*?\)", "", label)
        core = re.sub(r"\[.*?\]", "", core)
        cat = _category_from_label(core)
        if not cat:
            continue
        lvl = re.search(r"\d", core)
        note_m = re.search(r"\((.*)\)", label)
        clean_note, note_tags = _extract_tags_from_note(
            note_m.group(1).strip() if note_m else "")
        seg = {
            "start": parse_clock(m.group(1)),
            "end": parse_clock(m.group(2)),
            "category": cat,
            "level": _clamp_level(lvl.group(0)) if lvl else 2,
            "action": _action_from_label(core),
            "note": clean_note,
            "source": "videoskip",
        }
        if note_tags:
            seg["tags"] = note_tags
        segments.append(seg)
    title = re.sub(r"\.skp$", "", filename or "", flags=re.I)
    title = re.sub(r" \[[^\]]*\]", "", title).replace("_", " ").strip()
    return normalize_filter({
        "title": title,
        "segments": segments,
        "offsets": offsets if isinstance(offsets, dict) else {},
        "anchors": anchors,
    })


def serialize_skp(flt):
    out = ""
    for a in flt.get("anchors") or []:
        if a.get("kind") == "screenshot":
            out += format_clock(a.get("t", 0)) + "\n" + str(a.get("text") or "") + "\n\n"
            break
    for s in flt.get("segments", []):
        if s.get("source") == "auto-profanity":
            continue
        note = re.sub(r"[()]", "", str(s.get("note") or ""))
        # Lossy interchange: tags ride along in the note text (the
        # .json form is lossless; .skp has no tags field). ``pad`` likewise
        # has no .skp field and does not survive this format.
        suffix = _tags_suffix(s.get("tags"))
        if suffix:
            # With no base note, the outer "(...)" wrap below supplies the
            # parens, so use the bare "tags: a,b" text (no doubling).
            note = (note + suffix) if note else suffix.strip()[1:-1]
        out += (
            format_clock(s["start"]) + " --> " + format_clock(s["end"]) + "\n"
            + _SKP_CATEGORY_WORD.get(s.get("category"), "other")
            + _SKP_ACTION_WORD.get(s.get("action"), "")
            + " " + str(s.get("level") or 2)
            + (f" ({note})" if note else "")
            + "\n\n"
        )
    out += json.dumps(flt.get("offsets") or {}) + "\n"
    return out


# --------------------------------------------------------------- .mcf (MovieContentFilter)
# WebVTT: header "WEBVTT MovieContentFilter 1.1.0", NOTE block with
# TITLE/YEAR/TYPE lines, cues whose payload is "<category>=<low|medium|high> <note>"
# (also accepts "<category> <level> [(note)]").

def parse_mcf(text):
    lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    meta, segments, identifiers = {}, [], {}
    i = 0
    in_note = False
    while i < len(lines):
        line = lines[i]
        if line.strip().upper().startswith("WEBVTT"):
            i += 1
            continue
        if line.strip() == "NOTE":
            in_note = True
            i += 1
            continue
        m = ARROW_RE.match(line)
        if m:
            body = []
            i += 1
            while i < len(lines) and lines[i].strip() != "":
                body.append(lines[i].strip())
                i += 1
            payload = " ".join(body)
            seg = _parse_mcf_payload(payload, m)
            if seg:
                segments.append(seg)
            in_note = False
            continue
        if in_note and line.strip():
            idm = re.match(r"(?i)^NOTE\s+([A-Za-z][A-Za-z0-9_-]*)\s+(\S+)\s*$",
                           line.strip())
            if idm and (idm.group(1).lower() in _MCF_IDENTIFIER_SERVICES
                        or _UUID_RE.match(idm.group(2))):
                identifiers[idm.group(1).lower()] = idm.group(2)
                i += 1
                continue
            kv = re.match(r"^([A-Za-z]+)\s+(.+)$", line.strip())
            if kv:
                meta[kv.group(1).upper()] = kv.group(2).strip()
        i += 1
    flt = {"title": meta.get("TITLE", ""), "segments": segments}
    if identifiers:
        flt["identifiers"] = identifiers
    if meta.get("YEAR", "").isdigit():
        flt["year"] = int(meta["YEAR"])
    return normalize_filter(flt)


def _parse_mcf_payload(payload, m):
    kv = re.match(r"^([A-Za-z_]+)\s*=\s*([A-Za-z0-9]+)\s*(.*)$", payload)
    if kv:
        cat = (SCANNER_CATEGORY_MAP.get(kv.group(1).lower())
               or categorize(kv.group(1)) or "other")
        level = _MCF_LEVEL_FROM_WORD.get(kv.group(2).lower(), 2)
        note = kv.group(3).strip()
        action = "blank"
    else:
        core = re.sub(r"\(.*?\)", "", payload)
        cat = _category_from_label(core)
        if not cat:
            return None
        lvl = re.search(r"\d", core)
        level = _clamp_level(lvl.group(0)) if lvl else 2
        note_m = re.search(r"\((.*)\)", payload)
        note = note_m.group(1).strip() if note_m else ""
        action = _action_from_label(core)
    clean_note, note_tags = _extract_tags_from_note(note)
    seg = {
        "start": parse_clock(m.group(1)),
        "end": parse_clock(m.group(2)),
        "category": cat,
        "level": level,
        "action": action,
        "note": clean_note,
        "source": "mcf",
    }
    if note_tags:
        seg["tags"] = note_tags
    return seg


def serialize_mcf(flt):
    out = ["WEBVTT MovieContentFilter 1.1.0", "NOTE"]
    if flt.get("title"):
        out.append(f"TITLE {flt['title']}")
    if flt.get("year") is not None:
        out.append(f"YEAR {flt['year']}")
    out.append("TYPE episode" if flt.get("episode") is not None else "TYPE movie")
    for svc, asset_id in sorted((flt.get("identifiers") or {}).items()):
        out.append(f"NOTE {svc.upper()} {asset_id}")
    out.append("")
    for s in flt.get("segments", []):
        out.append(f"{format_clock(s['start'])} --> {format_clock(s['end'])}")
        action = s.get("action") if s.get("action") in ACTIONS else "blank"
        if action == "blank":
            line = f"{s.get('category', 'other')}={_MCF_LEVEL_WORD.get(s.get('level') or 2, 'medium')}"
            if s.get("note"):
                line += f" {re.sub(r'[()]', '', str(s['note']))}"
            # Lossy interchange, as in .skp: tags appended to the note text;
            # ``pad`` has no .mcf field and does not survive either.
            line += _tags_suffix(s.get("tags"))
        else:
            # Non-blank actions ride the action-bearing cue form the parser
            # also accepts ("<category-word>[ action] <level> [(note)]",
            # e.g. "profanity audio 3"): the category=level form would
            # force every cue back to blank on import. Tags ride the
            # note parens, as in .skp; ``pad`` does not survive .mcf.
            note_text = re.sub(r"[()]", "", str(s.get("note") or ""))
            suffix = _tags_suffix(s.get("tags"))
            if suffix:
                note_text = (note_text + suffix) if note_text else suffix.strip()[1:-1]
            act_word = _SKP_ACTION_WORD.get(action, "").strip()
            line = (
                _SKP_CATEGORY_WORD.get(s.get("category"), "other")
                + (f" {act_word}" if act_word else "")
                + f" {s.get('level') or 2}"
                + (f" ({note_text})" if note_text else "")
            )
        out.append(line)
        out.append("")
    return "\n".join(out)


# --------------------------------------------------------------- sniffing

def parse_filter_text(text, filename=""):
    """Parse any supported filter file (JSON / .skp / .mcf) by content+name."""
    trimmed = str(text).strip()
    head = trimmed[:2000]
    if re.match(r"(?i)webvtt\s+moviecontentfilter", head) or filename.lower().endswith(".mcf"):
        return parse_mcf(text)
    if filename.lower().endswith(".skp") or ARROW_RE.search("\n".join(trimmed.split("\n")[:4])):
        return parse_skp(text, filename)
    return normalize_filter(json.loads(trimmed))


def serialize_filter(flt, fmt):
    if fmt == "json":
        return json.dumps(normalize_filter(flt), indent=2) + "\n"
    if fmt == "skp":
        return serialize_skp(normalize_filter(flt))
    if fmt == "mcf":
        return serialize_mcf(normalize_filter(flt))
    raise ValueError(f"unknown format: {fmt}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Convert filter files between JSON, .skp and .mcf.")
    ap.add_argument("infile")
    ap.add_argument("--to", choices=["json", "skp", "mcf"], required=True)
    ap.add_argument("--out", default=None)
    ap.add_argument("--service", default=None, help="playback service for --asset (peacock|disneyplus|hulu)")
    ap.add_argument("--asset", default=None, help="playback asset UUID to stamp as identifier")
    ap.add_argument("--title", default=None)
    ap.add_argument("--year", type=int, default=None)
    args = ap.parse_args(argv)
    text = Path(args.infile).read_text(encoding="utf-8")
    flt = parse_filter_text(text, args.infile)
    if args.title:
        flt["title"] = args.title
    if args.year is not None:
        flt["year"] = args.year
    if args.asset:
        flt.setdefault("identifiers", {})[args.service or "peacock"] = args.asset
    out = serialize_filter(flt, args.to)
    if args.out:
        Path(args.out).write_text(out, encoding="utf-8")
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
