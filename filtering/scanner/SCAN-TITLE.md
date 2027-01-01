# Scanning a new title — reference prompt + scripted workflow

Last updated 2026-12-29. Everything below is the proven path from the
2026-12-29 sessions (Oppenheimer full localization, Disney+ trials).
`scan_title.sh` (this directory) automates the mechanical stages; the
prompt at the bottom is what to hand an agent (or yourself) for anything
the script doesn't cover.

## Quick start (scripted)

```sh
cd filtering/scanner
./scan_title.sh --slug oppenheimer \
  --service peacock \
  --url 'https://www.peacocktv.com/watch/playback/vod/_/602fd345-3ad6-33fd-a70d-a0e059b8d38a' \
  --profile Paul
```

Stages the script runs (each is idempotent — already-up stages are skipped):

1. **Preflight**: VM boot (`qemu-run.sh`, if down) → SSH wait (key
   `~/.t3/vm-spike-ssh/id_ed25519`, override with `VM_SSH_KEY`) → CDP tunnel
   on 9224 → guest Chrome via the `spikechrome` scheduled task → Ollama
   model pull if missing → control server on :8081.
2. **Navigate** guest Chrome to the playback URL, click the profile
   (Peacock: `Paul` for R-rated/mature, `Account Holder` otherwise; run
   `cdp_nav_host.py profile` for Account Holder, `clicktext <name>` else).
3. **Position**: Peacock — bar-seek to presentation ~5s via control
   `/seek?pres=5` (player-native seek; raw `currentTime` seeks wedge this
   player). Disney+ — play traverse from the fresh-navigate resume point
   (chunked assets make scripted start positioning unreliable; see caveats).
4. **Localize pass**: `live_sample.py --mode step --step-s 1 --vlm-on suspect
   --audit-every 10` (Peacock) until the asset ends; Disney+ uses play mode
   at `--rate 1 --interval 0.5` (1x realtime; interval 0.5 because the
   tick sleeps a full interval after capture+score — interval 1 measured
   ~0.7fps live, 0.5 sustains >=1 frame per content-second;
   `SCAN_SECONDS` required).
   The initial scan always runs at >=1fps realtime — no 2x/4x speedups.
   Frames stay in RAM; only records land in
   `runs/<slug>-localize.frames.jsonl`.
5. **Report**: `scan_report.py` writes `runs/<slug>-report.md` (flagged
   samples with asset + content timestamps, severities, VLM descriptions),
   `runs/<slug>.asset.json` (rules output), a JS fragment (legacy), and
   filter files (`<slug>.json` + `.skp`/`.mcf`). **Nothing is
   applied automatically** — promotion is importing the verified
   filter file (extension Options page, or
   `filtering/windows-vm/update_intervals.py --filter` for the live guest).

Useful env knobs: `SCAN_SECONDS` (cap the localize pass wall-clock for
tests), `CDP_PORT` (default 9224), `VM_SSH_KEY`, `SCAN_STEP_S` (default 1),
`SCAN_RATE` (default 1, Disney play pass).

## Caption pull (`--captions`)

For language filtering (profanity), frames are the wrong signal —
captions are. `caption_pull.py` harvests them instead of scanning:
`scan_title.sh ... --captions` runs the normal preflight/navigate/
profile/play stages, then exits through the caption pull (no
localize pass). Standalone it attaches to the already-playing guest
session (`--url` navigates first, then re-enables CC):

```sh
CDP_PORT=9224 python3 filtering/scanner/caption_pull.py --slug hamilton \
  --service disneyplus --asset-id <uuid> --title Hamilton \
  --url 'https://www.disneyplus.com/play/<uuid>'
```

What it does:

