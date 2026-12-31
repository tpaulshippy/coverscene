// BloodClone pure core logic (no DOM, no chrome.*) -- shared by content.js
// and node:test (filtering/filter-extension/test_core.js). Loaded first by manifest.json.
//
// Two concerns live here so they can be unit-tested without a live player:
//   1. Interval checks against content-time seconds.
//   2. Ad-pod content-time mapping. SSAI ads (Peacock/Disney+/Hulu) are
//      stitched into the
//      same <video> timeline, so player time (currentTime) = content time +
//      cumulative ad duration. The mapper below consumes observations
//      (playerT, wallT, ad flag, seeked flag) fed by content.js and returns
//      the content time to test intervals against. It is deliberately a
//      small state machine with three mechanisms, in priority order:
//        a. In-ad accumulation: while the ad signal is present, content time
//           freezes; when the ad ends, the player-time spent in the ad is
//           added to the offset. Handles continuously-stitched pods.
//        b. Seek invariance: a user/resume seek (seeked observation) moves
//           playerT but never changes the offset. A seek *during* an ad
//           resets the ad clock so pre-seek ad time is not accumulated.
//        c. Unexplained-discontinuity compensation: if playerT jumps far
//           more/less than wall time elapsed while playing, with no seek and
//           no ad transition, the offset absorbs the excess so content time
//           stays continuous across a spliced pod boundary. Reported via
//           `resynced` so content.js can log it -- this path needs live
//           verification on a real streaming player before it is trusted.
(function () {
  'use strict';

  var UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;

  function parseAssetId(pathname) {
    var m = String(pathname || '').match(UUID_RE);
    return m ? m[0].toLowerCase() : null;
  }

  function saneIntervals(list) {
    if (!Array.isArray(list)) return [];
    return list.filter(function (iv) {
      return iv && typeof iv.start === 'number' && typeof iv.end === 'number' &&
        isFinite(iv.start) && isFinite(iv.end) && iv.end >= iv.start;
    });
  }

  // True iff content time t falls in [start-pad, end+pad] for any interval.
  // Non-finite t is never "active" here; callers decide fail-open/fail-black.
  function isIntervalActiveAt(t, intervals, pad) {
    if (typeof t !== 'number' || !isFinite(t) || !Array.isArray(intervals)) return false;
    var p = typeof pad === 'number' && isFinite(pad) ? pad : 0;
    for (var i = 0; i < intervals.length; i++) {
      if (t >= intervals[i].start - p && t <= intervals[i].end + p) return true;
    }
    return false;
  }

  // Overlap resolution order, strongest first: when several segments cover
  // the same content time, the highest-precedence action wins.
  var ACTION_PRECEDENCE = ['skip', 'mute', 'blank', 'blur', 'fast'];

  function actionPrecedenceRank(action) {
    var idx = ACTION_PRECEDENCE.indexOf(action);
    // Missing/invalid action counts as 'blank' for precedence.
    return idx >= 0 ? idx : ACTION_PRECEDENCE.indexOf('blank');
  }

  // activeSegmentAt(t, intervals, pad) -> the matched segment object (the
  // actual object from the list) or null. Matching/pad semantics mirror
  // isIntervalActiveAt (t in [start-pad, end+pad]), except entries with
  // non-finite/non-numeric times or end < start are skipped (saneIntervals
  // logic), so a zero-length segment (end == start) can still match.
  // On multiple matches the highest ACTION_PRECEDENCE wins (invalid/
  // missing action counts as 'blank'); ties go to the earliest start,
  // then the earliest end, then the first encountered.
  function activeSegmentAt(t, intervals, pad) {
    if (typeof t !== 'number' || !isFinite(t) || !Array.isArray(intervals)) return null;
    var p = typeof pad === 'number' && isFinite(pad) ? pad : 0;
    var best = null;
    var bestRank = 0;
    for (var i = 0; i < intervals.length; i++) {
      var seg = intervals[i];
      if (!seg || typeof seg !== 'object') continue;
      if (typeof seg.start !== 'number' || typeof seg.end !== 'number' ||
          !isFinite(seg.start) || !isFinite(seg.end) || seg.end < seg.start) continue;
      if (!(t >= seg.start - p && t <= seg.end + p)) continue;
      var rank = actionPrecedenceRank(seg.action);
      if (!best || rank < bestRank ||
          (rank === bestRank && (seg.start < best.start ||
            (seg.start === best.start && seg.end < best.end)))) {
        best = seg;
        bestRank = rank;
      }
    }
    return best;
  }

  // ---- ad-signal heuristic -------------------------------------------------
  // Pure classifier over a DOM snapshot supplied by content.js:
  //   { text: string, classNames: string, adSelectorHit: boolean }
  // Heuristic only -- live player DOMs must be checked against this before
  // relying on it (see README "Known limitations"). Patterns cover Peacock
  // ("Ad 1 of 2", "your video will resume") and the Disney+/Hulu SSAI pod
  // chrome ("Ad 1/3 · 0:15", countdown, "ad break"). A bare "Ad" label is
  // deliberately NOT a text signal: it false-fires on titles ("Ad Astra").
  // adSelectorHit comes from content.js querying known ad-bar selectors
  // (Hulu `.AdUnitView__adBarContainer` / `.Timeline__playhead--ad` are
  // live-calibrated community selectors; the Disney+ testids are inferred
  // and that player partly renders in shadow DOM -- see README).
  var AD_TEXT_RE = /(ad\s*\d+\s*of\s*\d+|ad\s*\d+\s*\/\s*\d+|ad\s*[•·]\s*\d+:\d\d|your video will resume|will resume in|advertisement|ad ends in|ad break|ads?\s+remaining|skip ad\b|sponsored)/i;

  function detectAd(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return { isAd: false, reason: null };
    if (snapshot.adSelectorHit) return { isAd: true, reason: 'selector' };
    var text = String(snapshot.text || '');
    var m = text.match(AD_TEXT_RE);
    if (m) return { isAd: true, reason: 'text:' + m[0].toLowerCase() };
    var tokens = String(snapshot.classNames || '').toLowerCase().split(/[\s_-]+/);
    for (var i = 0; i < tokens.length; i++) {
      var tok = tokens[i];
      if (tok === 'ad' || tok === 'ads' || tok === 'advert' || tok === 'advertisement' ||
          tok.indexOf('advert') === 0) {
        return { isAd: true, reason: 'class:' + tok };
      }
    }
    return { isAd: false, reason: null };
  }

  // ---- content-time mapper -------------------------------------------------
  // createContentMapper() -> { update(obs), offset() }
  // obs: { playerT:number, wallT:number(s, monotonic), playing:boolean,
  //        ad:boolean, seeked:boolean }
  // update returns { contentT, inAd, offset, resynced }.
  var JUMP_TOLERANCE_S = 2.0; // excess beyond elapsed wall time = discontinuity
  var MAX_AD_POD_S = 1800;    // sanity bound: longer "ads" are ignored, not accumulated

  function createContentMapper() {
    var offset = 0;          // cumulative ad seconds inserted into playerT
    var inAd = false;
    var adStartPlayerT = null;
    var lastPlayerT = null;
    var lastWallT = null;

    function result(contentT, resynced) {
      return { contentT: contentT, inAd: inAd, offset: offset, resynced: !!resynced };
    }

    function update(obs) {
      if (!obs || typeof obs.playerT !== 'number' || !isFinite(obs.playerT)) {
        return result(NaN, false); // caller fail-closes/handles unknown position
      }
      var playerT = obs.playerT;
      var wallT = typeof obs.wallT === 'number' && isFinite(obs.wallT) ? obs.wallT : null;
      var ad = !!obs.ad;
      var resynced = false;

      if (lastPlayerT === null) { // first observation: adopt playerT as-is
        lastPlayerT = playerT;
        lastWallT = wallT;
        if (ad) { inAd = true; adStartPlayerT = playerT; }
        return result(inAd ? playerT - offset : playerT - offset, false);
      }

      // (b) Seek during an ad: restart the ad clock at the seek target so
      //     only post-seek ad time accumulates. Content offset unchanged.
      if (obs.seeked && inAd && ad) {
        adStartPlayerT = playerT;
      } else if (obs.seeked && inAd && !ad) {
        // Seek landed us out of the ad: drop the partial pod unaccumulated.
        inAd = false;
        adStartPlayerT = null;
      } else if (obs.seeked && !inAd) {
        // Ordinary content seek: offset unchanged by definition --
        // unless playerT jumped backward by more than a plausible
        // user seek (>20s): that is a chunk/element swap resetting
        // chunk-local time, so absorb the drop to keep content time
        // continuous (content.js slider seeding corrects the small
        // residual seek delta within ~0.5s).
        if (lastPlayerT !== null && playerT < lastPlayerT - 20) {
          offset += (playerT - lastPlayerT);
          resynced = true;
        }
      } else if (!obs.seeked) {
        // (a) Ad transitions (continuous stitching, no jump expected).
        if (ad && !inAd) {
          inAd = true;
          adStartPlayerT = playerT;
        } else if (!ad && inAd) {
          var pod = playerT - adStartPlayerT;
          if (pod > 0 && pod <= MAX_AD_POD_S) offset += pod;
          inAd = false;
          adStartPlayerT = null;
        } else if (!inAd && obs.playing && wallT !== null && lastWallT !== null) {
          // (c) Unexplained discontinuity while playing content.
          var excess = (playerT - lastPlayerT) - (wallT - lastWallT);
          if (excess > JUMP_TOLERANCE_S || excess < -JUMP_TOLERANCE_S) {
            // Offset may go negative on chunked players (Disney+
            // resets playerT every ~44s chunk): each reset absorbs
            // ~-chunkDur so content time stays continuous. Do NOT
            // clamp at 0 -- that destroys accumulation and content
            // time collapses to chunk-local time after the first reset.
            offset += excess;
            resynced = true;
          }
        }
      }

      lastPlayerT = playerT;
      lastWallT = wallT;

      if (inAd) {
        // Content time freezes at the ad boundary for the pod's duration.
        return result(adStartPlayerT - offset, resynced);
      }
      return result(playerT - offset, resynced);
    }

    return {
      update: update,
      offset: function () { return offset; },
    // Align content time to an external absolute position (e.g. the
    // player's Timeline slider value): offset := playerT - contentT.
    // Used by content.js on first observation and after large drift
    // (cross-chunk seeks), where playerT alone cannot recover the
    // absolute position.
    seed: function (contentT, playerT) {
      offset = playerT - contentT;
      inAd = false; adStartPlayerT = null;
      lastPlayerT = playerT; lastWallT = null;
    },
      reset: function () {
        offset = 0; inAd = false; adStartPlayerT = null;
        lastPlayerT = null; lastWallT = null;
      }
    };
  }

  // ---- manual creator-mode helpers -----------------------------------------
  // Pure logic for the panel in content.js where a user marks in/out
  // timestamps while scrubbing and edits the resulting segments before
  // saving them as filter-file segments. No DOM here, so the panel only
  // has to wire inputs to these functions.

  // parseTimestamp(str) -> seconds (number), or NaN when unparseable.
  // Accepts plain seconds ("90", "90.5", "90,5" with a comma decimal),
  // "m:ss"/"mm:ss" and "h:mm:ss", each with an optional fractional part on
  // the last component ("1:02:03.5"). Surrounding whitespace is trimmed.
  // Rejects empty/non-string/negative input, more than three colon parts,
  // any empty part, a part after the first that is >= 60 (in colon form),
  // and any part that is not fully numeric -- each part is regex-validated
  // whole so trailing junk like "12:34abc" cannot slip past parseFloat.
  function parseTimestamp(str) {
    if (typeof str !== 'string') return NaN;
    var s = str.trim();
    if (!s) return NaN;
    var parts = s.split(':');
    if (parts.length > 3) return NaN;
    var total = 0;
    for (var i = 0; i < parts.length; i++) {
      var part = parts[i];
      if (!part) return NaN;
      var isLast = i === parts.length - 1;
      var value;
      if (isLast) {
        // Fractional part (dot or comma decimal) allowed only here.
        if (!/^\d+(?:[.,]\d+)?$/.test(part)) return NaN;
        value = parseFloat(part.replace(',', '.'));
      } else {
        if (!/^\d+$/.test(part)) return NaN;
        value = parseInt(part, 10);
      }
      // In colon form every part after the first is a sub-minute field.
      if (parts.length > 1 && i > 0 && value >= 60) return NaN;
      total = total * 60 + value;
    }
    return total;
  }

  // sortSegments(list) -> NEW array of sanitized segment copies, sorted by
  // start asc then end asc. Input is never mutated. Only object entries
  // with finite numeric start/end, start >= 0 and end > start are kept
  // (zero-length segments are dropped here, unlike saneIntervals which
  // keeps them). start/end are rounded to milliseconds; all other fields
  // on each segment are preserved via a shallow copy. Non-array -> [].
  function sortSegments(list) {
    if (!Array.isArray(list)) return [];
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var seg = list[i];
      if (!seg || typeof seg !== 'object') continue;
      if (typeof seg.start !== 'number' || typeof seg.end !== 'number' ||
          !isFinite(seg.start) || !isFinite(seg.end)) continue;
      if (seg.start < 0) continue;
      var start = Math.round(seg.start * 1000) / 1000;
      var end = Math.round(seg.end * 1000) / 1000;
      if (start === 0) start = 0; // normalize a rounded -0 to 0
      if (end === 0) end = 0;
      if (!(end > start)) continue; // drops empty/reversed, incl. after rounding
      var copy = {};
      for (var key in seg) {
        if (Object.prototype.hasOwnProperty.call(seg, key)) copy[key] = seg[key];
      }
      copy.start = start;
      copy.end = end;
      out.push(copy);
    }
    out.sort(function (a, b) {
      if (a.start !== b.start) return a.start - b.start;
      return a.end - b.end;
    });
    return out;
  }

  // validateSegmentTimes(start, end, duration) -> null when OK, else a
  // short human-readable error string for the panel to show. The duration
  // upper-bound check applies only when duration is a finite number > 0;
  // null/undefined/NaN (unknown length) means no upper-bound check.
  function validateSegmentTimes(start, end, duration) {
    if (typeof start !== 'number' || typeof end !== 'number' ||
        !isFinite(start) || !isFinite(end)) {
      return 'Start and end must be finite numbers';
    }
    if (start < 0) return 'Start must be at least 0 seconds';
    if (end <= start) return 'End must be after start';
    if (typeof duration === 'number' && isFinite(duration) && duration > 0 &&
        end > duration) {
      return 'End exceeds duration of ' + duration + ' seconds';
    }
    return null;
  }

  // findOverlaps(list) -> array of [i, j] index pairs into the SORTED
  // order (per sortSegments semantics) whose time ranges overlap, i.e.
  // next.start < prev.end for the pair. Touching segments (end == start)
  // do not overlap. Invalid entries are dropped first, so indices refer
  // to the sorted kept segments, not the raw input. Non-array -> [].
  function findOverlaps(list) {
    var sorted = sortSegments(list);
    var pairs = [];
    for (var i = 0; i < sorted.length; i++) {
      for (var j = i + 1; j < sorted.length; j++) {
        if (sorted[j].start < sorted[i].end && sorted[i].start < sorted[j].end) {
          pairs.push([i, j]);
        }
      }
    }
    return pairs;
  }

  globalThis.BLOODCLONE_CORE = {
    parseAssetId: parseAssetId,
    saneIntervals: saneIntervals,
    isIntervalActiveAt: isIntervalActiveAt,
    ACTION_PRECEDENCE: ACTION_PRECEDENCE,
    activeSegmentAt: activeSegmentAt,
    detectAd: detectAd,
    createContentMapper: createContentMapper,
    parseTimestamp: parseTimestamp,
    sortSegments: sortSegments,
    validateSegmentTimes: validateSegmentTimes,
    findOverlaps: findOverlaps,
    JUMP_TOLERANCE_S: JUMP_TOLERANCE_S,
    MAX_AD_POD_S: MAX_AD_POD_S
  };
})();
