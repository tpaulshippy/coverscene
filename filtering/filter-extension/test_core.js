// Unit tests for core.js (pure logic). Run: node --test filtering/filter-extension/test_core.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
require('./core.js');
const core = globalThis.BLOODCLONE_CORE;
assert.ok(core, 'core.js must expose BLOODCLONE_CORE');

const iv = [{ start: 100, end: 110 }, { start: 200, end: 205 }];

test('parseAssetId finds first UUID segment, lowercases, else null', () => {
  assert.equal(
    core.parseAssetId('/watch/playback/vod/_/602FD345-3AD6-33FD-A70D-A0E059B8D38A'),
    '602fd345-3ad6-33fd-a70d-a0e059b8d38a');
  assert.equal(core.parseAssetId('/watch/asset/movies/oppenheimer/602fd345-3ad6-33fd-a70d-a0e059b8d38a'),
    '602fd345-3ad6-33fd-a70d-a0e059b8d38a');
  // Disney+ (incl. Hulu content played inside Disney+): /play/<uuid> movies,
  // /browse/entity-<uuid> details/TV. First-UUID rule covers both as-is.
  assert.equal(core.parseAssetId('/play/46bee9e1-869a-4a04-a145-de2c28552866'),
    '46bee9e1-869a-4a04-a145-de2c28552866');
  assert.equal(core.parseAssetId('/browse/entity-3E171A81-A5DC-42C7-9B31-43EC454E9940'),
    '3e171a81-a5dc-42c7-9b31-43ec454e9940');
  // Standalone Hulu player.
  assert.equal(core.parseAssetId('/watch/46bee9e1-869a-4a04-a145-de2c28552866'),
    '46bee9e1-869a-4a04-a145-de2c28552866');
  // Disney+ /video/ player shape + Hulu details shapes (slug-prefixed UUID).
  assert.equal(core.parseAssetId('/video/46bee9e1-869a-4a04-a145-de2c28552866'),
    '46bee9e1-869a-4a04-a145-de2c28552866');
  assert.equal(core.parseAssetId('/series/some-show-46bee9e1-869a-4a04-a145-de2c28552866'),
    '46bee9e1-869a-4a04-a145-de2c28552866');
  assert.equal(core.parseAssetId('/movie/some-movie-46bee9e1-869a-4a04-a145-de2c28552866'),
    '46bee9e1-869a-4a04-a145-de2c28552866');
  assert.equal(core.parseAssetId('/watch'), null);
  assert.equal(core.parseAssetId(''), null);
  assert.equal(core.parseAssetId(null), null);
});

test('saneIntervals drops junk, keeps valid (incl. zero-length)', () => {
  assert.deepEqual(
    core.saneIntervals([{ start: 1, end: 2 }, { start: 5, end: 5 }, { start: 9, end: 3 },
      { start: 'x', end: 2 }, null, { start: NaN, end: 1 }]),
    [{ start: 1, end: 2 }, { start: 5, end: 5 }]);
  assert.deepEqual(core.saneIntervals(undefined), []);
});

test('isIntervalActiveAt honours pad and rejects non-finite t', () => {
  assert.equal(core.isIntervalActiveAt(100, iv, 1), true);
  assert.equal(core.isIntervalActiveAt(99, iv, 1), true);
  assert.equal(core.isIntervalActiveAt(98.9, iv, 1), false);
  assert.equal(core.isIntervalActiveAt(111, iv, 1), true);
  assert.equal(core.isIntervalActiveAt(111.1, iv, 1), false);
  assert.equal(core.isIntervalActiveAt(150, iv, 1), false);
  assert.equal(core.isIntervalActiveAt(NaN, iv, 1), false);
  assert.equal(core.isIntervalActiveAt(105, [], 1), false);
  assert.equal(core.isIntervalActiveAt(105, iv, 0), true);
});

test('ACTION_PRECEDENCE is strongest-first and exported on core', () => {
  assert.deepEqual(core.ACTION_PRECEDENCE, ['skip', 'mute', 'blank', 'blur', 'fast']);
});

test('activeSegmentAt: no match / non-array / non-finite t -> null', () => {
  const segs = [{ start: 100, end: 110, action: 'blank' }];
  assert.equal(core.activeSegmentAt(150, segs, 1), null);
  assert.equal(core.activeSegmentAt(105, [], 1), null);
  assert.equal(core.activeSegmentAt(105, undefined, 1), null);
  assert.equal(core.activeSegmentAt(105, null, 1), null);
  assert.equal(core.activeSegmentAt(105, 'nope', 1), null);
  assert.equal(core.activeSegmentAt(NaN, segs, 1), null);
  assert.equal(core.activeSegmentAt(Infinity, segs, 1), null);
  assert.equal(core.activeSegmentAt('105', segs, 1), null);
});

test('activeSegmentAt: single match returns the same object, pad honored', () => {
  const a = { start: 100, end: 110, action: 'mute' };
  const b = { start: 200, end: 205, action: 'blank' };
  assert.equal(core.activeSegmentAt(105, [a, b], 0), a);
  assert.equal(core.activeSegmentAt(99, [a, b], 1), a);   // start - pad
  assert.equal(core.activeSegmentAt(111, [a, b], 1), a);  // end + pad
  assert.equal(core.activeSegmentAt(98.9, [a, b], 1), null);
  assert.equal(core.activeSegmentAt(111.1, [a, b], 1), null);
  // No pad argument behaves like pad 0.
  assert.equal(core.activeSegmentAt(204, [a, b]), b);
});

test('activeSegmentAt: overlap precedence skip > mute > blank > blur > fast', () => {
  const blank = { start: 100, end: 110, action: 'blank' };
  const skip = { start: 102, end: 108, action: 'skip' };
  assert.equal(core.activeSegmentAt(105, [blank, skip], 0), skip);
  assert.equal(core.activeSegmentAt(105, [skip, blank], 0), skip);

  const mute = { start: 100, end: 110, action: 'mute' };
  const blur = { start: 102, end: 108, action: 'blur' };
  assert.equal(core.activeSegmentAt(105, [blur, mute], 0), mute);

  const fast = { start: 100, end: 110, action: 'fast' };
  assert.equal(core.activeSegmentAt(105, [fast, blank], 0), blank);

  // Full strength ordering against a common overlapping partner.
  const byAction = {};
  for (const act of ['skip', 'mute', 'blank', 'blur', 'fast']) {
    byAction[act] = { start: 100, end: 110, action: act };
  }
  const all = Object.values(byAction);
  assert.equal(core.activeSegmentAt(105, all, 0), byAction.skip);
  assert.equal(core.activeSegmentAt(105, all.filter((s) => s.action !== 'skip'), 0), byAction.mute);
  assert.equal(
    core.activeSegmentAt(105, all.filter((s) => !['skip', 'mute'].includes(s.action)), 0),
    byAction.blank);
});

test('activeSegmentAt: missing/invalid action counts as blank for precedence', () => {
  const invalid = { start: 102, end: 108, action: 'bogus' };
  const fast = { start: 100, end: 110, action: 'fast' };
  const blur = { start: 100, end: 110, action: 'blur' };
  const mute = { start: 100, end: 110, action: 'mute' };
  const missing = { start: 101, end: 109 };
  // Invalid == blank, so it beats blur/fast but loses to mute.
  assert.equal(core.activeSegmentAt(105, [fast, invalid], 0), invalid);
  assert.equal(core.activeSegmentAt(105, [blur, invalid], 0), invalid);
  assert.equal(core.activeSegmentAt(105, [mute, invalid], 0), mute);
  // Missing action behaves the same way.
  assert.equal(core.activeSegmentAt(105, [fast, missing], 0), missing);
  assert.equal(core.activeSegmentAt(105, [mute, missing], 0), mute);
});

test('activeSegmentAt: ties go to earliest start, then earliest end', () => {
  const early = { start: 100, end: 110, action: 'blank' };
  const late = { start: 102, end: 108, action: 'blank' };
  assert.equal(core.activeSegmentAt(105, [late, early], 0), early);
  assert.equal(core.activeSegmentAt(105, [early, late], 0), early);

  const short = { start: 100, end: 108, action: 'mute' };
  const longSeg = { start: 100, end: 110, action: 'mute' };
  assert.equal(core.activeSegmentAt(105, [longSeg, short], 0), short);

  // Precedence beats an earlier start with a weaker action.
  const earlyFast = { start: 90, end: 110, action: 'fast' };
  const lateSkip = { start: 102, end: 108, action: 'skip' };
  assert.equal(core.activeSegmentAt(105, [earlyFast, lateSkip], 0), lateSkip);
});

