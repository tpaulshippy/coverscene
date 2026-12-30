# POC next steps — VidAngel-style filtering (handoff for the next agent)

> **2026-12-29 restructure:** the POC is now three products —
> `filtering/filter-extension/` (1), `filtering/broadcast/` (2), `filtering/scanner/`
> (3) — over shared `filtering/windows-vm/` infra, meeting at the shared
> `filtering/filter-file/` timestamp format (Clean Movie Night-compatible).
> See [`filtering/README.md`](filtering/README.md) for the map; session notes
> below are historical, with paths updated to the new layout.
> (`poc/` was renamed to `filtering/` later on 2026-12-29.)

Status as of 2026-12-28 on branch `filtered-streaming`. This repo is
Syft Watching (Cloudflare Pages kid-safe search). The POC lives under
`filtering/` so the Pages deploy (`public/` + `functions/`) is unaffected.

**Update 2026-12-28 (second session):**
route decided — desktop extension primary, VM = personal bridge,
gateway deferred (`filtering/DECISION.md`, incl. fail policy + bundled
intervals rationale). Steps 1–3 advanced offline: `filtering/scanner/`
(deterministic fail-to-review rules, evaluator, JSONL→asset CLI +
JS-fragment emitter, stubbed detect adapters; 31 unittests) and
`filtering/filter-extension/` gained `core.js` (pure ad-pod content-time mapper +
interval/ad-signal logic, 14 node tests), pause-in-interval blackout,
textTrack hiding, PiP prevention, fullscreen re-parenting. Detection
since wired: NudeNet classifier (verified installed API, in-memory
scoring, narrow exposed-label set) + `live_sample.py` CDP sampler
(frames in RAM only, deleted after scoring; timestamps from
`currentTime`). First live run (Office S1E1): 58 samples, all rejected,
0 intervals — clean negative control; statue-art edge case fires at
0.656 (above auto tier — calibration warning). Still open: verify the
ad-signal heuristic on a live ad pod, PySceneDetect adapter, verifier
stage, real labeled calibration set, VM audio (step 4 remainder),
gateway spike (step 6).

**Update 2026-12-28 (third session):** Disney+/Hulu support added to
the filtering + broadcast POC (extension manifest hosts, playback-UUID
parsing incl. `/play/`+`/video/`/`/watch/` shapes, Hulu/Disney ad-bar
selector + text probe patterns, generalized guest CDP page selection
and login start URL via `SPIKE_START_URL`). Hulu content inside the
Disney+ bundle plays on disneyplus.com and usually keeps its hulu.com
UUID. **Live-verified 2026-12-28 in the QEMU guest** (Agents of
S.H.I.E.L.D. S1E9 on Disney+): generalized login drove email →
passwordless branch → "Enter password instead" → password → profile
pick; playback stayed on `/play/<episode-uuid>` (≠ show entity id);
test-mode blackout+mute fired/restored on the real player after
fixing video selection (Disney+ keeps a hidden 0×0 preload `<video>`
first in DOM — extension now picks the largest visible video); HLS
broadcast playlist kept advancing. Still unverified: ad-pod
content-time mapping on Disney+ (pods present as separate timeline
segments, no ad signals in light DOM — see extension README live
findings) and any Hulu playback.

