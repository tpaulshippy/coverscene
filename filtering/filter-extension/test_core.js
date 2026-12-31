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
