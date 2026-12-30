# Architecture decision (POC next-steps step 5) — 2026-12-28

**Update 2026-12-29 — three products.** The POC is now organized as
three standalone products (`filtering/README.md`): filter extension
(product 1, primary, unchanged), broadcast VM→HLS (product 2,
personal bridge, unchanged), scanner (product 3: VM Chrome → local
LLM classification → filter files). Distribution decision below is
superseded in one respect: the bundled `intervals.js` fragment is
now the *fallback/seed*; the normal path is a **filter file**
(`filtering/filter-file/SPEC.md` — Clean Movie Night-compatible
`cleanstream-filter` JSON + `.skp`/`.mcf` exports) imported on the
extension's Options page, or pushed into the live guest extension
with `filtering/windows-vm/update_intervals.py --filter`. Fail policy
below applies to product 1 only.

## Decision

**Desktop extension is the primary route.** The proven pieces
(overlay blackout in guest Chrome, same code on host Chrome) productize
there first: interval pipeline → bundled intervals → ad-drift-tolerant
content-time mapping → hardening. This also fits Syft Watching's model
(`README.md`): the extension is the family browser extension, the router
allowlist stays the network gate.

**Interval distribution: bundled generated `intervals.js` for now.**
The offline pipeline emits a JS fragment per asset; pasting it into
`filtering/filter-extension/intervals.js` is the release step. No network requests,
no new `host_permissions`, works offline. Revisit a Pages-hosted JSON
fetch (with bundled fallback + storage cache) only when the asset count
or family-device count makes manual bundling the bottleneck — that
trigger, not a calendar date, is the decision point. `chrome.storage`
override already exists as the forward-compatible seam.

**Windows-guest VM: personal phone/TV bridge only, not a product.**
Phone viewing is a playable HLS stream in Safari (`filtering/broadcast/blood-stream/`,
Blood RFB capture → ffmpeg → rolling HLS), **not** a noVNC
remote-desktop session — a remote control of the box was tried and
rejected. Live broadcast to the owner's own devices only; never
recorded.

VM update 2026-12-28: **QEMU/UTM is now the primary VM**
(`host/qemu-run.sh` boots a copy of the tart-installed disk with
virtio-gpu + Intel HDA audio). Why: tart/VZ presents virtio-sound,
for which only a community test-signed driver exists — installed and
proven to wedge Chrome playback the moment audio renders (muted
plays, unmuted freezes <1s, reproduced 3×). Intel HDA uses Windows'
inbox driver: unmuted playback advances in real time, DRM frames
render non-black, and the Blood RFB client captures QEMU's VNC
server unchanged. Tart remains the muted fallback. Still open for
phone audio: host-side capture needs the macOS Microphone TCC grant
for the hosting app (a GUI click; no CLI grant exists), after which
`stream.sh --audio-device "Background Music"` muxes AAC live.
Licensing note stands: Windows-on-Apple-silicon distribution is
Parallels-authorized only; this remains a personal bridge either way.

**Gateway skip (Blood + mitmproxy): deferred.** Scaffold only. It
skips segments rather than blacking out, needs CA/proxy setup on the
iPhone, and its Phase-0 gates (Safari traffic actually proxied, QUIC
bypass, playlist anatomy, SSAI mapping cost) are unrun. Revisit only
if a phone-native Safari route becomes a hard requirement and the
extension route cannot cover the devices that matter.

## Fail policy (extension)

- Known asset, intervals exist, position unknowable → **fail black**.
  A leaked frame is the failure this product exists to prevent.
- Asset with no intervals → **fail open** (never black out a whole
  movie we have no data for).
- Paused inside an interval → stays blacked out (the still frame is
  the leak). Ended → restore.
- Pipeline errors/uncertainty → **fail to review queue**, never
  silently dropped and never auto-trusted (see `filtering/scanner/`).

## Legal / product posture (step 7, not legal advice)

Personal-use sideload only. Peacock's terms prohibit code
insertion/capture/retransmission; nothing here is distributable as a
service. The VM guest is likewise a personal proof, not an appliance.
Real distribution needs a proper legal review first — this note
records posture, not permission.
