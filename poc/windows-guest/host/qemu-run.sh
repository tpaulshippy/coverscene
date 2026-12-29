#!/bin/sh
# Start the QEMU Windows VM (primary VM since the 2026-12-28 switch from
# tart; tart remains the muted fallback). Boots a COPY of the tart-installed
# Windows disk under QEMU/HVF with virtio-gpu + Intel HDA audio (Windows
# inbox driver -- the path that doesn't wedge Chrome) and a passworded
# VNC server the Blood streamer captures from (stream.sh 5901 <log>).
#
#   sh poc/windows-guest/host/qemu-run.sh [disk.qcow2] [vnc-display]
#
# Firmware: UTM bundle's edk2 (padded 64MiB NVRAM copy -- QEMU 11 rejects
# UTM's 329K template at its native size). SSH: hostfwd 2222 -> guest 22;
# guest Chrome CDP: hostfwd 127.0.0.1:9223 -> guest 9222 (no SSH tunnel needed
# when Chrome was launched with --remote-debugging-port=9222, see run-chrome-ext.bat)
# (same key/profile as the tart disk). CDP: ssh -L via that jump:
#   ssh -L 9223:127.0.0.1:9222 -p 2222 admin@127.0.0.1
# Audio to the phone still needs the host Microphone TCC grant for the
# app running stream.sh (see blood-stream README) -- guest side is done.
set -eu

DISK="${1:-$HOME/.cache/syft-restream/utm-trial/win11.qcow2}"
DISPLAY_NUM="${2:-1}"
VNC_PORT=$((5900 + DISPLAY_NUM))
STATE_DIR="$HOME/.cache/syft-restream/utm-trial"
RES="/Applications/UTM.app/Contents/Resources/qemu"
CODE_FD="$RES/edk2-aarch64-code.fd"
[ -f "$CODE_FD" ] || CODE_FD="/opt/homebrew/share/qemu/edk2-aarch64-code.fd"
MON_SOCK="$STATE_DIR/mon.sock"
PW_FILE="$STATE_DIR/vnc-password.txt"
FAKE_LOG="$STATE_DIR/vnc.log"

mkdir -p "$STATE_DIR"
if [ ! -f "$DISK" ]; then
  echo "disk not found: $DISK" >&2
  echo "create it once from the tart disk: qemu-img convert -f raw -O qcow2 <tart disk.img> $DISK" >&2
  exit 2
fi
if [ ! -f "$STATE_DIR/vars.fd" ] || [ "$(stat -f%z "$STATE_DIR/vars.fd")" != "67108864" ]; then
  cp "$RES/edk2-arm-vars.fd" "$STATE_DIR/vars.fd"
  truncate -s 67108864 "$STATE_DIR/vars.fd"
fi
if [ ! -f "$PW_FILE" ]; then
  LC_ALL=C tr -dc 'a-z0-9' < /dev/urandom | head -c 16 > "$PW_FILE"
  chmod 600 "$PW_FILE"
fi
VNC_PW=$(cat "$PW_FILE")
printf 'vnc://:%s@127.0.0.1:%s\n' "$VNC_PW" "$VNC_PORT" > "$FAKE_LOG"
chmod 600 "$FAKE_LOG"

rm -f "$MON_SOCK"
qemu-system-aarch64 \
  -M virt -cpu host -accel hvf -smp 4 -m 8192 \
  -drive file="$DISK",format=qcow2,if=virtio \
  -drive file="$CODE_FD",format=raw,if=pflash,readonly=on \
  -drive file="$STATE_DIR/vars.fd",format=raw,if=pflash \
  -device virtio-gpu-pci -device qemu-xhci -device usb-kbd -device usb-tablet \
  -netdev user,id=net0,hostfwd=tcp::2222-:22,hostfwd=tcp:127.0.0.1:9223-:9222 -device virtio-net-pci,netdev=net0 \
  -audiodev coreaudio,id=audio0 -device intel-hda -device hda-output,audiodev=audio0 \
  -display vnc=127.0.0.1:$DISPLAY_NUM,password=on \
  -monitor unix:"$MON_SOCK",server,nowait &
QPID=$!
trap 'kill $QPID 2>/dev/null || true' INT TERM EXIT

# Set the VNC password via the HMP monitor, then wait.
for i in 1 2 3 4 5 6 7 8 9 10; do [ -S "$MON_SOCK" ] && break; sleep 1; done
VNC_PW="$VNC_PW" python3 - <<'PYEOF'
import os, socket, time
pw = os.environ["VNC_PW"]
s = socket.socket(socket.AF_UNIX)
s.connect(os.path.expanduser("~/.cache/syft-restream/utm-trial/mon.sock"))
s.settimeout(3)
time.sleep(0.5)
try:
    s.recv(4096)
except Exception:
    pass
s.sendall(f"set_password vnc {pw}\n".encode())
time.sleep(1)
s.close()
PYEOF

echo "qemu: VNC 127.0.0.1:$VNC_PORT (password file: $FAKE_LOG), SSH tcp://127.0.0.1:2222"
echo "stream: sh poc/windows-guest/host/stream.sh $VNC_PORT $FAKE_LOG"
wait $QPID
