#!/bin/sh
# Scan-a-title driver: preflight (VM/SSH/tunnel/Chrome/Ollama/control) ->
# navigate + profile -> position -> localize pass -> report/fragment ->
# (disney only) automatic refinement pass -> refine report.
# See SCAN-TITLE.md for the full workflow, the refinement steps it does
# NOT automate for peacock, and the player quirks behind every choice here.
#
# AUTO_REFINE: automatic refinement (slow re-scan of flagged windows) is
# part of the disney play-pass scan by default (1); AUTO_REFINE=0
# disables it (localize report only, refine manually per SCAN-TITLE.md).
# Peacock step refinement stays manual regardless.
#
# Usage:
#   ./scan_title.sh --slug SLUG --service peacock|disney --url URL --profile NAME [--captions]
#
# Env knobs: VM_SSH_KEY, CDP_PORT (9224), SCAN_SECONDS (0 = whole episode
# to asset/presentation end; setting it caps active sampling seconds),
# SCAN_STEP_S (1, peacock step pass),
# SCAN_RATE (1, disney play pass; realtime 1x with --interval 0.5: the
# tick sleeps a full interval AFTER capture+score, so interval 1 measured
# ~0.7fps live; 0.5 sustains >=1 frame per content-second).
# The initial localize scan uses no >1x playback speedups; VLM-every-frame
# means wall-clock sampling is VLM-bound (see localize comment below).
# Suspect windows are refined afterwards at half speed with dense frames
# (automatic for disney unless AUTO_REFINE=0; manual for peacock --
# see SCAN-TITLE.md).
set -eu

SLUG="" SERVICE="peacock" URL="" PROFILE="" CAPTIONS=0
while [ $# -gt 0 ]; do
  case "$1" in
    --slug) SLUG=$2; shift 2 ;;
    --service) SERVICE=$2; shift 2 ;;
    --url) URL=$2; shift 2 ;;
    --profile) PROFILE=$2; shift 2 ;;
    --captions) CAPTIONS=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
[ -n "$SLUG" ] && [ -n "$URL" ] || {
  echo "usage: scan_title.sh --slug SLUG --service peacock|disney --url URL [--profile NAME] [--captions]" >&2; exit 2; }

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
SSH_KEY="${VM_SSH_KEY:-$HOME/.t3/vm-spike-ssh/id_ed25519}"
CDP_PORT="${CDP_PORT:-9224}"
SCAN_SECONDS="${SCAN_SECONDS:-0}"
SCAN_STEP_S="${SCAN_STEP_S:-1}"
SCAN_RATE="${SCAN_RATE:-1}"
TS_IP=$(tailscale ip -4 2>/dev/null | head -1 || true)
[ -n "$TS_IP" ] || TS_IP=127.0.0.1
CONTROL="http://$TS_IP:8081"
RUNS=filtering/scanner/runs
mkdir -p "$RUNS"

