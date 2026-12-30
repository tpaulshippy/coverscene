// Unit tests for filterfile.js against the shared contract fixtures in
// ../filter-file/examples/ (same examples the Python mirror is tested
// against). Run: node --test filtering/filter-extension/test_filterfile.js
'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const FF = require('./filterfile.js');
const EXAMPLES = path.join(__dirname, '..', 'filter-file', 'examples');

function triples(flt) {
  return flt.segments.map((s) => [Math.round(s.start * 100) / 100, Math.round(s.end * 100) / 100, s.category, s.level]);
}

// .skp/.mcf clocks are centisecond text; Python and JS round half-ms
// differently, so cross-syntax compares allow 1cs slack.
function assertTriplesClose(actual, expected, msg) {
  assert.strictEqual(actual.length, expected.length, msg);
  actual.forEach((a, i) => {
    assert.ok(Math.abs(a[0] - expected[i][0]) <= 0.011, `${msg} seg${i} start ${a[0]} vs ${expected[i][0]}`);
    assert.ok(Math.abs(a[1] - expected[i][1]) <= 0.011, `${msg} seg${i} end ${a[1]} vs ${expected[i][1]}`);
    assert.deepStrictEqual(a.slice(2), expected[i].slice(2), msg);
  });
}

test('canonical JSON example parses with identifiers + intervalsByAsset', () => {
  const text = fs.readFileSync(path.join(EXAMPLES, 'oppenheimer-2023.syft.json'), 'utf8');
  const flt = FF.parseFilterText(text, 'oppenheimer-2023.syft.json');
  assert.strictEqual(flt.format, 'cleanstream-filter');
  assert.strictEqual(flt.title, 'Oppenheimer');
  assert.strictEqual(flt.segments.length, 3);
  const byAsset = FF.intervalsByAsset(flt);
  assert.deepStrictEqual(byAsset['602fd345-3ad6-33fd-a70d-a0e059b8d38a'][0], { start: 1392, end: 1492 });
});

test('every example parses identically in JSON, .skp and .mcf', () => {
  const jsons = fs.readdirSync(EXAMPLES).filter((f) => f.endsWith('.syft.json'));
  assert.ok(jsons.length >= 1, 'examples missing; run filtering/filter-file/make_examples.py');
  for (const jf of jsons) {
    const base = jf.replace(/\.syft\.json$/, '');
    const fromJson = FF.parseFilterText(fs.readFileSync(path.join(EXAMPLES, jf), 'utf8'), jf);
    for (const ext of ['skp', 'mcf']) {
      const name = `${base}.${ext}`;
      const back = FF.parseFilterText(fs.readFileSync(path.join(EXAMPLES, name), 'utf8'), name);
      assertTriplesClose(triples(back), triples(fromJson), `${jf} vs ${name}`);
    }
  }
});

test('.skp serializer matches the VideoSkip shape CMN emits', () => {
  const flt = FF.normalizeFilter({
    title: 'Example',
    offsets: { peacock: 0 },
    segments: [{ start: 61.5, end: 64, category: 'sex', level: 2, action: 'blank', note: 'a note' }],
  });
  const text = FF.serializeSkp(flt);
  assert.match(text, /^0:01:01\.50 --> 0:01:04\.00\nsex video 2 \(a note\)\n\n\{"peacock":0\}\n$/);
  const back = FF.parseSkp(text, 'Example.skp');
  assert.deepStrictEqual(triples(back), triples(flt));
});

test('empty segment list stays empty (known asset, nothing confirmed)', () => {
  const text = JSON.stringify({
    format: 'cleanstream-filter',
    version: 1,
    title: 'Example Show',
    identifiers: { disneyplus: '11111111-2222-3333-4444-555555555555' },
    offsets: { disneyplus: 0 },
    anchors: [],
    segments: [],
  });
  const flt = FF.parseFilterText(text, 'inline.syft.json');
  assert.deepStrictEqual(flt.segments, []);
  assert.deepStrictEqual(FF.intervalsByAsset(flt)['11111111-2222-3333-4444-555555555555'], []);
});

test('rejects non-filter JSON', () => {
  assert.throws(() => FF.parseFilterText('{"hello":1}', 'x.json'));
});
