# CoverScene (product 1)

Chrome MV3 extension that filters streaming video per segment
`action` (blank/blur the picture, mute audio only, skip the
segment, or fast-forward through it; default `blank`)
(Peacock, Disney+, Hulu — including Hulu content played inside
Disney+) during the segments in an imported **filter file**, with a
built-in **creator mode** for manually scanning a title and setting
your own segment timestamps while watching.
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
   file (`.json`, `.skp`, or `.mcf`). Files carrying a playback
   asset ID apply to that title immediately.

After editing any file here, reload the extension (↻ on
`chrome://extensions`) and reload the streaming tab.

## Filter files

Canonical format is cleanstream-filter JSON (`.json` files) = Clean
Movie Night's native format plus Syft `identifiers`
(`{"peacock": "<playback-uuid>"}` etc.). The importer also accepts
VideoSkip `.skp` (Clean Movie Night's Exchange format) and
MovieContentFilter `.mcf`. Full spec: `../filter-file/SPEC.md`;
converters: `filterfile.js` (this extension, pure + node-tested) and
`../filter-file/filterfile.py`.

- Segments are **content-time seconds** (movie timeline, ad pods
  excluded): `{start, end, category, level, action, note, source}`,
  plus optional `pad` (seconds, 0–5) replacing the global ±1s pad
  for that segment — caption-harvested language segments use
  `pad: 0.5`, with deliberately wide generator windows (0.4s before
  and 1.5s after the estimated word position, clamped to the cue)
  because sung/held words can land later than the proportional
  estimate.
- A file with `identifiers` for the playing asset applies
  automatically; playback honors each segment's `action`
  (`skip` seeks past it, `mute` mutes audio only, `blank` blacks
  the picture, `blur` blurs the video, `fast` plays at 8×; missing
  or invalid action defaults to `blank`). Title-only files
  (typical `.skp` from the Exchange)
  import into the library but don't auto-apply — re-import with the
  options page's asset-ID field set to the playback UUID from the
  movie URL to apply one.
- Imported files persist in `chrome.storage.local`
  (`intervalsByAsset` for playback — now also carrying each segment's
  CMN `category` when mappable, so playback category prefs can
  classify untagged segments — and `importedFilters` library) and
  can be re-exported as `.json`/`.skp`/`.mcf` from Options.
- `intervals.js` ships a small bundled set as fallback/seed. It is
  GENERATED from the canonical files in `../filter-file/filters/`
  (see `../filter-file/SPEC.md`) — do not hand-edit it; edit the
  canonical `.json` and rerun
  `python3 filtering/filter-file/generate_bundled.py` (which also
  regenerates `../broadcast/library.json` and
  `../filter-file/examples/`). Per asset, a stored array replaces
  the bundled one — including an *empty* stored array, which is how
  the creator panel saves "checked, no cuts" for a title.

## Playback filter settings (choose categories per title)

During playback, `Ctrl/Cmd+Shift+F` opens a small **Filter settings**
panel (shortcut-only, like creator mode — no floating button; it does
*not* suspend filtering, so toggles take effect live while the title
plays). It lists only the categories that exist on the loaded title,
each with its element count, VidAngel-style (e.g. “Nudity — 3
elements”; “elements” is the generic count word for a filtered
segment — a scene for visual categories, one mute segment per profane
cue/passage for Language); the footer reads “Filtering X of Y
elements”.

- **Categories are derived tags-first** (`core.js`
  `segmentCategoryKeys`): scanner tags (`nudity`, `sexual_activity`,
  `kissing`, `immodesty`, `violence`, `gore`, `substance_use`,
  `medical_body_process`, `vulgar_gesture`,
  `frightening_disturbing`) are their own categories;
  `profanity:<word>` tags collapse into **Language**; untagged
  segments fall back to their CMN `category` (`sex` → Sex,
  `substance` → Substance use, `intense` → Frightening / disturbing,
  …), and anything unclassifiable lands in **Other**. A segment with
  several categories stays filtered while *any* of them is on, so its
  per-category counts can overlap; the footer counts distinct elements.
- **Scope:** toggles write a **per-title** override (the first toggle
  snapshots the inherited all-titles list into the title's own entry);
  “Reset this title” deletes the override and falls back to the
  all-titles defaults, editable on the Options page under
  “Categories to filter (all titles)”. Stored in
  `chrome.storage.local` under `categoryFilterPrefs`
  (`{disabled: [...global], byAsset: {assetId: [...]}}`) — only the
  *disabled* keys are stored, so the default (nothing stored) filters
  everything, exactly as before this feature.
- **Language, word by word:** the Language row expands (“Words by
  severity”) into the profane words actually tagged on this title
  (`profanity:<word>` tags), grouped **Strong / Moderate / Mild**
  (plus Other for words outside the built-in lexicon) with per-word
  element counts and tri-state group switches (a group switch
  bulk-toggles its words). Word toggles store `profanity:<word>` keys
  in the same disabled lists; turning the master Language switch off
  disables the whole subsection and every language-only segment (a
  segment also tagged for an enabled visual category stays filtered
  via that category). A
  segment covering several words stays filtered while *any* of its
  words is enabled, and words you turn off drop out of the title-wide
  caption guard. Words with no segment on this title aren't listed;
  the Options page lists every known word the same way for the
  all-titles defaults.
- Turning every category off means nothing is filtered on that title
  (the fail-open path). Turning **Language** off normally disarms the
  title-wide caption guard too (see Fail policy) — but the guard is
  computed from *enabled mute segments*, so a still-enabled
  multi-category mute segment, or a legacy untagged mute classified
  as Other, can keep caption redaction armed even with Language off.
- Older stored intervals that predate category-carrying projections
  are enriched at load time from the matching `importedFilters`
  entry (then the bundled segments) by timestamp match.
- The creator panel is unaffected: it always edits the title's full
  segment list, regardless of playback category prefs.

## Creator mode (manual scanning + setting timestamps)

During playback, `Ctrl/Cmd+Shift+M` opens a panel for hand-marking
this title's segments — no scanner or import needed. (There is
deliberately no floating button over the video; the shortcut is the
only way in.) While the panel is open,
filtering is **suspended** so you can see the exact scene you're
marking; closing the panel resumes filtering immediately.

- **Scan aids:** Play/Pause toggle and ±1s / ±5s step buttons.
- **Marking:** `Mark start` / `Mark end` buttons, or `[` / `]` while
  scanning (`,`/`.` step ∓1s; keys are inactive while typing in a
  field). Marks capture the **mapped content time** — the same
  clock intervals are tested against, ad pods already accounted
  for — never raw `video.currentTime`, so chunked Disney+ playback
  and ad breaks can't skew the stamps.
- **Caption harvesting (language filters):** enable CC in the player,
  press **Harvest captions**, and play the title with the panel open.
  The panel watches the visible caption text (Disney+ Hive DOM in
  shadow DOM; showing `textTracks` elsewhere) and stamps each cue
  with mapped content time — this is how a title like *Hamilton*
  gets language segments without hand-marking every word. **Download
  captions (.vtt)** saves the harvested cue track. **Mute profanity
  from captions** scans the cues and appends `language`/`mute`
  segments to the editor: a wide window estimated around each
  profane word's position in its cue (0.4s before / 1.5s after,
  clamped to the cue; per-segment `pad: 0.5`), the
  word's severity as `level` (1 mild – 3 strong), and one
  `profanity:<word>` tag per distinct word (the seam for future
  per-word mute options). Edit times if needed, then Save/Export as
  usual. Limits: cues must be on screen while playing (very short
  screens can be missed), and word timing inside a cue is estimated
  proportionally — widen any window the preview shows leaking.
