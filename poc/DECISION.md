# Architecture decision (POC next-steps step 5) — 2026-12-28

## Decision

**Desktop extension is the primary route.** The proven pieces
(overlay blackout in guest Chrome, same code on host Chrome) productize
there first: interval pipeline → bundled intervals → ad-drift-tolerant
content-time mapping → hardening. This also fits Syft Watching's model
(`README.md`): the extension is the family browser extension, the router
allowlist stays the network gate.

**Interval distribution: bundled generated `intervals.js` for now.**
The offline pipeline emits a JS fragment per asset; pasting it into
`poc/extension/intervals.js` is the release step. No network requests,
no new `host_permissions`, works offline. Revisit a Pages-hosted JSON
fetch (with bundled fallback + storage cache) only when the asset count
or family-device count makes manual bundling the bottleneck — that
trigger, not a calendar date, is the decision point. `chrome.storage`
override already exists as the forward-compatible seam.

**Windows-guest VM: personal phone/TV bridge only, not a product.**
Playback + capture are proven, but audio through the guest is an open
blocker, the tart fork uses private APIs on a macOS-27-only path, and
Windows-on-Apple-silicon licensing restricts distribution to
Parallels-authorized channels. Keep it as the experimental bridge;
do not build the product on it. Phone viewing is a playable HLS
stream in Safari (`poc/blood-stream/`, Blood RFB capture → ffmpeg →
rolling HLS), **not** a noVNC remote-desktop session — a remote
control of the box was tried and rejected. Live broadcast to the
owner's own devices only; never recorded.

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
  silently dropped and never auto-trusted (see `poc/pipeline/`).

## Legal / product posture (step 7, not legal advice)

Personal-use sideload only. Peacock's terms prohibit code
insertion/capture/retransmission; nothing here is distributable as a
service. The VM guest is likewise a personal proof, not an appliance.
Real distribution needs a proper legal review first — this note
records posture, not permission.