**Update 2026-12-29 (fourth session):** verifier stage wired and
live-tried on both platforms. `filtering/scanner/vlm_verifier.py`
(Ollama `qwen3-vl:2b-instruct`, 1.9GB, ~4.2s/frame @672px on this M1
Pro, structured-JSON severity per category nudity/sexual_activity/
gore/violence + 1-line description, refusal/error => fail-to-review)
and `safety_classifier.py` (OwenElliott ONNX NSFW/NSFL/SFW, ~0.03s/
frame, not yet wired into the sampler). `rules.py` is multi-category
(`category_bars` default {2,2,2,3}, confidence-0 => review,
bar-1 => review; scalar records unchanged). `live_sample.py` gained
`--mode step` (pause-seek 1s steps, drift 0.000 within chunk/asset;
Disney+ chunk-end `ended` rollover fixed but paused-step traverse
loops on short intro chunks — play-through remains the Disney+
positioning method) and VLM triggers (`--vlm-on
suspect|shot|always`, `--audit-every`). Live trials
(`filtering/scanner/runs/trial-report-2026-12-29.md`, gitignored runs/):
Disney+ Tell Me Lies 1x play — VLM descriptions accurate, bed/
kissing scenes surfaced (sex 1-2), swimwear correctly 0, several
NudeNet FPs correctly rejected, but ~4-5s effective spacing still
samples brief exposure sparsely. Peacock Office clean control
perfect (73 samples all-zero). Peacock Oppenheimer: BluRay part
timings in intervals.js do NOT align with the Peacock asset clock
(+202s incl. ad pods; paused stepping appears to skip SSAI pods so
step/play timestamps diverge); one concordant nudity hit in a
play traverse did not reproduce under stepping (likely ad pod).
8B model benchmarked (~16.7s/frame, 5.5GB) — separate-pass only.
Still open: severity calibration on labeled frames (2B over-fires
sex=2 on kissing), safety-classifier sampler wiring, Disney+
step positioning, full-episode slow scan + human verification.
Guest access note: QEMU SSH key lives at `~/.t3/vm-spike-ssh/`
(ephemeral per-session keys from earlier sessions are gone);
`qemu-run.sh` now also hostfwds CDP 9223 but Chrome binds guest
loopback only, so the SSH tunnel on another local port (9224 used
here) is still the working CDP path.

## What is proven (evidence in repo)

1. **Overlay extension blackout works.** MV3 extension in `filtering/filter-extension/`
   blacks out + mutes the Peacock `<video>` during precomputed intervals.
   Verified in a Windows guest Chrome via CDP state (`#bloodclone-overlay`
   display none→block, `video.muted` true→restored) and VNC captures:
   `filtering/windows-vm/evidence/extension-blackout-active.png` (pure black
   video area) vs `extension-restored.png` (clean frame after).
2. **A Windows 11 ARM guest on this Mac can play Peacock DRM.**
   `filtering/windows-vm/evidence/oppenheimer-syncopy.png` (feature frame)
   plus ad frames. Linux guest Chrome fails licensing (second Widevine
   license request → HTTP 400, every title); Windows passes.
3. **The Mac can capture the guest display.** tart's
   `--vnc-experimental` server on the host serves the guest framebuffer;
   `vncdotool capture` frames are non-black for DRM video (no FairPlay
   capture blackout on this path, unlike ScreenCaptureKit/ReplayKit).

## Repo map (this branch)

- `extension/` — MV3 overlay extension (the portable piece; works in any
  desktop Chrome, guest or host). Start here.
- `windows-vm/` — automation used for the proof: `get_iso.py`
  (Microsoft ISO via their connector API), CDP sign-in/nav scripts
  (`cdp_login_host.py`, `cdp_nav_host.py`, `cdp_load_ext.py`), `vnc_key.py`
  (raw RFB key injection), `run-chrome-ext.bat` (guest Chrome launcher),
  `build_vz_bundle.py` (superseded raw-VZ path, reference only).
- `windows-vm/vzrunner/` — raw Swift Virtualization runner. Boots and
  validates but halts at the ISO "press any key" prompt (no public
  key-injection API). Superseded by tart; kept as reference.
- `windows-vm/build-tart.sh` — clones+builds the tart fork that works
  (below), pinned commit, codesigns with `entitlements.plist`.
- `gateway/` — alternative architecture scaffold: Blood skip-engine
  (`blood-core/`, loopback `127.0.0.1:8765` contract documented at the top
  of `main.blood`), mitmproxy addon (`proxy/`, observe/rewrite modes,
  never-modify DRM guard), status webclient (`webclient/`). The Phase-0
  spike checklist for it lived in the originating scratch workspace as
  `SPIKE.md` (questions: does iPhone Safari traffic route through the
  proxy, playlist shape, asset identification, hand-drop-segment test,
  SSAI ad mapping). Not yet run against real Peacock traffic.
