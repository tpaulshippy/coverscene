"""Reconstruct content-time from a Disney+ live_sampling frames file.

Disney+ (guest, verified live 2026-12-28) does not
present an episode as one continuous timeline. It plays a sequence of
chunk assets -- ad pods and content chunks between pods -- each with its
own ``currentTime`` starting near 0:

* ad chunks are ordinary VoD assets: ``duration`` is constant from the
  first sampled tick and short (one spot or a short pod, <= ~240s).
* content chunks are event-style playlists: ``duration`` starts small
  and grows in steps as segments append (each tick's ``dur`` is roughly
  ``t + buffered-ahead``), reaching the chunk length only at its end.

``live_sample.py`` records ``{t, dur, ...}`` chronologically (file order
is wall order), which is what makes reconstruction possible offline:

* chunk boundaries are large ``t`` drops (> ``drop_threshold_s``; real
  transitions drop by a whole chunk, while in-chunk rebuffer retries
  only drop ~15s and stay in the same chunk);
* a chunk is an ad iff its ``dur`` never grows (max-min <= 1s) and its
  final duration is short (<= ``ad_max_dur_s``) -- everything else is
  treated as content (fail-to-include: a misclassified ad chunk only
  costs blackout time, a misclassified content chunk would leak frames
  and shift every later offset);
* content time = (sum of final durations of preceding content chunks)
  + t within the chunk. Ad chunk records are dropped.

Known loss: Disney+ preloads the next chunk on the hidden preload
``<video>`` and swaps it in already ~20s along, so the first ~20s of
each chunk after a pod are never visible to the sampler. Nudity exactly
spanning a pod boundary can therefore be under-covered; the chunk table
printed to stderr exists so a human eyeballs the segmentation before
trusting the output.

Usage::

    python3 content_time.py frames.jsonl --out mapped.frames.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Union

try:  # package import (python3 -m filtering.scanner.content_time)
    from .rules import load_jsonl
except ImportError:  # script import (python3 filtering/scanner/content_time.py)
    from rules import load_jsonl

__all__ = ["segment_chunks", "classify_chunk", "reconstruct", "main",
           "merge_fragments"]


def segment_chunks(records: list, drop_threshold_s: float = 25.0) -> list:
    """Split chronologically-ordered records into per-chunk record lists.

    A boundary is a ``t`` drop larger than ``drop_threshold_s`` versus
    the immediately preceding record.
    """
    chunks: list = []
    prev_t = None
    for record in records:
        t = record.get("t")
        if (
            prev_t is not None
            and isinstance(t, (int, float))
            and t < prev_t - drop_threshold_s
        ) or not chunks:
            chunks.append([])
        chunks[-1].append(record)
        if isinstance(t, (int, float)):
            prev_t = t
    return chunks


def classify_chunk(chunk: list, ad_max_dur_s: float = 240.0) -> dict:
    """Return chunk stats incl. ``is_ad`` for one chunk's records."""
    durs = [r["dur"] for r in chunk if isinstance(r.get("dur"), (int, float))]
    ts = [r["t"] for r in chunk if isinstance(r.get("t"), (int, float))]
    dur_first = durs[0] if durs else None
    dur_max = max(durs) if durs else None
    growth = (dur_max - dur_first) if durs else None
    is_ad = bool(
        durs
        and growth is not None
        and growth <= 1.0
        and dur_max is not None
        and dur_max <= ad_max_dur_s
    )
    return {
        "n": len(chunk),
        "t_min": min(ts) if ts else None,
        "t_max": max(ts) if ts else None,
        "dur_first": dur_first,
        "dur_max": dur_max,
        "growth": growth,
        "is_ad": is_ad,
    }


