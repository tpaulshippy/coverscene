#!/usr/bin/env python3
"""Static server for the broadcast player page + HLS segments.

Like `python3 -m http.server` but sends Cache-Control: no-store on
HTML/playlist responses, so the phone player page always picks up the
latest player.html on a plain refresh -- no versioned filenames or
cache-busting URLs needed. Segment (.ts) responses keep default
caching behaviour.
"""

import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


class NoCacheHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        path = urlparse(self.path).path
        if path in ("", "/") or path.endswith((".html", ".m3u8")):
            self.send_header("Cache-Control",
                             "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        super().end_headers()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bind", required=True,
                    help="address to bind (Tailscale IPv4)")
    ap.add_argument("--directory", required=True)
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()
    handler = lambda *a, **kw: NoCacheHandler(*a, directory=args.directory, **kw)  # noqa: E731
    server = ThreadingHTTPServer((args.bind, args.port), handler)
    print(f"[serve] http://{args.bind}:{args.port}/ "
          f">= {args.directory} (no-cache html/m3u8)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