test('activeSegmentAt: invalid entries skipped, zero-length may match', () => {
  const good = { start: 100, end: 110, action: 'blank' };
  const junk = [
    null, undefined, 'junk', 42,
    { start: NaN, end: 110, action: 'skip' },
    { start: 100, end: Infinity, action: 'skip' },
    { start: '100', end: '110', action: 'skip' },
    { start: 110, end: 100, action: 'skip' }, // end < start
  ];
  assert.equal(core.activeSegmentAt(105, [...junk, good], 0), good);
  assert.equal(core.activeSegmentAt(105, junk, 0), null);

  const point = { start: 105, end: 105, action: 'mute' };
  assert.equal(core.activeSegmentAt(105, [point], 0), point);
  assert.equal(core.activeSegmentAt(106, [point], 1), point); // via pad
  assert.equal(core.activeSegmentAt(106, [point], 0), null);
});

test('detectAd: text signals hit, innocent substrings miss', () => {
  assert.equal(core.detectAd({ text: 'Ad 1 of 2', classNames: '' }).isAd, true);
  assert.equal(core.detectAd({ text: 'Your video will resume in 5', classNames: '' }).isAd, true);
  assert.equal(core.detectAd({ text: '', classNames: 'player-ad-container dark' }).isAd, true);
  assert.equal(core.detectAd({ text: 'loading header shadow', classNames: 'header shadow-player' }).isAd, false);
  assert.equal(core.detectAd(null).isAd, false);
  assert.equal(core.detectAd({}).isAd, false);
});

test('detectAd: Disney+/Hulu pod chrome hits, bare "Ad" title misses', () => {
  assert.equal(core.detectAd({ text: 'Ad 1/3 · 0:15', classNames: '' }).isAd, true);
  assert.equal(core.detectAd({ text: 'Ad • 0:07', classNames: '' }).isAd, true);
  assert.equal(core.detectAd({ text: 'Ad break — video will resume in 10', classNames: '' }).isAd, true);
  assert.equal(core.detectAd({ text: '2 ads remaining', classNames: '' }).isAd, true);
  // A bare "Ad" must never fire (titles like "Ad Astra" render in player UI).
  assert.equal(core.detectAd({ text: 'Ad Astra — now playing', classNames: '' }).isAd, false);
  assert.equal(core.detectAd({ text: 'Ad', classNames: '' }).isAd, false);
});

test('detectAd: ad-bar selector hit fires regardless of text', () => {
  assert.equal(core.detectAd({ text: '', classNames: '', adSelectorHit: true }).isAd, true);
  assert.equal(core.detectAd({ text: '', classNames: '', adSelectorHit: false }).isAd, false);
});

function obs(playerT, wallT, extra) {
  return Object.assign({ playerT, wallT, playing: true, ad: false, seeked: false }, extra || {});
}

test('mapper: no ads -> content time equals player time', () => {
  const m = core.createContentMapper();
  assert.equal(m.update(obs(10, 0)).contentT, 10);
  assert.equal(m.update(obs(11, 1)).contentT, 11);
  assert.equal(m.offset(), 0);
});

test('mapper: one continuous 30s pod shifts later content by 30s', () => {
  const m = core.createContentMapper();
  m.update(obs(100, 0));                       // content 100
  const during = m.update(obs(115, 15, { ad: true })); // ad starts (detected here)
  assert.equal(during.inAd, true);
  m.update(obs(130, 30, { ad: true }));
  const after = m.update(obs(145, 45));        // ad over; pod measured 130->145? see below
  // pod accumulated = 145 - 115 (first in-ad observation) = 30
  assert.equal(after.offset, 30);
  assert.equal(after.contentT, 115);
  assert.equal(m.update(obs(146, 46)).contentT, 116);
});

test('mapper: content time freezes during ad', () => {
  const m = core.createContentMapper();
  m.update(obs(50, 0));
  m.update(obs(50, 0, { ad: true }));          // ad boundary at content 50
  const frozen = m.update(obs(65, 15, { ad: true }));
  assert.equal(frozen.contentT, 50);
});

test('mapper: multiple pods accumulate', () => {
  const m = core.createContentMapper();
  m.update(obs(0, 0));
  m.update(obs(10, 10, { ad: true }));
  m.update(obs(40, 40));                        // +30
  assert.equal(m.offset(), 30);
  m.update(obs(50, 50, { ad: true }));          // content 20 at pod start
  const r = m.update(obs(70, 70));              // +20 -> offset 50
  assert.equal(r.offset, 50);
  assert.equal(r.contentT, 20);
});

test('mapper: user seek does not change offset', () => {
  const m = core.createContentMapper();
  m.update(obs(0, 0));
  m.update(obs(10, 10, { ad: true }));
  m.update(obs(40, 40));                        // offset 30
  const r = m.update(obs(600, 41, { seeked: true })); // jump to playerT 600
  assert.equal(r.offset, 30);
  assert.equal(r.contentT, 570);
  assert.equal(r.resynced, false);
});

test('mapper: seek during ad restarts ad clock (pre-seek ad time dropped)', () => {
  const m = core.createContentMapper();
  m.update(obs(100, 0));
  m.update(obs(110, 10, { ad: true }));         // ad starts ~110
  m.update(obs(120, 20, { ad: true, seeked: true })); // seek within ad
  const r = m.update(obs(150, 50));             // ad ends: only 120->150 counts
  assert.equal(r.offset, 30);
  assert.equal(r.contentT, 120);
});

test('mapper: unexplained forward jump is absorbed as inserted time', () => {
  const m = core.createContentMapper();
  m.update(obs(100, 0));
  const r = m.update(obs(140, 1));              // +40 player in 1s wall, no seek/ad
  assert.equal(r.resynced, true);
  assert.equal(r.contentT, 101);                // continuous: 100 + 1s elapsed
  assert.equal(m.update(obs(141, 2)).contentT, 102);
});

test('mapper: small jitter within tolerance does not resync', () => {
  const m = core.createContentMapper();
  m.update(obs(100, 0));
  const r = m.update(obs(101.5, 1));
  assert.equal(r.resynced, false);
  assert.equal(r.offset, 0);
});

test('mapper: unknown position yields NaN content time', () => {
  const m = core.createContentMapper();
  assert.ok(Number.isNaN(m.update(obs(NaN, 0)).contentT));
  assert.ok(Number.isNaN(m.update({ playerT: undefined, wallT: 0 }).contentT));
});

test('mapper: chunk reset accumulates negative offset, content continuous', () => {
  const m = core.createContentMapper();
  m.update(obs(0, 0));
  m.update(obs(44, 44));                        // chunk 1 plays out
  const r = m.update(obs(1, 45));               // chunk reset: 44 -> 1 in 1s wall
  assert.equal(r.resynced, true);
  assert.equal(r.contentT, 45);                 // continuous across the reset
  assert.equal(m.update(obs(2, 46)).contentT, 46);
  assert.ok(m.offset() < 0);                    // offset went negative, not clamped
});

test('mapper: seed aligns content time to an external position', () => {
  const m = core.createContentMapper();
  m.update(obs(20, 0));
  m.seed(500, 20);                              // slider says presentation 500
  assert.equal(m.update(obs(21, 1)).contentT, 501);
  assert.equal(m.offset(), -480);
});

test('mapper: seeked chunk-swap backward jump absorbs into offset', () => {
  const m = core.createContentMapper();
  m.update(obs(0, 0));
  m.update(obs(44, 44));                        // chunk 1 plays out
  const r = m.update(obs(1, 45, { seeked: true })); // element swap resets t
  assert.equal(r.resynced, true);
  assert.equal(r.contentT, 44);                 // continuous across swap
  assert.equal(m.update(obs(2, 46)).contentT, 45);
  assert.ok(m.offset() < 0);
});

test('mapper: paused observations do not drift or resync', () => {
  const m = core.createContentMapper();
  m.update(obs(100, 0));
  const r = m.update(obs(100, 60, { playing: false }));
  assert.equal(r.contentT, 100);
  assert.equal(r.resynced, false);
});

test('parseTimestamp accepts plain, comma-decimal and colon forms', () => {
  assert.equal(core.parseTimestamp('90'), 90);
  assert.equal(core.parseTimestamp('90.5'), 90.5);
  assert.equal(core.parseTimestamp('90,5'), 90.5);
  assert.equal(core.parseTimestamp('0'), 0);
  assert.equal(core.parseTimestamp('  90  '), 90);
  assert.equal(core.parseTimestamp('2:03'), 123);
  assert.equal(core.parseTimestamp('02:03'), 123);
  assert.equal(core.parseTimestamp('1:02:03'), 3723);
  assert.equal(core.parseTimestamp('3723.5'), 3723.5);
  assert.equal(core.parseTimestamp('1:02:03.5'), 3723.5);
  assert.equal(core.parseTimestamp('1:02.5'), 62.5);
  assert.equal(core.parseTimestamp(' 1:02:03 '), 3723);
});

