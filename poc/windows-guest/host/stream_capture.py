#!/usr/bin/env python3
"""Capture the tart guest display (VNC) and broadcast it as an HLS stream.

Pipeline: vncdotool threaded client (framebuffer) -> rawvideo -> ffmpeg
(libx264) -> rolling HLS playlist (2s segments, only the last few kept on
disk). Serve the output directory with any static file server and open
index.m3u8 in a <video> element -- iPhone Safari plays HLS natively, so
the phone gets a normal stream, not a remote-remote desktop.

GUARDRAIL: live broadcast only. Segments are an ephemeral rolling buffer
(deleted as they age out); nothing is recorded or retained beyond the
broadcast window. Do not archive segments or playlists.

Usage:
  VNC_PASSWORD=... python3 stream_capture.py --hls-dir /path/to/hls-live
Password may also come from --password-file (first `vnc://:PW@` match),
which is how the tart-run log is consumed without printing the secret.
Audio: none (guest has no sound device yet) -- video-only stream.
"""
import argparse
import os
import re
import subprocess
import sys
import time


def read_password(args) -> str:
    if args.password_env and os.environ.get(args.password_env):
        return os.environ[args.password_env]
    if args.password_file:
        text = open(args.password_file, encoding="utf-8", errors="ignore").read()
        m = re.search(r"vnc://:([^@\s]+)@", text)
        if m:
            return m.group(1)
    raise SystemExit("no VNC password: set --password-env or --password-file")


def ffmpeg_cmd(width, height, fps, hls_dir):
    playlist = os.path.join(hls_dir, "index.m3u8")
    seg_pattern = os.path.join(hls_dir, "seg%05d.ts")
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
        "-an",  # no guest audio device; video-only broadcast
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-pix_fmt", "yuv420p", "-profile:v", "high",
        "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
        "-b:v", "1500k", "-maxrate", "1500k", "-bufsize", "3000k",
        "-f", "hls", "-hls_time", "2", "-hls_list_size", "3",
        "-hls_flags", "delete_segments+append_list",
        "-hls_segment_filename", seg_pattern,
        playlist,
    ]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--vnc-host", default="127.0.0.1")
    ap.add_argument("--vnc-port", type=int, default=57679)
    ap.add_argument("--password-env", default="VNC_PASSWORD")
    ap.add_argument("--password-file", default=None,
                    help="log file containing vnc://:PASSWORD@host (tart-run2.log)")
    ap.add_argument("--fps", type=int, default=10)
    ap.add_argument("--hls-dir", required=True)
    ap.add_argument("--max-frames", type=int, default=0, help="0 = run until killed")
    args = ap.parse_args()

    from vncdotool.api import connect

    os.makedirs(args.hls_dir, exist_ok=True)
    password = read_password(args)
    client = connect(f"{args.vnc_host}::{args.vnc_port}", password=password, timeout=10)
    try:
        client.refreshScreen()
    except TypeError:
        # Threaded proxy may return the underlying Deferred synchronously;
        # refreshScreen() above already waited in that case.
        pass
    frame = client.screen.copy()
    width, height = frame.size
    print(f"capture: {width}x{height} @ {args.fps}fps -> {args.hls_dir}/index.m3u8",
          file=sys.stderr, flush=True)

    proc = subprocess.Popen(
        ffmpeg_cmd(width, height, args.fps, args.hls_dir),
        stdin=subprocess.PIPE, stderr=subprocess.STDOUT, stdout=sys.stderr)
    interval = 1.0 / args.fps
    sent = 0
    try:
        next_tick = time.monotonic()
        while not args.max_frames or sent < args.max_frames:
            next_tick += interval
            frame = client.screen.copy().convert("RGB")
            if frame.size != (width, height):
                print(f"frame size changed {frame.size} != {(width, height)}; "
                      "restart stream_capture (ffmpeg input is fixed-size)",
                      file=sys.stderr, flush=True)
                break
            try:
                proc.stdin.write(frame.tobytes())
            except BrokenPipeError:
                break
            sent += 1
            # Refresh for the next tick; full refresh = reliable (incremental
            # can stall when the guest is static).
            try:
                client.refreshScreen()
            except Exception as exc:  # keep last good frame flowing
                print(f"refresh failed: {exc!r}", file=sys.stderr, flush=True)
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.monotonic()  # dropped ticks; stay realtime
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        proc.wait(timeout=10)
        try:
            client.disconnect()
        except Exception:
            pass
    print(f"capture stopped after {sent} frames", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
