// BloodClone bundled intervals (seed/fallback only -- the normal way
// to add titles is importing a filter file on the extension's Options
// page; see README.md and ../filter-file/SPEC.md).
//
// Intervals are content-time seconds (the movie's own timeline, i.e.
// video.currentTime on the main feature -- not wall-clock, not ad-pod time),
// as { start, end } objects. Pads (+/- PAD seconds) are applied in
// content.js, not here: an interval {start: 100, end: 110} blacks out
// roughly [99, 111] at the current PAD=1.0.
//
// Storage overrides win: at runtime content.js merges these bundled values
// with chrome.storage.local `intervalsByAsset` (same shape) and, per asset,
// a stored array (even empty) replaces the bundled array for that asset.
//
// Format / example:
//   "602fd345-3ad6-33fd-a70d-a0e059b8d38a": [
//     { "start": 123.4, "end": 128.0 },
//     { "start": 3600.0, "end": 3605.5 }
//   ]

globalThis.BLOODCLONE_INTERVALS = {
  // Oppenheimer (2023) (BluRay) (asset id from the Peacock URL).
  // Supplied as sequential parts; even-numbered parts are the nudity
  // segments to black out. Cumulative content-time derived from part
  // lengths (no padding here; content.js adds +/-1.0s PAD):
  //   Part 1 00:23:12 (1392s)             -> [0, 1392]
  //   Part 2 00:01:27 (87s, nudity)       -> [1392, 1479]   00:23:12-00:24:39
  //   Part 3 00:50:01 (3001s)             -> [1479, 4480]
  //   Part 4 00:00:27 (27s, nudity)       -> [4480, 4507]   01:14:40-01:15:07
  //   Part 5 00:00:29 (29s)               -> [4507, 4536]
  //   Part 6 00:00:54 (54s, nudity)       -> [4536, 4590]   01:15:36-01:16:30
  //   Part 7 01:43:46 (6226s)             -> [4590, 10816]  total 03:00:16
  // Correction 2026-12-29 (measured live on the Peacock asset):
  // exposure shot at asset t 1673-1677 (NudeNet FEMALE_BREAST_EXPOSED
  // 0.66-0.69 + VLM nudity=2 on steps 1673-1676, clean at 1671/1677;
  // one weak buttocks suspect at asset 1602 was VLM-rejected).
  // Peacock presentation (content) clock = asset t - 194.8s (asset
  // dur 11018.8 vs presentation dur 10824; measured offset ~195 at
  // asset 1550, ~192 at asset 4519), so exposure is content-time
  // ~[1478, 1482] -- at/just past this clip's BluRay end (1479).
  // Part 2 end extended 1479 -> 1492 to cover the measured exposure
  // plus offset uncertainty (~+/-4s; content.js adds +/-1.0s PAD).
  // Mapper verified live 2026-12-29: extension seeds presentation
  // offset from the Peacock slider (aria-valuemax 10824) and blackout
  // fired at asset ~1587 (content 1392) through the exposure shot.
  // Start unchanged: scene dialogue begins content ~1392 (asset
  // ~1587), no other exposure inside the clip.
  "602fd345-3ad6-33fd-a70d-a0e059b8d38a": [
    {
      "start": 1392.0,
      "end": 1492.0
    },
    // Parts 4/6 correction 2026-12-29 (measured live, asset clock =
    // content + 194.8s): Part 4 exposure at asset ~4701-4709 (VLM
    // nudity=2; content ~4506-4514) overruns clip end 4507 -> end
    // extended to 4518. Part 6 exposure at asset ~4739 and ~4761-4767
    // (content ~4545 and ~4566-4572) is inside the clip; tail samples
    // to asset ~4791 are VLM-clean (nudity 0-1) -> end extended
    // 4590 -> 4598 for lag/offset margin. Presented-frame lag in the
    // guest shifts captures by up to ~8s between passes; margins
    // above cover the union of both passes' hits.
    {
      "start": 4480.0,
      "end": 4518.0
    },
    {
      "start": 4536.0,
      "end": 4598.0
    }
  ],
  // 24 S1E1 (Disney+, promoted 2026-12-30 with manual edits: first two
  // scanner cuts dropped, kissing cut extended to 28:00). Source:
  // filtering/scanner/runs/24.promoted.syft.json (gitignored run artifact;
  // registry entry in filtering/broadcast/library.json). Content-time
  // seconds. These were promoted into the guest VM's extension storage
  // only — mirrored here so host-browser installs carry them too.
  "97e1a3fe-f313-44c7-978c-23537db1bab9": [
    { "start": 1652.0, "end": 1680.0 },
    { "start": 2054.0, "end": 2078.0 }
  ],
  // Rivals S1E1 (Disney+, scanner cuts; spot-checks noted in source file
  // as pending at promotion time). Source:
  // filtering/scanner/runs/rivals-s1e1.syft.json; registry entry in
  // filtering/broadcast/library.json. Content-time seconds.
  "c2548fd7-95c1-47bd-8cda-b4fe1bfa3803": [
    { "start": 1349.0, "end": 1389.0 },
    { "start": 3030.0, "end": 3084.0 }
  ],
};