test('parseTimestamp rejects junk, negatives, empty and out-of-range parts', () => {
  const bad = ['1:99', '-5', 'abc', '', '1:2:3:4', '12:34abc', '1:60', '1:00:60',
    '1::03', ':30', '30:', '   ', '-1:30', '90.5.5', '1.5:30', '12:34:56x'];
  for (const s of bad) {
    assert.ok(Number.isNaN(core.parseTimestamp(s)), `expected NaN for ${JSON.stringify(s)}`);
  }
  for (const v of [undefined, null, 90, NaN, {}, []]) {
    assert.ok(Number.isNaN(core.parseTimestamp(v)), `expected NaN for ${String(v)}`);
  }
});

test('sortSegments sorts, rounds to ms, drops invalid and preserves fields', () => {
  const input = [
    { start: 10, end: 20, label: 'b' },
    { start: 1.23456, end: 2.34567, label: 'a', extra: 42 },
    { start: 10, end: 15, label: 'b-shorter' },
    { start: 5, end: 5, label: 'zero-length' },
    { start: 9, end: 3, label: 'reversed' },
    { start: -1, end: 5, label: 'negative' },
    { start: NaN, end: 5 },
    { start: 1, end: Infinity },
    { start: '1', end: 5 },
    null,
    'junk',
    { start: 30, end: 40 },
  ];
  const snapshot = JSON.parse(JSON.stringify(input.slice(0, 3)));
  const out = core.sortSegments(input);
  assert.deepEqual(out, [
    { start: 1.235, end: 2.346, label: 'a', extra: 42 },
    { start: 10, end: 15, label: 'b-shorter' },
    { start: 10, end: 20, label: 'b' },
    { start: 30, end: 40 },
  ]);
  // Non-mutation: input order/values unchanged, results are new objects.
  assert.deepEqual(input.slice(0, 3), snapshot);
  assert.equal(input[0].label, 'b');
  assert.notEqual(out[2], input[0]);
  assert.notEqual(out, input);
  assert.deepEqual(core.sortSegments(undefined), []);
  assert.deepEqual(core.sortSegments(null), []);
  assert.deepEqual(core.sortSegments('nope'), []);
  assert.deepEqual(core.sortSegments([]), []);
});

test('validateSegmentTimes: ok, ordering, negative, finite and duration bounds', () => {
  assert.equal(core.validateSegmentTimes(0, 10, 100), null);
  assert.equal(core.validateSegmentTimes(5, 10, 10), null); // end == duration is ok
  assert.ok(core.validateSegmentTimes(10, 10, 100));       // end <= start
  assert.ok(core.validateSegmentTimes(10, 9, 100));
  assert.ok(core.validateSegmentTimes(-1, 10, 100));       // negative start
  assert.ok(core.validateSegmentTimes(NaN, 10, 100));      // non-finite
  assert.ok(core.validateSegmentTimes(0, Infinity, 100));
  assert.ok(core.validateSegmentTimes('0', 10, 100));
  const beyond = core.validateSegmentTimes(0, 101, 100);
  assert.ok(beyond);
  assert.match(beyond, /duration/);
  assert.match(beyond, /100/);
  // No duration (null/undefined/NaN): no upper-bound check.
  assert.equal(core.validateSegmentTimes(0, 99999, null), null);
  assert.equal(core.validateSegmentTimes(0, 99999, undefined), null);
  assert.equal(core.validateSegmentTimes(0, 99999, NaN), null);
});

test('findOverlaps: none, one pair, touching is not overlap, sorted indices', () => {
  assert.deepEqual(core.findOverlaps([]), []);
  assert.deepEqual(core.findOverlaps(null), []);
  assert.deepEqual(core.findOverlaps(undefined), []);
  // Disjoint segments.
  assert.deepEqual(core.findOverlaps([{ start: 0, end: 10 }, { start: 20, end: 30 }]), []);
  // Touching (end == next start) is NOT an overlap.
  assert.deepEqual(core.findOverlaps([{ start: 0, end: 10 }, { start: 10, end: 20 }]), []);
  // One overlapping pair.
  assert.deepEqual(
    core.findOverlaps([{ start: 0, end: 10 }, { start: 5, end: 15 }, { start: 20, end: 30 }]),
    [[0, 1]]);
  // Indices are into sorted order, regardless of input order.
  assert.deepEqual(
    core.findOverlaps([{ start: 20, end: 30 }, { start: 5, end: 15 }, { start: 0, end: 10 }]),
    [[0, 1]]);
  // A segment nested in an earlier one overlaps that earlier segment too.
  assert.deepEqual(
    core.findOverlaps([{ start: 0, end: 20 }, { start: 5, end: 10 }, { start: 12, end: 15 }]),
    [[0, 1], [0, 2]]);
  // Invalid/zero-length entries are dropped before indexing.
  assert.deepEqual(
    core.findOverlaps([{ start: 0, end: 10 }, { start: 5, end: 5 }, { start: 5, end: 15 }]),
    [[0, 1]]);
});

// ---- profanity / language filtering ---------------------------------------

test('PROFANITY_WORDS: required words present at required levels', () => {
  const level3 = ['fuck', 'fucks', 'fucked', 'fucking', 'fuckin', 'fucker',
    'fuckers', 'motherfucker', 'motherfuckers', 'motherfuckin', 'shit',
    'shits', 'shittin', 'shitty', 'bullshit'];
  const level2 = ['bitch', 'bitches', 'asshole', 'assholes', 'bastard',
    'bastards', 'cocksucker', 'cocksuckers', 'goddamn', 'goddammit', 'piss',
    'pissed', 'whore', 'whoreson'];
  const level1 = ['damn', 'dammit', 'hell', 'ass', 'crap', 'jesus', 'christ'];
  for (const w of level3) assert.equal(core.PROFANITY_WORDS[w], 3, w);
  for (const w of level2) assert.equal(core.PROFANITY_WORDS[w], 2, w);
  for (const w of level1) assert.equal(core.PROFANITY_WORDS[w], 1, w);
  // Sanity: every key is lowercase and every level is 1, 2 or 3.
  for (const [w, level] of Object.entries(core.PROFANITY_WORDS)) {
    assert.equal(w, w.toLowerCase(), w);
    assert.ok([1, 2, 3].includes(level), `${w}=${level}`);
  }
});

test('profanityWordsInText: whole-token, case, punctuation, order', () => {
  assert.deepEqual(core.profanityWordsInText('Hello, FUCK! goddamn?'), [
    { word: 'fuck', index: 7, token: 'FUCK' },
    { word: 'goddamn', index: 13, token: 'goddamn' },
  ]);
  assert.deepEqual(core.profanityWordsInText('damn, hell.'), [
    { word: 'damn', index: 0, token: 'damn' },
    { word: 'hell', index: 6, token: 'hell' },
  ]);
  assert.deepEqual(core.profanityWordsInText(''), []);
  assert.deepEqual(core.profanityWordsInText('a clean line'), []);
});

test('profanityWordsInText: false-positive guards (pass/class/hello)', () => {
  assert.deepEqual(core.profanityWordsInText('pass the class, hello'), []);
  assert.deepEqual(core.profanityWordsInText('assassin passes the hellish class'), []);
  // ...while a real standalone "ass" token still matches.
  assert.deepEqual(core.profanityWordsInText('you ass'), [
    { word: 'ass', index: 4, token: 'ass' },
  ]);
});

test('profanityWordsInText: hyphen splits, trailing apostrophe tokenizes', () => {
  assert.deepEqual(core.profanityWordsInText('mother-fucker'), [
    { word: 'fucker', index: 7, token: 'fucker' },
  ]);
  assert.deepEqual(core.profanityWordsInText("fuckin' off"), [
    { word: 'fuckin', index: 0, token: "fuckin'" },
  ]);
  assert.deepEqual(core.profanityWordsInText("don't be a bitch"), [
    { word: 'bitch', index: 11, token: 'bitch' },
  ]);
});

test('profanityWordsInText: words-scoped matching (array/Set, normalized)', () => {
  assert.deepEqual(core.profanityWordsInText('hello fuck world', ['hello']), [
    { word: 'hello', index: 0, token: 'hello' },
  ]);
  assert.deepEqual(core.profanityWordsInText('hello fuck world', new Set(['WORLD'])), [
    { word: 'world', index: 11, token: 'world' },
  ]);
  // Provided words are normalized the same way (trailing apostrophe stripped).
  assert.deepEqual(core.profanityWordsInText("fuckin' now", ["fuckin'"]), [
    { word: 'fuckin', index: 0, token: "fuckin'" },
  ]);
  // An explicitly empty word list overrides the default lexicon.
  assert.deepEqual(core.profanityWordsInText('fuck shit', []), []);
  assert.deepEqual(core.profanityWordsInText('fuck shit', new Set()), []);
  // Non-string words in the list are ignored.
  assert.deepEqual(core.profanityWordsInText('fuck', [null, 42, 'fuck']), [
    { word: 'fuck', index: 0, token: 'fuck' },
  ]);
});

