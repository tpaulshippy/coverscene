#!/usr/bin/env python3
"""DOM/state-only CDP probe for the BloodClone extension (guest-side).

Usage (host, CDP tunnel on 9223):
  cdp_probe_host.py state    -- video/overlay/tracks/PiP/fullscreen state
  cdp_probe_host.py adsnap   -- ad-signal snapshot exactly as content.js
                                probeAdSignal() collects it, plus any
                                ad-ish player-container text/class hints

HARD RULE: this script never captures frames. No Page.captureScreenshot,
no screencast, no VNC capture. It only Runtime.evaluate()s DOM state.
The movie must not be recorded; verifying player *state* is enough.
"""
import asyncio
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from cdp_nav_host import CDP, page_ws  # noqa: E402

STATE = """(() => { const v = document.querySelector('video');
  const o = document.getElementById('bloodclone-overlay');
  return JSON.stringify({
    url: location.href, title: document.title,
    hasVideo: !!v,
    t: v && +v.currentTime.toFixed(2), dur: v && +v.duration.toFixed(2),
    muted: v && v.muted, paused: v && v.paused, ended: v && v.ended,
    readyState: v && v.readyState,
    disablePiP: v && v.disablePictureInPicture,
    pipElement: !!document.pictureInPictureElement,
    fsElement: document.fullscreenElement ? document.fullscreenElement.tagName : null,
    fsIsVideoParent: !!(o && document.fullscreenElement && document.fullscreenElement.contains(o)),
    tracks: v ? [...v.textTracks].map(t => t.kind + ':' + t.mode) : null,
    overlay: o ? {display: o.style.display, w: o.style.width, h: o.style.height,
                  parentTag: o.parentElement && o.parentElement.tagName,
                  parentClass: o.parentElement && String(o.parentElement.className).slice(0,80)} : null});
})()"""

# Mirrors content.js probeAdSignal() snapshot collection verbatim.
ADSNAP = """(() => { const v = document.querySelector('video'); if (!v) return '{}';
  let c = v.parentElement;
  for (let i = 0; i < 2 && c && c.parentElement; i++) c = c.parentElement;
  const text = c ? String(c.textContent || '').replace(/\\s+/g, ' ').slice(0, 2000) : '';
  let classNames = '', n = v;
  for (let j = 0; j < 4 && n; j++) {
    if (typeof n.className === 'string') classNames += ' ' + n.className;
    n = n.parentElement;
  }
  const hints = (text.match(/.{0,30}\\b(ad|advert|resume|sponsored|skip)\\b.{0,30}/gi) || []).slice(0, 8);
  const adEls = [...c.querySelectorAll('[class],[id]')]
    .map(e => (String(e.className && e.className.baseVal !== undefined ? '' : e.className) + ' ' + (e.id || '')))
    .filter(s => /(^|[\\s_-])(ad|ads|advert)([\\s_-]|$)/i.test(s)).slice(0, 8);
  return JSON.stringify({text, classNames: classNames.slice(0, 500), hints, adEls});
})()"""


async def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "state"
    expr = ADSNAP if cmd == "adsnap" else STATE
    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        print(await cdp.eval(expr))


if __name__ == "__main__":
    asyncio.run(main())
