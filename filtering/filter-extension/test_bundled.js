// Bundled-intervals guard: intervals.js must ship with the extension and
// stay in sync with the canonical filters
// (filtering/filter-file/filters/*.syft.json, via
// filtering/filter-file/generate_bundled.py) and the promotion registry
// (filtering/broadcast/library.json), which is generated from the same
// canonical files.
// Run: node --test filtering/filter-extension/test_bundled.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const EXT_DIR = __dirname;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

require('./core.js');
const core = globalThis.BLOODCLONE_CORE;
assert.ok(core, 'core.js must expose BLOODCLONE_CORE');

require('./intervals.js');
const bundled = globalThis.BLOODCLONE_INTERVALS;
assert.ok(bundled && typeof bundled === 'object', 'intervals.js must set BLOODCLONE_INTERVALS');

test('manifest loads intervals.js before content.js within the same content_scripts block', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(EXT_DIR, 'manifest.json'), 'utf8'));
  assert.ok((manifest.description || '').length <= 132,
    'manifest description exceeds Chrome\'s 132-character limit');
  const blocks = manifest.content_scripts || [];
  const contentBlocks = blocks.filter(cs => (cs.js || []).includes('content.js'));
  assert.ok(contentBlocks.length > 0, 'manifest must inject content.js');
  for (const block of contentBlocks) {
    const at = name => block.js.indexOf(name);
    assert.ok(at('intervals.js') >= 0 && at('intervals.js') < at('content.js'),
      'intervals.js must load before content.js in the same block: ' + JSON.stringify(block.matches || []));
    assert.ok(at('core.js') >= 0 && at('core.js') < at('content.js'),
      'core.js must load before content.js in the same block: ' + JSON.stringify(block.matches || []));
  }
});

// content.js has no node harness (it needs a live player DOM + chrome.*),
// so guard its regression-prone one-liners at the source level here, in the
// same spirit as the manifest guard above.
test('content.js: creator preview, caption upkeep, fallback seed, mute, and Jump guards', () => {
  const src = fs.readFileSync(path.join(EXT_DIR, 'content.js'), 'utf8');
  // A4: the creator indicator matches the unsaved editor model, not the
  // saved intervals list the tick loop uses for real playback.
  assert.match(src, /matched = activeSegmentAt\(contentT, creatorSegments\)/);
  // A5: connected cached caption nodes are re-hidden every maintenance pass.
  assert.match(src, /ccHiddenEls\[ci\]\.el\.style\.display = 'none'/);
  // A12: no repeated whole-document BFS in the caption finder; targeted
  // Hive-class selector instead, with a negative-search backoff.
  assert.doesNotMatch(src, /scanQueue\(\[document\], 200, 100000, true\)/);
  assert.match(src, /\.hive-subtitle-renderer-wrapper/);
  assert.match(src, /ccLastSearchFound/);
  // A6: the fallback creator seed round-trips iv (action/tags preserved),
  // instead of forcing blank nudity over every bundled interval.
  assert.match(src, /return creatorCloneSegment\(iv, true\)/);
  const seedBlock = src.match(/function creatorSeedFromBase[\s\S]*?\n  \}/);
  assert.ok(seedBlock && !seedBlock[0].includes("action: 'blank'"),
    'creatorSeedFromBase must not hardcode blank actions');
  // A13: entering a mute segment always saves the prior muted boolean so
  // maintainActionEffects can reapply mute if the player unmutes itself.
  assert.match(src, /if \(savedMuted === null\) savedMuted = videoEl\.muted;/);
  // A14: Jump must not clamp its presentation-time target to the
  // chunk-local videoEl.duration.
  assert.doesNotMatch(src, /Math\.min\(dur, Math\.max\(0, current\.start \+ off\)\)/);
});

test('every bundled entry is keyed by a UUID with strictly positive segments', () => {
  const assets = Object.keys(bundled);
  assert.ok(assets.length > 0, 'bundled intervals must not be empty');
  for (const asset of assets) {
    assert.match(asset, UUID_RE, asset + ' must be a UUID');
    const list = bundled[asset];
    assert.ok(Array.isArray(list) && list.length > 0, asset + ' must have segments');
    assert.equal(core.saneIntervals(list).length, list.length, asset + ': all segments sane');
    for (const seg of list) {
      assert.ok(seg.end > seg.start, asset + ': segment end > start (' + seg.start + '-' + seg.end + ')');
    }
  }
});

test('promotion registry (broadcast/library.json) is fully bundled, cut counts match', () => {
  const registry = JSON.parse(
    fs.readFileSync(path.join(EXT_DIR, '..', 'broadcast', 'library.json'), 'utf8'));
  assert.ok(Array.isArray(registry.entries) && registry.entries.length > 0);
  for (const entry of registry.entries) {
    const list = bundled[entry.asset_id];
    assert.ok(list, entry.title + ' (' + entry.asset_id + ') is in the registry but NOT bundled in intervals.js');
    assert.equal(list.length, entry.cuts,
      entry.title + ': bundled ' + list.length + ' segment(s) != registry cuts ' + entry.cuts);
  }
});

