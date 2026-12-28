# BloodClone Overlay (prototype)

Chrome MV3 extension that blacks out + mutes Peacock video during
precomputed nudity intervals. Vanilla JS, no build step, no network
requests. `content.js` applies a ±1.0s pad (`PAD`) around each interval.

## Load unpacked

Desktop Chrome (macOS) and the guest Chrome alike:

1. Open `chrome://extensions` in that Chrome.
2. Enable **Developer mode** (top-right toggle).
3. Click **Load unpacked** and select this folder (`vm-spike/extension/`).
4. Reload any open Peacock tab (or navigate to a movie) so the content
   scripts attach at `document_idle`.

For the Windows guest Chrome, load the same folder the same way (or launch
guest Chrome with `--load-extension=<this folder>` pointing at the shared
copy of the folder). After editing any file below, reload the extension
from `chrome://extensions` (its ↻ button) and reload the Peacock tab.

## Intervals: format and where to edit

`intervals.js` defines `globalThis.BLOODCLONE_INTERVALS`, mapping a Peacock
asset UUID to an array of `{ start, end }` in **content-time seconds**
(the movie timeline, i.e. `video.currentTime` on the main feature):

```js
"602fd345-3ad6-33fd-a70d-a0e059b8d38a": [
  { "start": 123.4, "end": 128.0 },
  { "start": 3600.0, "end": 3605.5 }
]
```

Primary editing method: edit `intervals.js`, reload the extension, reload
the tab. (The Oppenheimer entry ships empty.)

Advanced override: `content.js` also reads `chrome.storage.local`
`intervalsByAsset` (same shape), re-reading on `chrome.storage.onChanged`;
per asset, a non-empty storage array replaces the bundled one for that
asset. Note a content script cannot be written to from the *page* console —
storage can only be set from an extension page/context. Since this
prototype deliberately has no background/service worker or options page,
editing `intervals.js` is the intended workflow; storage override is
forward compatibility (e.g. a future options page).

## Test mode (verify the mechanism anywhere)

Append `?bloodclone-test=1` (or `&bloodclone-test=1` if the URL already has
a query string) to the playback URL, e.g.:

```
https://www.peacocktv.com/watch/playback/vod/_/602fd345-...?bloodclone-test=1
```

Once video metadata is available the extension creates a one-off interval
`[currentTime + 8, currentTime + 28]` for the current asset (in addition to
any real intervals; created once per page load) and logs it — watch for the
blackout + mute 8 seconds after it loads. Transitions are logged to the
console as `console.debug('[bloodclone]', …)` on init / asset / intervals
loaded / test interval / active–inactive transitions only.

## Peacock asset-id URL patterns

`content.js` takes the first UUID-like segment of `location.pathname`:

- `/watch/playback/vod/_/<uuid>`
- `/watch/asset/movies/<slug>/<uuid>`
- `/watch/asset/tv/<slug>/<uuid>`

## Known limitations

- **Ad-pod drift:** no ad detection in this prototype. After an ad pod,
  `video.currentTime` may no longer equal movie content time, so intervals
  can fire at the wrong content moment until… they re-sync only on seek.
  (Seeks re-sync inherently because `currentTime` is read every frame.)
  The single `isIntervalActive(t)` helper in `content.js` is where an
  ad/content-time mapper would plug in. **TODO.**
- **PiP / casting bypass the overlay:** picture-in-picture and cast
  sessions render the raw video element, not our overlay div.
- **Fullscreen:** the overlay is appended to `video.parentElement` so it
  stays inside the fullscreen subtree — verify visually on your player
  build; if the player creates its own fullscreen wrapper around a
  different element, this needs revisiting.
- **Personal-use prototype:** no interval quality guarantees, no UI.
  Personal use only; respect Peacock's terms of service.
