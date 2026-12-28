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
  "602fd345-3ad6-33fd-a70d-a0e059b8d38a": []
};
