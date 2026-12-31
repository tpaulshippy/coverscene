#!/bin/sh
# Broadcast the tart guest display as a playable HLS stream on Tailscale.
#
#   sh filtering/broadcast/stream.sh [vnc-port] [tart-log]
#
# Open http://<tailscale-ip>:8080/ in iPhone Safari: a normal <video>
# stream (HLS), not a remote desktop. Nothing is recorded: ffmpeg keeps
# only the last 8 segments (rolling window) and this script deletes the
# segment buffer on exit.
#
# Audio: guest sound comes from tart's virtio-sound pass-through (needs
# the community viosnd driver + test-signing in the guest -- see
# blood-stream README) and is captured on the host via the
# "Background Music" virtual device (AUDIO_DEVICE env, default on;
# set AUDIO_DEVICE= for video-only). Requires Microphone permission
# for the hosting app (T3 Code) in System Settings > Privacy &
# Security > Microphone -- macOS offers no CLI grant for this.
#
# Requires: Blood toolchain (blood build), ffmpeg.
set -eu

VNC_PORT="${1:-57679}"
TART_LOG="${2:-$HOME/.t3/scratch/2026-12-28-plan-a-clone-of-vidangel-8318c56c/vm-spike/windows/tart-run2.log}"
TS_IP="$(tailscale ip -4 2>/dev/null | head -1)"
SERVE_DIR="${SERVE_DIR:-$HOME/.cache/syft-restream/hls-live}"
HTTP_PORT="${HTTP_PORT:-8080}"
HERE="$(cd "$(dirname "$0")" && pwd)"
BLOOD_DIR="$HERE/blood-stream"
BLOOD_BIN="${BLOOD_STREAM_BIN:-$BLOOD_DIR/blood_stream}"

[ -n "$TS_IP" ] || { echo "no Tailscale IPv4 found" >&2; exit 2; }
[ -f "$TART_LOG" ] || { echo "tart log not found: $TART_LOG (pass as arg 2)" >&2; exit 2; }
[ -d "$BLOOD_DIR" ] || { echo "blood-stream package not found: $BLOOD_DIR" >&2; exit 2; }

# Build the Blood capture program (incremental; a no-op when fresh).
(cd "$BLOOD_DIR" && blood build >/dev/null)

mkdir -p "$SERVE_DIR/hls"
cp "$HERE/player.html" "$SERVE_DIR/index.html"
rm -f "$SERVE_DIR/hls"/*.ts "$SERVE_DIR/hls/index.m3u8"

python3 "$HERE/serve_nocache.py" --bind "$TS_IP" --directory "$SERVE_DIR" --port "$HTTP_PORT" >/dev/null 2>&1 &
SERVER_PID=$!
GUARD_PID=""
TUNNEL_PID=""
cleanup() {
  [ -n "$TUNNEL_PID" ] && kill "$TUNNEL_PID" 2>/dev/null || true
  [ -n "$GUARD_PID" ] && kill "$GUARD_PID" 2>/dev/null || true
  kill "$SERVER_PID" 2>/dev/null || true
  rm -f "$SERVE_DIR/hls"/*.ts "$SERVE_DIR/hls/index.m3u8"
}
trap cleanup EXIT INT TERM

AUDIO_DEVICE="${AUDIO_DEVICE-Background Music}"
# Capture rate: 20fps default (10fps looks like freeze-step judder in
# motion). The capture loop ticks anchored at this rate and ffmpeg
# stamps frames by count at the same rate, so delivery must keep up;
# verified 20fps holds 2.00s segment cadence. FPS= to override.
FPS="${FPS-20}"
# Crop the broadcast to the streaming video area only (not the whole guest
# desktop). Computes the rect over CDP at startup; on any failure it
# falls back to full-frame. CROP=0 disables. Restart this script after
# moving/resizing/maximizing the guest Chrome window.
CROP_FILE="$SERVE_DIR/crop.json"
rm -f "$CROP_FILE"
# CDP goes over the SSH tunnel on 9224 (ssh -N -L 9224:127.0.0.1:9222 to the
# guest, as scan_title.sh sets up) -- the QEMU hostfwd on 9223 wedges and
# accepts connections it never answers. CDP_PORT env overrides the port.
# A standalone broadcast must not assume a scan already started the
# tunnel: create and verify it here (same guest SSH endpoint/key as
# scan_title.sh; VM_SSH_KEY overrides the key path). A pre-existing
# tunnel is left running on our exit; one we start is killed by the
# cleanup trap. This is best-effort -- the VNC stream itself does not
# need CDP, and crop/tab-guard fall back when it is unavailable.
CDP_PORT="${CDP_PORT:-9224}"
cdp_up() { curl -s -m 3 "http://127.0.0.1:$CDP_PORT/json/list" >/dev/null 2>&1; }
if ! cdp_up; then
  SSH_KEY="${VM_SSH_KEY:-$HOME/.t3/vm-spike-ssh/id_ed25519}"
  if [ -f "$SSH_KEY" ]; then
    ssh -N -L "$CDP_PORT":127.0.0.1:9222 -o IdentitiesOnly=yes \
      -o ServerAliveInterval=15 -i "$SSH_KEY" -p 2222 admin@127.0.0.1 \
      >/dev/null 2>&1 &
    TUNNEL_PID=$!
    sleep 3
  else
    echo "cdp: no SSH key at $SSH_KEY (VM_SSH_KEY=... to override); cannot start the $CDP_PORT tunnel" >&2
  fi
fi
if ! cdp_up; then
  echo "cdp: tunnel on $CDP_PORT not up; crop/tab-guard unavailable, streaming full frame" >&2
fi
if [ "${CROP:-1}" != "0" ]; then
  if CDP_PORT="$CDP_PORT" python3 "$HERE/crop_rect.py" --out "$CROP_FILE" 2>/dev/null; then
    echo "crop: $(cat "$CROP_FILE")"
  else
    echo "crop: rect unavailable, streaming full frame" >&2
    rm -f "$CROP_FILE"
  fi
fi

# Tab guard: the broadcast shows whatever tab is foreground in the
# guest window, so keep the player tab fronted (and spare
# about:blank tabs closed) for the whole stream. TAB_GUARD=0 disables.
# Skipped if one is already running (e.g. started by scan_title.sh);
# a pre-existing guard is left running on our exit, not killed.
if [ "${TAB_GUARD:-1}" != "0" ] && ! pgrep -f "tab_guard.py" >/dev/null 2>&1; then
  CDP_PORT="$CDP_PORT" python3 "$HERE/../windows-vm/tab_guard.py" \
    --vnc-port "$VNC_PORT" --vnc-password-file "$TART_LOG" &
  GUARD_PID=$!
fi

echo "stream: http://$TS_IP:$HTTP_PORT/  (iPhone Safari, live broadcast only)"
# No exec: the EXIT trap must run to stop the server and drop segments.
set -- --vnc-port "$VNC_PORT" --password-file "$TART_LOG" --hls-dir "$SERVE_DIR/hls"
[ -n "$AUDIO_DEVICE" ] && set -- "$@" --audio-device "$AUDIO_DEVICE"
[ -n "$FPS" ] && set -- "$@" --fps "$FPS"
[ -f "$CROP_FILE" ] && set -- "$@" --crop-file "$CROP_FILE"
"$BLOOD_BIN" "$@"