def _is_dup_fragment(stats: dict, prev_stats: dict) -> bool:
    """Preload-swap duplicate: a short constant-duration chunk whose
    duration matches the previous chunk's final duration. Disney+
    preloads the next chunk on the hidden video; when the swap happens
    the sampler sees a brief replay of the previous chunk from ~t=20
    before moving on. Its frames belong (by visibility) to whatever
    chunk plays next, so they are merged forward, not counted again.
    """
    if stats["t_max"] is None or stats["t_max"] > 100:
        return False
    if stats["growth"] is None or stats["growth"] > 1.0:
        return False
    if stats["dur_max"] is None:
        return False
    if prev_stats["dur_max"] is not None:
        return abs(stats["dur_max"] - prev_stats["dur_max"]) <= max(
            10.0, 0.02 * prev_stats["dur_max"])
    if prev_stats["t_max"] is not None:
        return abs(stats["dur_max"] - prev_stats["t_max"]) <= 10.0
    return False


def _is_transition_fragment(stats: dict, next_stats: dict) -> bool:
    """Preload-visible start of the next content chunk: sampled from
    ~t=20 (swap point) with duration still growing through the first
    manifest append steps, then the main video restarts the same chunk
    from ~t=20 (a t-drop boundary in the raw segmentation). Merging
    into the next chunk maps these frames at their true content times.
    """
    if stats["t_min"] is None or stats["t_min"] < 15:
        return False
    if stats["t_max"] is None or stats["t_max"] > 100:
        return False
    if stats["growth"] is not None and stats["growth"] <= 1.0:
        return False  # constant-duration chunk: a real ad pod, not a fragment
    if next_stats["t_min"] is None or next_stats["t_min"] >= stats["t_max"]:
        return False  # no overlap with the next chunk's timeline
    if (stats["dur_max"] is not None and next_stats["dur_max"] is not None
            and next_stats["dur_max"] <= stats["dur_max"]):
        return False
    return True


def merge_fragments(chunks: list) -> list:
    """Merge preload/transition fragments into the following chunk.

    Returns items ``{"own": [...], "extra": [...]}`` where ``extra``
    holds fragment records folded into this chunk (they carry this
    chunk's local ``t`` values, so they map with this chunk's offset).
    Chunk classification/offset stats are always computed from ``own``
    records only.
    """
    items = [{"own": list(chunk), "extra": []} for chunk in chunks]
    changed = True
    while changed:
        changed = False
        # Pass 1: duplicate fragments (constant dur ~= prev chunk's).
        for i in range(1, len(items)):
            stats = classify_chunk(items[i]["own"])
            prev_stats = classify_chunk(items[i - 1]["own"])
            if _is_dup_fragment(stats, prev_stats):
                frag = items[i]["extra"] + items[i]["own"]
                if i + 1 < len(items):
                    items[i + 1]["extra"] = frag + items[i + 1]["extra"]
                else:
                    items[i - 1]["extra"] = items[i - 1]["extra"] + frag
                del items[i]
                changed = True
                break
        if changed:
            continue
        # Pass 2: transition fragments (growing dur, overlaps next chunk).
        for i in range(len(items) - 1):
            stats = classify_chunk(items[i]["own"])
            next_stats = classify_chunk(items[i + 1]["own"])
            if _is_transition_fragment(stats, next_stats):
                frag = items[i]["extra"] + items[i]["own"]
                items[i + 1]["extra"] = frag + items[i + 1]["extra"]
                del items[i]
                changed = True
                break
    return items


