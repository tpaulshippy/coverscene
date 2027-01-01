# Filter file format — one timestamp format for all three products

Status: adopted 2026-12-29 (three-product split). Canonical file:
**cleanstream-filter JSON** (`.json` files; formerly "Syft JSON",
`.syft.json` — the extension importer still accepts that legacy suffix,
as JSON is content-sniffed), which *is* the Clean Movie Night native
filter format (`"format": "cleanstream-filter"`, v1) plus Syft-specific
fields CMN preserves untouched. Converters to/from **VideoSkip `.skp`** and
**MovieContentFilter `.mcf`** live in `filterfile.py` (scanner/host)
and `filterfile.js` (extension) — keep them in lockstep; both are
tested against `examples/`.

## Why this shape

Clean Movie Night does not invent its tags: its built-in scene tags
come from the VideoSkip Exchange (videoskip.org), narrowed to
timestamps + categories + short labels, and it imports user/community
files in exactly two syntaxes (verified against the published
extension, v0.3.3, `src/shared/parsers.js`):

- JSON with a `segments` array ("cleanstream-filter"), and
- VideoSkip `.skp` text files (by content sniffing).

Its community-repo index keys files by `"<service>:<id>"` or
`"name:<normalized-title>"`, and its pack offsets are per-service
seconds. So a filter file that uses the same JSON shape, category names
(`sex`, `violence`, `language`, `substance`, `intense`, `other`),
levels (1–3) and actions (`skip`, `mute`, `blank`, `blur`, `fast`)
round-trips through CMN unchanged apart from our extra fields.
`.mcf` support (MovieContentFilter / WebVTT) covers the wider
ecosystem (Kodi addon, CleanStream); CMN itself does not parse it.

## Canonical JSON

```json
{
  "format": "cleanstream-filter",
  "version": 1,
  "title": "Oppenheimer",
  "year": 2023,
  "identifiers": { "peacock": "602fd345-3ad6-33fd-a70d-a0e059b8d38a" },
  "offsets": { "peacock": 0 },
  "anchors": [],
  "segments": [
    { "start": 1392.0, "end": 1492.0, "category": "sex", "level": 3,
      "action": "blank", "note": "nudity, BluRay part 2 extended for measured Peacock offset",
      "source": "syft-manual" }
  ]
}
```

