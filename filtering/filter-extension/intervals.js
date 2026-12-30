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
// a non-empty storage array replaces the bundled array for that asset.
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
  // Tell Me Lies S1E1 (Disney+ playback UUID). First-pass live scan
  // (filtering/scanner, rate 4x): confirmed tier only; suspects are in
  // runs/tell-me-lies-s1e1.asset.json review list, not yet applied.
  "2a2a3219-926d-44cc-9034-cbc35cc8b9fa": [
    // (Removed 2026-12-28: former confirmed [738.954,740.954] scan
    // hit -- single sample at 0.6046, no verifier, and dense
    // resampling of presentation ~620-1065 found no corroborating
    // frames (only false-positive buttocks hits on clothed scenes).
    // Likely covered-breast misread; treat as suspect only.)
    // Bedroom shot: user-flagged at presentation ~7:52 during live
    // verification (~3s of exposed nudity). Dense resample scored
    // FEMALE_BREAST_EXPOSED 0.71 at presentation ~471.5-475; the 4x
    // scan missed it (samples landed on covered frames at scan
    // content 504.5-552.2, ~+33s drift vs presentation). Window is
    // in PRESENTATION (slider) coordinates -- the mapper seeds
    // primarily from the remaining-time readout (accurate ~1-1.5s,
    // verified: active@467.5/inactive@479.0 for the previous
    // [468.5,478] window) with slider valuenow as fallback.
    // Shot-only window, no pre-roll: [469.5,476.5] vs shot
    // 471.5-475 (+/-1s extension PAD only).
    // Later weaker hits in that scene (<=0.38) and the 580s suspect
    // stay unfiltered pending verification. NOTE: the other
    // intervals in this file are still scan-content coordinates
    // (drift vs presentation grows to ~+60s by episode end) --
    // convert during verification.
    {
      "start": 469.5,
      "end": 476.5
    }
  ],
  // Tell Me Lies S1E2. Same first-pass scan session.
  // (Removed 2026-12-28: former confirmed scan hits at
  // [2018.629,2020.629] (0.73) and [2687.033,2691.109] (0.79) --
  // dense resampling found no corroborating >=0.5 frames anywhere
  // in their plausible presentation ranges (A: ~1941-2158 fine +
  // 620-1941 coarse; B: 2616-2702 fine, mostly ad-pod playback).
  // Only false positives (clothed cleavage/chest misreads, ad
  // frames). Likely marginal FPs or sub-second flashes; treat as
  // suspects pending human verification timestamps. No confirmed
  // intervals for S1E2 until a shot is user-flagged + pinpointed.)
  "dcf1f258-5d4b-449b-92e2-f7f41f07795d": [],
  // Tell Me Lies S1E3. Complete rescan (supersedes scan-1 partial;
  // scan-1 files kept as tell-me-lies-s1e3-scan1.* cross-check).
  // Suspects are in runs/tell-me-lies-s1e3.asset.json review list.
  "336aa7ca-7546-4dcc-8cb8-e5ca3e3128b9": [
    {
      "start": 2602.165,
      "end": 2618.257
    },
    {
      "start": 3204.446,
      "end": 3206.446
    }
  ]
};