- `windows-vm/evidence/` — proof frames (re-capture fresh ones when
  reproducing; old ones may show account chrome).

## Architecture options (pick one to productize)

| Route | Status | Watch on | Notes |
|---|---|---|---|
| Desktop extension (this repo `extension/`) | **Proven in guest; same code on host Chrome** | Mac/desktop browser | Simplest. Needs interval DB + ad-drift handling. PiP/casting bypass. |
| Windows guest (tart fork) + VNC restream | **Proven playback+capture** | iPhone/TV via restream | Only route that puts a censored picture on a phone. Needs audio solution (see below) + VNC/WebRTC viewer. Private-API tart fork is fragile. |
| Gateway skip (Blood + mitmproxy, Safari client) | Scaffold only | iPhone Safari | Segment *skip* not blackout; CA+proxy setup on iPhone; SSAI mapping is the hard part. |

Dead ends (do not repeat): Linux guest (license 400); QEMU+HVF Windows
(boot manager spins at TianoCore logo); raw Swift VZ runner (halts at
press-any-key); ScreenCaptureKit/ReplayKit on iOS/macOS (read-only taps,
FairPlay frames black, no write-back); `WKWebView` overlay over the
Peacock app (no cross-app overlay API on iOS).

## Reproduce the proof

### A. Desktop extension (fastest loop)

1. Chrome → `chrome://extensions` → Developer mode → Load unpacked →
   select `filtering/filter-extension/`.
2. Open a Peacock playback URL with `?bloodclone-test=1` appended.
   Within ~10s of playback starting, video should black out + mute for
   20s, then restore. (Test interval anchors at first *playing* frame.)
   The same test applies to Disney+ `/play/<uuid>` and Hulu
   `/watch/<uuid>` URLs — check the console `[bloodclone] init` log
   for the resolved `assetId`.
3. Real intervals: edit `filtering/filter-extension/intervals.js`
   (`BLOODCLONE_INTERVALS[assetUuid] = [{start, end}, ...]`, content-time
   seconds; asset UUID is the UUID path segment in
   `/watch/playback/vod/_/<uuid>`), reload extension.

### B. Windows guest via tart fork (phone/TV path)

Prereqs: Apple Silicon Mac, Xcode CLT (`swiftc`), tart fork built below.
All commands run on the Mac host; guest IP comes from `tart ip win11`
(VZ NAT, host-only bridge network).

```sh
# 0. Build tart fork from source (pinned commit, codesigned)
filtering/windows-vm/build-tart.sh        # binary: ~/.cache/syft-tart-src/.build/release/tart

# 1. Get Windows 11 ARM64 ISO (tokenized Microsoft API flow; URL never printed)
python3 filtering/windows-vm/get_iso.py ~/Win11.iso   # ~8.5 GB, prints SHA256

# 2. Create + run the guest (unattended DISM install, ~12 min)
export TART_HOME=$PWD/filtering/windows-vm/tart-home   # gitignored
$TART create win11 --from-iso ~/Win11.iso --disk-size 64
nohup $TART run win11 --vnc-experimental > tart-run.log 2>&1 &
$TART ip win11   # guest IP on 192.168.64.0/24
```

Guest hardening — order matters (learned the hard way):

1. SSH in with the fork image's documented default guest login
   (see upstream blog/README; host-only NAT address, still rotate it).
2. **First** install your SSH pubkey
   (`C:\ProgramData\ssh\administrators_authorized_keys`, restrict ACLs),
   verify key login.
3. **Then** rotate the password to an *alphanumeric-only* generated one
   (`net user admin <pwd>`); a symbol-leading generated password silently
   mismatched once and locked us out (guest had to be recreated).
   Verify both key and password logins before proceeding.
4. Install Chrome ARM64: `winget install --id Google.Chrome -e --silent
   --accept-package-agreements --accept-source-agreements --source winget`
   (Windows cmd separators are `&`, not `;`).

Browser automation (guest Chrome must run in the interactive session):

