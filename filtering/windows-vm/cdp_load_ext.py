#!/usr/bin/env python3
"""Load an unpacked extension via CDP Extensions.loadUnpacked (browser ws).
Requires Chrome launched with --enable-unsafe-extension-debugging.
Usage: cdp_load_ext.py <guest-extension-path>   (CDP_PORT env, default 9223)
Prints only the extension id.
"""
import asyncio
import json
import os
import sys
import urllib.request

import websockets


async def main():
    port = os.environ.get("CDP_PORT", "9223")
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/json/version", timeout=5
    ) as r:
        ws_url = json.load(r)["webSocketDebuggerUrl"]
    # The tunnel maps host:9223 -> guest:9222; rewrite the port accordingly.
    ws_url = ws_url.replace(":9222/", f":{port}/", 1)
    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
        await ws.send(
            json.dumps(
                {
                    "id": 1,
                    "method": "Extensions.loadUnpacked",
                    "params": {"path": sys.argv[1]},
                }
            )
        )
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1:
                print(json.dumps(msg.get("result", msg), indent=2)[:2000])
                return


if __name__ == "__main__":
    asyncio.run(main())
