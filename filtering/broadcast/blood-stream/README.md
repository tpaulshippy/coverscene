# blood-stream — guest display → HLS broadcast, in Blood

A Blood implementation of the tart guest-display broadcast pipeline.
The Python reference is `filtering/broadcast/stream_capture.py`
(vncdotool); this package replaces the Python + vncdotool hop with a
self-contained Blood program and is now what
`filtering/broadcast/stream.sh` launches.

## Architecture

```
tart guest display
  └─ VNC/RFB server (tart --vnc-experimental, 127.0.0.1:<port>)
       └─ blood-stream (this package, pure Blood RFB client)
            ├─ DES/VNC-auth handshake (des.blood: pure DES, no deps)
            ├─ persistent BGRA framebuffer (rfb.blood blit/convert)
            └─ ffmpeg stdin pipe (std.sys.spawn_stdin / PipeChild)
                 └─ libx264 ultrafast zerolatency → rolling HLS
                      (index.m3u8 + seg*.ts, 2s segments, list_size 3)
                           └─ static http.server (stream.sh)
                                └─ iPhone Safari <video> (native HLS)
```

The client requests a refresh every frame at `--fps` (default 10;
full/non-incremental for the first frame, incremental after), uses
**Raw pixels only**, and sets a 32bpp/depth-24 true-colour
little-endian pixel format. Rectangles are blitted into a persistent
framebuffer and the whole frame is converted BGRA→RGB24 and written
to ffmpeg's stdin (`rawvideo rgb24 -s WxH -r fps`), encoded exactly
like the Python reference: libx264 ultrafast + zerolatency,
yuv420p/high, GOP = 2·fps with `sc_threshold 0`, 1500k, HLS
`hls_time 2`, `hls_list_size 8`, `delete_segments+append_list`.
When tart stalls a refresh reply (static guest screen), the last
frame is re-sent at the tick rate — the same keep-last-frame
behavior as the Python thread.

Tart's experimental VNC server also emits pseudo-encoding rectangles
(the tart log itself warns: *"It is unclear if we can support clients
that don't support this pseudo encoding"*), and in practice it drops
the connection if the client has not announced them in
SetEncodings. The client therefore announces exactly what it handles
— CopyRect (1), Cursor (−239, payload discarded: the broadcast
carries the desktop, not the cursor sprite), DesktopSize (−223,
aborts if the size actually changes — the ffmpeg input is
fixed-size), LastRect (−224) — and consumes SetColourMapEntries
messages, which tart also sends.

## DES / VNC auth notes

RFB security type 2 is challenge/response DES:

1. Password → key: pad with NUL / truncate to 8 bytes, bit-reverse
   each byte (`vnc_key_bytes` in `des.blood`).
2. Encrypt each 8-byte half of the server's 16-byte challenge with
   pure-Blood DES (FIPS 46-3 tables, ECB single-block encryption) and
   send the 16-byte response (`vnc_response`).
3. Server replies SecurityResult; anything but 0 fails the capture.

DES is implemented from scratch in `des.blood` and unit-tested against
textbook vectors (key `0123456789ABCDEF` encrypts `Now is t` →
`3FA40E8A984D4815`, plus three more oracle vectors). No crypto
dependency, no FFI.

**The password is never printed.** It is read at runtime from
`--password-file` (a tart log containing `vnc://:PASSWORD@host…`),
extracted in memory, and only non-secret diagnostics (dimensions,
frame counts, failure kinds) go to stderr.

## Running

Normal path (Tailscale + iPhone Safari):

```sh
sh filtering/broadcast/stream.sh [vnc-port] [tart-log]
```

`stream.sh` builds this package (`blood build`), serves the HLS
directory with `python3 -m http.server` on the Tailscale IP, runs the
Blood binary, and on exit kills the server and deletes the segments.

Directly:

```sh
cd filtering/broadcast/blood-stream
blood build          # -> ./blood_stream
./blood_stream --password-file tart-run2.log \
               --hls-dir /path/to/hls-live \
               [--vnc-port 57679] [--vnc-host 127.0.0.1] \
               [--fps 10] [--max-frames 0]
```

`--max-frames 0` (default) runs until killed; `--max-frames N` exits
cleanly after N frames (ffmpeg's stdin is closed so the playlist is
finalized). Requires `ffmpeg` on PATH.

## Fallback

`filtering/broadcast/stream_capture.py` is retained, unmodified,
as the Python/vncdotool fallback with the same CLI shape
(`--vnc-port/--password-file/--hls-dir/--fps/--max-frames`). If the
Blood toolchain or binary is unavailable, run it directly.

## Guardrails & limitations

- **Live broadcast only, nothing recorded.** ffmpeg keeps only the
  last 8 rolling segments (`delete_segments`) and `stream.sh` deletes
  the segment buffer on exit. Do not archive segments or playlists.
- **Audio (optional).** With the QEMU guest (Intel HDA), guest sound
  reaches the host via CoreAudio. Set the host default output to the
  Background Music virtual device (sound keeps playing through the
  speakers via its pass-through), then pass `--audio-device
  "Background Music"`: ffmpeg captures it via avfoundation
  (`none:<name>` — a bare name fails to open) and muxes AAC into the
  same segments. Without `--audio-device` the stream is video-only
  (`-an`). Capture needs the Microphone TCC grant for the app running
  `stream.sh`. The phone player starts muted (autoplay policy) and
  unmutes on the first tap.
- **Fixed geometry.** ffmpeg's rawvideo input is sized from ServerInit;
  a guest resolution change aborts the capture (restart the stream).
- **Secret hygiene.** The VNC password lives only in the tart log and
  this process's memory; it is never logged, echoed, or written to the
  HLS directory.
- FPS is a full-refresh rate limit (request pacing), not a vsync lock:
  a slow server or encoder simply drops ticks, like the Python version.