# --- scan-state file (no-video monitor snapshot) -------------------------------
# live_sample.py maintains this file during the localize pass (after
# each scored sample) and scan_report.py stamps the final "done" state.
# We seed it now (phase preflight, then navigate below) so a monitor
# polling the file sees the scan from the very start. Best-effort: the
# python snippet is guarded with || true and must never fail the scan.
STATE="$RUNS/$SLUG.scan-state.json"
ASSET_ID=$(printf '%s' "$URL" | grep -oE '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}' | head -1 || true)
STATE_SERVICE="$SERVICE"
[ "$STATE_SERVICE" = disney ] && STATE_SERVICE=disneyplus
write_state() {
  python3 - "$STATE" "$SLUG" "$STATE_SERVICE" "$ASSET_ID" "$1" "${2:-}" <<'PYEOF' || true
import json, os, sys
from datetime import datetime, timezone
path, slug, service, asset_id, phase, err = sys.argv[1:7]
now = datetime.now(timezone.utc).isoformat()
state = {}
try:
    with open(path, encoding="utf-8") as fh:
        loaded = json.load(fh)
    if isinstance(loaded, dict):
        state = loaded
except Exception:
    state = {}
state.update({
    "schema": 1,
    "slug": slug,
    "service": service or None,
    "asset_id": asset_id or None,
    "phase": phase,
    "mode": state.get("mode"),
    "started_at": state.get("started_at") or now,
    "updated_at": now,
    "elapsed_s": state.get("elapsed_s", 0),
    "position": state.get("position") or {
        "asset_t": None, "dur": None, "content_t": None,
        "paused": None, "ended": None, "tab_visible": None},
    "counts": state.get("counts") or {
        "samples": 0, "scored": 0, "gated": 0, "vlm_calls": 0, "vlm_errors": 0},
    "current": state.get("current") or {
        "classifier": None, "top_hit": None, "shot": None, "vlm": None},
    "found": state.get("found") or [],
    "error": err or None,
})
parent = os.path.dirname(path)
if parent:
    os.makedirs(parent, exist_ok=True)
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(state, fh, indent=2)
    fh.write("\n")
os.replace(tmp, path)
PYEOF
}
# Best-effort: stamp phase "error" (+ message) into the state file if
# the script fails out. (No-op where ERR traps are unsupported.)
trap 'write_state error "scan_title.sh failed (rc=$?)"' ERR || true
write_state preflight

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
write_state navigate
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

# --- caption pull (--captions) -------------------------------------------------
# Harvest captions + emit a language filter instead of scanning frames
# (see SCAN-TITLE.md). Title is best-effort from the control state.
if [ "$CAPTIONS" = 1 ]; then
  TITLE=$(state_json | python3 -c 'import sys,json; print((json.load(sys.stdin) or {}).get("title") or "")' 2>/dev/null || true)
  log "caption pull -> $RUNS/$SLUG-captions.json (+ .captions.vtt, -language.json)"
  CDP_PORT="$CDP_PORT" python3 filtering/scanner/caption_pull.py --slug "$SLUG" --service "$STATE_SERVICE" --asset-id "$ASSET_ID" --title "$TITLE" --out-dir "$RUNS" --state-file "$RUNS/$SLUG.captions-state.json" || exit $?
  exit 0
fi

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
fi

# --- localize pass -------------------------------------------------------------
# VLM runs on EVERY scored frame on this pass by design (slow; in play
# mode sampling thins to roughly one sample per VLM latency -- accepted
# tradeoff).
FRAMES="$RUNS/$SLUG-localize.frames.jsonl"
SECONDS_ARG=""
[ "$SCAN_SECONDS" != 0 ] && SECONDS_ARG="--seconds $SCAN_SECONDS"
log "localize pass -> $FRAMES (frames in RAM only; records flushed per sample)"
if [ "$SERVICE" = peacock ]; then
  CDP_PORT="$CDP_PORT" python3 filtering/scanner/live_sample.py \
    --mode step --step-s "$SCAN_STEP_S" --vlm-on always --safety on \
    --scan-state "$STATE" --scan-phase localize --scan-slug "$SLUG" \
    --asset-id "$ASSET_ID" --service "$STATE_SERVICE" \
    $SECONDS_ARG --out "$FRAMES"
else
  CDP_PORT="$CDP_PORT" python3 filtering/scanner/live_sample.py \
    --mode play --rate "$SCAN_RATE" --interval 0.5 --vlm-on always \
    --safety on \
    --scan-state "$STATE" --scan-phase localize --scan-slug "$SLUG" \
    --asset-id "$ASSET_ID" --service "$STATE_SERVICE" \
    $SECONDS_ARG --out "$FRAMES"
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
  --service "$SERVICE" --url "$URL" --offset "$OFFSET" --out-dir "$RUNS" \
  --scan-state "$STATE" \
  --refine-windows-out "$RUNS/$SLUG-refine-windows.json"

