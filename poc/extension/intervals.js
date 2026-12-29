// BloodClone bundled intervals.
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
  // Oppenheimer (asset id from the Peacock URL). No intervals precomputed yet.
  "602fd345-3ad6-33fd-a70d-a0e059b8d38a": [],
  // Tell Me Lies S1E1 (Disney+ playback UUID). First-pass live scan
  // (poc/pipeline, rate 4x): confirmed tier only; suspects are in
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