1. **CC enable** via the player settings modal (the "Subtitles,
   \<language\>" label is verified; already-on just closes the modal).
2. **Seek-sweep VTT capture** (verified live on Disney+ Hamilton
   2026-12-31): each slider seek fetches a ~290s `text/vtt` window,
   so sweeping every 240 presentation seconds (`--step`) and keeping
   the earliest-span body per seek reconstructs most of the track.
   Bodies are parsed in memory and not retained on disk unless
   `--keep-windows` (`runs/<slug>-vtt-windows/seek-<pres>.vtt`).
3. **DOM gap-fill**: presentation ranges no VTT window covered are
   played through at `--rate` (default 8x) with an in-page harvester
   reading the caption DOM (content-time seeded from the
   remaining-time readout / slider), then merged with the sweep cues.
4. **Outputs** in `runs/`: `<slug>-captions.json` (merged cues,
   window spans, remaining gaps, CC label), `<slug>.captions.vtt`,
   and `<slug>-language.json` — the canonical filter with one
   `language`/`mute` segment per profane cue (word timing estimated
   within the cue, ±pad at playback).

Use it for titles where the filterable content is language (e.g.
Hamilton). Limits: the VTT window behaviour is Disney+-verified;
tail/credits windows may not fetch, so DOM fill is best-effort
(time-boxed, may return partial cues); word-in-cue timing is
estimated by character position, not spoken-word timestamps.
Exits nonzero with a clear message when no presentation length can
be found or zero cues are harvested. All outputs land in the
gitignored `runs/` — commit a curated filter file deliberately.

## After the localize pass (manual/agent steps the script does not do)

1. **Refine each hit cluster** at `--step-s 0.5`: enter the window by stepping
   continuously from ≥40s before it (bar-seek to ~40s before, pause, then
   step). Never raw-seek into a window and step — paused seeks freeze frames
   in this guest and the pass silently records one stale frame.
2. **Boundaries are union-of-passes estimates.** Presented-frame lag in the
   guest shifts captures by up to ~8s between passes and some passes have
   frozen stretches (check `diff` — sustained ≈0 diffs = frozen, blind).
   Widen window ends to cover the union of hits across passes.
3. **Clocks**: intervals are CONTENT (presentation) time. Peacock:
   `content = asset − offset`, offset = asset duration − presentation
   duration (from `/state`: `dur − pres_max`; Oppenheimer = 194.8s).
   Spot-check against the on-screen UI clock during playback (it only
   updates while playing). Disney+: run `content_time.py` first; the
   extension seeds from slider/AX presentation clocks (mapper verified
   live on Peacock 2026-12-29; Disney seeding is the older proven path).
4. **Categories/bars** (ten visual categories, severity 0–3): nudity≥2,
   sexual_activity≥2, kissing≥2, immodesty≥2, violence≥3, gore≥2,
   substance_use≥2, medical_body_process≥2, vulgar_gesture≥2,
   frightening_disturbing≥3 confirmed; bar−1 or verifier-confidence-0 →
   review queue, never auto-blackout. Kissing now scores in its own
   category (passionate kissing alone confirms at its bar); treat
   borderline sex hits as review until calibrated.
5. **Human verification before promotion**: uncorroborated intervals get
   removed (see git history). Deliver the report + proposed filter files;
   promote only after a human watches the windows. Extension
   adds ±1s PAD; bake extra margin into `end` when captures lagged.
6. **Player quirks worth knowing**: Peacock ignores arrow-key seeking
   (control `/skip` handles it via direct delta); seek+play from paused
   wedges the player (recover via `Page.reload` autoplay or the control
   watchdog); Disney+ paused-stepping loops on short intro chunks
   (play-through positioning only); Peacock paused seeking skips ad pods,
   so step-mode and play-mode asset clocks diverge by cumulative ads.

### Disney+ refinement (`refine_window.py`, proven on a Disney+ series episode)

`scan_title.sh` does not automate refinement. `filtering/scanner/refine_window.py`
does the Disney+ play-through version: one continuous session, traverse at
2x to each window start (transit only, not scanning), then sample suspect
windows at 0.5x with dense frames (`--interval 0.25`). Windows are PRES (presentation)
seconds — the AX clock is authoritative; mapped chunk-offset times from the
localize pass do not transfer across sessions (chunk lengths vary per
session; mapped lagged presentation by ~0s at Ep1 chunk7 but ~40-60s at
chunks 2/4 in that session).

```sh
python3 filtering/scanner/refine_window.py --slug <slug> \
  --asset-uuid <playback-uuid> \
  --browse-url 'https://www.disneyplus.com/browse/entity-<uuid>' \
  --episode-needle '<episode-row synopsis text>' \
  --window <name>:<pres-start>:<secs> --window <name2>:<pres-start>:<secs>
# or --attach to reuse the current player session (no navigation)
```

Learnings baked in (each cost a failed attempt during that refinement):

- **Position by AX remaining-time**, not the slider value: slider
  `aria-valuenow` was observed frozen at 1273 while video played to ~1575.
  valuemax (the slider's maximum presentation time) minus remaining-time, disambiguated by
  continuity; wake the mouse + `Accessibility.enable` before each poll.
- **The sampling rate is driven via the control server**
  (`/rate?rate=<sample-rate>`, 0.5 by default): live_sample `--rate 1` is
  a no-op (SETRATE only applied when != 1), so without the control-server
  post the player would stay at traverse rate and race past the window.
- **Wedge recovery**: if AX time nodes vanish entirely (player UI
  unmounted, spinner stuck), `Page.reload` + autoplay restores it and
  Disney resumes near the current position. Built into the traverse loop.
- **Fresh-start verification**: browse `clicktext` can match the header
  "continue" synopsis instead of the episode row and silently resume
  mid-episode. The script aborts unless the first pres reading is <300.
- Re-apply traverse rate every poll: Disney resets playbackRate at
  segment transitions. Expect ~0.125 content-s sample spacing at 0.5x
  with `--interval 0.25`.
- Align refine records to presentation via the logged trigger:
  `pres(t) ≈ pres_first_record + (t - t_first)` within a chunk (±3s).

## The prompt (copy-paste for an agent session)

Just reference this file — the details live here, not in the prompt:

```text
Follow filtering/scanner/SCAN-TITLE.md exactly to scan a new title.

Title: <e.g. "Oppenheimer" / "Some Series S1E2">
Service: <Peacock | Disney+ | Hulu>
Asset URL/UUID: <playback URL or UUID if known, else find it in the guest>
Categories/bars (ten visual categories): nudity≥2, sexual_activity≥2,
kissing≥2, immodesty≥2, violence≥3, gore≥2, substance_use≥2,
medical_body_process≥2, vulgar_gesture≥2, frightening_disturbing≥3
(severity 0-3; bar−1 or verifier confidence 0 → review, never auto-blackout)

Run ./scan_title.sh --slug <slug> --service <service> --url '<url>'
--profile <profile> for the localize pass, then:
1. Refine each hit cluster at --step-s 0.5, entering continuously from ≥40s
   before (never raw-seek into a window and step — frames freeze).
   Disney+: use refine_window.py (AX-pres traverse + 0.5x dense sampling; see
   "Disney+ refinement" above) instead of step mode.
   Boundaries = union of passes, ends widened for the ±8s guest lag.
2. Convert to content time with this title's measured offset
   (dur − pres_max via /state; note it in your report).
3. Deliver: runs/<slug>-report.md, the frames.jsonl path, proposed
   filter files (do NOT edit intervals.js), and counts (samples,
   VLM calls, hits per category, verifier-rejected false positives).
   I'll verify the windows, then we commit.
Frames stay in RAM; no screenshots except clean QA boundary frames.
If the player wedges/freezes, recover via Page.reload autoplay — don't
restart the VM.
```
