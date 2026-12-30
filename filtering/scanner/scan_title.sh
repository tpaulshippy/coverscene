#!/bin/sh
# Scan-a-title driver: preflight (VM/SSH/tunnel/Chrome/Ollama/control) ->
# navigate + profile -> position -> localize pass -> report/fragment.
# See SCAN-TITLE.md for the full workflow, refinement steps it does NOT
# automate, and the player quirks behind every choice here.
#
# Usage:
#   ./scan_title.sh --slug SLUG --service peacock|disney --url URL --profile NAME
#
# Env knobs: VM_SSH_KEY, CDP_PORT (9224), SCAN_SECONDS (0 = to asset end;
# required for disney play pass), SCAN_STEP_S (5), SCAN_RATE (2, disney play).
set -eu

SLUG="" SERVICE="peacock" URL="" PROFILE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --slug) SLUG=$2; shift 2 ;;
    --service) SERVICE=$2; shift 2 ;;
    --url) URL=$2; shift 2 ;;
    --profile) PROFILE=$2; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
[ -n "$SLUG" ] && [ -n "$URL" ] || {
  echo "usage: scan_title.sh --slug SLUG --service peacock|disney --url URL [--profile NAME]" >&2; exit 2; }

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
SSH_KEY="${VM_SSH_KEY:-$HOME/.t3/vm-spike-ssh/id_ed25519}"
CDP_PORT="${CDP_PORT:-9224}"
SCAN_SECONDS="${SCAN_SECONDS:-0}"
SCAN_STEP_S="${SCAN_STEP_S:-5}"
SCAN_RATE="${SCAN_RATE:-2}"
TS_IP=$(tailscale ip -4 2>/dev/null | head -1 || true)
[ -n "$TS_IP" ] || TS_IP=127.0.0.1
CONTROL="http://$TS_IP:8081"
RUNS=filtering/scanner/runs
mkdir -p "$RUNS"

log() { printf '[scan] %s\n' "$*"; }
die() { printf '[scan] ERROR: %s\n' "$*" >&2; exit 1; }
gssh() { ssh -o BatchMode=yes -o ConnectTimeout=15 -o IdentitiesOnly=yes \
  -o LogLevel=ERROR -i "$SSH_KEY" -p 2222 admin@127.0.0.1 "$1"; }
cdp_up() { curl -s -m 3 "http://127.0.0.1:$CDP_PORT/json/list" >/dev/null 2>&1; }
state_json() { curl -s -m 30 "$CONTROL/state" || true; }

# --- preflight: VM -----------------------------------------------------------
if ! pgrep -f qemu-system-aarch64 >/dev/null 2>&1; then
  log "booting guest VM (log: $RUNS/vm.log)"
  nohup sh filtering/windows-vm/qemu-run.sh >"$RUNS/vm.log" 2>&1 &
fi
log "waiting for guest SSH"
_ok=""
for _i in $(seq 1 40); do
  if gssh hostname >/dev/null 2>&1; then _ok=1; break; fi
  sleep 8
done
[ -n "$_ok" ] || die "guest SSH never came up (key: $SSH_KEY)"
log "guest SSH ok"

# --- preflight: CDP tunnel + Chrome ------------------------------------------
if ! cdp_up; then
  log "starting CDP tunnel on $CDP_PORT"
  nohup ssh -N -L "$CDP_PORT":127.0.0.1:9222 -o IdentitiesOnly=yes \
    -o ServerAliveInterval=15 -i "$SSH_KEY" -p 2222 admin@127.0.0.1 \
    >"$RUNS/tunnel.log" 2>&1 &
  sleep 3
fi
if ! cdp_up; then
  log "launching guest Chrome via spikechrome task"
  gssh "schtasks /create /tn spikechrome /tr C:\\Users\\admin\\run-chrome-ext.bat /sc once /st 00:00 /it /f" >/dev/null 2>&1 || true
  gssh "schtasks /run /tn spikechrome" >/dev/null 2>&1 || true
  _ok=""
  for _i in $(seq 1 20); do
    if cdp_up; then _ok=1; break; fi
    sleep 3
  done
  [ -n "$_ok" ] || die "guest Chrome CDP never came up on $CDP_PORT"
fi
log "CDP up on $CDP_PORT"

# --- preflight: tab guard -------------------------------------------------------
# Keeps the player tab foreground in the guest window (a stray
# about:blank covering it would silently corrupt CDP screenshots'
# meaning and any concurrent phone stream). TAB_GUARD=0 disables.
if [ "${TAB_GUARD:-1}" != "0" ] && ! pgrep -f "tab_guard.py" >/dev/null 2>&1; then
  log "starting tab guard (log: $RUNS/tab_guard.log)"
  CDP_PORT="$CDP_PORT" nohup python3 filtering/windows-vm/tab_guard.py \
    --vnc-port "${VNC_PORT:-5901}" \
    >"$RUNS/tab_guard.log" 2>&1 &
  sleep 1
fi
log "tab guard ok"

