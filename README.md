# CoverScene

CoverScene is a free, open-source (MIT) Chrome extension that filters
scenes in Peacock, Disney+, and Hulu — including Hulu content played
inside Disney+. During the segments listed in a filter file, it applies
a per-segment action: black out the picture (the default), blur the
picture, mute the audio, skip past the segment, or fast-forward through
it at 8×.

- **Website / install guide:** <https://coverscene.app/install>
- **Latest release zip:** <https://github.com/tpaulshippy/coverscene/releases/latest/download/coverscene.zip>
- **Extension source:** [`filtering/filter-extension/`](filtering/filter-extension/)
- **Detailed extension notes:** [`filtering/filter-extension/README.md`](filtering/filter-extension/README.md)

Vanilla JavaScript, Manifest V3, no build step, no account, and no
network requests.

## What it does

Each segment in a filter file has content-time `start`/`end` seconds
(the title's own timeline, ad pods excluded), plus `category`, `level`,
`action`, and `note` fields. While a segment is playing, CoverScene
applies its action:

| Action | Effect |
|---|---|
| `blank` (default) | Blacks out the picture only; audio keeps playing. Also used when `action` is missing or invalid. |
| `blur` | Blurs the picture only. |
| `mute` | Mutes the audio only. |
| `skip` | Seeks past the segment. |
| `fast` | Plays the segment at 8× speed. |

A ±1.0s pad is applied around each segment, and a content-time mapper
accounts for ad pods stitched into the player's timeline, so timestamps
stay aligned with the movie timeline. When segments overlap, only the
highest-precedence action applies: `skip > mute > blank > blur > fast`.

During playback, `Ctrl/Cmd+Shift+F` opens a **filter settings panel**
listing only the categories present on the title you have loaded —
VidAngel-style, each with how many elements it contains (e.g. “Nudity ·
3 elements”). Turn a category off and elements belonging solely to
that category play unfiltered;
changes apply immediately without pausing playback. Settings are
per-title by default (the first toggle gives the title its own setting,
and “Reset this title” returns it to your all-titles defaults, which
live on the Options page). A segment tagged with several categories
stays filtered while any of them is on. Everything is filtered by
default, so existing setups are unchanged until you opt out of a
category. Language gets finer control: its row expands into the
individual profane words tagged on the title, grouped by severity
(Strong / Moderate / Mild / Other), each with its own switch — turning a word
off leaves segments made of other words filtered, and the master
Language switch turns off every language-only segment at once
(multi-category segments can still stay filtered via their other
category).

Playback behavior is deliberately conservative:

- A known title with segments but an unknowable playback position
  **fails black** rather than leaking a flagged scene.
- A title with no segments **fails open** — the extension never blacks
  out a whole title for lack of data.
- Pausing inside a segment stays covered (a still frame would leak);
  playback ending restores everything.
- Text tracks are hidden during an action and restored afterward,
  including Disney+'s DOM-rendered captions — except a language
  `mute` segment tagged `profanity:<word>`, which keeps captions
  visible with just the profane word block-redacted.

## Install

CoverScene is sideloaded — there is no Chrome Web Store listing.

### From the release zip

1. Download [`coverscene.zip`](https://github.com/tpaulshippy/coverscene/releases/latest/download/coverscene.zip)
   (always the latest release; see <https://coverscene.app/install>).
2. Unzip it and keep the folder intact — `manifest.json` must sit at
   the top level of the unzipped `coverscene-<version>` folder.
3. Open `chrome://extensions` in Chrome (in Edge, use
   `edge://extensions`), enable **Developer mode**, click
   **Load unpacked**, and select the unzipped folder.
4. Optionally pin CoverScene via the puzzle-piece toolbar menu.
5. Right-click the extension icon → **Options** to import filter files.
6. Reload your streaming tab so the extension can attach to the player.

To update, replace the files inside the same folder with the new
version's files, reload the extension (↻ on `chrome://extensions`), and
reload the streaming tab. Imported filters persist in local storage
until the extension is removed.

### From source

Clone this repository and **Load unpacked** the
[`filtering/filter-extension/`](filtering/filter-extension/) folder the
same way. After editing any file there, reload the extension and the
streaming tab.

A small bundled set of filters applies automatically, including:

- *Die Hard* (1988) — language muting with caption redaction, plus sex
  skips carried over from VideoSkip (timings pending verification
  against the Disney+ clock)
- *Oppenheimer* (2023)
- *24*, Season 1 Episodes 1–3
- *Hamilton* (2020) — language muting with caption redaction, plus one skip
- *Alien* (1979) — Peacock nudity blanking (2 segments converted from
  VideoSkip; timings pending verification against the Peacock clock)

## Filter files

Import filter files from the **Options** page (right-click the
extension icon → **Options**). Three formats are accepted:

- **`.json`** — the canonical format: Clean Movie Night's native
  `cleanstream-filter` JSON plus service `identifiers`. Files are
  shared with the Clean Movie Night / VideoSkip ecosystem.
- **`.skp`** — VideoSkip Exchange format.
- **`.mcf`** — MovieContentFilter format.

A file carrying a playback asset ID applies to that title
automatically. Title-only files (typical `.skp` files) import into the
library but do not auto-apply — re-import with the Options page's
asset-ID field set to the playback UUID from the movie URL. Use the
UUID seen during playback, not a details-page ID: a Disney+ details
(`/browse/entity-`) ID can differ from its `/play/` ID, and a Hulu
series page ID is show-level while each episode plays at its own UUID.

Imported files persist in `chrome.storage.local` and can be
re-exported as `.json`, `.skp`, or `.mcf` from Options. The full
format spec, converters (including the extension-side
`filterfile.js`), and examples live in
[`filtering/filter-file/`](filtering/filter-file/SPEC.md).

## Creator mode

During playback, press `Ctrl/Cmd+Shift+M` to open a panel for
hand-marking this title's segments — no imported file needed. While
the panel is open, filtering effects are suspended so you can see the
scene you are marking (a gray indicator still covers the current
segment); closing the panel resumes filtering immediately.

- Mark segment starts/ends with the panel buttons or the `[` / `]`
  keys, and step ±1s with `,` / `.`.
- Edit each segment's times, category, level, action, and note; jump
  to a segment's start or delete it (with undo).
- **Save** applies the filter to this title right away. Saving zero
  segments means "checked, no cuts" for that title.
- **Export** downloads the current edits as `.json`, `.skp`, or
  `.mcf` — also the path when the page has no detectable asset ID.

Marks capture mapped content time (ad pods already accounted for),
never raw player time, so chunked Disney+ playback cannot skew them.

For language-heavy titles (e.g. *Hamilton*), the panel can also
**harvest the caption track** while playing with CC enabled:
captured cues are stamped in content time, downloadable as `.vtt`,
and **Mute profanity from captions** turns profane cues into
per-word-tagged (`profanity:<word>`) `mute` segments — severity as
the segment level — ready to edit and Save. At playback those
segments mute the audio while the caption line stays visible with
only the tagged word redacted.

### Test mode

Append `?bloodclone-test=1` (or `&bloodclone-test=1`) to a playback
URL to verify the mechanism with no filter file: once playback is
running, the picture blacks out for 20 seconds starting 8 seconds in
(audio continues), once per page load.

## Privacy and permissions

CoverScene requests only the `storage` permission and host access to
`peacocktv.com`, `disneyplus.com`, and `hulu.com`. There is no account
and the extension makes **no network requests** — importing and
exporting are local files, and imported filters stay in
`chrome.storage.local`.

## Known limitations

- Ad-pod detection is heuristic and best-effort; a missed pod can
  shift later segments until a seek or discontinuity re-syncs the
  content-time mapper. Precise Disney+ mapping across ad pods is not
  fully verified.
- Picture-in-picture is blocked where the player honors that;
  casting renders outside the page and cannot be filtered.
- Hulu can lag the URL behind the actually-playing episode during
  episode transitions.
- Category playback preferences are on/off per category, not per
  level — the per-segment `action` chosen in the file or creator panel
  is what plays for elements in an enabled category.

See the [detailed extension README](filtering/filter-extension/README.md)
for asset-ID URL patterns, the fail policy in full, and live-verification
status.

## Development

The extension source is in [`filtering/filter-extension/`](filtering/filter-extension/):
`manifest.json`, `content.js` (player integration), `core.js`
(content-time mapping and segment logic), `filterfile.js` (format
import/export), `intervals.js` (bundled seed filters), and the Options
page. Pushes touching the extension automatically cut a GitHub release
with the install zip.

Run the extension tests from the repository root:

```sh
node --test filtering/filter-extension/test_core.js filtering/filter-extension/test_filterfile.js filtering/filter-extension/test_bundled.js
```

`intervals.js` is generated from the canonical filters in
`filtering/filter-file/filters/` — do not hand-edit it; see the
[format spec](filtering/filter-file/SPEC.md) for how the bundled set is
regenerated.

## Repository layout

- [`filtering/filter-extension/`](filtering/filter-extension/) — the
  CoverScene extension source (this README's subject), with its own
  detailed [`README.md`](filtering/filter-extension/README.md).
- [`filtering/filter-file/`](filtering/filter-file/SPEC.md) — filter
  file format spec, converters, canonical filters, and examples.
- [`filtering/marketing/`](filtering/marketing/) — the
  `coverscene.app` website and install page.
- [`directory-app/`](directory-app/README.md) — the separate Syft
  Watching kid-friendly search page (`public/` + `functions/`); see its
  [README](directory-app/README.md).

## License and legal posture

CoverScene is open source under the [MIT License](LICENSE). It is
personal-use sideload software: filter files contain segment
timestamps and labels only, and nothing here downloads, copies, or
modifies the stream itself. Respecting each service's terms is the
user's responsibility. CoverScene is an independent project and is not
affiliated with, endorsed by, or sponsored by Peacock, Disney+, Hulu,
or their parent companies.
