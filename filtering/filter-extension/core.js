// BloodClone pure core logic (no DOM, no chrome.*) -- shared by content.js
// and node:test (filtering/filter-extension/test_core.js). Loaded first by manifest.json.
//
// Three concerns live here so they can be unit-tested without a live player:
//   1. Interval checks against content-time seconds (with optional
//      per-segment pad overriding the shared pad).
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
//   3. Language (profanity) filtering: a small lexicon matched whole-token
//      against harvested caption text, on-screen redaction, and conversion
//      of caption cues into 'language'/'mute' segments (words only in
//      notes/tags, never lyric text).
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

  // segmentPad(seg, defaultPad) -> the pad to use for one segment: seg.pad
  // when it is a finite number >= 0 (0 is valid and wins over the default),
  // else defaultPad when finite >= 0, else 0.
  function segmentPad(seg, defaultPad) {
    if (seg && typeof seg.pad === 'number' && isFinite(seg.pad) && seg.pad >= 0) {
      return seg.pad;
    }
    if (typeof defaultPad === 'number' && isFinite(defaultPad) && defaultPad >= 0) {
      return defaultPad;
    }
    return 0;
  }

  // activeSegmentAt(t, intervals, pad) -> the matched segment object (the
  // actual object from the list) or null. Matching/pad semantics mirror
  // isIntervalActiveAt (t in [start-pad, end+pad]), except each segment's
  // window uses segmentPad(seg, pad) -- a per-segment pad (including 0)
  // overrides the shared pad -- and entries with non-finite/non-numeric
  // times or end < start are skipped (saneIntervals logic), so a
  // zero-length segment (end == start) can still match.
  // On multiple matches the highest ACTION_PRECEDENCE wins (invalid/
  // missing action counts as 'blank'); ties go to the earliest start,
  // then the earliest end, then the first encountered.
  function activeSegmentAt(t, intervals, pad) {
    if (typeof t !== 'number' || !isFinite(t) || !Array.isArray(intervals)) return null;
    var best = null;
    var bestRank = 0;
    for (var i = 0; i < intervals.length; i++) {
      var seg = intervals[i];
      if (!seg || typeof seg !== 'object') continue;
      if (typeof seg.start !== 'number' || typeof seg.end !== 'number' ||
          !isFinite(seg.start) || !isFinite(seg.end) || seg.end < seg.start) continue;
      var p = segmentPad(seg, pad);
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

  // ---- profanity / caption harvest ---------------------------------------
  // PROFANITY_WORDS: lowercase word -> level (1 mild, 2 moderate, 3 strong).
  var PROFANITY_WORDS = {
    // level 3 (strong)
    fuck: 3, fucks: 3, fucked: 3, fucking: 3, fuckin: 3, fucker: 3,
    fuckers: 3, motherfucker: 3, motherfuckers: 3, motherfuckin: 3,
    motherfuck: 3, shit: 3, shits: 3, shittin: 3, shitty: 3, bullshit: 3,
    // level 2 (moderate)
    bitch: 2, bitches: 2, asshole: 2, assholes: 2, bastard: 2, bastards: 2,
    cocksucker: 2, cocksuckers: 2, goddamn: 2, goddammit: 2, goddamned: 2,
    piss: 2, pissed: 2, whore: 2, whoreson: 2,
    // level 1 (mild; religious exclamations observed in Hamilton cues:
    // "Jesus Christ, this will be fun", "Sweet Jesus" -- tagged level 1
    // so a future per-word/level option can leave them alone)
    damn: 1, dammit: 1, damned: 1, hell: 1, ass: 1, crap: 1,
    jesus: 1, christ: 1,
  };

  // Word normalization shared by tokens, caller-supplied word lists and
  // 'profanity:<word>' tags: lowercase, one trailing apostrophe stripped
  // ("fuckin'" -> "fuckin"). Input must be a string.
  function normalizeProfanityWord(word) {
    return word.toLowerCase().replace(/'$/, '');
  }

  // profanityDisabledKey(word) -> 'profanity:<normalized>' or null.
  // word must be a string; trimmed, lowercased, one trailing apostrophe
  // stripped (via normalizeProfanityWord); result must be non-empty and
  // match /^[a-z0-9][a-z0-9'-]*$/.
  function profanityDisabledKey(word) {
    if (typeof word !== 'string') return null;
    var normalized = normalizeProfanityWord(word.trim());
    if (!normalized) return null;
    if (!/^[a-z0-9][a-z0-9'-]*$/.test(normalized)) return null;
    return 'profanity:' + normalized;
  }

  // wordSeverityLevel(word) -> 1|2|3 from PROFANITY_WORDS after the same
  // bare-word normalization as profanityDisabledKey, else null.
  function wordSeverityLevel(word) {
    var key = profanityDisabledKey(word);
    if (!key) return null;
    var bare = key.slice('profanity:'.length);
    return Object.prototype.hasOwnProperty.call(PROFANITY_WORDS, bare)
      ? PROFANITY_WORDS[bare] : null;
  }

  // Build a normalized Set from a caller-supplied words collection (array
  // or Set). Returns null when words is null/undefined (meaning: use the
  // default lexicon); any other provided value -- including an empty
  // collection -- yields a (possibly empty) set used instead of the lexicon.
  function profanityWordSet(words) {
    if (words === undefined || words === null) return null;
    var set = new Set();
    if (typeof words.forEach === 'function') {
      words.forEach(function (w) {
        if (typeof w !== 'string') return;
        var normalized = normalizeProfanityWord(w);
        if (normalized) set.add(normalized);
      });
    }
    return set;
  }

  // profanityWordsInText(text, words?) -> [{word, index, token}] in
  // encounter order. Tokenized with /[A-Za-z]+(?:'[A-Za-z]*)?/g, so
  // hyphenated compounds split ("mother-fucker" yields "fucker") and a
  // trailing apostrophe tokenizes ("fuckin'"). Matching is whole-token
  // only against PROFANITY_WORDS, or against `words` (array/Set of words,
  // normalized the same way) when provided: "pass"/"class"/"hello" never
  // match ass/hell. word is the normalized token, token the original
  // substring, index its char offset in text. Non-string -> [].
  function profanityWordsInText(text, words) {
    if (typeof text !== 'string') return [];
    var custom = profanityWordSet(words);
    var re = /[A-Za-z]+(?:'[A-Za-z]*)?/g;
    var out = [];
    var m;
    while ((m = re.exec(text)) !== null) {
      var token = m[0];
      var word = normalizeProfanityWord(token);
      if (!word) continue;
      var matched = custom
        ? custom.has(word)
        : Object.prototype.hasOwnProperty.call(PROFANITY_WORDS, word);
      if (matched) out.push({ word: word, index: m.index, token: token });
    }
    return out;
  }

  // redactProfanity(text, words?) -> text with each matched token's letters
  // replaced by '█' (U+2588), same length; punctuation and apostrophes are
  // preserved ("Fuckin' off" -> "██████' off", "damn," -> "████,").
  // No match -> text unchanged. Non-string -> returned as-is.
  function redactProfanity(text, words) {
    if (typeof text !== 'string') return text;
    var finds = profanityWordsInText(text, words);
    if (!finds.length) return text;
    var out = '';
    var pos = 0;
    for (var i = 0; i < finds.length; i++) {
      var find = finds[i];
      out += text.slice(pos, find.index);
      for (var j = 0; j < find.token.length; j++) {
        var ch = find.token[j];
        out += /[A-Za-z]/.test(ch) ? '█' : ch;
      }
      pos = find.index + find.token.length;
    }
    out += text.slice(pos);
    return out;
  }

  function roundMs(value) {
    var rounded = Math.round(value * 1000) / 1000;
    return rounded === 0 ? 0 : rounded; // normalize a rounded -0 to 0
  }

  // mergeCaptionCues(cues) -> cleaned [{start, end, text}]: only object
  // entries with finite start >= 0, end > start and non-empty string text
  // are kept; text whitespace is collapsed to single spaces and trimmed;
  // start/end are rounded to ms; entries are sorted by start then end;
  // entries with identical normalized text whose ranges overlap or are
  // adjacent (gap <= 0.05s) merge into their union range. Non-array -> [].
  function mergeCaptionCues(cues) {
    if (!Array.isArray(cues)) return [];
    var cleaned = [];
    for (var i = 0; i < cues.length; i++) {
      var cue = cues[i];
      if (!cue || typeof cue !== 'object') continue;
      if (typeof cue.start !== 'number' || typeof cue.end !== 'number' ||
          !isFinite(cue.start) || !isFinite(cue.end)) continue;
      if (cue.start < 0 || !(cue.end > cue.start)) continue;
      if (typeof cue.text !== 'string') continue;
      var text = cue.text.replace(/\s+/g, ' ').trim();
      if (!text) continue;
      var start = roundMs(cue.start);
      var end = roundMs(cue.end);
      if (!(end > start)) continue; // dropped by rounding, as in sortSegments
      cleaned.push({ start: start, end: end, text: text });
    }
    cleaned.sort(function (a, b) {
      if (a.start !== b.start) return a.start - b.start;
      return a.end - b.end;
    });
    // Merge identical-text ranges (gap <= 0.05s, incl. overlap) per text.
    var groups = [];
    for (var g = 0; g < cleaned.length; g++) {
      var group = null;
      for (var k = 0; k < groups.length; k++) {
        if (groups[k].text === cleaned[g].text) { group = groups[k]; break; }
      }
      if (!group) {
        group = { text: cleaned[g].text, cues: [] };
        groups.push(group);
      }
      group.cues.push(cleaned[g]);
    }
    var out = [];
    for (var gi = 0; gi < groups.length; gi++) {
      var list = groups[gi].cues; // already start/end sorted
      var cur = null;
      for (var ci = 0; ci < list.length; ci++) {
        var item = list[ci];
        if (cur && item.start - cur.end <= 0.05 + 1e-9) {
          if (item.end > cur.end) cur.end = item.end;
        } else {
          if (cur) out.push(cur);
          cur = { start: item.start, end: item.end, text: item.text };
        }
      }
      if (cur) out.push(cur);
    }
    out.sort(function (a, b) {
      if (a.start !== b.start) return a.start - b.start;
      return a.end - b.end;
    });
    return out;
  }

  // profanityTagWords(seg) -> words from seg.tags entries matching
  // /^profanity:(.+)$/i (lowercased, one trailing apostrophe stripped),
  // deduped in encounter order. Missing seg/tags or no matches -> [].
  function profanityTagWords(seg) {
    if (!seg || !Array.isArray(seg.tags)) return [];
    var out = [];
    for (var i = 0; i < seg.tags.length; i++) {
      var tag = seg.tags[i];
      if (typeof tag !== 'string') continue;
      var m = tag.trim().match(/^profanity:(.+)$/i);
      if (!m) continue;
      var word = normalizeProfanityWord(m[1].trim());
      if (!word) continue;
      if (out.indexOf(word) < 0) out.push(word);
    }
    return out;
  }

  // cuesToLanguageSegments(cues, opts?) -> [{start, end,
  // category:'language', level, action:'mute', note, source:
  // 'caption-harvest', tags, pad}] harvested from profane caption cues.
  // Input is first cleaned via mergeCaptionCues. opts {pad=0.5,
  // before=0.4, after=1.5}: pad sanitizes to finite 0..5 else 0.5,
  // before/after to finite >= 0 else 0.4/1.5. Per cue, each profane word gets
  // a window around its estimated time (by char position within the cue),
  // clamped to the cue; one segment per cue unions those windows, with
  // tags 'profanity:<word>' (unique, encounter order), level = max word
  // level (default 2), and note = unique words joined ', ' (never lyric
  // text). Segments overlapping or with gap < 0.25s then merge (union
  // range/tags, level = max). Sorted by start.
  function cuesToLanguageSegments(cues, opts) {
    var o = opts && typeof opts === 'object' ? opts : {};
    var pad = (typeof o.pad === 'number' && isFinite(o.pad) &&
               o.pad >= 0 && o.pad <= 5) ? o.pad : 0.5;
    var before = (typeof o.before === 'number' && isFinite(o.before) &&
                  o.before >= 0) ? o.before : 0.4;
    var after = (typeof o.after === 'number' && isFinite(o.after) &&
                 o.after >= 0) ? o.after : 1.5;
    var cleaned = mergeCaptionCues(cues);
    var perCue = [];
    for (var i = 0; i < cleaned.length; i++) {
      var cue = cleaned[i];
      var finds = profanityWordsInText(cue.text);
      if (!finds.length) continue;
      var textLen = Math.max(1, cue.text.length);
      var cueDur = cue.end - cue.start;
      var winStart = Infinity;
      var winEnd = -Infinity;
      var words = [];
      var level = 0;
      for (var f = 0; f < finds.length; f++) {
        var find = finds[f];
        if (words.indexOf(find.word) < 0) words.push(find.word);
        var wordLevel = Object.prototype.hasOwnProperty.call(PROFANITY_WORDS, find.word)
          ? PROFANITY_WORDS[find.word] : 2;
        if (wordLevel > level) level = wordLevel;
        var frac = (find.index + find.token.length / 2) / textLen;
        var wordT = cue.start + frac * cueDur;
        var wordDur = Math.max(0.25, (find.token.length / textLen) * cueDur);
        var wStart = Math.max(cue.start, wordT - before);
        var wEnd = Math.min(cue.end, wordT + wordDur + after);
        if (!(wEnd > wStart)) {
          // Expand the end by up to 0.5s, within the cue if possible.
          wEnd = Math.min(cue.end, wStart + 0.5);
          if (!(wEnd > wStart)) wEnd = wStart + 0.5;
        }
        if (wStart < winStart) winStart = wStart;
        if (wEnd > winEnd) winEnd = wEnd;
      }
      if (!level) level = 2;
      var start = roundMs(winStart);
      var end = roundMs(winEnd);
      if (!(end > start)) end = roundMs(start + 0.001);
      var tags = words.map(function (w) { return 'profanity:' + w; });
      perCue.push({
        start: start,
        end: end,
        category: 'language',
        level: level,
        action: 'mute',
        note: words.join(', '),
        source: 'caption-harvest',
        tags: tags,
        pad: pad,
      });
    }
    perCue.sort(function (a, b) {
      if (a.start !== b.start) return a.start - b.start;
      return a.end - b.end;
    });
    var merged = [];
    for (var s = 0; s < perCue.length; s++) {
      var seg = perCue[s];
      var last = merged.length ? merged[merged.length - 1] : null;
      if (last && seg.start - last.end < 0.25 - 1e-9) {
        if (seg.end > last.end) last.end = seg.end;
        for (var t = 0; t < seg.tags.length; t++) {
          if (last.tags.indexOf(seg.tags[t]) < 0) last.tags.push(seg.tags[t]);
        }
        if (seg.level > last.level) last.level = seg.level;
        last.note = profanityTagWords(last).join(', ');
      } else {
        merged.push(seg);
      }
    }
    merged.sort(function (a, b) {
      if (a.start !== b.start) return a.start - b.start;
      return a.end - b.end;
    });
    return merged;
  }

  // ---- playback filter-settings categories ---------------------------------
  // Pure logic for the per-category enable/disable settings panel: each
  // segment maps to one or more category keys (scanner tags win over the
  // CMN-bucket category), and a segment stays enabled when at least one
  // of its keys is not disabled. Keys, labels and the field map follow
  // the Lane A contract exactly (designer lane codes against these).
  var FILTER_CATEGORY_ORDER = ['nudity', 'sexual_activity', 'kissing', 'immodesty', 'sex', 'violence', 'gore', 'substance_use', 'language', 'frightening_disturbing', 'medical_body_process', 'vulgar_gesture', 'other'];

  var FILTER_CATEGORY_LABELS = {
    nudity: 'Nudity',
    sexual_activity: 'Sexual activity',
    kissing: 'Kissing',
    immodesty: 'Immodesty',
    sex: 'Sex',
    violence: 'Violence',
    gore: 'Gore',
    substance_use: 'Substance use',
    language: 'Language',
    frightening_disturbing: 'Frightening / disturbing',
    medical_body_process: 'Medical / body process',
    vulgar_gesture: 'Vulgar gesture',
    other: 'Other'
  };

  // The 10 scanner tags (identity in the field map below).
  var FILTER_SCANNER_TAGS = ['nudity', 'sexual_activity', 'kissing', 'immodesty', 'violence', 'gore', 'substance_use', 'medical_body_process', 'vulgar_gesture', 'frightening_disturbing'];

  // Field map: CMN category values (and unknown-tag fallback) -> panel
  // keys, with identity for the 10 scanner tags.
  var FILTER_CATEGORY_FIELD_MAP = {
    sex: 'sex',
    violence: 'violence',
    language: 'language',
    substance: 'substance_use',
    intense: 'frightening_disturbing',
    other: 'other',
    profanity: 'language',
    drugs: 'substance_use',
    nudity: 'nudity',
    sexual_activity: 'sexual_activity',
    kissing: 'kissing',
    immodesty: 'immodesty',
    gore: 'gore',
    substance_use: 'substance_use',
    medical_body_process: 'medical_body_process',
    vulgar_gesture: 'vulgar_gesture',
    frightening_disturbing: 'frightening_disturbing'
  };

  function mapFilterCategoryField(raw) {
    if (typeof raw !== 'string') return null;
    var key = raw.trim().toLowerCase();
    if (!key) return null;
    return Object.prototype.hasOwnProperty.call(FILTER_CATEGORY_FIELD_MAP, key)
      ? FILTER_CATEGORY_FIELD_MAP[key] : null;
  }

  // segmentCategoryKeys(seg) -> deduped category keys in canonical order.
  // Tags win over seg.category when they yield at least one key; otherwise
  // seg.category through the field map, else ['other']. Null/non-object
  // seg -> [].
  function segmentCategoryKeys(seg) {
    if (!seg || typeof seg !== 'object') return [];
    var found = [];
    if (Array.isArray(seg.tags)) {
      for (var i = 0; i < seg.tags.length; i++) {
        var rawTag = seg.tags[i];
        if (typeof rawTag !== 'string') continue;
        var tag = rawTag.trim().toLowerCase();
        if (!tag) continue;
        var key = null;
        if (tag.indexOf('profanity:') === 0 && tag.length > 'profanity:'.length) {
          key = 'language';
        } else if (FILTER_SCANNER_TAGS.indexOf(tag) >= 0) {
          key = tag;
        } else {
          key = mapFilterCategoryField(tag);
        }
        if (key && found.indexOf(key) < 0) found.push(key);
      }
    }
    if (found.length) {
      return FILTER_CATEGORY_ORDER.filter(function (k) { return found.indexOf(k) >= 0; });
    }
    var fromCategory = mapFilterCategoryField(seg.category);
    return [fromCategory || 'other'];
  }

  // summarizeCategories(list) -> [{key,label,count}] for categories
  // present on sane segments only, in canonical order. Multi-key
  // segments count once in each key. Non-array -> [].
  function summarizeCategories(list) {
    if (!Array.isArray(list)) return [];
    var counts = {};
    var sane = saneIntervals(list);
    for (var i = 0; i < sane.length; i++) {
      var keys = segmentCategoryKeys(sane[i]);
      for (var j = 0; j < keys.length; j++) {
        counts[keys[j]] = (counts[keys[j]] || 0) + 1;
      }
    }
    var out = [];
    for (var k = 0; k < FILTER_CATEGORY_ORDER.length; k++) {
      var key = FILTER_CATEGORY_ORDER[k];
      if (counts[key]) {
        out.push({ key: key, label: FILTER_CATEGORY_LABELS[key], count: counts[key] });
      }
    }
    return out;
  }

  var LANGUAGE_SEVERITY_GROUPS = [{ level: 3, label: 'Strong' }, { level: 2, label: 'Moderate' }, { level: 1, label: 'Mild' }, { level: null, label: 'Other' }];

  // summarizeLanguageWords(list) -> groups present only, in
  // LANGUAGE_SEVERITY_GROUPS order: [{level,label,words:[{word,level,count}]}].
  // Words are profanityTagWords over sane segments only; count is the
  // number of distinct sane segments containing the word. Words within a
  // group sort count DESC, then word ASC. Non-array -> [].
  function summarizeLanguageWords(list) {
    if (!Array.isArray(list)) return [];
    var counts = Object.create(null);
    var sane = saneIntervals(list);
    for (var i = 0; i < sane.length; i++) {
      var words = profanityTagWords(sane[i]);
      for (var j = 0; j < words.length; j++) {
        var w = words[j];
        // Skip malformed words (e.g. 'profanity:two words'): they have
        // no valid disabled key, so a panel row for them could never
        // be toggled or persisted. Valid unknown words still count.
        if (!profanityDisabledKey(w)) continue;
        counts[w] = (counts[w] || 0) + 1;
      }
    }
    var out = [];
    for (var g = 0; g < LANGUAGE_SEVERITY_GROUPS.length; g++) {
      var group = LANGUAGE_SEVERITY_GROUPS[g];
      var groupWords = [];
      var keys = Object.keys(counts);
      for (var k = 0; k < keys.length; k++) {
        var word = keys[k];
        var level = wordSeverityLevel(word);
        if (level !== group.level) continue;
        groupWords.push({ word: word, level: level, count: counts[word] });
      }
      if (!groupWords.length) continue;
      groupWords.sort(function (a, b) {
        if (a.count !== b.count) return b.count - a.count;
        if (a.word < b.word) return -1;
        if (a.word > b.word) return 1;
        return 0;
      });
      out.push({ level: group.level, label: group.label, words: groupWords });
    }
    return out;
  }

  // normalizeDisabledCategoryList(list) -> deduped valid keys in
  // canonical order: category keys first in FILTER_CATEGORY_ORDER order,
  // then profanity:<word> keys sorted alphabetically. Accepts array or
  // Set; drops non-strings/unknown keys; junk -> [].
  function normalizeDisabledCategoryList(list) {
    var items = null;
    if (Array.isArray(list)) items = list;
    else if (list instanceof Set) items = Array.from(list);
    else return [];
    var seen = new Set();
    var profanitySeen = new Set();
    for (var i = 0; i < items.length; i++) {
      var raw = items[i];
      if (typeof raw !== 'string') continue;
      var trimmed = raw.trim();
      if (trimmed.toLowerCase().indexOf('profanity:') === 0) {
        var profanityKey = profanityDisabledKey(trimmed.slice('profanity:'.length));
        if (profanityKey) profanitySeen.add(profanityKey);
        continue;
      }
      var key = trimmed.toLowerCase();
      if (FILTER_CATEGORY_ORDER.indexOf(key) >= 0) seen.add(key);
    }
    var categories = FILTER_CATEGORY_ORDER.filter(function (k) { return seen.has(k); });
    var profanityKeys = Array.from(profanitySeen).sort();
    return categories.concat(profanityKeys);
  }

  // isCategorySegmentEnabled(seg, disabled) -> enabled iff at least one
  // of the segment's keys is not disabled (any-enabled union). Empty
  // keys (null/non-object seg) -> true, fail-closed filtering of junk is
  // left to saneIntervals callers. Disabled may be array or Set.
  // Language gate: when the seg has profanity words AND 'language' is
  // among its keys, the 'language' key counts as enabled iff 'language'
  // is not disabled AND NOT every profanity word's profanity:<word> key
  // is disabled. All other keys count as enabled iff not disabled.
  function isCategorySegmentEnabled(seg, disabled) {
    var keys = segmentCategoryKeys(seg);
    if (!keys.length) return true;
    var normalized = normalizeDisabledCategoryList(disabled);
    var words = profanityTagWords(seg);
    var languageGate = words.length > 0 && keys.indexOf('language') >= 0;
    var everyWordDisabled = false;
    if (languageGate) {
      everyWordDisabled = true;
      for (var w = 0; w < words.length; w++) {
        var wordKey = profanityDisabledKey(words[w]);
        if (!wordKey || normalized.indexOf(wordKey) < 0) {
          everyWordDisabled = false;
          break;
        }
      }
    }
    for (var i = 0; i < keys.length; i++) {
      var key = keys[i];
      if (key === 'language' && languageGate) {
        if (normalized.indexOf('language') < 0 && !everyWordDisabled) return true;
      } else if (normalized.indexOf(key) < 0) {
        return true;
      }
    }
    return false;
  }

  // filterSegmentsByCategory(list, disabled) -> enabled sane segments
  // (same object refs, input order). Non-array -> [].
  function filterSegmentsByCategory(list, disabled) {
    if (!Array.isArray(list)) return [];
    var normalized = normalizeDisabledCategoryList(disabled);
    return saneIntervals(list).filter(function (seg) {
      return isCategorySegmentEnabled(seg, normalized);
    });
  }

  // countFilteredSegments(list, disabled) -> number of enabled sane
  // segments (distinct segments, not per-key counts).
  function countFilteredSegments(list, disabled) {
    return filterSegmentsByCategory(list, disabled).length;
  }

  // withCategoryToggled(list, key, enabled) -> NEW normalized disabled
  // list in canonical order: enabled===true removes key, otherwise adds
  // it. Unknown key -> copy of the normalized list unchanged.
  function withCategoryToggled(list, key, enabled) {
    var normalized = normalizeDisabledCategoryList(list);
    if (typeof key !== 'string') return normalized.slice();
    var trimmed = key.trim();
    var normalizedKey = null;
    if (trimmed.toLowerCase().indexOf('profanity:') === 0) {
      normalizedKey = profanityDisabledKey(trimmed.slice('profanity:'.length));
      if (!normalizedKey) return normalized.slice();
    } else {
      normalizedKey = trimmed.toLowerCase();
      if (FILTER_CATEGORY_ORDER.indexOf(normalizedKey) < 0) return normalized.slice();
    }
    var next = normalized.filter(function (k) { return k !== normalizedKey; });
    if (enabled !== true) next.push(normalizedKey);
    return normalizeDisabledCategoryList(next);
  }

  // resolveCategoryDisabled(prefs, assetId) -> {disabled, hasAssetOverride}.
  // Prefs shape {disabled:[global], byAsset:{assetId:[keys]}}. An ARRAY
  // byAsset entry for the asset (even empty) wins over the global list;
  // lookup is exact first, then case-insensitive. Junk/null prefs are
  // tolerated (global []); null assetId -> global, override=false.
  function resolveCategoryDisabled(prefs, assetId) {
    var p = prefs && typeof prefs === 'object' ? prefs : {};
    var globalDisabled = normalizeDisabledCategoryList(p.disabled);
    if (assetId === null || assetId === undefined) {
      return { disabled: globalDisabled, hasAssetOverride: false };
    }
    var byAsset = p.byAsset && typeof p.byAsset === 'object' ? p.byAsset : null;
    if (!byAsset) return { disabled: globalDisabled, hasAssetOverride: false };
    var assetKey = String(assetId);
    if (Object.prototype.hasOwnProperty.call(byAsset, assetKey) &&
        Array.isArray(byAsset[assetKey])) {
      return {
        disabled: normalizeDisabledCategoryList(byAsset[assetKey]),
        hasAssetOverride: true
      };
    }
    var lowered = assetKey.toLowerCase();
    var keys = Object.keys(byAsset);
    for (var i = 0; i < keys.length; i++) {
      if (keys[i].toLowerCase() !== lowered) continue;
      if (!Array.isArray(byAsset[keys[i]])) continue;
      return {
        disabled: normalizeDisabledCategoryList(byAsset[keys[i]]),
        hasAssetOverride: true
      };
    }
    return { disabled: globalDisabled, hasAssetOverride: false };
  }

  // enrichSegmentCategories(list, metadataList) -> NEW array of shallow
  // copies of the sane segments in list. A segment missing a usable
  // category (no non-empty string category) and/or tags (no non-empty
  // tags array) is filled from the FIRST metadata segment with the same
  // start/end rounded to ms: category copied when a non-empty string,
  // tags copied as a string-filtered copy when non-empty. Existing
  // values are never overwritten and inputs are never mutated.
  // Non-array list -> []; junk metadata skipped (matched by finite
  // numeric start/end only, regardless of other sanity).
  function enrichSegmentCategories(list, metadataList) {
    if (!Array.isArray(list)) return [];
    var byTime = new Map();
    if (Array.isArray(metadataList)) {
      for (var m = 0; m < metadataList.length; m++) {
        var meta = metadataList[m];
        if (!meta || typeof meta !== 'object') continue;
        if (typeof meta.start !== 'number' || typeof meta.end !== 'number' ||
            !isFinite(meta.start) || !isFinite(meta.end)) continue;
        var metaKey = roundMs(meta.start) + '|' + roundMs(meta.end);
        if (!byTime.has(metaKey)) byTime.set(metaKey, meta);
      }
    }
    var sane = saneIntervals(list);
    var out = [];
    for (var i = 0; i < sane.length; i++) {
      var seg = sane[i];
      var copy = {};
      for (var field in seg) {
        if (Object.prototype.hasOwnProperty.call(seg, field)) copy[field] = seg[field];
      }
      var needsCategory = !(typeof seg.category === 'string' && seg.category.trim().length > 0);
      var needsTags = !(Array.isArray(seg.tags) && seg.tags.length > 0);
      if (needsCategory || needsTags) {
        var match = byTime.get(roundMs(seg.start) + '|' + roundMs(seg.end));
        if (match) {
          if (needsCategory && typeof match.category === 'string' && match.category.trim().length > 0) {
            copy.category = match.category;
          }
          if (needsTags && Array.isArray(match.tags)) {
            var filtered = match.tags.filter(function (t) { return typeof t === 'string'; });
            if (filtered.length) copy.tags = filtered;
          }
        }
      }
      out.push(copy);
    }
    return out;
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
    PROFANITY_WORDS: PROFANITY_WORDS,
    profanityWordsInText: profanityWordsInText,
    redactProfanity: redactProfanity,
    segmentPad: segmentPad,
    mergeCaptionCues: mergeCaptionCues,
    cuesToLanguageSegments: cuesToLanguageSegments,
    profanityTagWords: profanityTagWords,
    JUMP_TOLERANCE_S: JUMP_TOLERANCE_S,
    MAX_AD_POD_S: MAX_AD_POD_S,
    FILTER_CATEGORY_ORDER: FILTER_CATEGORY_ORDER,
    FILTER_CATEGORY_LABELS: FILTER_CATEGORY_LABELS,
    segmentCategoryKeys: segmentCategoryKeys,
    summarizeCategories: summarizeCategories,
    normalizeDisabledCategoryList: normalizeDisabledCategoryList,
    isCategorySegmentEnabled: isCategorySegmentEnabled,
    filterSegmentsByCategory: filterSegmentsByCategory,
    countFilteredSegments: countFilteredSegments,
    withCategoryToggled: withCategoryToggled,
    resolveCategoryDisabled: resolveCategoryDisabled,
    enrichSegmentCategories: enrichSegmentCategories,
    profanityDisabledKey: profanityDisabledKey,
    wordSeverityLevel: wordSeverityLevel,
    LANGUAGE_SEVERITY_GROUPS: LANGUAGE_SEVERITY_GROUPS,
    summarizeLanguageWords: summarizeLanguageWords
  };
})();