test('profanityWordsInText: non-string text -> []', () => {
  for (const v of [undefined, null, 42, {}, [], true]) {
    assert.deepEqual(core.profanityWordsInText(v), []);
  }
});

test('redactProfanity: letters -> blocks, punctuation/apostrophes kept, same length', () => {
  const cases = [
    ["Fuckin' off", '██████\' off'],
    ['damn,', '████,'],
    ['damn, shit!', '████, ████!'],
    ['mother-fucker', 'mother-██████'], // hyphen splits: only "fucker" matches
    ['goddamn it, FUCK.', '███████ it, ████.'],
  ];
  for (const [input, expected] of cases) {
    const out = core.redactProfanity(input);
    assert.equal(out, expected, input);
    assert.equal(out.length, input.length, input);
  }
});

test('redactProfanity: no match unchanged, words-scoped, non-string as-is', () => {
  const clean = 'pass the class, hello';
  assert.equal(core.redactProfanity(clean), clean);
  assert.equal(core.redactProfanity(''), '');
  assert.equal(core.redactProfanity('hello fuck', ['hello']), '█████ fuck');
  assert.equal(core.redactProfanity('hello fuck', []), 'hello fuck');
  assert.equal(core.redactProfanity(null), null);
  assert.equal(core.redactProfanity(undefined), undefined);
  assert.equal(core.redactProfanity(42), 42);
});

test('segmentPad: seg.pad wins (incl. 0), else valid default, else 0', () => {
  assert.equal(core.segmentPad({ pad: 0 }, 1), 0);       // 0 is valid, not default
  assert.equal(core.segmentPad({ pad: 2 }, 1), 2);
  assert.equal(core.segmentPad({ pad: 0.35 }, 1), 0.35);
  assert.equal(core.segmentPad({}, 1), 1);
  assert.equal(core.segmentPad({ pad: -1 }, 1), 1);      // negative seg pad ignored
  assert.equal(core.segmentPad({ pad: NaN }, 1), 1);
  assert.equal(core.segmentPad({ pad: Infinity }, 2), 2);
  assert.equal(core.segmentPad({ pad: '2' }, 3), 3);
  assert.equal(core.segmentPad(null, 0.5), 0.5);
  assert.equal(core.segmentPad(undefined, 0.5), 0.5);
  assert.equal(core.segmentPad({}, -1), 0);              // invalid default -> 0
  assert.equal(core.segmentPad({}, NaN), 0);
  assert.equal(core.segmentPad({}, undefined), 0);
  assert.equal(core.segmentPad({ pad: -1 }, -5), 0);
  assert.equal(core.segmentPad(null, null), 0);
});

test('activeSegmentAt: per-segment pad overrides shared pad', () => {
  // pad:0 segment does not match 0.5s outside its range, even with a
  // generous shared pad; the pad-less segment uses the shared pad.
  const tight = { start: 100, end: 110, action: 'mute', pad: 0 };
  const loose = { start: 200, end: 210, action: 'mute' };
  assert.equal(core.activeSegmentAt(99.5, [tight], 1), null);
  assert.equal(core.activeSegmentAt(110.5, [tight], 1), null);
  assert.equal(core.activeSegmentAt(100, [tight], 1), tight);
  assert.equal(core.activeSegmentAt(110, [tight], 1), tight);
  assert.equal(core.activeSegmentAt(199.5, [loose], 1), loose);
  assert.equal(core.activeSegmentAt(210.5, [loose], 1), loose);
  // A larger per-segment pad widens beyond a zero shared pad.
  const wide = { start: 100, end: 110, action: 'blur', pad: 2 };
  assert.equal(core.activeSegmentAt(98, [wide], 0), wide);
  assert.equal(core.activeSegmentAt(112, [wide], 0), wide);
  assert.equal(core.activeSegmentAt(97.9, [wide], 0), null);
});

test('activeSegmentAt: earlier default-pad vs later pad:0 segment (deterministic)', () => {
  const early = { start: 100, end: 110, action: 'mute' };            // shared pad 1
  const late = { start: 105, end: 115, action: 'skip', pad: 0 };     // exact window
  // 0.5s before early.start: only early matches (via shared pad); late's
  // higher precedence cannot fire outside its pad:0 window.
  assert.equal(core.activeSegmentAt(99.5, [early, late], 1), early);
  assert.equal(core.activeSegmentAt(99.5, [late, early], 1), early);
  // Inside both: late wins on precedence (skip > mute).
  assert.equal(core.activeSegmentAt(107, [early, late], 1), late);
  // 0.5s after early.end but inside late: both match, late still wins.
  assert.equal(core.activeSegmentAt(110.5, [early, late], 1), late);
  // 0.5s after late.end: late (pad 0) no longer matches, early expired too.
  assert.equal(core.activeSegmentAt(115.5, [early, late], 1), null);
});

test('mergeCaptionCues: non-array -> [], junk dropped, text normalized, sorted, rounded', () => {
  assert.deepEqual(core.mergeCaptionCues(undefined), []);
  assert.deepEqual(core.mergeCaptionCues(null), []);
  assert.deepEqual(core.mergeCaptionCues('nope'), []);
  assert.deepEqual(core.mergeCaptionCues([]), []);
  const out = core.mergeCaptionCues([
    { start: 10.0004, end: 11.23456, text: '  hello\n\t world  ' },
    { start: 1, end: 2, text: 'first' },
    null, undefined, 'junk', 42,
    { start: NaN, end: 2, text: 'nan start' },
    { start: -1, end: 2, text: 'negative' },
    { start: 5, end: 5, text: 'zero length' },
    { start: 6, end: 5, text: 'reversed' },
    { start: 7, end: 8, text: '   ' },
    { start: 7, end: 8, text: 42 },
    { start: '7', end: 8, text: 'string start' },
    { start: 7, end: Infinity, text: 'infinite end' },
    { start: 20, end: 21 }, // no text
  ]);
  assert.deepEqual(out, [
    { start: 1, end: 2, text: 'first' },
    { start: 10, end: 11.235, text: 'hello world' },
  ]);
});

test('mergeCaptionCues: identical text overlapping/adjacent (<=0.05s) merges to union', () => {
  // Overlapping, after whitespace normalization.
  assert.deepEqual(core.mergeCaptionCues([
    { start: 1.5, end: 3, text: 'hello   world' },
    { start: 0, end: 2, text: 'hello world' },
  ]), [{ start: 0, end: 3, text: 'hello world' }]);
  // Adjacent with exactly 0.05s gap merges.
  assert.deepEqual(core.mergeCaptionCues([
    { start: 0, end: 1, text: 'x' },
    { start: 1.05, end: 2, text: 'x' },
  ]), [{ start: 0, end: 2, text: 'x' }]);
  // 0.06s gap does not merge.
  assert.deepEqual(core.mergeCaptionCues([
    { start: 0, end: 1, text: 'x' },
    { start: 1.06, end: 2, text: 'x' },
  ]), [
    { start: 0, end: 1, text: 'x' },
    { start: 1.06, end: 2, text: 'x' },
  ]);
  // Chain of overlaps merges into one union.
  assert.deepEqual(core.mergeCaptionCues([
    { start: 0, end: 2, text: 'same' },
    { start: 1, end: 3, text: 'same' },
    { start: 2.5, end: 4, text: 'same' },
  ]), [{ start: 0, end: 4, text: 'same' }]);
  // Different text overlapping does not merge; same text far apart does not merge.
  assert.deepEqual(core.mergeCaptionCues([
    { start: 0, end: 2, text: 'one' },
    { start: 1, end: 3, text: 'two' },
    { start: 10, end: 12, text: 'one' },
  ]), [
    { start: 0, end: 2, text: 'one' },
    { start: 1, end: 3, text: 'two' },
    { start: 10, end: 12, text: 'one' },
  ]);
});

test('cuesToLanguageSegments: clean cue skipped, default window/fields exact', () => {
  assert.deepEqual(core.cuesToLanguageSegments([]), []);
  assert.deepEqual(core.cuesToLanguageSegments(null), []);
  assert.deepEqual(core.cuesToLanguageSegments([{ start: 0, end: 2, text: 'clean line' }]), []);
  const segs = core.cuesToLanguageSegments([
    { start: 0, end: 2, text: 'a clean line' },
    { start: 10, end: 14, text: 'oh fuck yeah' },
  ]);
  // fuck at index 3/12: wordT=11.667, wordDur=1.333 -> [10.667, 14.5 clamped to 14]
  assert.deepEqual(segs, [{
    start: 10.667,
    end: 14,
    category: 'language',
    level: 3,
    action: 'mute',
    note: 'fuck',
    source: 'caption-harvest',
    tags: ['profanity:fuck'],
    pad: 0.5,
  }]);
});

