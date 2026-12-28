#!/bin/sh
# DEPRECATED (2026-12-28): noVNC remote-desktop viewing was rejected --
# the phone needs a playable stream, not remote control. Use stream.sh
# (Blood RFB capture -> HLS) instead. Kept for guest control/lockouts.
# Live-broadcast the tart guest display to a phone/TV browser over Tailscale.
#
#   sh poc/windows-guest/host/restream.sh [vnc-port] [listen-ip] [listen-port]
#
# Serves noVNC (websockify) bound to this Mac's Tailscale IPv4 only, proxying
# websockets to tart's --vnc-experimental server on loopback. Open
# http://<tailscale-ip>:6080/vnc.html on the phone (same tailnet), tap
# Connect, enter the VNC password from tart-run.log if prompted.
#
# GUARDRAIL: this is live broadcast only. Frames are forwarded in memory to
# connected viewers; nothing is recorded, written to disk, or retained.
# Do not add screencast/file capture -- recording the movie is illegal.
# Audio: VNC carries no audio and the guest has no sound device yet, so
# viewing is muted (POC-NEXT-STEPS step 4 remains open for audio).
set -eu

VNC_PORT="${1:-57679}"
TS_IP="${2:-$(tailscale ip -4 2>/dev/null | head -1)}"
HTTP_PORT="${3:-6080}"
NOVNC_DIR="${NOVNC_DIR:-$HOME/.cache/syft-restream/noVNC}"
WEBSOCKIFY="$(command -v websockify || echo "$HOME/.local/bin/websockify")"

[ -n "$TS_IP" ] || { echo "no Tailscale IPv4; pass listen-ip as arg 2" >&2; exit 2; }
[ -f "$NOVNC_DIR/vnc.html" ] || {
  echo "noVNC checkout missing at $NOVNC_DIR" >&2
  echo "  git clone --depth 1 https://github.com/novnc/noVNC $NOVNC_DIR" >&2
  exit 2
}

echo "restream: http://$TS_IP:$HTTP_PORT/vnc.html  ->  127.0.0.1:$VNC_PORT (live only, no recording)"
exec "$WEBSOCKIFY" --web "$NOVNC_DIR" "$TS_IP:$HTTP_PORT" "127.0.0.1:$VNC_PORT"
