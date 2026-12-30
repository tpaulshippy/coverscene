# Syft Watching Filter (product 1)

Chrome MV3 extension that blacks out + mutes streaming video
(Peacock, Disney+, Hulu — including Hulu content played inside
Disney+) during the segments in an imported **filter file**.
Vanilla JS, no build step, no network requests. `content.js` applies
a ±1.0s pad (`PAD`) around each segment.

This product stands alone: load it unpacked, import a filter file,
press play. It does not need the VM, the broadcast, or the scanner.
Filter files are shared with the Clean Movie Night / VideoSkip
ecosystem — format, converters and examples live in
[`../filter-file/`](../filter-file/SPEC.md).

## Install

Desktop Chrome (macOS/Windows/Linux):

1. Open `chrome://extensions`, enable **Developer mode**.
2. **Load unpacked** → select this folder (`filtering/filter-extension/`).
3. Right-click the extension icon → **Options** → import a filter
   file (`.syft.json`, `.skp`, or `.mcf`). Files carrying a playback
   asset ID apply to that title immediately.

After editing any file here, reload the extension (↻ on
`chrome://extensions`) and reload the streaming tab.

## Filter files

Canonical format is Syft JSON = Clean Movie Night's native
`cleanstream-filter` JSON plus Syft `identifiers`
(`{"peacock": "<playback-uuid>"}` etc.). The importer also accepts
VideoSkip `.skp` (Clean Movie Night's Exchange format) and
MovieContentFilter `.mcf`. Full spec: `../filter-file/SPEC.md`;
converters: `filterfile.js` (this extension, pure + node-tested) and
`../filter-file/filterfile.py`.

- Segments are **content-time seconds** (movie timeline, ad pods
  excluded): `{start, end, category, level, action, note, source}`.
- A file with `identifiers` for the playing asset applies
  automatically; segments blank+mute regardless of `action` (the
  field is preserved for Clean Movie Night users, who may skip
  instead). Title-only files (typical `.skp` from the Exchange)
  import into the library but don't auto-apply — re-import with the
  options page's asset-ID field set to the playback UUID from the
  movie URL to apply one.
- Imported files persist in `chrome.storage.local`
  (`intervalsByAsset` for playback, `importedFilters` library) and
  can be re-exported as `.syft.json`/`.skp`/`.mcf` from Options.
- `intervals.js` ships a small bundled set as fallback/seed (the
  same data as `../filter-file/examples/`). Per asset, a non-empty
  imported array replaces the bundled one.

## Test mode (verify the mechanism anywhere)

Append `?bloodclone-test=1` (or `&bloodclone-test=1`) to a playback
URL. Once playback is running, the extension blacks out + mutes for
20s starting 8s in (`[currentTime+8, currentTime+28]`, content
time), once per page load. No filter file needed.

## Asset-id URL patterns

`core.js`/`parseAssetId` takes the first UUID-like segment of
`location.pathname`:

- Peacock: `/watch/playback/vod/_/<uuid>`, `/watch/asset/movies/<slug>/<uuid>`,
  `/watch/asset/tv/<slug>/<uuid>`
- Disney+: `/play/<uuid>`, `/video/<uuid>` (playback),
  `/browse/entity-<uuid>` (details)
- Hulu: `/watch/<uuid>` (playback), `/series/<slug>-<uuid>`,
  `/movie/<slug>-<uuid>` (details)

**Key filter files by the UUID seen during playback, not from a
details page.** A Disney+ `/browse/entity-` id can differ from the
`/play/` id for the same title, and a Hulu `/series/` id is
show-level while each episode plays at its own `/watch/<uuid>`.
Confirm the logged `assetId` (`[bloodclone] init`) on a real session
before trusting an id found elsewhere. Hulu-on-Disney+ titles
usually keep their hulu.com UUID on disneyplus.com, with per-title
exceptions.

## Ad-pod mapping

These services stitch SSAI ads into the same `<video>` timeline, so
`currentTime` = content time + cumulative ad duration. `core.js`
(`createContentMapper`) maintains that offset: a DOM-heuristic ad
signal (player text/class probes plus known ad-bar selectors,
polled 2×/s) freezes content time during a pod and accumulates the
pod's player-time when it ends; seeks never change the offset; an
unexplained playing-time jump with no seek/ad transition is absorbed
as spliced time (logged as a resync). Disney+ additionally gets
absolute-position seeding from its remaining-time readout / Timeline
slider (`content.js`), since chunked playback resets `currentTime`.

Live status (2026-12-29): blackout+mute verified live on Peacock and
Disney+ in a guest VM; precise Disney+ content-time mapping across
ad pods is **not** fully verified (pods present as separate timeline
segments, no ad signals in light DOM — the discontinuity path
absorbs transitions). The mapper logic is covered by `test_core.js`;
the heuristic patterns in `core.detectAd`/`AD_SELECTORS` need
per-player calibration as players change.

## Fail policy

- Known asset with segments, position unknowable → **fail black**.
- Asset with no segments → fail open (never black out a whole movie
  with no data).
- Paused inside a segment stays blacked out (still frame = leak);
  ended restores everything.
- Text tracks are hidden during a blackout and restored after.
  Players with DOM-rendered captions may still leak caption text —
  unverified.

## Known limitations

- Ad-signal heuristic not yet verified live against real ad pods on
  every player (above). A missed pod shifts later segments until a
  seek/discontinuity re-syncs.
- **PiP prevented where honoured, casting not preventable:**
  `disablePictureInPicture` is set and `enterpictureinpicture` is
  logged; cast sessions render outside the page entirely.
- **Fullscreen:** overlay re-parents into the fullscreen element on
  `fullscreenchange`; verify visually on your player build.
- **Hulu asset lag:** Hulu can lag `location.pathname` behind the
  actually-playing entity on episode transitions.
- One action only: imported segments always blank+mute (no skip /
  mute-only modes yet), and no category/level filtering UI.

## Tests

```sh
node --test filtering/filter-extension/test_core.js filtering/filter-extension/test_filterfile.js
```

## Legal posture

Personal-use sideload only; respecting each service's terms is on
the user. Segment timestamps + labels only — nothing here downloads,
copies or modifies the stream itself.
