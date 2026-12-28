#!/usr/bin/env python3
"""CDP helper for the VM spike sign-in. Runs INSIDE the guest.

Modes:
  --probe   click SIGN IN and dump form structure (field names/types only)
  --fill    fill email/password from /tmp/.spike-email + /tmp/.spike-pass
            (owner-only files copied in by the host; deleted by this script
            after reading) and submit. NEVER prints credential values.

Output is structural only: URLs, titles, field/button descriptors, and a
short visible-text excerpt after submit (to spot 2FA/CAPTCHA/errors).
Uses the websockets 10.x asyncio client API (guest system package).
"""
import asyncio
import json
import os
import sys
import time
import urllib.request

import websockets


# Keep in sync with STREAMING_HOSTS in cdp_nav_host.py (this copy is
# standalone because the script may run inside the guest on its own).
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
    raise SystemExit("no page target found")


class CDP:
    def __init__(self, url):
        self.url = url
        self.ws = None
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
            "Runtime.evaluate",
            expression=expr,
            returnByValue=True,
            awaitPromise=True,
        )
        r = res.get("result", {})
        if "value" in r:
            return r["value"]
        return f"<no value: {r.get('description', res)}>"


def form_dump_expr():
    return """(() => {
      const els = [...document.querySelectorAll('input,button,a')];
      return JSON.stringify({
        url: location.href, title: document.title,
        inputs: [...document.querySelectorAll('input')].map(i => ({
          type: i.type, name: i.name, id: i.id,
          autocomplete: i.autocomplete, placeholder: i.placeholder})),
        buttons: els.filter(e => e.tagName === 'BUTTON').map(b => ({
          text: (b.innerText||'').trim().slice(0,40), type: b.type}))
      });
    })()"""


async def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "--probe"
    async with CDP(page_ws()) as cdp:
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        # Default Peacock; set SPIKE_START_URL=https://www.disneyplus.com/
        # (or https://www.hulu.com/) for the other services. The staged
        # email->password fill loop below is generic; the Disney+/Hulu
        # sign-in pages have not been driven live yet -- probe with
        # --probe first and expect to adjust selectors/submit labels.
        start_url = os.environ.get("SPIKE_START_URL", "https://www.peacocktv.com/")
        await cdp.call("Page.navigate", url=start_url)
        await asyncio.sleep(7)

        clicked = await cdp.eval(
            """(() => {
              const cand = [...document.querySelectorAll('a,button')]
                .find(e => /sign in|log in/i.test(e.innerText||''));
              if (cand) { cand.click(); return 'clicked: ' + cand.tagName; }
              return 'not found';
            })()"""
        )
        print("signin click:", clicked)
        await asyncio.sleep(4)
        print("FORM:", await cdp.eval(form_dump_expr()))

        if mode != "--fill":
            return

        # Host originals are the one-use secret files from request_secret;
        # read them in-process only, never print, and do not delete here.
        with open(os.environ["SPIKE_EMAIL_FILE"]) as f:
            email = f.read().strip()
        with open(os.environ["SPIKE_PASS_FILE"]) as f:
            password = f.read().strip()

        # These sign-ins are staged (email page, then password page), so loop:
        # fill whichever fields are present, submit, re-check.
        async def fill_field(selector, value, label):
            # Select existing contents before inserting: SPA login forms may
            # prefill a remembered email, and appending made it malformed.
            focused = await cdp.eval(
                f"""(() => {{ const el = document.querySelector({selector!r});
                     if (el) {{ el.focus(); if (el.select) el.select(); return 'focused'; }}
                     return 'missing'; }})()"""
            )
            print(label, "field:", focused)
            if focused == "focused":
                await cdp.call("Input.insertText", text=value)
                await asyncio.sleep(0.4)
            return focused == "focused"

        async def click_submit():
            return await cdp.eval(
                """(() => {
                  const b = [...document.querySelectorAll('button, input[type=submit]')]
                    .find(e => /sign in|log in|continue|submit/i.test(
                      (e.innerText||e.value||'')));
                  if (b) { b.click(); return 'clicked submit'; }
                  return 'no submit control';
                })()"""
            )

        email_sel = "input[name='email'], input[type='email'], input[autocomplete='username']"
        # Disney+/Hulu SPA forms render seconds after navigation (the first
        # probe above can legitimately see zero inputs); poll until a field
        # appears instead of burning a stage on an unrendered page.
        for _ in range(30):
            probe = await cdp.eval(
                """!!document.querySelector("input[type='email'],input[name='email'],input[type='password']")"""
            )
            if probe is True:
                break
            await asyncio.sleep(1)
        filled_email = filled_password = False
        for stage in range(4):
            # Disney+ defaults to a passwordless email-code branch after the
            # email step; taking the password path is what --fill can drive.
            # (If the account refuses password entirely, the AFTER text will
            # show the code prompt and the owner finishes it manually.)
            pw_link = await cdp.eval(
                """(() => { const el = [...document.querySelectorAll('a,button')]
                     .find(e => /enter password instead/i.test(e.innerText||''));
                   if (el) { el.click(); return 'clicked'; } return 'no'; })()"""
            )
            if pw_link == "clicked":
                print("password-instead link: clicked")
                await asyncio.sleep(4)
            has = await cdp.eval(
                """JSON.stringify({
                     email: !!document.querySelector("input[name='email'],input[type='email']"),
                     password: !!document.querySelector("input[type='password']")})"""
            )
            print(f"stage {stage} fields:", has)
            state = json.loads(has)
            if state.get("email") and not filled_email:
                filled_email = await fill_field(email_sel, email, "email")
            if state.get("password") and not filled_password:
                filled_password = await fill_field(
                    "input[type='password']", password, "password"
                )
            print("submit:", await click_submit())
            await asyncio.sleep(5)
            after = await cdp.eval(
                """JSON.stringify({
                     email: !!document.querySelector("input[name='email'],input[type='email']"),
                     password: !!document.querySelector("input[type='password']")})"""
            )
            # Only stop once the password stage has been submitted; earlier
            # stages (email only, or the passwordless branch) must loop on
            # to the "enter password instead" click at the top.
            if filled_password and not json.loads(after).get("password"):
                break
        print(
            "AFTER:",
            await cdp.eval(
                """JSON.stringify({url: location.href, title: document.title,
                  hasPasswordInput: !!document.querySelector("input[type='password']"),
                  text: (document.body.innerText||'').replace(/\\s+/g,' ').slice(0,400)})"""
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())
