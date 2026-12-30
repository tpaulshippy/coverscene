# Rivals S1E1 — scan analysis (companion to rivals-s1e1-report.md)

- Title/service: Rivals S1:E1 (Disney+, Hulu bundle), profile Paul
- Browse entity: `97399b9f-964e-444c-91f3-7db9f11efe5d`; playback asset: `c2548fd7-95c1-47bd-8cda-b4fe1bfa3803`
- Runtime: 3276s (54:36, AX slider valuemax). Localize: `scan_title.sh --slug rivals-s1e1
  --service disney --url <play URL> --profile Paul`, SCAN_SECONDS=3300, play rate2
  (effective 1.21x wall), `--vlm-on suspect --audit-every 15`. Frames in RAM only.
- Records: `rivals-s1e1-localize.frames.jsonl` (1525 raw) -> Ep1 mapped
  `rivals-s1e1-localize-ep1.mapped.jsonl` (1077). Ep2+ autoplay tail excluded.
- Nothing applied to `intervals.js`. Human spot-check still required before promotion.

## Chunk-table diagnosis

Merged Ep1 chunks: 0 content(481.3) / 1 AD80 / 2 content(630) / 3 AD80 / 4 content(791.9) /
5 content(906.7) / 6 AD50 / 7 content(356 sampled). Ep2 starts at chunk8 (chunk7's last
description reads the "Rivals S1:E2" player interface; chunk9 shows SKIP INTRO).
Re-map used `--episode-starts 8`. Mapped Ep1 total 3165.9 vs true 3276 — but per-chunk
drift is NOT linear (see refinement): mapped≈presentation for chunk7, mapped lags
presentation by ~40s at chunk4 and ~60s at chunk2 in the refine sessions (session chunk
lengths vary). AX presentation clock is authoritative where available.

Mapper bug fixed: `content_time.reconstruct` dropped `vlm`/`categories`; preserved keys
added (`vlm`, `categories`, `diff`, `shot`, `mode`), pipeline tests pass (64).

## Counts (Ep1 localize)

Samples 1077; VLM calls 187 (0 errors); verifier-rejected suspects 16; at-bar nudity≥2:2,
sexual_activity≥2:2, gore≥2:0, violence≥3:0 (max violence 2); rules 4 confirmed /
24 review / 1049 rejected.

## Refinement (final, attempts 4-6; attempts 1-3 failed — see scan logs)

Working method: traverse the playing Ep1 session at playbackRate 2 (re-applied per poll;
Disney resets rate at segment transitions), position by AX presentation clock
(slider valuemax 3276; remaining-time candidates with continuity — the slider
aria-valuenow was observed frozen/stale once, so remaining-time is primary), then sample
at genuine 1x (`--rate 1` + control `/rate?rate=1`; note `--rate 1` alone is a no-op in
live_sample). Sample density at 1x: ~0.4 content-s. Bed window refined attached to the
resume session (trigger pres3050.0); teacup+tennis refined after a `Page.reload` autoplay
recovery (player UI had wedged with no controls mounted; reload resumed at pres467).
Triggers: teacup pres653 -> 281 records; tennis pres1302 -> 271; bed pres3050 -> 429.

Presentation alignment per window (pres = first-record pres + (t - t_first), ±3s):
tennis pres = t+1151, bed pres = t+2810, teacup pres = t+541 (chunk-locals matched the
localize pass within ~1s in these sessions, cross-validating alignment).

### Results (union of localize + refine)

- **Teacup (mapped 686-688) — FALSE POSITIVE, excluded.** Refine reproduced the exact
  frame at chunk-local t205.6: classifier 0.68 (localize 0.65), VLM all-zero both passes
  ("woman holding a teacup"). Pres ~747.
- **Tennis nudity — CONFIRMED, two moments.** Localize hit t202.4 (nud2). Refine:
  t202.0 clf0.50 nud2/sex1 + t205.0 clf0.37 nud2 (woman nude playing tennis; onset after
  all-zero audit t198.9, offset by t208.0), and a second moment t233.5 nud2 (man nude
  with towel; onset after t233.0, offset by t236.7) that localize missed.
  Presentation: [1353.4, 1356.4] and [1384.9, ~1388].
- **Bed nudity+sexual_activity — CONFIRMED.** Refine hits at t252.6 clf0.75 nud2/sex2
  (exposed breasts), t260.5 clf0.63 nud2 (buttocks close-up — missed by localize),
  t264.4 clf0.29 sex2 (scream, red lighting). Onset after t252.2; clothed/office by
  t279.7 audit. Presentation cluster [3062, 3074].
- **Fight (mapped 2679-2681) — excluded, not refined.** VLM sex2 on a physical
  altercation ("one man appearing to strike the other"); violence2 below bar 3.
  Description is unambiguous; re-add only if human viewing shows otherwise.

## Final proposed intervals (presentation clock, NOT applied)

`rivals-s1e1.proposed.fragment.js` (extension adds ±1s PAD on top):

- Tennis nudity 1: [1349, 1360] (22:29-22:40)
- Tennis nudity 2: [1383, 1389] (23:03-23:09)
- Bed nudity+sexual_activity: [3058, 3084] (50:58-51:24)

Machine fragment (mapped clock) is `rivals-s1e1.fragment.js`. Bar−1 review windows
(handgun violence2 6:14 mapped; bikini sex1; lingerie nudity1; open-shirt nudity1;
kiss sex1) remain review-only per bars rule. Human verification: spot-check the three
proposed windows, then tighten/edit `poc/extension/intervals.js`.
