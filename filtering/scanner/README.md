# Scanner (product 3) — sample a playing title, emit filter files

Watches a title play in the guest VM (`../windows-vm/`), scores
sampled frames with local classifiers (NudeNet + an Ollama VLM
verifier), applies deterministic fail-to-review rules, and emits
**filter files** (`../filter-file/SPEC.md`): canonical Syft/CMN JSON
plus `.skp`/`.mcf` exports that the filter extension (product 1)
imports — no code edits needed to ship a new title.

Originally "POC pipeline step 1" (`POC-NEXT-STEPS.md`): the offline,
deterministic half of the interval pipeline for one exact asset.
The rules/evaluate core is Python 3 stdlib only; detection stages need
their packages (`nudenet`, Pillow, vncdotool's websockets — see
`live_sample.py`). **No labeled real imagery ships in this repo** and
live sampling never writes frames to disk — the tests run on synthetic
frame records and a fake detector only.

## Scanning a new title

See **SCAN-TITLE.md** (reference workflow + copy-paste prompt) and
**scan_title.sh** (automates preflight → localize pass → report/fragment;
`scan_report.py` builds the deliverables). Refinement passes and
intervals.js promotion stay manual by design.

## Stages

```text
exact-asset video (user-provided, offline)          OR live guest playback
  |                                                    |
  |  detect.extract_keyframes_ffmpeg()      [implemented, ffmpeg CLI]
  |                                                    |
  |  live_sample.py CDP capture + currentTime [implemented]
  v                                                    v
keyframe images + timestamps.txt (content-time seconds)   in-memory frames + t
  |                                                    |
  +----------------->  NudeNetClassifier + SafetyClassifier (ONNX
  |                    NSFW/NSFL/SFW, recorded per frame)  <------------+
                      [implemented, local ONNX]
  v
frame records {t, classifier, safety, verifier, error}
  |
  |  verifier (localize scan: every scored frame; refinement:
  |  combined suspects only)                [vlm_verifier.py: Ollama Qwen3-VL]
  v
rules.build_intervals()                     [implemented, deterministic]
  |
  v
asset.json  {schema, asset_id, intervals[], review[], stats}
  |
  v
run_pipeline.py --filter-json/--filter-skp/--filter-mcf
  (via ../filter-file/filterfile.py; scanner categories map
   nudity/sexual_activity/kissing/immodesty->sex, violence/gore->violence,
   substance_use->substance, frightening_disturbing->intense,
   medical_body_process/vulgar_gesture->other; segment tags keep the
   scanner names verbatim)
  |
  v
filter extension imports the file (Options page, or
filtering/windows-vm/update_intervals.py --filter for the live guest),
applies PAD + ad-pod mapping, blacks out [start-PAD, end+PAD]
```