- Times are **content-time seconds** (the title's own timeline, no ad
  pods). The extension applies its ±1s pad and ad-pod mapping; other
  consumers apply their own offsets (`offsets`, per service, seconds
  to add — CMN's pack uses the same idea).
- `identifiers` maps service name → **playback** asset UUID (the UUID
  in the `/play/…` / `/watch/…` URL during playback, never a
  details-page id — see filter-extension README). This is what makes
  a file apply to the right asset in our extension, and it is also
  CMN's `"<service>:<id>"` community-index key.
- `segments[].category` uses CMN names. Scanner categories map in per
  the taxonomy table below (`nudity`/`sexual_activity`/`kissing`/
  `immodesty` → `sex`, `violence`/`gore` → `violence`,
  `substance_use` → `substance`, `frightening_disturbing` → `intense`,
  `medical_body_process`/`vulgar_gesture` → `other`).
- `segments[].tags` (optional list of strings): the **scanner taxonomy
  preserved verbatim** — `nudity`, `sexual_activity`, `kissing`,
  `immodesty`, `violence`, `gore`, `substance_use`,
  `medical_body_process`, `vulgar_gesture`, `frightening_disturbing`
  in that canonical order — even though `category` collapses several
  of them (e.g. `nudity`/`sexual_activity` → `sex`).
  A segment may carry several tags (every category at/above its bar on
  the merged scanner window); scalar-classifier windows are tagged
  `["nudity"]` (the classifier only scores nudity-class labels).
  Untagged legacy segments have no `tags` (unknown — consumers do not
  invent them). Playback category preferences act on `tags` first
  (e.g. “sex but no nudity”), precisely because the CMN `category`
  cannot express that distinction; untagged segments fall back to
  their CMN `category`. CMN ignores the field (preserved untouched on
  import, like `identifiers`). The extension's playback projection
  (JS `intervalsByAsset`, Python `intervals_by_asset`, and the
  bundled `intervals.js` generated from it) therefore carries
  `category` (the CMN bucket) alongside `start`/`end`/`action`/
  `tags`/`pad` whenever it is mappable, so playback can classify
  untagged segments.
- `segments[].pad` (optional, seconds): per-segment playback pad for
  this segment instead of the player's global 1s pad. Valid only when a
  real number (not bool), finite, `0 <= pad <= 5`; normalization
  preserves it rounded to 3 decimals (ms) and omits it when
  invalid/absent. Absent = the global pad applies (currently ±1s).
  Caption-harvest language segments use `pad: 0.5`. Their generator
  windows (`before: 1.0`, `after: 1.5` around the estimated word
  position in the cue, clamped to the cue) are deliberately wide —
  effective margins 1.5s at the head and 2.0s at the tail — because
  word timing inside a cue is estimated proportionally and sung/held
  words can land later than the estimate. Not representable in
  `.skp`/`.mcf` (no field there, unlike `tags` which ride the note
  suffix described below — `.json` is lossless).
- Language segments from caption harvest (`source: "caption-harvest"`):
  `category` is `language`, `action` is `mute`, `level` is the word
  severity (1 mild .. 3 strong), and `note` is the bare words joined
  `", "` (never lyric text). They carry one tag per distinct word,
  `profanity:<word>` (e.g. `["profanity:fuck", "profanity:shit"]`), so
  playback preferences mute by word/severity group, and `pad: 0.5`
  (above).

### Scanner taxonomy (visual categories)

VidAngel-like VISUAL mains; language is excluded (audio-only — the
scanner scores frames, never audio):

| VidAngel main | Scanner categories | CMN category |
|---|---|---|
| Intimacy | `sexual_activity`, `kissing` | sex |
| Nudity | `nudity`, `immodesty` | sex |
| Violence | `violence`, `gore` | violence |
| Substances | `substance_use` | substance |
| Other-visual | `medical_body_process`, `vulgar_gesture`, `frightening_disturbing` | other, other, intense |
- `segments[].action`: what to do in the window. Our extension
  honors it per segment: `skip` seeks past the segment, `mute`
  silences audio only, `blank` (the default, also used for
  missing/invalid values) blacks out the picture only — the audio
  keeps playing — `blur` blurs the picture only, and `fast` plays
  at 8×. When segments overlap, only the highest-precedence action
  applies (`skip > mute > blank > blur > fast`). The field is also
  preserved for CMN (its users may choose skip/mute/cover per
  category in their profile).
- `segments[].source`: provenance (`syft-scanner`, `syft-manual`,
  `videoskip`, `mcf`, …). `note`: short human label.

A file with no `identifiers` still imports into CMN by title match,
and into our extension's library list — but our extension only
auto-applies by asset UUID, so the options page warns and offers a
manual "apply to asset ID" field.

## .skp (VideoSkip Exchange)

```
0:23:12.00 --> 0:24:52.00
sex video 3 (nudity, BluRay part 2 extended for measured Peacock offset)

{"peacock": 0}
```

Clock `H:MM:SS.cc`; label `<category-word>[ audio| video| blur| fast] <level> [(note)]`;
category words: `sex`, `violence`, `profanity`, `substance`, `intense`,
`other`. Trailing JSON line is the per-service offsets object. The
optional leading screenshot-anchor block and trailing data-URI
screenshot are parsed/skipped, never required. Identifiers/title do
not survive `.skp` (title comes from the filename) — `.json` is
the lossless form; `.skp` is for sharing with CMN/VideoSkip users.
Segment `tags` have no `.skp` field either: as a documented lossy
interchange they are appended to the note text as `(tags: a,b)`
(e.g. `sex video 2 (scanner hit (tags: nudity,gore))`). Our `.skp`
parser reconstructs the `tags` list from that suffix — but only in
the generated forms: a parenthesized `(tags: a,b)` at the end of the
note, or a bare `tags: a,b` as the whole note; ordinary note text
ending in `tags: x` is left untouched. Limitations: tags containing
`,`, `(`, or `)` are omitted at serialize time (they cannot survive
the delimiters), while whitespace-bearing tags round-trip whole.
Segment `pad` likewise has no `.skp` field and does not survive this
format.

## .mcf (MovieContentFilter)

```
WEBVTT MovieContentFilter 1.1.0
NOTE
TITLE Oppenheimer
YEAR 2023
TYPE movie
NOTE PEACOCK 602fd345-3ad6-33fd-a70d-a0e059b8d38a

0:23:12.00 --> 0:24:52.00
sex=high nudity, BluRay part 2 extended for measured Peacock offset
```

Cue payload `category=low|medium|high note` (parser also accepts
`category level (note)` and scanner category names, including
underscore names such as `substance_use=high`). `blank` segments use
the `category=level` form; non-blank actions use the action-bearing
form `category-word[ audio| blur| fast] level [(note)]` (e.g.
`profanity audio 3` for a `mute` language segment, bare `sex 3` for
`skip`), so actions survive an MCF round-trip instead of collapsing
to `blank`. Logger-style NOTE lines keep title/year and, as extra
NOTE lines (`NOTE PEACOCK <uuid>`), our identifiers — importers
populate `identifiers` from those service NOTE lines, so an imported
`.mcf` auto-applies to the matching playback asset. As with `.skp`,
segment `tags` are appended to the cue note as `(tags: a,b)` and
our `.mcf` parser reconstructs them from that suffix under the same
rules and limitations as `.skp` above (`.json` is lossless), and
segment `pad` likewise has no `.mcf` field and does not survive
this format.

## Who produces / consumes what

| | JSON | .skp | .mcf |
|---|---|---|---|
| Scanner (product 3) emits | ✔ canonical | ✔ | ✔ |
| Extension (product 1) imports | ✔ (options page) | ✔ | ✔ |
| Clean Movie Night imports | ✔ (community repo / user file) | ✔ (user/tag import) | ✘ |
| VideoSkip Exchange users | converted via .skp | ✔ | — |

## Examples

Canonical filters live in `filters/` — one committed `.json` per
asset (`24-s1e1`, `24-s1e2`, `24-s1e3`, `die-hard-1988`, `hamilton-2020`, `oppenheimer-2023`). They are
the single source of truth: `generate_bundled.py` derives everything
else from them — `examples/<stem>.{json,skp,mcf}` triples
(regression fixtures, tested against all three syntaxes),
`../filter-extension/intervals.js` (bundled seed/fallback), and
`../broadcast/library.json` (promotion registry seed). Edit a
canonical file, then rerun:

    python3 filtering/filter-file/generate_bundled.py