# --- automatic refinement (disney play pass only) ------------------------------
# Slow re-scan of the flagged windows at 0.5x (refine_window.py --attach,
# seeded from the scan_report windows plan, seeked to just before the
# first window) + presentation-aligned refine report
# (summarize_refine.py). AUTO_REFINE=0 disables; peacock stays manual.
# REFINE_OK tracks the whole auto-refine stage (refine + summary):
# the refine report is only advertised when both succeed.
REFINE_OK=0
if [ "$SERVICE" = disney ] && [ "${AUTO_REFINE:-1}" != "0" ]; then
  # Seek target = first window pres - 50 (clamped >= 0); empty when the
  # windows plan is missing/empty (nothing flagged to refine).
  SEEK_START=$(python3 -c '
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        windows = json.load(fh)
except Exception:
    windows = []
first = windows[0].get("pres") if windows and isinstance(windows[0], dict) else None
print(max(0.0, float(first) - 50.0) if first is not None else "")
' "$RUNS/$SLUG-refine-windows.json" 2>/dev/null || true)
  if [ -z "$SEEK_START" ]; then
    log "no flagged windows to refine; skipping auto-refine"
  else
    write_state refine
    log "auto-refine pass -> $RUNS/$SLUG-refine.log (windows: $RUNS/$SLUG-refine-windows.json)"
    # --asset-uuid enables refine_window.py's URL guard, so a stale
    # or autoplayed session cannot produce evidence for the wrong
    # episode (empty when the URL carried no UUID: guard disabled,
    # as before).
    REFINE_OK=1
    if ! CDP_PORT="$CDP_PORT" python3 filtering/scanner/refine_window.py \
      --slug "$SLUG" --attach --asset-uuid "$ASSET_ID" \
      --seek-start "$SEEK_START" \
      --windows-file "$RUNS/$SLUG-refine-windows.json" \
      --cdp-port "$CDP_PORT" \
      >>"$RUNS/$SLUG-refine.log" 2>&1; then
      REFINE_OK=0
      log "WARNING: auto-refine failed (see $RUNS/$SLUG-refine.log); localize report stands"
    fi
    if [ "$REFINE_OK" = 1 ]; then
      if ! python3 filtering/scanner/summarize_refine.py --slug "$SLUG" \
        --runs-dir "$RUNS" --log "$RUNS/$SLUG-refine.log" \
        --json-out "$RUNS/$SLUG-refine.json"; then
        REFINE_OK=0
        log "WARNING: refine summary failed"
      fi
    fi
    if [ "$REFINE_OK" = 1 ]; then
      log "Refine report: $RUNS/$SLUG-refine-report.md (log: $RUNS/$SLUG-refine.log)"
    else
      log "auto-refine failed or skipped; no refine report advertised (localize report stands; see $RUNS/$SLUG-refine.log)"
    fi
    write_state done
  fi
fi

log "done. Report: $RUNS/$SLUG-report.md"
log "Asset JSON: $RUNS/$SLUG.asset.json · Fragment: $RUNS/$SLUG.fragment.js"
log "Filter files: $RUNS/$SLUG.json (+ .skp/.mcf) — import via the extension Options page"
if [ "$SERVICE" = disney ] && [ "${AUTO_REFINE:-1}" != "0" ] \
    && [ "$REFINE_OK" = 1 ]; then
  log "Refine report: $RUNS/$SLUG-refine-report.md (auto-refine log: $RUNS/$SLUG-refine.log)"
  log "NEXT: verify windows by watching, THEN promote the filter file. Nothing was applied."
elif [ "$SERVICE" = disney ] && [ "${AUTO_REFINE:-1}" != "0" ]; then
  log "auto-refine failed/skipped (see $RUNS/$SLUG-refine.log); no refine report"
  log "NEXT (manual): refine hit clusters at --step-s 0.5 (see SCAN-TITLE.md),"
  log "verify windows by watching, THEN promote the filter file. Nothing was applied."
else
  log "NEXT (manual): refine hit clusters at --step-s 0.5 (see SCAN-TITLE.md),"
  log "verify windows by watching, THEN promote the filter file. Nothing was applied."
fi
