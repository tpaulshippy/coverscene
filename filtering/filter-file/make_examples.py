"""Regenerate examples/ from the bundled extension intervals.

Source data mirrors filtering/filter-extension/intervals.js (human-verified
windows as of 2026-12-29). Run: python3 filtering/filter-file/make_examples.py
Writes one .syft.json + .skp + .mcf per title into examples/.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from filterfile import normalize_filter, serialize_filter  # noqa: E402

EXAMPLES = [
    {
        "slug": "oppenheimer-2023",
        "title": "Oppenheimer",
        "year": 2023,
        "identifiers": {"peacock": "602fd345-3ad6-33fd-a70d-a0e059b8d38a"},
        "offsets": {"peacock": 0},
        "segments": [
            {"start": 1392.0, "end": 1492.0, "category": "sex", "level": 3,
             "action": "blank", "note": "nudity, BluRay part 2 extended for measured Peacock offset",
             "source": "syft-manual"},
            {"start": 4480.0, "end": 4518.0, "category": "sex", "level": 3,
             "action": "blank", "note": "nudity, BluRay part 4 extended for measured exposure",
             "source": "syft-manual"},
            {"start": 4536.0, "end": 4598.0, "category": "sex", "level": 3,
             "action": "blank", "note": "nudity, BluRay part 6 extended for lag/offset margin",
             "source": "syft-manual"},
        ],
    },
    {
        "slug": "tell-me-lies-s01e01",
        "title": "Tell Me Lies",
        "year": 2022,
        "season": 1,
        "episode": 1,
        "identifiers": {"disneyplus": "2a2a3219-926d-44cc-9034-cbc35cc8b9fa"},
        "offsets": {"disneyplus": 0},
        "segments": [
            {"start": 469.5, "end": 476.5, "category": "sex", "level": 3,
             "action": "blank", "note": "bedroom shot, exposed nudity, human-verified in presentation coordinates",
             "source": "syft-manual"},
        ],
    },
    {
        "slug": "tell-me-lies-s01e02",
        "title": "Tell Me Lies",
        "year": 2022,
        "season": 1,
        "episode": 2,
        "identifiers": {"disneyplus": "dcf1f258-5d4b-449b-92e2-f7f41f07795d"},
        "offsets": {"disneyplus": 0},
        "segments": [],
    },
    {
        "slug": "tell-me-lies-s01e03",
        "title": "Tell Me Lies",
        "year": 2022,
        "season": 1,
        "episode": 3,
        "identifiers": {"disneyplus": "336aa7ca-7546-4dcc-8cb8-e5ca3e3128b9"},
        "offsets": {"disneyplus": 0},
        "segments": [
            {"start": 2602.165, "end": 2618.257, "category": "sex", "level": 2,
             "action": "blank", "note": "scanner confirmed tier, first-pass rescan",
             "source": "syft-scanner"},
            {"start": 3204.446, "end": 3206.446, "category": "sex", "level": 2,
             "action": "blank", "note": "scanner confirmed tier, first-pass rescan",
             "source": "syft-scanner"},
        ],
    },
]


def main() -> int:
    out_dir = Path(__file__).resolve().parent / "examples"
    out_dir.mkdir(exist_ok=True)
    for ex in EXAMPLES:
        flt = normalize_filter(ex)
        (out_dir / f"{ex['slug']}.syft.json").write_text(
            serialize_filter(flt, "json"), encoding="utf-8")
        (out_dir / f"{ex['slug']}.skp").write_text(
            serialize_filter(flt, "skp"), encoding="utf-8")
        (out_dir / f"{ex['slug']}.mcf").write_text(
            serialize_filter(flt, "mcf"), encoding="utf-8")
        print(f"{ex['slug']}: {len(flt['segments'])} segments")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
