# Broadcast (product 2) — guest screen → playable HLS on your devices

Runs a Chrome playing a streaming service inside the shared Windows
VM (`../windows-vm/`), captures the guest display, and restreams it
as a rolling HLS feed your phone/TV browser can play natively
(iPhone Safari `<video>` — a playable stream, not a remote desktop;
a noVNC remote-control version was tried and rejected).

This product stands alone as "play anything from the guest Chrome
on a phone". Filtering is **not** built in: broadcast shows whatever
the guest Chrome shows. Load the filter extension
(`../filter-extension/`) in the guest Chrome (via
`../windows-vm/cdp_load_ext.py`) and the broadcast is filtered;
without it, it's a plain restream.

**Live broadcast only.** Segments roll-delete (last 8 kept — a
16-second rolling window so phone players don't race deletion), nothing
is recorded or retained. Verification/cropping prefers CDP state
probes over screenshots (see `../windows-vm/README.md`).

## Run it

Prereqs: the VM up (`../windows-vm/qemu-run.sh`, primary; tart
fallback), guest Chrome launched with `--remote-debugging-port=9222`
(`../windows-vm/run-chrome-ext.bat`), logged into the streaming
service (`cdp_login_host.py`, `cdp_nav_host.py`), `ffmpeg`, the Blood
toolchain (`blood build`), Tailscale on this Mac, and — for audio —
the hosting app's macOS Microphone TCC grant (GUI click; no CLI
grant exists).

```sh
# 1. Start the guest session + navigate to playback (../windows-vm/README.md)
# 2. Crop is computed automatically over CDP at stream start (CROP=0 disables)
sh filtering/broadcast/stream.sh [vnc-port] [tart-log]
#    -> prints http://<tailscale-ip>:8080/  (phone player page + HLS)
# 3. Playback remote (play/pause/seek/episode/rate) on :8081:
CDP_PORT=9224 python3 filtering/broadcast/control_server.py --bind <tailscale-ip>
# (CDP rides the SSH tunnel on 9224, as `scan_title.sh` sets up; the
# QEMU hostfwd on 9223 wedges. For a standalone broadcast with no scan
# running, start the tunnel first -- guest SSH endpoint + key mirror
# scan_title.sh (`VM_SSH_KEY` overrides the key path):
#   ssh -N -L 9224:127.0.0.1:9222 -o IdentitiesOnly=yes \
#     -o ServerAliveInterval=15 \
#     -i "${VM_SSH_KEY:-$HOME/.t3/vm-spike-ssh/id_ed25519}" \
#     -p 2222 admin@127.0.0.1 &)
```

`stream.sh` also starts `../windows-vm/tab_guard.py` (unless
`TAB_GUARD=0` or one is already running): the phone sees whatever tab
is foreground in the guest window, so the guard keeps the player tab
fronted and closes spare blank tabs.

## Pieces

| File | Role |
|---|---|
| `stream.sh` | Orchestrator: build Blood capture, serve player+HLS on the Tailscale IP, crop, tab guard, cleanup on exit |
| `blood-stream/` | Blood-language RFB/VNC client → ffmpeg → rolling HLS (see its README); the capture engine |
| `player.html` | The phone page: `<video>` HLS playback + touch controls calling `control_server.py` |
| `control_server.py` | CDP-backed playback remote (`/state`, `/play`, `/skip`, `/seek`, `/rate`, `/episode`…) on :8081; absolute-position clock. Also borrowed by the scanner for episode/clock positioning — documented dependency |
| `serve_nocache.py` | Static server for player page + segments (no-cache HTML/playlists) |
| `crop_rect.py` | Computes the broadcast crop = the rendered `<video>` rect in guest-display coordinates |
| `test_tracker.py`, `test_control_perf.py` | control_server unit/integration tests |

## Audio

QEMU/UTM guest (Intel HDA inbox driver) is the audio-capable VM —
tart's virtio-sound path wedges Chrome unmuted (see
`../README.md`). Host-side setup, verified live 2026-12-30:
set the macOS default output device to **Background Music** (the
running QEMU follows the default-output switch; sound still passes
through to the speakers), grant the launching app Microphone
permission, then `stream.sh` muxes live AAC by default
(`AUDIO_DEVICE=` for video-only; the capture opens the device as
avfoundation `none:<name>`). `player.html` starts muted (Safari
autoplay policy) and unmutes on the first tap.

## Tests

```sh
python3 -m unittest discover -s filtering/broadcast -p 'test_*.py' -v   # control_server
cd filtering/broadcast/blood-stream && blood check && blood test        # capture engine
```

## Legal posture

Personal live broadcast to the owner's own devices over Tailscale;
nothing stored. Streaming terms generally prohibit capture/
retransmission — personal-use posture only, not legal advice.
