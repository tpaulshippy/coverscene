# Scanning a new title — reference prompt + scripted workflow

Last updated 2026-12-29. Everything below is the proven path from the
2026-12-29 sessions (Oppenheimer full localization, Tell Me Lies trials).
`scan_title.sh` (this directory) automates the mechanical stages; the
prompt at the bottom is what to hand an agent (or yourself) for anything
the script doesn't cover.

## Quick start (scripted)

```sh
cd poc/pipeline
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
4. **Localize pass**: `live_sample.py --mode step --step-s 5 --vlm-on suspect
   --audit-every 20` (Peacock) until the asset ends. Frames stay in RAM;
   only records land in `runs/<slug>-localize.frames.jsonl`.
5. **Report**: `scan_report.py` writes `runs/<slug>-report.md` (flagged
   samples with asset + content timestamps, severities, VLM descriptions),
   `runs/<slug>.asset.json` (rules output) and a JS fragment. **Nothing is
   applied to `intervals.js` automatically.**

Useful env knobs: `SCAN_SECONDS` (cap the localize pass wall-clock for
tests), `CDP_PORT` (default 9224), `VM_SSH_KEY`, `SCAN_STEP_S` (default 5).

## After the localize pass (manual/agent steps the script does not do)

1. **Refine each hit cluster** at `--step-s 1`: enter the window by stepping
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
4. **Categories/bars**: nudity≥2, sexual_activity≥2, gore≥2, violence≥3
   confirmed; bar−1 or verifier-confidence-0 → review queue, never
   auto-blackout. 2B VLM over-fires `sexual_activity=2` on kissing — treat
   borderline sex hits as review until calibrated.
5. **Human verification before promotion**: uncorroborated intervals get
   removed (see git history). Deliver the report + proposed fragment;
   edit `intervals.js` only after a human watches the windows. Extension
   adds ±1s PAD; bake extra margin into `end` when captures lagged.
6. **Player quirks worth knowing**: Peacock ignores arrow-key seeking
   (control `/skip` handles it via direct delta); seek+play from paused
   wedges the player (recover via `Page.reload` autoplay or the control
   watchdog); Disney+ paused-stepping loops on short intro chunks
   (play-through positioning only); Peacock paused seeking skips ad pods,
   so step-mode and play-mode asset clocks diverge by cumulative ads.

## The prompt (copy-paste for an agent session)

Just reference this file — the details live here, not in the prompt:

```text
Follow poc/pipeline/SCAN-TITLE.md exactly to scan a new title.

Title: <e.g. "Oppenheimer" / "Tell Me Lies S1E4">
Service: <Peacock | Disney+ | Hulu>
Asset URL/UUID: <playback URL or UUID if known, else find it in the guest>
Categories/bars: nudity≥2, sexual_activity≥2, gore≥2, violence≥3
(severity 0-3; bar−1 or verifier confidence 0 → review, never auto-blackout)

Run ./scan_title.sh --slug <slug> --service <service> --url '<url>'
--profile <profile> for the localize pass, then:
1. Refine each hit cluster at --step-s 1, entering continuously from ≥40s
   before (never raw-seek into a window and step — frames freeze).
   Boundaries = union of passes, ends widened for the ±8s guest lag.
2. Convert to content time with this title's measured offset
   (dur − pres_max via /state; note it in your report).
3. Deliver: runs/<slug>-report.md, the frames.jsonl path, proposed
   intervals fragment (do NOT edit intervals.js), and counts (samples,
   VLM calls, hits per category, verifier-rejected false positives).
   I'll verify the windows, then we commit.
Frames stay in RAM; no screenshots except clean QA boundary frames.
If the player wedges/freezes, recover via Page.reload autoplay — don't
restart the VM.
```
