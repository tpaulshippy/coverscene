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