// --- Canonical guards: filters/*.syft.json are the single source of truth;
// intervals.js and broadcast/library.json are generated from them by
// ../filter-file/generate_bundled.py. These compare actual timestamps/fields,
// not just cut counts.
const FF = require('./filterfile.js');
const FILTERS_DIR = path.join(EXT_DIR, '..', 'filter-file', 'filters');

function loadCanonical() {
  const files = fs.readdirSync(FILTERS_DIR)
    .filter((f) => f.endsWith('.syft.json')).sort();
  assert.ok(files.length > 0, 'canonical filters/ must not be empty');
  return files.map((name) => {
    const raw = JSON.parse(fs.readFileSync(path.join(FILTERS_DIR, name), 'utf8'));
    return { name: name, raw: raw, flt: FF.normalizeFilter(raw) };
  });
}

function loadLibrary() {
  return JSON.parse(
    fs.readFileSync(path.join(EXT_DIR, '..', 'broadcast', 'library.json'), 'utf8'));
}

function libraryUrl(service, assetId) {
  if (service === 'peacock') {
    return 'https://www.peacocktv.com/watch/playback/vod/_/' + assetId;
  }
  if (service === 'disneyplus') {
    return 'https://www.disneyplus.com/play/' + assetId;
  }
  return null;
}

test('canonical filters: exactly one identifier each, no duplicate assets', () => {
  const seen = new Set();
  for (const { name, raw, flt } of loadCanonical()) {
    assert.equal(Object.keys(raw.identifiers || {}).length, 1,
      name + ': exactly one identifier in the canonical file');
    const ids = Object.entries(flt.identifiers || {});
    assert.equal(ids.length, 1, name + ': exactly one identifier after normalize');
    assert.match(ids[0][1], UUID_RE, name + ': identifier must be a UUID');
    assert.ok(flt.segments.length >= 1, name + ': at least one segment');
    assert.ok(!seen.has(ids[0][1]), name + ': duplicate asset ' + ids[0][1]);
    seen.add(ids[0][1]);
  }
});

test('canonical asset set == bundled keys == library asset_ids (all directions)', () => {
  const canonicalAssets = loadCanonical().map(({ flt }) => {
    const ids = Object.values(flt.identifiers || {});
    assert.equal(ids.length, 1, 'canonical filter must have exactly one identifier');
    return ids[0];
  });
  const registry = loadLibrary();
  const libraryAssets = registry.entries.map((e) => e.asset_id);
  assert.equal(new Set(libraryAssets).size, libraryAssets.length,
    'library asset_ids must be unique');
  assert.deepStrictEqual(Object.keys(bundled).sort(), [...canonicalAssets].sort(),
    'bundled keys != canonical assets');
  assert.deepStrictEqual([...libraryAssets].sort(), [...canonicalAssets].sort(),
    'library asset_ids != canonical assets');
});

test('bundled segments deep-equal canonical intervalsByAsset (timestamps and tags)', () => {
  for (const { name, flt } of loadCanonical()) {
    const byAsset = FF.intervalsByAsset(flt);
    const assets = Object.keys(byAsset);
    assert.equal(assets.length, 1, name + ': exactly one asset');
    assert.deepStrictEqual(bundled[assets[0]], byAsset[assets[0]],
      name + ' (' + assets[0] + '): bundled segments != canonical segments');
  }
});

test('library entries match derivation from canonical filters', () => {
  const byAsset = new Map();
  for (const { name, flt } of loadCanonical()) {
    const ids = Object.entries(flt.identifiers || {});
    assert.equal(ids.length, 1, name + ': exactly one identifier');
    byAsset.set(ids[0][1], { service: ids[0][0], flt: flt, name: name });
  }
  const registry = loadLibrary();
  for (const entry of registry.entries) {
    const canonical = byAsset.get(entry.asset_id);
    assert.ok(canonical, entry.asset_id + ' in library but not in canonical filters');
    const service = canonical.service;
    const flt = canonical.flt;
    const where = canonical.name + ' (' + entry.asset_id + ')';
    assert.equal(entry.service, service, where + ': service');
    assert.equal(entry.title, flt.title || '', where + ': title');
    assert.equal(entry.season ?? null, flt.season ?? null, where + ': season');
    assert.equal(entry.episode ?? null, flt.episode ?? null, where + ': episode');
    assert.equal(entry.year ?? null, flt.year ?? null, where + ': year');
    assert.equal(entry.cuts, flt.segments.length, where + ': cuts');
    assert.equal(entry.url ?? null, libraryUrl(service, entry.asset_id), where + ': url');
  }
});