test('cuesToLanguageSegments: window clamped to cue start and cue end', () => {
  const head = core.cuesToLanguageSegments([
    { start: 20, end: 22, text: 'fuck this now please' },
  ]);
  assert.equal(head.length, 1);
  assert.equal(head[0].start, 20);   // wordT-before (19.2) clamped up to cue start
  assert.equal(head[0].end, 22);     // wordT+wordDur+after (22.1) clamped to cue end
  const tail = core.cuesToLanguageSegments([
    { start: 30, end: 31, text: 'please say fuck' },
  ]);
  assert.equal(tail.length, 1);
  assert.equal(tail[0].start, 30);   // wordT-before (29.867) clamped up to cue start
  assert.equal(tail[0].end, 31);     // wordT+wordDur+after (32.633) clamped to cue end
});

test('cuesToLanguageSegments: multi-word cue -> one segment, multiple tags, level=max', () => {
  const segs = core.cuesToLanguageSegments([
    { start: 40, end: 44, text: 'damn this fuck shit' },
  ]);
  assert.equal(segs.length, 1);
  assert.equal(segs[0].level, 3); // max(damn=1, fuck=3, shit=3)
  assert.deepEqual(segs[0].tags, ['profanity:damn', 'profanity:fuck', 'profanity:shit']);
  assert.equal(segs[0].note, 'damn, fuck, shit');
  // Repeated word in one cue: tag/note deduped, still one segment.
  const repeated = core.cuesToLanguageSegments([
    { start: 40, end: 44, text: 'fuck and fuck again' },
  ]);
  assert.equal(repeated.length, 1);
  assert.deepEqual(repeated[0].tags, ['profanity:fuck']);
  assert.equal(repeated[0].note, 'fuck');
  // Mild-only cue keeps level 1.
  const mild = core.cuesToLanguageSegments([{ start: 0, end: 2, text: 'damn it all' }]);
  assert.equal(mild[0].level, 1);
  assert.equal(mild[0].note, 'damn');
});

test('cuesToLanguageSegments: note contains words only, never lyric text', () => {
  const segs = core.cuesToLanguageSegments([
    { start: 0, end: 3, text: 'you motherfucker spectacular thing' },
  ]);
  assert.equal(segs.length, 1);
  assert.equal(segs[0].note, 'motherfucker');
  assert.ok(!segs[0].note.includes('spectacular'));
  assert.ok(!segs[0].note.includes('you'));
  assert.deepEqual(segs[0].tags, ['profanity:motherfucker']);
});

test('cuesToLanguageSegments: overlapping profane cues merge (gap < 0.25s)', () => {
  const segs = core.cuesToLanguageSegments([
    { start: 50, end: 52, text: 'fuck off now' },
    { start: 51.8, end: 53.8, text: 'shit off now' },
  ]);
  // Cue windows [50, 52] and [51.8, 53.8]: overlapping -> one segment.
  assert.equal(segs.length, 1);
  assert.equal(segs[0].start, 50);
  assert.equal(segs[0].end, 53.8);
  assert.equal(segs[0].level, 3);
  assert.deepEqual(segs[0].tags, ['profanity:fuck', 'profanity:shit']);
  assert.equal(segs[0].note, 'fuck, shit');
  // Far-apart profane cues stay separate, sorted by start.
  const separate = core.cuesToLanguageSegments([
    { start: 100, end: 102, text: 'shit happens here' },
    { start: 0, end: 2, text: 'fuck happens here' },
  ]);
  assert.equal(separate.length, 2);
  assert.ok(separate[0].start < separate[1].start);
  assert.equal(separate[0].note, 'fuck');
  assert.equal(separate[1].note, 'shit');
});

test('cuesToLanguageSegments: custom opts and opt sanitization', () => {
  const cue = [{ start: 10, end: 14, text: 'oh fuck yeah' }];
  // before/after 0: window is exactly [wordT, wordT+wordDur] = [11.667, 13].
  const custom = core.cuesToLanguageSegments(cue, { pad: 0, before: 0, after: 0 });
  assert.equal(custom.length, 1);
  assert.equal(custom[0].pad, 0);
  assert.equal(custom[0].start, 11.667);
  assert.equal(custom[0].end, 13);
  // Invalid pad (>5) -> 0.5; invalid before/after -> 1.0/1.5 (default window).
  const sanitized = core.cuesToLanguageSegments(cue, { pad: 99, before: -1, after: NaN });
  assert.equal(sanitized[0].pad, 0.5);
  assert.equal(sanitized[0].start, 10.667);
  assert.equal(sanitized[0].end, 14);
  // Valid extremes kept: pad 5, large before/after (clamped to cue bounds).
  const wide = core.cuesToLanguageSegments(cue, { pad: 5, before: 10, after: 10 });
  assert.equal(wide[0].pad, 5);
  assert.equal(wide[0].start, 10);
  assert.equal(wide[0].end, 14);
  // Non-object opts behave like defaults.
  const noOpts = core.cuesToLanguageSegments(cue, 'nope');
  assert.equal(noOpts[0].pad, 0.5);
  assert.equal(noOpts[0].start, 10.667);
});

test('profanityTagWords: parses, lowercases, strips apostrophe, dedupes', () => {
  const seg = {
    tags: ['profanity:Fuck', 'language', "profanity:shit'", 'PROFANITY:DAMN',
      'profanity:fuck', 'profanity:', 'xprofanity:ass', 'profanity:ass', 123, null],
  };
  assert.deepEqual(core.profanityTagWords(seg), ['fuck', 'shit', 'damn', 'ass']);
  assert.deepEqual(core.profanityTagWords({}), []);
  assert.deepEqual(core.profanityTagWords({ tags: [] }), []);
  assert.deepEqual(core.profanityTagWords({ tags: 'profanity:fuck' }), []);
  assert.deepEqual(core.profanityTagWords({ tags: ['mute', 'language'] }), []);
  assert.deepEqual(core.profanityTagWords(null), []);
  assert.deepEqual(core.profanityTagWords(undefined), []);
  // Round-trip with generated segments.
  const generated = core.cuesToLanguageSegments([
    { start: 0, end: 4, text: 'damn that fuck shit' },
  ])[0];
  assert.deepEqual(core.profanityTagWords(generated), ['damn', 'fuck', 'shit']);
});

// ---- playback filter-settings categories -----------------------------------

test('FILTER_CATEGORY_ORDER/LABELS exported exactly as contracted', () => {
  assert.deepEqual(core.FILTER_CATEGORY_ORDER, ['nudity', 'sexual_activity', 'kissing', 'immodesty', 'sex', 'violence', 'gore', 'substance_use', 'language', 'frightening_disturbing', 'medical_body_process', 'vulgar_gesture', 'other']);
  assert.deepEqual(core.FILTER_CATEGORY_LABELS, {
    nudity: 'Nudity', sexual_activity: 'Sexual activity', kissing: 'Kissing',
    immodesty: 'Immodesty', sex: 'Sex', violence: 'Violence', gore: 'Gore',
    substance_use: 'Substance use', language: 'Language',
    frightening_disturbing: 'Frightening / disturbing',
    medical_body_process: 'Medical / body process', vulgar_gesture: 'Vulgar gesture',
    other: 'Other',
  });
});

test('segmentCategoryKeys: null/non-object -> [], {} and bogus tags -> [other]', () => {
  assert.deepEqual(core.segmentCategoryKeys(null), []);
  assert.deepEqual(core.segmentCategoryKeys(undefined), []);
  assert.deepEqual(core.segmentCategoryKeys(42), []);
  assert.deepEqual(core.segmentCategoryKeys('sex'), []);
  assert.deepEqual(core.segmentCategoryKeys({}), ['other']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: [] }), ['other']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['bogus'] }), ['other']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: 'nudity' }), ['other']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'bogus' }), ['other']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 42 }), ['other']);
});

test('segmentCategoryKeys: scanner tags win over category, canonical order, deduped', () => {
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['nudity'], category: 'sex' }), ['nudity']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['sexual_activity', 'kissing'] }), ['sexual_activity', 'kissing']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['kissing', 'sexual_activity'] }), ['sexual_activity', 'kissing']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['nudity', 'nudity'] }), ['nudity']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: [42, null, 'NUDITY', ' gore '] }), ['nudity', 'gore']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['violence', 'gore'] }), ['violence', 'gore']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['bogus'], category: 'violence' }), ['violence']);
});

test('segmentCategoryKeys: profanity tags collapse to language; field-map tag fallback', () => {
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['profanity:fuck', 'profanity:shit'] }), ['language']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['PROFANITY:Fuck'] }), ['language']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: [' profanity:damn '] }), ['language']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['profanity'] }), ['language']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['language'] }), ['language']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['substance'] }), ['substance_use']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['drugs'] }), ['substance_use']);
  assert.deepEqual(core.segmentCategoryKeys({ tags: ['sex'] }), ['sex']);
});