def reconstruct(records: list, drop_threshold_s: float = 25.0,
                ad_max_dur_s: float = 240.0,
                episode_starts: frozenset = frozenset()) -> tuple:
    """Map raw sampler records to content-time records.

    Returns ``(mapped_records, chunk_table)`` where each chunk-table row
    is the ``classify_chunk`` stats plus ``index``, ``offset`` (content
    seconds before this chunk; unchanged across ad chunks) and
    ``episode`` (1-based; increments at each index in
    ``episode_starts``, where the offset also resets to 0). Mapped
    records carry the same ``episode`` field.
    """
    items = merge_fragments(segment_chunks(records, drop_threshold_s))
    all_stats = [classify_chunk(item["own"], ad_max_dur_s) for item in items]
    # Preroll special case: a leading chunk whose duration was never
    # reported (None throughout) sampled mid-asset (t_min >= 20; the
    # sampler starts ~15-30s into the first asset), followed by an ad
    # chunk, is a preroll promo asset, not content. Verified on Tell
    # Me Lies S1E3 rescan: a 553s dur-None preroll reel whose suspects
    # (t308/445) scored 0.0 at the same content times in scan 1.
    if (
        len(all_stats) > 1
        and all_stats[0]["dur_max"] is None
        and (all_stats[0]["t_min"] or 0) >= 20
        and all_stats[1]["is_ad"]
    ):
        all_stats[0]["is_ad"] = True
    mapped: list = []
    table: list = []
    offset = 0.0
    episode = 1
    for index, (item, stats) in enumerate(zip(items, all_stats)):
        if index in episode_starts:
            episode += 1
            offset = 0.0
        stats = dict(stats)
        stats["index"] = index
        stats["offset"] = round(offset, 3)
        stats["episode"] = episode
        table.append(stats)
        if not stats["is_ad"]:
            for record in item["extra"] + item["own"]:
                if not isinstance(record.get("t"), (int, float)):
                    continue
                out = {
                    "t": round(offset + float(record["t"]), 3),
                    "classifier": record.get("classifier"),
                    "verifier": record.get("verifier"),
                    "episode": episode,
                }
                for key in ("error", "classifier_error", "verifier_error", "hits",
                            "vlm", "categories", "diff", "shot", "mode",
                            # Presentation-clock estimate from the
                            # localize session, kept so the refine
                            # plan can be expressed in AX presentation
                            # coordinates (see scan_report).
                            "pres_t"):
                    if key in record:
                        out[key] = record[key]
                mapped.append(out)
            if stats["dur_max"] is not None:
                offset += float(stats["dur_max"])
    return mapped, table


def _format_table(table: list) -> str:
    lines = [
        "chunk  ep  kind     n    t_range          dur_first->max   offset"
    ]
    for row in table:
        kind = "AD" if row["is_ad"] else "content"
        lines.append(
            f"{row['index']:<6} {row.get('episode', 1):<3} {kind:<8} {row['n']:<4} "
            f"{row['t_min']}..{row['t_max']}  "
            f"{row['dur_first']}->{row['dur_max']}  {row['offset']}"
        )
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("frames", help="raw live_sample frames.jsonl")
    parser.add_argument("--out", required=True, help="mapped output JSONL")
    parser.add_argument("--drop-threshold-s", type=float, default=25.0,
                        help="t-drop (s) that starts a new chunk (default 25)")
    parser.add_argument("--ad-max-dur-s", type=float, default=240.0,
                        help="constant-duration chunk at/below this is an ad")
    parser.add_argument("--episode-starts", default="",
                        help="comma-separated merged-chunk indices where a "
                        "new episode begins (offset resets; records are "
                        "tagged with an episode number)")
    parser.add_argument("--episode-out-prefix", default=None,
                        help="also write PREFIX-ep<N>.mapped.jsonl per episode")
    args = parser.parse_args(argv)
    try:
        records, errors = load_jsonl(Path(args.frames))
    except OSError as exc:
        print(f"error: cannot read {args.frames}: {exc}", file=sys.stderr)
        return 2
    for err in errors:
        print(f"warning: skipped invalid line: {err}", file=sys.stderr)
    starts = frozenset(
        int(x) for x in args.episode_starts.split(",") if x.strip())
    mapped, table = reconstruct(
        records, args.drop_threshold_s, args.ad_max_dur_s, starts)
    print(_format_table(table), file=sys.stderr)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for record in mapped:
            fh.write(json.dumps(record) + "\n")
    if args.episode_out_prefix:
        by_episode: dict = {}
        for record in mapped:
            by_episode.setdefault(record.get("episode", 1), []).append(record)
        for episode, ep_records in sorted(by_episode.items()):
            ep_out = Path(f"{args.episode_out_prefix}-ep{episode}.mapped.jsonl")
            with ep_out.open("w", encoding="utf-8") as fh:
                for record in ep_records:
                    fh.write(json.dumps(record) + "\n")
            print(f"[content_time] episode {episode}: "
                  f"{len(ep_records)} records -> {ep_out}", file=sys.stderr)
    print(
        f"[content_time] {len(records)} raw -> {len(mapped)} mapped records "
        f"({len(table)} chunks) -> {out}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