# --- preflight: Ollama model + control server --------------------------------
if command -v ollama >/dev/null 2>&1; then
  ollama list 2>/dev/null | grep -q 'qwen3-vl:2b-instruct' \
    || { log "pulling qwen3-vl:2b-instruct"; ollama pull qwen3-vl:2b-instruct >/dev/null; }
else
  log "WARNING: ollama not found; VLM verifier will fail to review queue"
fi
if ! curl -s -m 3 "$CONTROL/state" >/dev/null 2>&1; then
  log "starting control server on $CONTROL"
  CDP_PORT="$CDP_PORT" nohup python3 filtering/broadcast/control_server.py \
    --bind "$TS_IP" --port 8081 >"$RUNS/control.log" 2>&1 &
  sleep 3
fi
log "control server ok"

# --- navigate + profile --------------------------------------------------------
log "navigating guest Chrome to $URL"
CDP_PORT="$CDP_PORT" python3 filtering/windows-vm/cdp_nav_host.py goto "$URL" >/dev/null 2>&1 || true
sleep 8
if [ -n "$PROFILE" ]; then
  log "selecting profile: $PROFILE"
  if [ "$SERVICE" = peacock ] && [ "$PROFILE" = "Account Holder" ]; then
    CDP_PORT="$CDP_PORT" python3 filtering/windows-vm/cdp_nav_host.py profile >/dev/null 2>&1 || true
  else
    CDP_PORT="$CDP_PORT" python3 filtering/windows-vm/cdp_nav_host.py clicktext "$PROFILE" >/dev/null 2>&1 || true
  fi
  sleep 8
fi
curl -s -m 30 -X POST "$CONTROL/play" >/dev/null 2>&1 || true
_ok=""
for _i in $(seq 1 20); do
  if state_json | grep -q '"paused": false'; then _ok=1; break; fi
  sleep 3
done
[ -n "$_ok" ] || log "WARNING: player not confirmed playing; scan may record pauses"
log "player playing: $(state_json | python3 -c 'import sys,json; s=json.load(sys.stdin); print(s.get("title"), "t=", s.get("t"))' 2>/dev/null || echo '?')"

# --- position + clock offset ---------------------------------------------------
OFFSET=0
if [ "$SERVICE" = peacock ]; then
  # Player-native bar seek near the start (raw currentTime seeks wedge
  # this player); step mode then enters continuously from there.
  curl -s -m 60 -X POST "$CONTROL/seek?pres=5" >/dev/null 2>&1 || true
  sleep 2
  OFFSET=$(state_json | python3 -c '
import sys, json
s = json.load(sys.stdin)
d, pm = s.get("dur"), s.get("pres_max")
print((d - pm) if (d and pm) else 0)' 2>/dev/null || echo 0)
  log "asset-content offset: ${OFFSET}s (dur - pres_max)"
elif [ "$SCAN_SECONDS" = 0 ]; then
  die "disney play pass needs SCAN_SECONDS (play mode has no ended-stop); set e.g. SCAN_SECONDS=3600"
fi

# --- localize pass -------------------------------------------------------------
FRAMES="$RUNS/$SLUG-localize.frames.jsonl"
SECONDS_ARG=""
[ "$SCAN_SECONDS" != 0 ] && SECONDS_ARG="--seconds $SCAN_SECONDS"
log "localize pass -> $FRAMES (frames in RAM only; records flushed per sample)"
if [ "$SERVICE" = peacock ]; then
  CDP_PORT="$CDP_PORT" python3 filtering/scanner/live_sample.py \
    --mode step --step-s "$SCAN_STEP_S" --vlm-on suspect --audit-every 20 \
    $SECONDS_ARG --out "$FRAMES"
else
  CDP_PORT="$CDP_PORT" python3 filtering/scanner/live_sample.py \
    --mode play --rate "$SCAN_RATE" --interval 0.5 --vlm-on suspect \
    --audit-every 15 $SECONDS_ARG --out "$FRAMES"
fi

# --- report --------------------------------------------------------------------
REPORT_FRAMES="$FRAMES"
if [ "$SERVICE" = disney ]; then
  REPORT_FRAMES="$RUNS/$SLUG-localize.mapped.jsonl"
  log "mapping Disney chunk-local times -> content time"
  python3 filtering/scanner/content_time.py "$FRAMES" --out "$REPORT_FRAMES" || \
    die "content_time.py failed; inspect $FRAMES manually"
  OFFSET=0
fi
python3 filtering/scanner/scan_report.py --frames "$REPORT_FRAMES" --slug "$SLUG" \
  --service "$SERVICE" --url "$URL" --offset "$OFFSET" --out-dir "$RUNS"

log "done. Report: $RUNS/$SLUG-report.md"
log "Asset JSON: $RUNS/$SLUG.asset.json · Fragment: $RUNS/$SLUG.fragment.js"
log "Filter files: $RUNS/$SLUG.syft.json (+ .skp/.mcf) — import via the extension Options page"
log "NEXT (manual): refine hit clusters at --step-s 1 (see SCAN-TITLE.md),"
log "verify windows by watching, THEN promote the filter file. Nothing was applied."