test('segmentCategoryKeys: CMN category fallbacks through the field map', () => {
  assert.deepEqual(core.segmentCategoryKeys({ category: 'sex' }), ['sex']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'violence' }), ['violence']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'language' }), ['language']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'substance' }), ['substance_use']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'intense' }), ['frightening_disturbing']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'other' }), ['other']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'profanity' }), ['language']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'drugs' }), ['substance_use']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'nudity' }), ['nudity']);
  assert.deepEqual(core.segmentCategoryKeys({ category: 'SEX' }), ['sex']);
});

test('summarizeCategories: present-only, canonical order, sane-only, multi-tag counts each', () => {
  const list = [
    { start: 0, end: 1, tags: ['kissing', 'sexual_activity'] },
    { start: 1, end: 2, tags: ['nudity'] },
    { start: 2, end: 3, category: 'sex' },
    { start: 3, end: 2, tags: ['nudity'] },      // reversed: skipped
    { start: NaN, end: 4, tags: ['nudity'] },    // non-finite: skipped
    null,
    { start: 5, end: 5 },                        // zero-length sane -> other
  ];
  assert.deepEqual(core.summarizeCategories(list), [
    { key: 'nudity', label: 'Nudity', count: 1 },
    { key: 'sexual_activity', label: 'Sexual activity', count: 1 },
    { key: 'kissing', label: 'Kissing', count: 1 },
    { key: 'sex', label: 'Sex', count: 1 },
    { key: 'other', label: 'Other', count: 1 },
  ]);
  assert.deepEqual(core.summarizeCategories([]), []);
  assert.deepEqual(core.summarizeCategories(null), []);
  assert.deepEqual(core.summarizeCategories('nope'), []);
  assert.deepEqual(core.summarizeCategories(undefined), []);
});

test('normalizeDisabledCategoryList: canonical order, dedupe, Set input, junk -> []', () => {
  assert.deepEqual(core.normalizeDisabledCategoryList(['kissing', 'nudity', 'nudity']), ['nudity', 'kissing']);
  assert.deepEqual(core.normalizeDisabledCategoryList(new Set(['gore', 'nudity'])), ['nudity', 'gore']);
  assert.deepEqual(core.normalizeDisabledCategoryList(['bogus', 42, null, {}, 'gore']), ['gore']);
  for (const junk of [null, undefined, 'nudity', 42, {}, true]) {
    assert.deepEqual(core.normalizeDisabledCategoryList(junk), []);
  }
  assert.deepEqual(core.normalizeDisabledCategoryList([]), []);
});

test('isCategorySegmentEnabled/filter/count: any-enabled union semantics', () => {
  const both = { start: 0, end: 1, tags: ['nudity', 'sexual_activity'] };
  // Only one of its keys disabled -> still enabled.
  assert.equal(core.isCategorySegmentEnabled(both, ['nudity']), true);
  // Both keys disabled -> disabled.
  assert.equal(core.isCategorySegmentEnabled(both, ['nudity', 'sexual_activity']), false);
  assert.equal(core.isCategorySegmentEnabled(both, new Set(['sexual_activity', 'nudity'])), false);
  // {} maps to ['other'].
  assert.equal(core.isCategorySegmentEnabled({}, ['other']), false);
  assert.equal(core.isCategorySegmentEnabled({}, []), true);
  assert.equal(core.isCategorySegmentEnabled({}, ['nudity']), true);
  // Empty keys (null seg) fail closed to enabled.
  assert.equal(core.isCategorySegmentEnabled(null, ['nudity', 'other']), true);
  // Unknown disabled keys are ignored.
  assert.equal(core.isCategorySegmentEnabled({ tags: ['nudity'] }, ['bogus']), true);
  assert.equal(core.isCategorySegmentEnabled({ tags: ['profanity:fuck'] }, ['language']), false);

  const a = { start: 0, end: 1, tags: ['nudity'] };
  const b = { start: 2, end: 3, category: 'sex' };
  const insane = { start: 5, end: 4, tags: ['nudity'] };
  const list = [a, insane, b, both];
  const kept = core.filterSegmentsByCategory(list, ['nudity']);
  assert.deepEqual(kept, [b, both]);
  assert.equal(kept[0], b);      // same object refs
  assert.equal(kept[1], both);
  assert.deepEqual(core.filterSegmentsByCategory(list, ['nudity', 'sexual_activity', 'sex']), []);
  assert.deepEqual(core.filterSegmentsByCategory(null, []), []);
  assert.deepEqual(core.filterSegmentsByCategory('nope', []), []);
  // Distinct segments, not per-key counts: `both` counts once.
  assert.equal(core.countFilteredSegments(list, ['nudity']), 2);
  assert.equal(core.countFilteredSegments(list, []), 3);
  assert.equal(core.countFilteredSegments(null, []), 0);
});

test('withCategoryToggled: add/remove, canonical order, unknown key copies unchanged', () => {
  assert.deepEqual(core.withCategoryToggled(['nudity'], 'kissing', false), ['nudity', 'kissing']);
  assert.deepEqual(core.withCategoryToggled(['kissing'], 'nudity', false), ['nudity', 'kissing']);
  assert.deepEqual(core.withCategoryToggled(['nudity', 'kissing'], 'nudity', true), ['kissing']);
  // enabled !== true (incl. undefined) adds.
  assert.deepEqual(core.withCategoryToggled([], 'gore', undefined), ['gore']);
  assert.deepEqual(core.withCategoryToggled([], 'gore', 1), ['gore']);
  // Unknown key -> normalized copy unchanged (new array).
  const orig = ['nudity'];
  const copy = core.withCategoryToggled(orig, 'bogus', false);
  assert.deepEqual(copy, ['nudity']);
  assert.notEqual(copy, orig);
  assert.deepEqual(core.withCategoryToggled(orig, 'bogus', true), ['nudity']);
  assert.deepEqual(core.withCategoryToggled(null, 'gore', false), ['gore']);
  assert.deepEqual(core.withCategoryToggled(['bogus', 'gore', 'gore'], 'violence', false), ['violence', 'gore']);
  assert.deepEqual(core.withCategoryToggled(['nudity'], 42, false), ['nudity']);
});

test('resolveCategoryDisabled: global default, asset override (even empty), case-insensitive, junk', () => {
  assert.deepEqual(
    core.resolveCategoryDisabled({ disabled: ['kissing', 'nudity'] }, null),
    { disabled: ['nudity', 'kissing'], hasAssetOverride: false });
  assert.deepEqual(
    core.resolveCategoryDisabled({ disabled: ['nudity'], byAsset: { 'asset-1': [] } }, 'asset-1'),
    { disabled: [], hasAssetOverride: true });
  assert.deepEqual(
    core.resolveCategoryDisabled({ disabled: ['nudity'], byAsset: { 'asset-1': ['gore'] } }, 'asset-1'),
    { disabled: ['gore'], hasAssetOverride: true });
  assert.deepEqual(
    core.resolveCategoryDisabled({ disabled: [], byAsset: { 'ASSET-1': ['gore'] } }, 'asset-1'),
    { disabled: ['gore'], hasAssetOverride: true });
  // Exact key wins over a case-variant key.
  assert.deepEqual(
    core.resolveCategoryDisabled({ byAsset: { 'Asset-1': ['gore'], 'asset-1': ['nudity'] } }, 'asset-1'),
    { disabled: ['nudity'], hasAssetOverride: true });
  // No matching asset -> global.
  assert.deepEqual(
    core.resolveCategoryDisabled({ disabled: ['nudity'], byAsset: { other: ['gore'] } }, 'asset-1'),
    { disabled: ['nudity'], hasAssetOverride: false });
  // Non-array byAsset value does not count as an override.
  assert.deepEqual(
    core.resolveCategoryDisabled({ disabled: ['nudity'], byAsset: { 'asset-1': 'gore' } }, 'asset-1'),
    { disabled: ['nudity'], hasAssetOverride: false });
  // Junk/null prefs tolerated.
  for (const junk of [null, undefined, 'junk', 42, []]) {
    assert.deepEqual(core.resolveCategoryDisabled(junk, 'asset-1'),
      { disabled: [], hasAssetOverride: false });
  }
  assert.deepEqual(core.resolveCategoryDisabled({ disabled: 'nudity', byAsset: 'x' }, 'asset-1'),
    { disabled: [], hasAssetOverride: false });
  assert.deepEqual(core.resolveCategoryDisabled(null, null),
    { disabled: [], hasAssetOverride: false });
});