```sh
# Launch Chrome with remote debugging via a scheduled task (/IT) running
# filtering/windows-vm/run-chrome-ext.bat copied into the guest, then:
ssh -N -L 9223:127.0.0.1:9222 admin@<guest-ip> &          # CDP tunnel
CDP_PORT=9223 python3 filtering/windows-vm/cdp_load_ext.py 'C:\Users\admin\bloodclone-extension'
#   (Chrome 159 ignores --load-extension; loadUnpacked needs
#    --enable-unsafe-extension-debugging, already in the .bat)
SPIKE_EMAIL_FILE=<secret-file> SPIKE_PASS_FILE=<secret-file> \
  CDP_PORT=9223 python3 filtering/windows-vm/cdp_login_host.py --fill
CDP_PORT=9223 python3 filtering/windows-vm/cdp_nav_host.py video  # probe: t/muted/overlay
```

For Disney+/Hulu in the guest instead of Peacock: set
`SPIKE_START_URL=https://www.disneyplus.com/` (or `https://www.hulu.com/`)
for `cdp_login_host.py --fill` (email → Continue → password staged flow;
the script now also clicks Disney+'s "Enter password instead" when it
defaults to the passwordless code branch — complete any remaining
one-time-code/2FA step manually in the guest), and pick the
profile with `cdp_nav_host.py clicktext <profile-name>` — the `profile`
command is Peacock-specific. `cdp_nav_host.py goto
https://www.disneyplus.com/play/<uuid>` then drives playback; the
extension manifest already matches all three services.

Credentials: never put them in chat, code, or this repo. Use a private
secret-input mechanism (one-use owner-only files) and pass *paths* via
env vars as above; scripts read values in-process and never print them.
Peacock may still throw 2FA/CAPTCHA — that step is the account owner's.

VNC capture/keys (port+password are printed in tart-run.log on start):

```sh
pip install --user vncdotool
vncdotool -p <vnc-password> -s 127.0.0.1::<vnc-port> capture /tmp/shot.png
vncdotool -p <vnc-password> -s 127.0.0.1::<vnc-port> key return   # etc.
```

### C. Gateway scaffold (`filtering/gateway/`)

```sh
cd filtering/gateway/blood-core && blood check && blood test   # Blood toolchain pin in package.blood; run `blood guide` first
cd ../proxy && BLOODCLONE_MODE=observe mitmdump -s addon.py --listen-port 8080  # Phase-0 data collection
cd ../webclient && python3 serve.py   # status page on 127.0.0.1:8000
```

Contract is documented at the top of `blood-core/main.blood`
(`POST /rewrite`, `GET /health` on 127.0.0.1:8765; TLS termination is
mitmproxy's job, never Blood's).

## Next steps (prioritized)

1. **Interval DB pipeline (offline, on the Mac).** For a title's exact
   Peacock asset: PySceneDetect keyframes → cheap local NSFW classifier
   (NudeNet ONNX/CoreML, low threshold) → verifier on suspicious frames
   only (local MLX-VLM; TypeSafe Jev is the cloud alternative — typed
   probabilities but frames leave the machine and vision is experimental)
   → deterministic rule layer (thresholds, hysteresis, merge, pad;
   fail-to-review on error) → `[{start,end}]` content-time intervals.
   Validate precision/recall on a labeled set incl. swimwear, statuary/
   art, medical, breastfeeding edge cases before trusting any tier.
   Key intervals by asset UUID; extension reads them from bundled
   `intervals.js` today — decide distribution (bundled per release vs
   fetched JSON from a Syft Watching Pages endpoint vs storage sync).
2. **Ad-pod timeline mapping.** Peacock SSAI ads are stitched into the
   same `<video>` timeline, so `currentTime` drifts by cumulative ad
   duration (varies per session/tier). Prototype ignores this; production
   needs ad-break detection (player DOM/state) and content-time mapping
   in the single `isIntervalActive(t)` hook. Padding alone will leak.
