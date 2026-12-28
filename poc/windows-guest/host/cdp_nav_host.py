#!/usr/bin/env python3
"""CDP navigation helper (guest-side). Usage:
  cdp_nav.py profile          -- dismiss bubbles, click Account Holder profile (Peacock)
  cdp_nav.py goto <url>       -- navigate the streaming page (Peacock/Disney+/Hulu)
  cdp_nav.py clicktext <txt>  -- click first visible element containing text (case-insens)
  cdp_nav.py state            -- print url/title/text excerpt
Never handles credentials.
"""
import asyncio
import json
import os
import sys
import urllib.request

import websockets


# Streaming services the guest session may be playing. page_ws prefers a
# page on one of these hosts; anything else is still accepted as fallback
# (e.g. a fresh about:blank before goto). Hulu content watched through the
# Disney+ bundle plays on disneyplus.com; hulu.com covers standalone Hulu.
STREAMING_HOSTS = ("peacocktv.com", "disneyplus.com", "hulu.com")


def page_ws():
    port = os.environ.get("CDP_PORT", "9223")
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
        targets = json.load(r)
    for t in targets:
        url = t.get("url", "")
        if t.get("type") == "page" and any(h in url for h in STREAMING_HOSTS):
            return t["webSocketDebuggerUrl"]
    for t in targets:
        if t.get("type") == "page":
            return t["webSocketDebuggerUrl"]
    raise SystemExit("no page target")


class CDP:
    def __init__(self, url):
        self.url = url
        self.mid = 0

    async def __aenter__(self):
        self.ws = await websockets.connect(self.url, max_size=8 * 1024 * 1024)
        return self

    async def __aexit__(self, *exc):
        await self.ws.close()

    async def call(self, method, **params):
        self.mid += 1
        mid = self.mid
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == mid:
                return msg.get("result", {})

    async def eval(self, expr):
        res = await self.call(
            "Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True
        )
        r = res.get("result", {})
        return r.get("value", f"<no value {r.get('description', res)}>")


STATE = """JSON.stringify({url: location.href, title: document.title,
  text: (document.body.innerText||'').replace(/\\s+/g,' ').slice(0,300)})"""


async def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "state"
    async with CDP(page_ws()) as cdp:
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        if cmd == "profile":
            await cdp.call(
                "Input.dispatchKeyEvent",
                type="keyDown",
                key="Escape",
                code="Escape",
                windowsVirtualKeyCode=27,
            )
            await cdp.call(
                "Input.dispatchKeyEvent",
                type="keyUp",
                key="Escape",
                code="Escape",
                windowsVirtualKeyCode=27,
            )
            await asyncio.sleep(1)
            clicked = await cdp.eval(
                """(() => {
                  const els = [...document.querySelectorAll('a,button,[role=button],div')];
                  const el = els.find(e => /account holder/i.test(e.innerText||'')
                    && (e.innerText||'').length < 40);
                  if (el) { el.click(); return 'clicked account holder'; }
                  return 'not found';
                })()"""
            )
            print(clicked)
            await asyncio.sleep(6)
        elif cmd == "clickxy":
            x, y = float(sys.argv[2]), float(sys.argv[3])
            for typ in ("mousePressed", "mouseReleased"):
                await cdp.call(
                    "Input.dispatchMouseEvent",
                    type=typ,
                    x=x,
                    y=y,
                    button="left",
                    buttons=1,
                    clickCount=1,
                )
                await asyncio.sleep(0.15)
            await asyncio.sleep(5)
        elif cmd == "anchors":
            print(
                await cdp.eval(
                    """JSON.stringify([...document.querySelectorAll('a[href]')]
                      .filter(a => /asset|watch|play|browse|entity/.test(a.getAttribute('href')||''))
                      .slice(0,12).map(a => ({
                        href: a.getAttribute('href'),
                        text: (a.innerText||a.getAttribute('aria-label')||'')
                          .replace(/\\s+/g,' ').slice(0,60)})))"""
                )
            )
        elif cmd == "search":
            query = sys.argv[2]
            opened = await cdp.eval(
                """(() => {
                  const b = document.querySelector(
                    "button[aria-label*='earch' i], a[aria-label*='earch' i]");
                  if (b) { b.click(); return 'clicked search icon'; }
                  return 'no search icon';
                })()"""
            )
            print(opened)
            await asyncio.sleep(2)
            focused = await cdp.eval(
                """(() => {
                  const inputs = [...document.querySelectorAll('input')]
                    .filter(i => i.offsetParent !== null);
                  const el = inputs.find(i =>
                    /search/i.test(i.placeholder||'') || i.type === 'search');
                  if (el) { el.focus(); return 'focused'; }
                  return 'inputs: ' + inputs.map(i => i.type + ':' + i.placeholder).join(',');
                })()"""
            )
            print("search input:", focused)
            if focused == "focused":
                await cdp.call("Input.insertText", text=query)
                await asyncio.sleep(1)
                await cdp.call(
                    "Input.dispatchKeyEvent",
                    type="keyDown",
                    key="Enter",
                    code="Enter",
                    windowsVirtualKeyCode=13,
                )
                await cdp.call(
                    "Input.dispatchKeyEvent",
                    type="keyUp",
                    key="Enter",
                    code="Enter",
                    windowsVirtualKeyCode=13,
                )
            await asyncio.sleep(6)
        elif cmd == "video":
            print(
                await cdp.eval(
                    """(() => { const v = document.querySelector('video');
                      const o = document.getElementById('bloodclone-overlay');
                      return JSON.stringify({
                        hasVideo: !!v, t: v && +v.currentTime.toFixed(2),
                        dur: v && +v.duration.toFixed(2),
                        muted: v && v.muted, paused: v && v.paused,
                        readyState: v && v.readyState,
                        overlay: o ? {display: o.style.display,
                          w: o.style.width, h: o.style.height} : null});
                    })()"""
                )
            )
        elif cmd == "goto":
            await cdp.call("Page.navigate", url=sys.argv[2])
            await asyncio.sleep(6)
        elif cmd == "clicktext":
            needle = sys.argv[2].lower()
            clicked = await cdp.eval(
                f"""(() => {{
                  const n = {needle!r};
                  const els = [...document.querySelectorAll('a,button,[role=button]')];
                  let el = els.find(e => (e.innerText||'').toLowerCase().includes(n));
                  if (!el) {{
                    const img = [...document.querySelectorAll('img')]
                      .find(i => ((i.alt||'') + ' ' + (i.getAttribute('aria-label')||''))
                        .toLowerCase().includes(n));
                    el = img && img.closest('a,button,[role=button],div');
                  }}
                  if (!el) {{
                    el = document.querySelector(`[aria-label*="${{n}}" i]`);
                  }}
                  if (el) {{ el.scrollIntoView(); el.click(); return 'clicked'; }}
                  return 'not found';
                }})()"""
            )
            print("clicktext:", clicked)
            await asyncio.sleep(6)
        print("STATE:", await cdp.eval(STATE))


if __name__ == "__main__":
    asyncio.run(main())