test('enrichSegmentCategories: fills category+tags by ms-rounded timestamp match', () => {
  const meta = [{ start: 10, end: 12, category: 'sex', tags: ['nudity', 42, 'gore'] }];
  const playback = [{ start: 10.0004, end: 12.0004, action: 'blank' }];
  const out = core.enrichSegmentCategories(playback, meta);
  assert.deepEqual(out, [{
    start: 10.0004, end: 12.0004, action: 'blank', category: 'sex', tags: ['nudity', 'gore'],
  }]);
  // Inputs not mutated; output is a new object with a copied tags array.
  assert.deepEqual(playback, [{ start: 10.0004, end: 12.0004, action: 'blank' }]);
  assert.notEqual(out[0], playback[0]);
  assert.notEqual(out[0].tags, meta[0].tags);
  out[0].tags.push('mutated');
  assert.deepEqual(meta[0].tags, ['nudity', 42, 'gore']);
});

test('enrichSegmentCategories: never overwrites existing category/tags', () => {
  const meta = [{ start: 10, end: 12, category: 'sex', tags: ['nudity'] }];
  const playback = [
    { start: 10, end: 12, category: 'violence', tags: ['gore'] },
    { start: 10, end: 12, category: 'sex' },     // tags only filled
    { start: 10, end: 12, tags: ['kissing'] },   // category only filled
  ];
  const out = core.enrichSegmentCategories(playback, meta);
  assert.deepEqual(out[0], { start: 10, end: 12, category: 'violence', tags: ['gore'] });
  assert.deepEqual(out[1], { start: 10, end: 12, category: 'sex', tags: ['nudity'] });
  assert.deepEqual(out[2], { start: 10, end: 12, tags: ['kissing'], category: 'sex' });
});

test('enrichSegmentCategories: no match unchanged (copy), first match wins, junk metadata skipped', () => {
  const playback = [{ start: 99, end: 100, action: 'skip' }];
  const out = core.enrichSegmentCategories(playback, [{ start: 10, end: 12, category: 'sex' }]);
  assert.deepEqual(out, playback);
  assert.notEqual(out[0], playback[0]);

  const meta = [
    null, 'junk', { start: '10', end: 12, category: 'bogus' }, { start: NaN, end: 12 },
    { start: 10, end: 12, category: 'sex', tags: ['nudity'] },
    { start: 10, end: 12, category: 'violence', tags: ['gore'] },
  ];
  assert.deepEqual(core.enrichSegmentCategories([{ start: 10, end: 12 }], meta),
    [{ start: 10, end: 12, category: 'sex', tags: ['nudity'] }]);

  // Empty-string category / empty tags count as missing; metadata tags
  // that filter to nothing add no tags field.
  assert.deepEqual(
    core.enrichSegmentCategories([{ start: 10, end: 12, category: '', tags: [] }], meta),
    [{ start: 10, end: 12, category: 'sex', tags: ['nudity'] }]);
  const bare = core.enrichSegmentCategories([{ start: 10, end: 12 }],
    [{ start: 10, end: 12, category: 'sex', tags: [42] }]);
  assert.deepEqual(bare, [{ start: 10, end: 12, category: 'sex' }]);
  assert.equal(Object.prototype.hasOwnProperty.call(bare[0], 'tags'), false);

  // Non-array metadata -> unchanged copies; non-array list -> [].
  assert.deepEqual(core.enrichSegmentCategories([{ start: 1, end: 2 }], null),
    [{ start: 1, end: 2 }]);
  assert.deepEqual(core.enrichSegmentCategories(null, meta), []);
  assert.deepEqual(core.enrichSegmentCategories('nope', meta), []);
  // Insane playback entries are dropped (sane segments only).
  assert.deepEqual(
    core.enrichSegmentCategories([{ start: 5, end: 4 }, { start: 10, end: 12 }], meta),
    [{ start: 10, end: 12, category: 'sex', tags: ['nudity'] }]);
});

test('enrichSegmentCategories: whitespace-only category is repaired from metadata', () => {
  const meta = [{ start: 10, end: 12, category: 'violence', tags: ['gore'] }];
  assert.deepEqual(
    core.enrichSegmentCategories([{ start: 10, end: 12, category: '   ' }], meta),
    [{ start: 10, end: 12, category: 'violence', tags: ['gore'] }]);
  // Whitespace-only metadata category never overwrites / fills.
  assert.deepEqual(
    core.enrichSegmentCategories([{ start: 10, end: 12 }],
      [{ start: 10, end: 12, category: '  ', tags: ['gore'] }]),
    [{ start: 10, end: 12, tags: ['gore'] }]);
});

// ---- per-word profanity severity filtering ---------------------------------

test('profanityDisabledKey: canonicalizes, trims, strips one apostrophe, else null', () => {
  assert.equal(core.profanityDisabledKey('Fuck'), 'profanity:fuck');
  assert.equal(core.profanityDisabledKey("fuckin'"), 'profanity:fuckin');
  assert.equal(core.profanityDisabledKey('  Fuck  '), 'profanity:fuck');
  assert.equal(core.profanityDisabledKey("  fuckin'  "), 'profanity:fuckin');
  assert.equal(core.profanityDisabledKey('SHIT'), 'profanity:shit');
  for (const v of [null, undefined, '', '   ', 42, {}, [], true]) {
    assert.equal(core.profanityDisabledKey(v), null, String(v));
  }
  assert.equal(core.profanityDisabledKey('two words'), null);
  assert.equal(core.profanityDisabledKey('fuck!'), null);
  assert.equal(core.profanityDisabledKey('-fuck'), null);
  assert.equal(core.profanityDisabledKey("'fuck"), null);
});

test('normalizeDisabledCategoryList: profanity keys canonicalized, ordered after categories, deduped, junk dropped', () => {
  assert.deepEqual(core.normalizeDisabledCategoryList(['Profanity:SHIT']), ['profanity:shit']);
  assert.deepEqual(
    core.normalizeDisabledCategoryList(['profanity:shit', 'gore', 'profanity:fuck', 'nudity']),
    ['nudity', 'gore', 'profanity:fuck', 'profanity:shit']);
  assert.deepEqual(
    core.normalizeDisabledCategoryList(['profanity:fuck', 'Profanity:Fuck', 'PROFANITY:FUCK']),
    ['profanity:fuck']);
  assert.deepEqual(
    core.normalizeDisabledCategoryList(['profanity:', 'profanity:two words', 'profanity: ', 42, null, 'nudity']),
    ['nudity']);
  assert.deepEqual(
    core.normalizeDisabledCategoryList(new Set(['profanity:shit', 'kissing'])),
    ['kissing', 'profanity:shit']);
  assert.deepEqual(
    core.normalizeDisabledCategoryList(new Set(['profanity:damn', 'Profanity:Damn', 'gore'])),
    ['gore', 'profanity:damn']);
  // Category-only ordering unchanged.
  assert.deepEqual(core.normalizeDisabledCategoryList(['kissing', 'nudity']), ['nudity', 'kissing']);
  assert.deepEqual(core.normalizeDisabledCategoryList(["profanity:fuckin'"]), ['profanity:fuckin']);
});

test('withCategoryToggled: profanity keys add/remove case-insensitively, canonical order, unknown unchanged', () => {
  assert.deepEqual(core.withCategoryToggled([], 'profanity:fuck', false), ['profanity:fuck']);
  assert.deepEqual(core.withCategoryToggled(['nudity'], 'Profanity:Fuck', false), ['nudity', 'profanity:fuck']);
  assert.deepEqual(core.withCategoryToggled(['nudity', 'profanity:fuck'], 'profanity:fuck', true), ['nudity']);
  assert.deepEqual(core.withCategoryToggled(['profanity:fuck'], 'PROFANITY:FUCK', true), []);
  assert.deepEqual(core.withCategoryToggled(['nudity', 'profanity:fuck'], 'bogus', false), ['nudity', 'profanity:fuck']);
  assert.deepEqual(core.withCategoryToggled(['nudity'], 'profanity:', false), ['nudity']);
  assert.deepEqual(core.withCategoryToggled(['nudity'], 'profanity:two words', false), ['nudity']);
  assert.deepEqual(
    core.withCategoryToggled(['profanity:shit', 'gore'], 'profanity:fuck', false),
    ['gore', 'profanity:fuck', 'profanity:shit']);
  assert.deepEqual(core.withCategoryToggled([], 'profanity:damn', undefined), ['profanity:damn']);
  assert.deepEqual(
    core.withCategoryToggled(['gore', 'profanity:shit'], 'profanity:fuck', true),
    ['gore', 'profanity:shit']);
});