- **Editing:** the panel loads the segments currently in effect for
  the asset (full segments from a matching imported filter, else the
  bundled/storage intervals seeded from those intervals themselves —
  `action`/`tags` preserved, with `sex`/2/`blank` only as defaults
  where an interval carries none), each with
  editable start/end (`h:mm:ss.cc`), category, level, action, and
  note, plus Jump-to-start and Delete (with Undo). The category
  picker uses the **scanner taxonomy** (`nudity`, `sexual_activity`,
  `kissing`, `immodesty`, `violence`, `gore`, `substance_use`,
  `medical_body_process`, `vulgar_gesture`,
  `frightening_disturbing`, plus legacy `language`/`other`):
  picking one sets the segment's CMN `category` and preserves the
  scanner word in `tags` (new marks default to `nudity` →
  `category: "sex"`, `tags: ["nudity"]`), matching scanner/promoted
  filter files. Bad times block
  Save (highlighted + status message); overlaps warn but don't block.
- **Save** writes `intervalsByAsset` + `importedFilters` in one
  storage set: the filter applies on this title right away (no
  reload), appears in the Options library, and can be re-exported
  there. Saving **zero** segments saves "checked, no cuts" (an empty
  stored list wins over bundled intervals). New marks are tagged
  `source: "syft-manual"`.
