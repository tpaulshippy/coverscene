"""CLI pipeline: frames.jsonl -> rules output JSON (+ optional JS fragment).

Usage::

    python3 run_pipeline.py frames.jsonl --asset <uuid> --out asset.json \
        [--js-fragment out.js]

The JS fragment is a single ``"<uuid>": [{...}]`` entry suitable for
pasting into the ``BLOODCLONE_INTERVALS`` object in
``poc/extension/intervals.js``. This script only *emits* the fragment; it
never edits ``intervals.js``. Intervals in both outputs are unpadded --
the extension applies PAD at runtime.

Invalid JSONL lines are counted, reported to stderr, and skipped.
Missing/blank ``--asset`` is an error exit (argparse uses exit code 2).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Union

try:  # package import (python3 -m poc.pipeline.run_pipeline)
    from .rules import RulesConfig, build_intervals, load_jsonl, write_json
except ImportError:  # script import (python3 poc/pipeline/run_pipeline.py)
    from rules import RulesConfig, build_intervals, load_jsonl, write_json

__all__ = [
    "read_records",
    "make_js_fragment",
    "write_js_fragment",
    "emit_js_fragment",
    "main",
]

_DEFAULTS = RulesConfig()


def read_records(path: Union[str, Path]) -> tuple:
    """Return ``(records, invalid_count)``; per-line details go to stderr in main."""
    records, errors = load_jsonl(path)
    return records, errors


def make_js_fragment(asset_id: str, intervals: list) -> str:
    """Return a ``"<uuid>": [{...}]`` snippet (no trailing comma)."""
    body_lines = json.dumps(intervals, indent=2).splitlines()
    lines = [f'  {json.dumps(str(asset_id))}: {body_lines[0]}']
    lines.extend("  " + line for line in body_lines[1:])
    return "\n".join(lines) + "\n"


def write_js_fragment(asset_id: str, intervals: list, path: Union[str, Path]) -> None:
    path = Path(path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(make_js_fragment(asset_id, intervals), encoding="utf-8")


emit_js_fragment = write_js_fragment


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the deterministic rule layer over frame records."
    )
    parser.add_argument("frames", help="JSONL frame records file")
    parser.add_argument("--asset", required=True, help="asset UUID from the playback URL (Peacock/Disney+/Hulu)")
    parser.add_argument("--out", required=True, help="Output JSON asset file")
    parser.add_argument(
        "--js-fragment",
        default=None,
        help="Optional JS fragment file ('\"<uuid>\": [...]' snippet)",
    )
    parser.add_argument("--suspect-threshold", type=float, default=_DEFAULTS.suspect_threshold)
    parser.add_argument("--auto-threshold", type=float, default=_DEFAULTS.auto_threshold)
    parser.add_argument("--verifier-accept", type=float, default=_DEFAULTS.verifier_accept)
    parser.add_argument("--verifier-reject", type=float, default=_DEFAULTS.verifier_reject)
    parser.add_argument("--gap-merge-s", type=float, default=_DEFAULTS.gap_merge_s)
    parser.add_argument("--point-span-s", type=float, default=_DEFAULTS.point_span_s)
    return parser


def main(argv: Optional[list] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.asset or not args.asset.strip():
        parser.error("--asset must be a non-empty asset UUID")
    try:
        config = RulesConfig(
            suspect_threshold=args.suspect_threshold,
            auto_threshold=args.auto_threshold,
            verifier_accept=args.verifier_accept,
            verifier_reject=args.verifier_reject,
            gap_merge_s=args.gap_merge_s,
            point_span_s=args.point_span_s,
        )
    except ValueError as exc:
        parser.error(str(exc))

    try:
        records, errors = read_records(args.frames)
    except OSError as exc:
        print(f"error: cannot read {args.frames}: {exc}", file=sys.stderr)
        return 2

    for err in errors:
        print(f"warning: skipped invalid line: {err}", file=sys.stderr)
    if errors:
        print(f"warning: skipped {len(errors)} invalid line(s)", file=sys.stderr)

    output = build_intervals(records, args.asset, config)
    write_json(output, args.out)

    if args.js_fragment:
        write_js_fragment(args.asset, output["intervals"], args.js_fragment)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
