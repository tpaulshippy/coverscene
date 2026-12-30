# BloodClone proxy (Phase-0 spike)

`addon.py` is a [mitmproxy](https://mitmproxy.org) addon running on your Mac.
It intercepts HLS playlist (`.m3u8`) responses in transit to iPhone Safari
and — only in rewrite mode — asks the separate Blood engine on
`http://127.0.0.1:8765` to rewrite them. In the default **observe** mode it
changes nothing; it just logs every playlist it sees (URL path, content-type,
segment count, total `EXTINF` duration). Those logs are the Phase-0 data.

> ⚠️ **Personal use only.** This is a private learning spike on your own
> Mac/phone. Nothing here is for distribution or sharing.
>
> ⚠️ **Terminate the proxy when you are done observing** (Ctrl-C in the
> mitmdump terminal). While it runs, the Mac holds a CA that your iPhone
> fully trusts for *all* HTTPS on that Wi-Fi — convenient for the spike,
> exactly why you should not leave it running unattended.
>
> ⚠️ **Never expose this beyond your LAN.** Bind/use it only on your home
> Wi-Fi. Do not port-forward 8080, do not run it on public/café networks.

## Run it (observe mode — the Phase-0 default)

From the project root, with mitmproxy installed on the Mac
(`brew install mitmproxy` or `pip install mitmproxy`):

```sh
mitmdump -s proxy/addon.py --listen-port 8080
```

mitmproxy listens on port **8080** by default; `--listen-port 8080` is
written out explicitly so the iPhone setup below has a fixed target.

Leave that terminal running — playlist log lines appear there like:

```
[bloodclone] playlist path=/.../master.m3u8 content_type=application/vnd.apple.mpegurl segments=1234 extinf_total=2873.400s mode=observe url=https://...
```

Then browse `peacocktv.com` in **Safari** on the iPhone (not the app —
see bypass notes below) and watch what gets logged. Ctrl-C stops the proxy.

## Point the iPhone at it

All of this is on the **same LAN Wi-Fi** as the Mac.

1. **Find the Mac's LAN IP** (e.g. System Settings → Wi-Fi → your Mac's IP,
   or `ipconfig getifaddr en0` in Terminal). Call it `<Mac-IP>` below.
2. **Install the mitmproxy CA**: in iPhone Safari, open
   <http://mitm.it>, choose the Apple/iOS certificate, and install the
   downloaded profile (Settings → General → VPN & Device Management).
3. **Enable full trust** for that CA: Settings → General → About →
   Certificate Trust Settings → turn on the mitmproxy CA under "Enable Full
   Trust For Root Certificates". (Installing the profile alone is *not*
   enough on iOS — without this step Safari reports certificate errors.)
4. **Set the Wi-Fi HTTP proxy manually**: Settings → Wi-Fi → tap the `(i)`
   next to your network → Configure Proxy → **Manual** → Server:
   `<Mac-IP>`, Port: `8080`, Authentication: off.
5. Open `peacocktv.com` in **Safari** (not the Peacock app) and play
   something. Playlist traffic should now appear in the mitmdump log.

When you're done, remove the manual proxy setting (step 4 → "Off") and
trust you no longer need (step 3, optional), and Ctrl-C mitmdump.

## Modes and environment variables

| Variable | Default | Meaning |
|---|---|---|
| `BLOODCLONE_MODE` | `observe` | `observe` = log only, never modify. `rewrite` = also rewrite `.m3u8` playlists via the Blood engine. Anything else behaves as observe. |
| `BLOODCLONE_REWRITE_URL` | `http://127.0.0.1:8765/rewrite` | Blood engine rewrite endpoint (fixed contract; override only for local testing). |
| `BLOODCLONE_INTERVALS_FILE` | `intervals.json` next to `addon.py` | Intervals file used in rewrite mode. |
| `BLOODCLONE_ENGINE_TIMEOUT` | `2.0` | Seconds to wait for the engine before failing open. |

Example — rewrite mode with a copied fake intervals file:

```sh
cp proxy/intervals.example.json proxy/intervals.json   # scaffold: asset "test", 10.0-14.0s
BLOODCLONE_MODE=rewrite mitmdump -s proxy/addon.py --listen-port 8080
```

Behaviour in rewrite mode, deliberately boring:

- Only `.m3u8` responses are modified, and only when the intervals file
  provides at least one interval.
- **Never modified, in any mode:** license requests/responses, key URLs, or
  anything matching `.lic`, `license`, `widevine`, `fairplay`, `skd://`,
  `primefacade` (case-insensitive), or any non-playlist content.
- On **any** engine error, timeout, or non-200 response the original
  playlist is passed through untouched (fail-open; logged). A dead engine
  must not break playback during the spike.
- `asset_id` sent to the engine is best-effort: the `asset_id` from
  `intervals.json` if set, else the last URL path component before `.m3u8`
  (a marked spike heuristic — see the TODO in `addon.py`).

The Blood engine itself is a separate component (loopback API on
`127.0.0.1:8765`, `POST /rewrite` + `GET /health`). Checklist/health status
is shown on the webclient page (`webclient/`, `python3 webclient/serve.py`,
<http://127.0.0.1:8000/> on the Mac) — the engine may simply be down during
Phase-0 observe mode; that is fine, observe mode never calls it.

## Bypass notes (why you might see nothing)

- **Native apps bypass this entirely.** The Peacock app can pin certificates
  and/or use QUIC/HTTP3, both of which sail straight past a manual HTTP
  proxy. That is expected, not a bug: the spike target is `peacocktv.com`
  in **Safari**, which honours the system Wi-Fi proxy and the installed CA.
  If nothing logs in the app, nothing about the addon is broken.
- **QUIC/HTTP3** (UDP 443) is not proxied by an HTTP proxy at all. Safari
  on iOS is far more likely to use plain HTTPS through the proxy than a
  native app is, which is another reason the spike uses Safari.
- If Safari shows certificate errors, re-check step 3 (full trust) first —
  it is the most commonly missed step.