test('wordSeverityLevel: levels from lexicon after normalization, else null', () => {
  assert.equal(core.wordSeverityLevel('fuck'), 3);
  assert.equal(core.wordSeverityLevel('bastard'), 2);
  assert.equal(core.wordSeverityLevel('damn'), 1);
  assert.equal(core.wordSeverityLevel('unknownword'), null);
  assert.equal(core.wordSeverityLevel("fuckin'"), 3);
  assert.equal(core.wordSeverityLevel('FUCK'), 3);
  assert.equal(core.wordSeverityLevel('  Bastard  '), 2);
  for (const v of [null, undefined, '', '   ', 42, {}, []]) {
    assert.equal(core.wordSeverityLevel(v), null, String(v));
  }
});

test('LANGUAGE_SEVERITY_GROUPS exported exactly', () => {
  assert.deepEqual(core.LANGUAGE_SEVERITY_GROUPS, [
    { level: 3, label: 'Strong' },
    { level: 2, label: 'Moderate' },
    { level: 1, label: 'Mild' },
    { level: null, label: 'Other' },
  ]);
});

test('summarizeLanguageWords: severity grouping, counts, unknown Other, insane skipped, ordering', () => {
  const list = [
    { start: 0, end: 1, tags: ['profanity:fuck', 'profanity:damn'] },
    { start: 1, end: 2, tags: ['profanity:fuck', 'profanity:bastard'] },
    { start: 2, end: 3, tags: ['profanity:shit', 'profanity:unknownword'] },
    { start: 3, end: 4, tags: ['profanity:fuck', 'profanity:fuck', 'PROFANITY:FUCK'] },
    { start: 5, end: 4, tags: ['profanity:fuck'] }, // insane: skipped
    { start: 6, end: 7, tags: ['nudity'] },
    { start: 7, end: 8, category: 'language' },
  ];
  assert.deepEqual(core.summarizeLanguageWords(list), [
    { level: 3, label: 'Strong', words: [
      { word: 'fuck', level: 3, count: 3 },
      { word: 'shit', level: 3, count: 1 },
    ] },
    { level: 2, label: 'Moderate', words: [
      { word: 'bastard', level: 2, count: 1 },
    ] },
    { level: 1, label: 'Mild', words: [
      { word: 'damn', level: 1, count: 1 },
    ] },
    { level: null, label: 'Other', words: [
      { word: 'unknownword', level: null, count: 1 },
    ] },
  ]);
  // Words count-desc then alpha within group; present-only groups.
  const tie = [
    { start: 0, end: 1, tags: ['profanity:shit'] },
    { start: 1, end: 2, tags: ['profanity:shit', 'profanity:bullshit'] },
    { start: 2, end: 3, tags: ['profanity:bullshit'] },
    { start: 3, end: 4, tags: ['profanity:fuck'] },
  ];
  assert.deepEqual(core.summarizeLanguageWords(tie), [
    { level: 3, label: 'Strong', words: [
      { word: 'bullshit', level: 3, count: 2 },
      { word: 'shit', level: 3, count: 2 },
      { word: 'fuck', level: 3, count: 1 },
    ] },
  ]);
  assert.deepEqual(core.summarizeLanguageWords([
    { start: 0, end: 1, tags: ['nudity'] },
    { start: 1, end: 2, category: 'language' },
  ]), []);
  assert.deepEqual(core.summarizeLanguageWords([]), []);
  for (const v of [null, undefined, 'nope', 42, {}]) {
    assert.deepEqual(core.summarizeLanguageWords(v), []);
  }
});

test('isCategorySegmentEnabled: language master and per-word gate matrix', () => {
  const fuckOnly = { tags: ['profanity:fuck'] };
  const fuckDamn = { tags: ['profanity:fuck', 'profanity:damn'] };
  const langCat = { category: 'language' };
  const langTag = { tags: ['language'] };
  const mixed = { tags: ['nudity', 'profanity:fuck'] };

  assert.equal(core.isCategorySegmentEnabled(fuckOnly, []), true);
  assert.equal(core.isCategorySegmentEnabled(fuckOnly, ['profanity:shit']), true);
  // Master 'language' disabled kills a purely-language tagged segment
  // even if its word key is not disabled.
  assert.equal(core.isCategorySegmentEnabled(fuckOnly, ['language']), false);
  assert.equal(core.isCategorySegmentEnabled(fuckDamn, ['language']), false);
  // Disabling only 'profanity:fuck' disables [fuck] but not [fuck,damn].
  assert.equal(core.isCategorySegmentEnabled(fuckOnly, ['profanity:fuck']), false);
  assert.equal(core.isCategorySegmentEnabled(fuckOnly, ['Profanity:Fuck']), false);
  assert.equal(core.isCategorySegmentEnabled(fuckDamn, ['profanity:fuck']), true);
  assert.equal(core.isCategorySegmentEnabled(fuckDamn, ['profanity:damn']), true);
  assert.equal(core.isCategorySegmentEnabled(fuckDamn, ['profanity:fuck', 'profanity:damn']), false);
  assert.equal(core.isCategorySegmentEnabled(fuckOnly, ['language', 'profanity:fuck']), false);
  // Untagged language-category segment is unaffected by word keys.
  assert.equal(core.isCategorySegmentEnabled(langCat, ['profanity:fuck']), true);
  assert.equal(core.isCategorySegmentEnabled(langCat, ['language']), false);
  assert.equal(core.isCategorySegmentEnabled(langTag, ['profanity:fuck']), true);
  assert.equal(core.isCategorySegmentEnabled(langTag, ['language']), false);
  // Mixed segment stays enabled via nudity when language master is off.
  assert.equal(core.isCategorySegmentEnabled(mixed, ['language']), true);
  assert.equal(core.isCategorySegmentEnabled(mixed, ['profanity:fuck']), true);
  assert.equal(core.isCategorySegmentEnabled(mixed, ['language', 'nudity']), false);
  assert.equal(core.isCategorySegmentEnabled(mixed, ['profanity:fuck', 'nudity']), false);
});

test('filterSegmentsByCategory/count: per-word profanity disabling integration', () => {
  const a = { start: 0, end: 1, tags: ['profanity:fuck'] };
  const b = { start: 1, end: 2, tags: ['profanity:fuck', 'profanity:damn'] };
  const c = { start: 2, end: 3, tags: ['nudity'] };
  const d = { start: 3, end: 4, category: 'language' };
  const list = [a, b, c, d];
  assert.deepEqual(core.filterSegmentsByCategory(list, ['profanity:fuck']), [b, c, d]);
  assert.equal(core.countFilteredSegments(list, ['profanity:fuck']), 3);
  assert.deepEqual(
    core.filterSegmentsByCategory(list, ['profanity:fuck', 'profanity:damn']), [c, d]);
  assert.deepEqual(core.filterSegmentsByCategory(list, ['language']), [c]);
  assert.equal(core.countFilteredSegments(list, ['language']), 1);
  const kept = core.filterSegmentsByCategory(list, ['profanity:fuck']);
  assert.equal(kept[0], b); // same object refs
});

test('resolveCategoryDisabled: profanity keys round-trip normalized (categories first, profanity alpha)', () => {
  assert.deepEqual(
    core.resolveCategoryDisabled({ disabled: ['profanity:shit', 'nudity', 'profanity:fuck', 'gore'] }, null),
    { disabled: ['nudity', 'gore', 'profanity:fuck', 'profanity:shit'], hasAssetOverride: false });
  assert.deepEqual(
    core.resolveCategoryDisabled(
      { disabled: ['language'], byAsset: { 'asset-1': ['PROFANITY:Damn', 'violence', 'profanity:bastard', 'profanity:damn'] } },
      'asset-1'),
    { disabled: ['violence', 'profanity:bastard', 'profanity:damn'], hasAssetOverride: true });
  assert.deepEqual(
    core.resolveCategoryDisabled({ disabled: ['profanity:fuck'], byAsset: { 'asset-1': [] } }, 'asset-1'),
    { disabled: [], hasAssetOverride: true });
});

test('profanityTagWords trims padded tags; summarize skips malformed words; gate honors padded tags', () => {
  const seg = { start: 0, end: 10, category: 'language', tags: [' profanity:Fuck ', 'profanity: damn'] };
  assert.deepEqual(core.profanityTagWords(seg), ['fuck', 'damn']);
  // Padded tag is controllable per word through the language gate.
  const only = { start: 0, end: 10, category: 'language', tags: [' profanity:FUCK '] };
  assert.equal(core.isCategorySegmentEnabled(only, ['profanity:fuck']), false);
  assert.equal(core.isCategorySegmentEnabled(only, []), true);
  // Malformed words (no valid disabled key) never reach the summary,
  // so no untoggleable panel rows are produced for them.
  assert.deepEqual(
    core.summarizeLanguageWords([
      { start: 0, end: 5, tags: ['profanity:two words', 'profanity:fuck'] },
      { start: 10, end: 15, tags: ['profanity:fuck'] },
    ]),
    [{ level: 3, label: 'Strong', words: [{ word: 'fuck', level: 3, count: 2 }] }]);
});
