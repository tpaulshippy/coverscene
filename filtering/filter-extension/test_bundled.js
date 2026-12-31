// Bundled-intervals guard: intervals.js must ship with the extension and
// stay in sync with the promotion registry (filtering/broadcast/library.json).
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

test('manifest loads intervals.js as a content script before content.js', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(EXT_DIR, 'manifest.json'), 'utf8'));
  const scripts = (manifest.content_scripts || []).flatMap(cs => cs.js || []);
  const at = name => scripts.indexOf(name);
  assert.ok(at('intervals.js') >= 0, 'manifest content_scripts must include intervals.js');
  assert.ok(at('core.js') >= 0 && at('core.js') < at('content.js'), 'core.js loads before content.js');
  assert.ok(at('intervals.js') < at('content.js'), 'intervals.js loads before content.js');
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