Output intervals are **unpadded** content-time seconds keyed by
playback asset UUID. `--js-fragment` output (paste into the
extension's bundled `intervals.js`) remains as the legacy fallback;
filter files are the normal distribution path now. A Pages-hosted
fetch is a documented revisit trigger (see `../DECISION.md`), not
current work.

## Rules and thresholds (`rules.py`)

| Setting | Default | Rationale |
|---|---|---|
| `suspect_threshold` | 0.08 | Cheap classifier runs hot/low: anything at/above is "suspicious" and earns a verifier call. High recall at this gate; precision is the verifier's job. |
| `safety_threshold` (live_sample `--safety-threshold`) | 0.5 | Safety suspect: max(NSFW, NSFL) at/above 0.5 earns a verifier call in suspect mode (and shot mode). Safety scores are recorded separately (`safety`/`safety_error`) and never auto-confirm. |
| `auto_threshold` | 0.60 | At/above this the classifier alone confirms; no verifier call needed. |
| `verifier_accept` | 0.70 | Verifier at/above confirms a suspect frame. |
| `verifier_reject` | 0.30 | Verifier at/below rejects it. Between 0.30 and 0.70 the verifier abstains -> human review. |
| `gap_merge_s` | 5.0 s | Confirmed spans (and review spans, separately) merge when the gap between them is <= 5 s, so a brief score dip inside one scene doesn't fragment one moment into many skips. |
| `point_span_s` | 2.0 s | Hysteresis: a confirmed point expands to `[t - span/2, t + span/2]`. A single sampled frame is a point; without this it would black out zero seconds. |

### Visual category taxonomy (VLM tier)

Ten VidAngel-like VISUAL categories (bar = confirmation severity;
language/audio content is deliberately excluded — frames only). Segment
`tags` keep these names verbatim; CMN `category` collapses per the map:

| VidAngel main | Scanner categories (bar) | CMN category |
|---|---|---|
| Intimacy | `sexual_activity` (2), `kissing` (2) | sex |
| Nudity | `nudity` (2), `immodesty` (2) | sex |
| Violence | `violence` (3), `gore` (2) | violence |
| Substances | `substance_use` (2) | substance |
| Other-visual | `medical_body_process` (2), `vulgar_gesture` (2), `frightening_disturbing` (3) | other, other, intense |

Decision per point, fail-to-review (errors are never silently dropped):

- `error` present or `classifier` is `None` -> review (`classifier_error`)
- `classifier >= auto_threshold` -> confirmed
- `classifier >= suspect_threshold` -> verifier tier:
  - verifier `None`/error -> review (`verifier_missing` / `verifier_error`)
  - `verifier >= verifier_accept` -> confirmed
  - `verifier <= verifier_reject` -> rejected
  - in between -> review (`verifier_uncertain`)
- below `suspect_threshold` -> rejected

These are POC starting points, **not validated**. Before trusting any
tier: measure precision/recall on a labeled set including swimwear,
statuary/art, medical, and breastfeeding edge cases (per
`POC-NEXT-STEPS.md`), then tune.

## Files

- `rules.py` — pure deterministic layer. `build_intervals(records, asset_id, config)`
  plus `decide_record`, tolerant `load_jsonl`, and a small CLI.
- `evaluate.py` — interval-overlap evaluation (see below).
- `run_pipeline.py` — CLI: frames JSONL -> asset JSON (+ JS fragment).
- `detect.py` — detection adapters. ffmpeg keyframe extraction and the
  NudeNet classifier are implemented (the latter verified against the
  installed `nudenet` package; scoring is in-memory); PySceneDetect is
  still an honest stub.
- `live_sample.py` — live monitor: CDP viewport capture + `currentTime`
  at each tick, scene-diff gating, NudeNet scoring, JSONL records out.
  Frames never touch disk (see "Live sampling" below).
- `test_pipeline.py` — unittest suite (synthetic records + fake detector).

## Run it now (synthetic frames)

```sh
cd filtering/scanner   # or run with paths from the repo root

cat > /tmp/frames.jsonl <<'EOF'
{"t": 10.0, "classifier": 0.92, "verifier": null, "error": null}
{"t": 20.0, "classifier": 0.40, "verifier": 0.85, "error": null}
{"t": 30.0, "classifier": 0.40, "verifier": 0.50, "error": null}
{"t": 40.0, "classifier": null, "verifier": null, "error": "classifier crashed"}
EOF

python3 run_pipeline.py /tmp/frames.jsonl \
  --asset 602fd345-3ad6-33fd-a70d-a0e059b8d38a \
  --service peacock --title "Oppenheimer" --year 2023 \
  --out /tmp/asset.json --filter-json /tmp/oppenheimer.syft.json \
  --filter-skp /tmp/oppenheimer.skp --js-fragment /tmp/fragment.js
cat /tmp/asset.json            # intervals [9,11] and [19,21]; review: verifier_uncertain, classifier_error
cat /tmp/oppenheimer.syft.json # cleanstream-filter JSON w/ peacock identifier (CMN-compatible)
cat /tmp/oppenheimer.skp       # VideoSkip exchange export of the same segments
cat /tmp/fragment.js           # legacy: "602fd345-…": [ { "start": 9.0, "end": 11.0 }, … ]
```

Invalid JSONL lines are counted and reported to stderr, then skipped;
processing continues. Missing `--asset` exits with code 2.

### Evaluate against ground truth

```sh
cat > /tmp/gt.json <<'EOF'
[{"start": 9.0, "end": 22.0, "category": "nudity"}]
EOF
python3 evaluate.py /tmp/gt.json /tmp/asset.json
```

Prints JSON with second-level `tp_seconds`/`fp_seconds`/`fn_seconds`,
`precision`/`recall`/`f1`, event-level `event_hit_rate` (fraction of GT
intervals overlapped by any prediction), and `per_category` FP/FN seconds.
FN seconds take the GT interval's category; FP seconds take the predicted
interval's category (`"unknown"` for `rules.py` output, which carries no
category).

### Tests

```sh
# from the repo root
python3 -m py_compile filtering/scanner/*.py
python3 -m unittest discover -s filtering/scanner -p 'test_*.py' -v
```

## Live sampling (`live_sample.py`)

Samples the *playing* guest session instead of a video file — no movie
recording involved: frames are captured over CDP into RAM, scored, and
dropped; only `{t, classifier, verifier, hits, diff}` records persist.

```sh
# CDP tunnel to the guest first (see POC-NEXT-STEPS "Reproduce the proof")
python3 -m pip install --user nudenet   # once; Pillow/websockets come with vncdotool
CDP_PORT=9223 python3 live_sample.py --seconds 180 \
    --out runs/the-office-s1e1.frames.jsonl
python3 run_pipeline.py runs/the-office-s1e1.frames.jsonl \
    --asset 58fabbf4-9291-3575-bcdc-bd25eee192c8 --out runs/the-office-s1e1.asset.json
```

Scan-rate policy: the initial localize scan always runs at >=1fps
realtime (Peacock step `--step-s 1`; Disney play `--rate 1 --interval 0.5`
—the tick sleeps a full interval after capture+score, so interval 1
measured ~0.7fps live and 0.5 sustains >=1fps);
no 2x/4x speedups). Only suspect windows are refined afterwards at half
speed with dense frames (Peacock `--step-s 0.5`; Disney
`refine_window.py --sample-rate 0.5 --interval 0.25`).