- **Export** from the panel downloads the current edits (saved or
  not) as `.json` / `.skp` / `.mcf` — also the path when the
  page has no detectable asset ID, where in-place Save is disabled.

Notes: playback honors the per-segment `action` picked here (see
"Filter files" above), and the same field round-trips on export
for other players.
Jump seeks to `start + mapper offset` in player time, clamped
against the full presentation duration (never the chunk-local
`videoEl.duration`); on chunked players (Disney+) a target outside
the current chunk instead seeks via the Timeline slider's
presentation position (best-effort — some slider builds may ignore
synthetic pointer events), with slider seeding correcting the
landing position.

## Test mode (verify the mechanism anywhere)

Append `?bloodclone-test=1` (or `&bloodclone-test=1`) to a playback
URL. Once playback is running, the extension blacks out for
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

Live status (2026-12-29): blackout verified live on Peacock and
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
- **Creator mode is the one deliberate exception:** while the panel
  is open, real filtering effects are suspended so the maker can
  see the scene being marked — but a segment in the **current
  editor model** (unsaved edits and newly marked segments included)
  matching the playhead still shows an opaque **gray indicator
  overlay** (content blocked, label legible) labeled with its
  would-be action and time range
  (e.g. `SKIP · 0:23:25 → 0:23:44`), and the corresponding editor
  row is highlighted. Close the panel to preview the real effect.
- Text tracks are hidden during any active action and restored
  after — with one exception: a `mute` segment tagged
  `profanity:<word>` (caption-harvested language segments) keeps
  captions visible and redacts only the tagged words to `█` on the
  Disney+ DOM path, so a sung line survives around the muted word.
  Untagged `mute` segments keep the legacy hide behavior, as do
  `textTracks` players (cue text can't be safely rewritten there).
  Disney+ renders captions as DOM (Hive subtitle renderer
  inside the player UI's shadow DOM, `textTracks` empty): the
  extension pierces the shadow roots, sets the wrapper/cue boxes
  to `display:none` while an action is active (reasserted every
  maintenance pass), and restores them after — verified live on
  Disney+ (2026-12-31). The finder is a targeted depth-first walk
  (per-shadow-root Hive-class queries, descending into shadow
  roots in DOM order under an element budget — a breadth-first
  version exhausted its caps on the huge player-ui shadow DOM and
  never reached the Hive region; negative searches back off).
  Language-mute redaction re-walks the cached caption elements
  every frame so Hive re-renders can't leak a word between finder
  runs; other players' captions are handled by the text-track path
  above.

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
- **Caption harvest is creator-mode only:** it needs CC enabled in
  the player and a play-through with the panel open (filtering is
  suspended then, so harvest while scanning, not during a filtered
  family viewing). Word positions inside a cue are estimated, not
  exact (see Creator mode).
- Action overlap precedence is `skip > mute > blank > blur > fast`
  (core `ACTION_PRECEDENCE`); `skip` seeks in player time
  (`end + pad + mapper offset`, clamped to duration, blank overlay
  shown until the seek lands) and `fast` sets `playbackRate` 8 —
  both best-effort on chunked players (Disney+), where a seek can
  land in a different chunk. Playback prefs (above) are on/off per
  category — Language additionally per word/severity group — not per
  level for visual categories; segment level stays creator-panel
  metadata. (`mute` segments still mute audio only, by their explicit
  action, in enabled categories.)

## Tests

```sh
node --test filtering/filter-extension/test_core.js filtering/filter-extension/test_filterfile.js filtering/filter-extension/test_bundled.js
```

`test_bundled.js` guards the bundled set against the canonical
filters (`../filter-file/filters/*.json`): it fails if
`intervals.js` drops out of the manifest's content scripts, if a
bundled entry is malformed, if the canonical asset set, the bundled
keys and the promotion registry (`../broadcast/library.json`)
asset_ids differ in any direction, if the bundled segments
(timestamps and `tags`) differ from the canonical segments for an
asset, or if a registry entry's fields
(service/title/season/episode/year/cuts/url) differ from the
derivation from its canonical filter.

## Legal posture

Personal-use sideload only; respecting each service's terms is on
the user. Segment timestamps + labels only — nothing here downloads,
copies or modifies the stream itself.