3. **Extension hardening.** Verify fullscreen (overlay appends to player
   container — confirm on real player), disclose PiP/casting bypass,
   decide fail-open vs fail-black when position is unknown, handle
   subtitles inside the blackout region, multi-track audio.
4. **Phone/TV viewing path.** Restream the guest display to iPhone
   Safari (noVNC/websockify in front of tart's VNC, or WebRTC capture of
   the VNC frames). **Audio is the open blocker**: VZ Windows guests have
   no working sound device (virtio-sound has no Windows driver in this
   setup); investigate guest audio capture vs Mac-side audio from the
   same session, or accept muted viewing. Latency budget matters here.
   - *Update 2026-12-28:* the noVNC remote-desktop restream was tried and
   **rejected** — the phone needs a playable stream, not remote control.
   Replacement: Blood-language RFB capture (`filtering/broadcast/blood-stream/`) feeding
   ffmpeg → rolling HLS (2s segments, last 3 kept) served on the Mac's
   Tailscale IP, played by a plain `<video>` in iPhone Safari
   (`filtering/broadcast/stream.sh` + `player.html`). **Verified live
   2026-12-28:** Blood capture (DES auth, pseudo-encoding announcement
   required by tart, incremental refresh) → advancing playlist over HTTP
   on the Tailscale IP; `blood check`/`blood test` green (15 tests). A
   Python prototype of the same pipeline is retained as fallback. Note
   tart picks a fresh VNC port + password per run — pass both to
   `stream.sh` (see `filtering/broadcast/blood-stream/README.md`). Broadcast is
   live-only — segments roll-delete, nothing recorded. Audio update:
   guest-side solved by switching the bridge VM to QEMU/UTM (Intel HDA
   inbox driver; tart's virtio-sound path wedges Chrome unmuted via the
   only available community driver) — phone audio now only awaits the
   host Microphone TCC grant for capture (`--audio-device` is wired).
   Extension hardening also verified live this
   session via CDP DOM/state probes only (new build: PiP disabled, test
   blackout activates/restores); the ad-signal heuristic still awaits a
   real ad pod to confirm against.
5. **Architecture decision.** Desktop extension (simplest, Mac-only) vs
   VM restream (phone/TV, fragile private-API tart fork, macOS-27-only)
   vs gateway skip (iPhone-native Safari, CA/proxy setup, skip≠blackout).
   Weigh against Syft Watching's router-allowlist model (`README.md`):
   the extension may ultimately ship as the family browser extension with
   intervals served from Pages, VM only as a personal/phone bridge.
6. **Gateway spike (only if route 5 picks it).** Run the Phase-0 gates:
   iPhone Safari traffic actually proxied (QUIC bypass?), playlist
   anatomy, asset identification from URLs, hand-drop one segment range
   cleanly, EXTINF lockstep across variants, SSAI mapping cost.
7. **Legal/product review before real distribution.** Peacock terms
   prohibit code insertion/capture/retransmission; personal-use sideload
   is the current posture (not legal advice). Windows on Apple silicon
   licensing is also Microsoft-restricted (Parallels-authorized only) —
   the tart guest is a personal proof, not a distributable appliance.

## Security / hygiene notes

- **Never record the movie.** No screencast-to-file, no frame grabs for
  retention, no video files in this repo (audited: none tracked).
  Live broadcast capture to the owner's own devices over Tailscale
  (step 4 restream) is fine — frames forwarded in memory, nothing
  stored. Verification should prefer CDP DOM/state probes over captures.
- Never commit: Windows ISOs, VM disks/images, tart-home, Chrome
  profiles, SSH keys, password files, recording logs with account data.
  `.gitignore` covers the local artifact dirs; double-check `git status`.
- Guest VMs live only on the Mac's host-only NAT (192.168.64.0/24).
  Rotate the tart image's default guest password (pubkey-first, above).
- Evidence screenshots can contain account UI (profile names, save-
  password bubbles with the account email). Re-capture clean frames
  before sharing beyond the family.
- Secret files from private input expire (~24h); re-request rather than
  persisting copies. Scripts must keep the "read in-process, never print"
  property.