Defaults are dense on purpose: `--interval 1` with every tick scored
(`--force-every 1`, diff gate inert). A measured tick costs ~0.22s
(screenshot 0.19s + decode 0.01s + score 0.02s), so 1s sampling is
cheap; the rules `point_span_s` of 2.0s then overlaps between ticks
(no blind gaps). Sub-second flashes can still fall between ticks —
recall on brief events must be measured on a labeled set, and the
offline keyframe path below is the precision route.

Findings from the first live run (The Office S1E1, t≈221–403s, 58 scored
samples, 2026-12-28):

- **Negative control clean:** every sample's exposed-class score was 0.0
  -> 58 rejected, 0 intervals, 0 review. Top hits were faces and
  `FEMALE_BREAST_COVERED` (clothed) — correctly not scored.
- **Narrow exposed-label set matters:** one `ARMPITS_EXPOSED` hit scored
  0.86; including armpits/belly/feet would have false-fired an interval.
- **Art edge case fires:** a classical statue photo (Venus de Milo,
  public domain, scored in memory then deleted) scored
  `FEMALE_BREAST_EXPOSED` 0.656 — *above* the 0.60 auto-confirm tier.
  Fail-direction is safe (blackout instead of leak) but wasteful;
  do not trust the auto tier until calibration (below) — route all
  suspects through a verifier first.
- Scene-diff gating rarely triggered on sitcom pacing (cuts every few
  seconds); at the original 3s spacing that left ~1s blind gaps between
  samples (and up to 9s on static shots behind the gate). Retuned to
  1s / score-every-tick (see above); brief content between ticks can
  still be missed — offline keyframe pipelines remain the precision path.

Classifier score = max score over `EXPOSED_LABELS` only
(`detect.EXPOSED_LABELS`): female breast/genitalia exposed, male
genitalia exposed, anus exposed, buttocks exposed. All detections are
kept in each record's `hits` for audit.

## Content-time reconstruction, review reports, QA frames

Disney+ plays an episode as chunk assets (ad pods + content chunks,
each with its own `currentTime`), so raw sampler `t` values are
chunk-local. `content_time.py` reconstructs content time offline from
the chronological `{t, dur}` record stream: chunks split on large
`t` drops, preload-duplicate/transition fragments merge into the
following chunk, constant-duration short chunks are ads (excluded),
growing-duration chunks are content (offsets accumulate their final
durations), and `--episode-starts` resets offsets per episode. It
prints the chunk table to stderr — eyeball it before trusting output.
Drift caveat: a pod spliced *inside* a content chunk asset inflates
that chunk's duration, shifting later mapped times late by the pod
length (observed +45–60s by episode end on Disney+ chunked assets in trials;
auto-detection signal yet — confirm boundaries against picture).

`report.py` turns an asset + mapped records into a human-review
Markdown checklist (confirmed/review windows in mm:ss with peak score
and top labels, before/after *text* context from surrounding scored
records with exposed-body labels filtered out, and advisory suggested
blank windows). No frames are included in reports.

`qa_frames.py` is the one exception to "frames never touch disk": on a
dedicated playback pass it saves only the frames at window
before/after targets (±6s by default, always outside the span), and
only when that frame itself scores clean (< 0.08); a suspect context
frame becomes a black placeholder. Interior/suspect frames are never
written. Output lands in gitignored `runs/qa/<episode>/` as JPEGs +
`qa-manifest.json`.

Further episodes/titles are scanned only after a human has watched the edited results and verified the intervals.

## What `detect.py` still needs

1. **PySceneDetect**: install it, verify the current API against the
   installed version, then implement `PySceneDetectKeyframeExtractor`
   (today it tries the import and raises `RuntimeError`). Live sampling
   currently gates on frame diff instead.
2. **Verifier stage**: DONE (2026-12-29) — `vlm_verifier.py`
   (`OllamaVLMVerifier`, local Ollama `qwen3-vl:2b-instruct`) returns
   per-category severities for the ten visual categories above
   (0-3) + a one-line description; errors/refusals fail to review.
   `live_sample.py --vlm-on {suspect,shot,always}` triggers it
   in-RAM; `--mode step` pause-steps (exact within a chunk/asset,
   but Disney+ chunk rollover loops on short intro chunks when
   paused — play-through positioning still required there, and
   Peacock paused seeking skips ad pods so step/play clocks
   diverge). `safety_classifier.py` (NSFW/NSFL/SFW ONNX) is wired into
   `live_sample.py` as a per-frame first-stage scorer (`--safety on` by
   default; `safety`/`safety_error` recorded per record, and
   max(NSFW,NSFL) >= 0.5 counts as a suspect for VLM triggering, never
   auto-confirm). Threshold calibration on
   labeled frames remains open (kissing now scores in its own
   category; the 2B may still over-fire `sexual_activity` on
   intimate close-ups).
3. **Real labeled set**: labeled intervals on real content (with the
   swimwear/statuary/medical/breastfeeding edge cases) to validate
   precision/recall and tune every threshold above — starting with
   `auto_threshold` (see statue finding). Until then, treat all tiers
   as untrusted.
