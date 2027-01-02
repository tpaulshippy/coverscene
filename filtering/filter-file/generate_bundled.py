"""Generate bundled outputs from the canonical filters in filters/.

Canonical source of truth: filtering/filter-file/filters/*.json
(one committed .json per asset). This script derives, deterministically:

  * filtering/filter-extension/intervals.js   (bundled seed/fallback intervals)
  * filtering/broadcast/library.json          (promotion registry seed)
  * filtering/filter-file/examples/<stem>.{json,skp,mcf}  (fixtures/exports)

Run: python3 filtering/filter-file/generate_bundled.py

Do not hand-edit the generated outputs: edit the canonical .json and
rerun this script. Library URL synthesis below mirrors
filtering/windows-vm/update_intervals.py:library_entry -- keep them in sync.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from filterfile import intervals_by_asset, parse_filter_text, serialize_filter  # noqa: E402

HERE = Path(__file__).resolve().parent
FILTERS_DIR = HERE / "filters"
EXAMPLES_DIR = HERE / "examples"
INTERVALS_JS = HERE.parent / "filter-extension" / "intervals.js"
LIBRARY_JSON = HERE.parent / "broadcast" / "library.json"

# Provenance comments carried into the generated intervals.js, keyed by
# asset_id. {"pre": [lines...], "before_segment": {index: [lines...]}}
# Lines are the comment text after "// " (pre comments are written at
# asset indent, before_segment comments at segment indent).
ASSET_COMMENTS = {
    "602fd345-3ad6-33fd-a70d-a0e059b8d38a": {  # Oppenheimer (2023), canonical: filters/oppenheimer-2023.json
        "pre": [
            "Oppenheimer (2023) (BluRay) (asset id from the Peacock URL).",
            "Supplied as sequential parts; even-numbered parts are the nudity",
            "segments to black out. Cumulative content-time derived from part",
            "lengths (no padding here; content.js adds +/-1.0s PAD):",
            "  Part 1 00:23:12 (1392s)             -> [0, 1392]",
            "  Part 2 00:01:27 (87s, nudity)       -> [1392, 1479]   00:23:12-00:24:39",
            "  Part 3 00:50:01 (3001s)             -> [1479, 4480]",
            "  Part 4 00:00:27 (27s, nudity)       -> [4480, 4507]   01:14:40-01:15:07",
            "  Part 5 00:00:29 (29s)               -> [4507, 4536]",
            "  Part 6 00:00:54 (54s, nudity)       -> [4536, 4590]   01:15:36-01:16:30",
            "  Part 7 01:43:46 (6226s)             -> [4590, 10816]  total 03:00:16",
            "Correction 2026-12-29 (measured live on the Peacock asset):",
            "exposure shot at asset t 1673-1677 (NudeNet FEMALE_BREAST_EXPOSED",
            "0.66-0.69 + VLM nudity=2 on steps 1673-1676, clean at 1671/1677;",
            "one weak buttocks suspect at asset 1602 was VLM-rejected).",
            "Peacock presentation (content) clock = asset t - 194.8s (asset",
            "dur 11018.8 vs presentation dur 10824; measured offset ~195 at",
            "asset 1550, ~192 at asset 4519), so exposure is content-time",
            "~[1478, 1482] -- at/just past this clip's BluRay end (1479).",
            "Part 2 end extended 1479 -> 1492 to cover the measured exposure",
            "plus offset uncertainty (~+/-4s; content.js adds +/-1.0s PAD).",
            "Mapper verified live 2026-12-29: extension seeds presentation",
            "offset from the Peacock slider (aria-valuemax 10824) and blackout",
            "fired at asset ~1587 (content 1392) through the exposure shot.",
            "Start unchanged: scene dialogue begins content ~1392 (asset",
            "~1587), no other exposure inside the clip.",
        ],
        "before_segment": {
            1: [
                "Parts 4/6 correction 2026-12-29 (measured live, asset clock =",
                "content + 194.8s): Part 4 exposure at asset ~4701-4709 (VLM",
                "nudity=2; content ~4506-4514) overruns clip end 4507 -> end",
                "extended to 4518. Part 6 exposure at asset ~4739 and ~4761-4767",
                "(content ~4545 and ~4566-4572) is inside the clip; tail samples",
                "to asset ~4791 are VLM-clean (nudity 0-1) -> end extended",
                "4590 -> 4598 for lag/offset margin. Presented-frame lag in the",
                "guest shifts captures by up to ~8s between passes; margins",
                "above cover the union of both passes' hits.",
            ],
        },
    },
    "97e1a3fe-f313-44c7-978c-23537db1bab9": {  # 24 S1E1, canonical: filters/24-s1e1.json
        "pre": [
            "24 S1E1 (Disney+, promoted 2026-12-30 with manual edits: first two",
            "scanner cuts dropped, kissing cut extended to 28:00). Source:",
            "filtering/filter-file/filters/24-s1e1.json. Content-time",
            "seconds. These were promoted into the guest VM's extension storage",
            "only; the bundled copy here carries them to host-browser installs.",
        ],
        "before_segment": {},
    },
    "e0dc0fb1-cdd5-460b-8ad5-6d93fea16d19": {  # 24 S1E2, canonical: filters/24-s1e2.json
        "pre": [
            "24 S1E2 (Disney+, canonical filtering/filter-file/filters/24-s1e2.json,",
            "2026-12-30): three nudity segments (category sex, level 2, action blank,",
            "source syft-manual) exactly as supplied; content-time seconds,",
            "content.js adds +/-1.0s PAD.",
        ],
        "before_segment": {},
    },
    "d4875a4b-b073-409d-a490-7b5afa0ad467": {  # 24 S1E3, canonical: filters/24-s1e3.json
        "pre": [
            "24 S1E3 (Disney+, canonical filtering/filter-file/filters/24-s1e3.json,",
            "2026-12-30): one kissing segment (category sex, level 2, action blank,",
            "source syft-manual) exactly as supplied; content-time seconds,",
            "content.js adds +/-1.0s PAD.",
        ],
        "before_segment": {},
    },
    "efc8250c-aeed-4ab7-a492-07064c826bc1": {  # Die Hard, canonical: filters/die-hard-1988.json
        "pre": [
            "Die Hard (1988) (Disney+, caption-harvested language segments",
            "via scanner caption_pull.py: two seek-sweep WebVTT passes + DOM",
            "gap-fill, incl. a targeted rate-1 pass over the 5 remaining",
            ">=60s holes; 1,955 cues, 123 profanity mute segments tagged",
            "profanity:<word>, pad 0.5). The 3 sex skip segments are the",
            "original VideoSkip .skp timings, kept as-is. Source:",
            "filtering/filter-file/filters/die-hard-1988.json.",
            "WARNING (2027-01-01): caption evidence puts the VideoSkip",
            "file's clock ~202s behind Disney+ presentation time -- its",
            "one profanity segment [7089.73, 7096.41] sits on clean rescue",
            "dialogue here, while the line itself lands at 7293.6s -- so",
            "the sex timings may be similarly offset. Unverified; kept",
            "as-is per owner decision pending a visual spot-check.",
            "Content-time seconds = Disney+ presentation timeline",
            "(slider pres_max 7928); the 123 language segments carry",
            "pad: 0.5, the 3 sex skips use content.js's default +/-1.0s PAD.",
        ],
        "before_segment": {},
    },
    "f7f12d79-cfbe-4eb4-b275-091fd34b6dde": {  # Hamilton, canonical: filters/hamilton-2020.json
        "pre": [
            "Hamilton (2020) (Disney+, caption-harvested language segments",
            "via scanner caption_pull.py: seek-sweep WebVTT capture + DOM",
            "gap-fill; 3,088 cues, 42 profanity mute segments tagged",
            "profanity:<word>, pad 0.35). Source:",
            "filtering/filter-file/filters/hamilton-2020.json.",
            "Content-time seconds = Disney+ presentation timeline",
            "(slider pres_max 9616, intermission included).",
        ],
        "before_segment": {},
    },
    "8fd34a3f-be00-3c6e-b23b-a8b50681177b": {  # Alien, canonical: filters/alien-1979.json
        "pre": [
            "Alien (1979) (Peacock, VideoSkip Exchange skip 511 by",
            "egm-for-16+ converted via filterfile.py parse_skp: 2 nudity",
            "segments (level 3); source action skip changed to blank per",
            "repo nudity convention (picture blacked out, audio keeps",
            "playing) -- flip to skip in creator mode if preferred.",
            "Tags: nudity. Peacock asset id from its watch URL",
            "(runtime 1h56m). WARNING: source file was synced with None",
            "(no service clock measured) -- timings are UNVERIFIED",
            "against the Peacock clock; spot-check around 1:45:37",
            "before relying on them. Content-time seconds;",
            "content.js adds +/-1.0s PAD.",
        ],
        "before_segment": {},
    },
}

HEADER = [
    "// BloodClone bundled intervals -- GENERATED by",
    "// filtering/filter-file/generate_bundled.py from the canonical files in",
    "// filtering/filter-file/filters/*.json. Do not hand-edit this file:",
    "// edit the canonical .json and rerun",
    "//   python3 filtering/filter-file/generate_bundled.py",
    "// (see ../filter-file/SPEC.md and README.md).",
    "//",
    "// Intervals are content-time seconds (the movie's own timeline, i.e.",
    "// video.currentTime on the main feature -- not wall-clock, not ad-pod time),",
    "// as { start, end } objects (plus \"action\" when the canonical segment",
    "// has a valid one, \"category\" when it has a mappable one, \"tags\" when",
    "// it has them, and \"pad\" when it has a valid one). Pads (+/- PAD",
    "// seconds) are applied in content.js, not",
    "// here: an interval {start: 100, end: 110} blacks out roughly [99, 111]",
    "// at the current PAD=1.0. A per-segment \"pad\" when present overrides",
    "// the global +/-1s PAD for that segment.",
    "//",
    "// Storage overrides win: at runtime content.js merges these bundled values",
    "// with chrome.storage.local `intervalsByAsset` (same shape) and, per asset,",
    "// a stored array (even empty) replaces the bundled array for that asset.",
    "//",
    "// Format / example:",
    "//   \"602fd345-3ad6-33fd-a70d-a0e059b8d38a\": [",
    "//     { \"start\": 123.4, \"end\": 128.0 },",
    "//     { \"start\": 3600.0, \"end\": 3605.5 }",
    "//   ]",
    "",
]


def _num(value):
    return repr(float(value))


def _segment_js(item):
    parts = f'"start": {_num(item["start"])}, "end": {_num(item["end"])}'
    if "action" in item:
        parts += f', "action": {json.dumps(item["action"])}'
    if "category" in item:
        parts += f', "category": {json.dumps(item["category"])}'
    if item.get("tags"):
        parts += f', "tags": {json.dumps(item["tags"])}'
    if "pad" in item:
        parts += f', "pad": {_num(item["pad"])}'
    return "{ " + parts + " }"


def _library_url(service, asset_id):
    # Keep in sync with windows-vm/update_intervals.py:library_entry.
    if service == "peacock":
        return f"https://www.peacocktv.com/watch/playback/vod/_/{asset_id}"
    if service == "disneyplus":
        return f"https://www.disneyplus.com/play/{asset_id}"
    return None


def _validate_canonical_segments(path, raw):
    """Abort if normalization would drop any canonical segment.

    normalize_filter silently skips segments that are not objects or
    have missing/non-numeric/non-finite times, end <= start, or a
    negative start; in the canonical source of truth that must fail the
    build (with filename + segment index) instead of shipping a filter
    with silently missing coverage.
    """
    segments = raw.get("segments") if isinstance(raw, dict) else None
    if not isinstance(segments, list):
        raise SystemExit(f"error: {path.name}: no segments array")
    for idx, seg in enumerate(segments):
        where = f"{path.name}: segment {idx}"
        if not isinstance(seg, dict):
            raise SystemExit(f"error: {where}: not an object")
        try:
            start_raw, end_raw = seg.get("start"), seg.get("end")
            if isinstance(start_raw, bool) or isinstance(end_raw, bool):
                raise TypeError("boolean start/end")
            start, end = float(start_raw), float(end_raw)
        except (TypeError, ValueError):
            raise SystemExit(
                f"error: {where}: invalid start/end "
                f"({seg.get('start')!r}..{seg.get('end')!r})")
        if not (math.isfinite(start) and math.isfinite(end)):
            raise SystemExit(f"error: {where}: non-finite start/end")
        if start < 0 or end <= start:
            raise SystemExit(
                f"error: {where}: invalid range {start}..{end} "
                f"(need 0 <= start < end)")


def _load_canonical():
    """[(stem, filter_dict, service, asset_id), ...] sorted by filename."""
    files = sorted(FILTERS_DIR.glob("*.json"), key=lambda p: p.name)
    if not files:
        raise SystemExit(f"error: no canonical filters in {FILTERS_DIR}")
    loaded = []
    seen = {}
    for path in files:
        text = path.read_text(encoding="utf-8")
        try:
            raw = json.loads(text)
        except ValueError as exc:
            raise SystemExit(f"error: {path.name}: invalid JSON: {exc}")
        _validate_canonical_segments(path, raw)
        flt = parse_filter_text(text, path.name)
        if len(flt.get("segments") or []) != len(raw.get("segments") or []):
            raise SystemExit(
                f"error: {path.name}: normalization dropped segment(s) "
                f"({len(raw.get('segments') or [])} raw -> "
                f"{len(flt.get('segments') or [])} kept)")
        identifiers = flt.get("identifiers") or {}
        if len(identifiers) != 1:
            raise SystemExit(
                f"error: {path.name}: expected exactly one identifier, "
                f"got {len(identifiers)} ({sorted(identifiers)})")
        service, asset_id = next(iter(identifiers.items()))
        if asset_id in seen:
            raise SystemExit(
                f"error: duplicate asset {asset_id} in {path.name} "
                f"(already in {seen[asset_id]})")
        if not flt.get("segments"):
            raise SystemExit(f"error: {path.name}: no segments")
        seen[asset_id] = path.name
        stem = path.name[: -len(".json")]
        loaded.append((stem, flt, service, asset_id))
    unknown = sorted(set(ASSET_COMMENTS) - set(seen))
    if unknown:
        raise SystemExit(
            "error: ASSET_COMMENTS asset_id(s) not in canonical filters/: "
            + ", ".join(unknown))
    return loaded


def _check_orphans(canonical_ids):
    """Abort (writing nothing) if library.json carries non-canonical assets.

    Such entries are runtime promotion upserts; regenerating would clobber
    them, so refuse until they are promoted into filters/ first.
    """
    if not LIBRARY_JSON.exists():
        return
    data = json.loads(LIBRARY_JSON.read_text(encoding="utf-8"))
    orphans = sorted({e.get("asset_id") for e in data.get("entries", [])}
                     - canonical_ids)
    if orphans:
        raise SystemExit(
            "error: broadcast/library.json has asset_id(s) not in canonical "
            "filters/; refusing to overwrite (runtime upserts would be lost): "
            + ", ".join(str(o) for o in orphans)
            + " -- promote them into filters/ first.")


def _render_intervals_js(loaded):
    lines = list(HEADER)
    lines.append("globalThis.BLOODCLONE_INTERVALS = {")
    for _stem, flt, _service, asset_id in loaded:
        comments = ASSET_COMMENTS.get(asset_id, {})
        items = intervals_by_asset(flt)[asset_id]
        before = comments.get("before_segment") or {}
        for idx in before:
            if not 0 <= idx < len(items):
                raise SystemExit(
                    f"error: ASSET_COMMENTS before_segment index {idx} out of "
                    f"range for {asset_id} ({len(items)} segments)")
        for line in comments.get("pre") or []:
            lines.append(f"  // {line}")
        lines.append(f'  "{asset_id}": [')
        for i, item in enumerate(items):
            for line in before.get(i) or []:
                lines.append(f"    // {line}")
            comma = "," if i < len(items) - 1 else ""
            lines.append(f"    {_segment_js(item)}{comma}")
        lines.append("  ],")
    lines.append("};")
    return "\n".join(lines) + "\n"


def _render_library_json(loaded):
    entries = []
    for _stem, flt, service, asset_id in loaded:
        entries.append({
            "service": service,
            "asset_id": asset_id,
            "title": str(flt.get("title") or ""),
            "season": flt.get("season"),
            "episode": flt.get("episode"),
            "year": flt.get("year"),
            "cuts": len(flt.get("segments") or []),
            "url": _library_url(service, asset_id),
        })
    return json.dumps({"schema": 1, "entries": entries}, indent=2) + "\n"


def _write_examples(loaded):
    EXAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    canonical_stems = {stem for stem, _flt, _svc, _aid in loaded}
    deleted = []
    for path in sorted(EXAMPLES_DIR.iterdir()):
        if not path.is_file():
            continue
        stem = None
        for suffix in (".json", ".skp", ".mcf"):
            if path.name.endswith(suffix):
                stem = path.name[: -len(suffix)]
                break
        if stem is not None and stem not in canonical_stems:
            path.unlink()
            deleted.append(path.name)
    for stem, flt, _svc, _aid in loaded:
        (EXAMPLES_DIR / f"{stem}.json").write_text(
            serialize_filter(flt, "json"), encoding="utf-8")
        (EXAMPLES_DIR / f"{stem}.skp").write_text(
            serialize_filter(flt, "skp"), encoding="utf-8")
        (EXAMPLES_DIR / f"{stem}.mcf").write_text(
            serialize_filter(flt, "mcf"), encoding="utf-8")
    return deleted


def main():
    loaded = _load_canonical()
    _check_orphans({asset_id for _s, _f, _svc, asset_id in loaded})
    # Render everything before writing anything.
    intervals_text = _render_intervals_js(loaded)
    library_text = _render_library_json(loaded)
    INTERVALS_JS.write_text(intervals_text, encoding="utf-8")
    LIBRARY_JSON.write_text(library_text, encoding="utf-8")
    deleted = _write_examples(loaded)
    total = sum(len(flt["segments"]) for _s, flt, _svc, _aid in loaded)
    print(f"canonical: {len(loaded)} filter(s), {total} segment(s) "
          f"from {FILTERS_DIR}/*.json")
    for stem, flt, service, asset_id in loaded:
        print(f"  {stem}: {service} {asset_id} "
              f"({len(flt['segments'])} segments)")
    print(f"wrote {INTERVALS_JS.relative_to(HERE.parent.parent)}")
    print(f"wrote {LIBRARY_JSON.relative_to(HERE.parent.parent)}")
    print(f"wrote {len(loaded)} example triple(s) in examples/"
          + (f"; deleted stale: {', '.join(deleted)}" if deleted else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
