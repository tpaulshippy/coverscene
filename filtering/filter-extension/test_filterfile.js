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
  const text = fs.readFileSync(path.join(EXAMPLES, 'oppenheimer-2023.json'), 'utf8');
  const flt = FF.parseFilterText(text, 'oppenheimer-2023.json');
  assert.strictEqual(flt.format, 'cleanstream-filter');
  assert.strictEqual(flt.title, 'Oppenheimer');
  assert.strictEqual(flt.segments.length, 3);
  const byAsset = FF.intervalsByAsset(flt);
  assert.deepStrictEqual(byAsset['602fd345-3ad6-33fd-a70d-a0e059b8d38a'][0], { start: 1392, end: 1492, action: 'blank', category: 'sex' });
});

test('every example parses identically in JSON, .skp and .mcf', () => {
  const jsons = fs.readdirSync(EXAMPLES).filter((f) => f.endsWith('.json'));
  assert.ok(jsons.length >= 1, 'examples missing; run filtering/filter-file/generate_bundled.py');
  for (const jf of jsons) {
    const base = jf.replace(/\.json$/, '');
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
  const flt = FF.parseFilterText(text, 'inline.json');
  assert.deepStrictEqual(flt.segments, []);
  assert.deepStrictEqual(FF.intervalsByAsset(flt)['11111111-2222-3333-4444-555555555555'], []);
});

test('rejects non-filter JSON', () => {
  assert.throws(() => FF.parseFilterText('{"hello":1}', 'x.json'));
});

test('exports SCANNER_TAGS in canonical order, ACTIONS, and full SCANNER_CATEGORY_MAP', () => {
  assert.deepStrictEqual(FF.SCANNER_TAGS, [
    'nudity', 'sexual_activity', 'kissing', 'immodesty', 'violence',
    'gore', 'substance_use', 'medical_body_process', 'vulgar_gesture',
    'frightening_disturbing',
  ]);
  assert.deepStrictEqual(FF.ACTIONS, ['skip', 'mute', 'blank', 'blur', 'fast']);
  assert.strictEqual(Object.keys(FF.SCANNER_CATEGORY_MAP).length, 17);
  assert.deepStrictEqual(FF.SCANNER_CATEGORY_MAP, {
    nudity: 'sex',
    sexual_activity: 'sex',
    kissing: 'sex',
    immodesty: 'sex',
    sex: 'sex',
    violence: 'violence',
    gore: 'violence',
    substance_use: 'substance',
    medical_body_process: 'other',
    vulgar_gesture: 'other',
    frightening_disturbing: 'intense',
    language: 'language',
    profanity: 'language',
    substance: 'substance',
    drugs: 'substance',
    intense: 'intense',
    other: 'other',
  });
});

test('normalizeFilter preserves string tags, drops junk/non-list tags, maps scanner categories', () => {
  const flt = FF.normalizeFilter({
    title: 'Example',
    segments: [
      { start: 1, end: 2, category: 'nudity', level: 2, action: 'blank', tags: ['nudity', 42, null, 'gore', {}, true] },
      { start: 3, end: 4, category: 'immodesty', level: 2, action: 'blank', tags: [42, null] },
      { start: 5, end: 6, category: 'sex', level: 2, action: 'blank', tags: 'nudity' },
    ],
  });
  assert.strictEqual(flt.segments[0].category, 'sex');
  assert.deepStrictEqual(flt.segments[0].tags, ['nudity', 'gore']);
  assert.strictEqual(flt.segments[1].category, 'sex');
  assert.deepStrictEqual(flt.segments[1].tags, []);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(flt.segments[2], 'tags'), false);
});

test('serializeFilter skp/mcf append tags suffix; no tags means no suffix', () => {
  const withNote = {
    title: 'Example',
    segments: [{ start: 61.5, end: 64, category: 'sex', level: 2, action: 'blank', note: 'a note', tags: ['nudity', 'gore'] }],
  };
  const skpWithNote = FF.serializeFilter(withNote, 'skp');
  assert.ok(skpWithNote.includes('sex video 2 (a note (tags: nudity,gore))'), skpWithNote);

  const noNote = {
    title: 'Example',
    segments: [{ start: 61.5, end: 64, category: 'sex', level: 2, action: 'blank', note: '', tags: ['nudity', 'gore'] }],
  };
  const skpNoNote = FF.serializeFilter(noNote, 'skp');
  assert.ok(skpNoNote.includes('sex video 2 (tags: nudity,gore)'), skpNoNote);
  assert.ok(!skpNoNote.includes('((tags:'), skpNoNote);

  const mcf = FF.serializeFilter(withNote, 'mcf');
  assert.ok(mcf.includes(' (tags: nudity,gore)'), mcf);

  const untagged = {
    title: 'Example',
    segments: [{ start: 61.5, end: 64, category: 'sex', level: 2, action: 'blank', note: 'a note' }],
  };
  assert.ok(!FF.serializeFilter(untagged, 'skp').includes('tags:'));
  assert.ok(!FF.serializeFilter(untagged, 'mcf').includes('tags:'));
});

test('serializeSkp/parseSkp round-trip every action (table-driven)', () => {
  const expectedLabel = {
    skip: 'sex 2', mute: 'sex audio 2', blank: 'sex video 2',
    blur: 'sex blur 2', fast: 'sex fast 2',
  };
  for (const action of FF.ACTIONS) {
    const flt = FF.normalizeFilter({
      title: 'Example',
      segments: [{ start: 61.5, end: 64, category: 'sex', level: 2, action, note: 'hit' }],
    });
    const text = FF.serializeSkp(flt);
    assert.ok(text.includes(expectedLabel[action] + ' (hit)'), `${action}: ${text}`);
    const back = FF.parseSkp(text, 'Example.skp');
    assert.deepStrictEqual(triples(back), triples(flt), action);
    assert.strictEqual(back.segments[0].action, action, action);
  }
  // The CMN word for substance must survive SKP too (categorize() alone
  // cannot map the bare word "substance").
  const sub = FF.normalizeFilter({
    title: 'Example',
    segments: [{ start: 1, end: 2, category: 'substance', level: 2, action: 'mute', note: '' }],
  });
  const subBack = FF.parseSkp(FF.serializeSkp(sub), 'Example.skp');
  assert.deepStrictEqual(triples(subBack), triples(sub));
  assert.strictEqual(subBack.segments[0].action, 'mute');
});

test('MCF round-trip preserves identifiers and every action', () => {
  const flt = FF.normalizeFilter({
    title: 'Example',
    identifiers: { disneyplus: '11111111-2222-3333-4444-555555555555' },
    segments: [
      { start: 1, end: 2, category: 'sex', level: 3, action: 'skip', note: '' },
      { start: 3, end: 4, category: 'language', level: 3, action: 'mute', note: 'profanity' },
      { start: 5, end: 6, category: 'sex', level: 2, action: 'blank', note: 'hit' },
      { start: 7, end: 8, category: 'substance', level: 2, action: 'blur', note: '' },
      { start: 9, end: 10, category: 'violence', level: 1, action: 'fast', note: '' },
    ],
  });
  const text = FF.serializeFilter(flt, 'mcf');
  assert.ok(text.includes('NOTE DISNEYPLUS 11111111-2222-3333-4444-555555555555'), text);
  const back = FF.parseMcf(text);
  assert.deepStrictEqual(back.identifiers, flt.identifiers);
  assert.deepStrictEqual(back.segments.map((s) => s.action), flt.segments.map((s) => s.action));
  assertTriplesClose(triples(back), triples(flt), 'mcf actions round-trip');
  assert.deepStrictEqual(Object.keys(FF.intervalsByAsset(back)), ['11111111-2222-3333-4444-555555555555']);
});

test('parseMcf: service NOTE identifiers, language audio mute, underscore scanner categories', () => {
  const text = [
    'WEBVTT MovieContentFilter 1.1.0', 'NOTE', 'TITLE Example', 'YEAR 2000', 'TYPE movie',
    'NOTE DISNEYPLUS efc8250c-aeed-4ab7-a492-07064c826bc1', '',
    '0:00:01.00 --> 0:00:02.00', 'language audio 3', '',
    '0:00:03.00 --> 0:00:04.00', 'substance_use=high', '',
    '0:00:05.00 --> 0:00:06.00', 'medical_body_process=high', '',
    '0:00:07.00 --> 0:00:08.00', 'vulgar_gesture=medium', '',
  ].join('\n');
  const flt = FF.parseMcf(text);
  assert.deepStrictEqual(flt.identifiers,
    { disneyplus: 'efc8250c-aeed-4ab7-a492-07064c826bc1' });
  assert.deepStrictEqual(flt.segments.map((s) => [s.category, s.level, s.action]), [
    ['language', 3, 'mute'],
    ['substance', 3, 'blank'],
    ['other', 3, 'blank'],
    ['other', 2, 'blank'],
  ]);
});

test('every example .mcf carries the JSON identifiers and actions', () => {
  const jsons = fs.readdirSync(EXAMPLES).filter((f) => f.endsWith('.json'));
  assert.ok(jsons.length >= 1, 'examples missing; run filtering/filter-file/generate_bundled.py');
  for (const jf of jsons) {
    const base = jf.replace(/\.json$/, '');
    const fromJson = FF.parseFilterText(fs.readFileSync(path.join(EXAMPLES, jf), 'utf8'), jf);
    const back = FF.parseFilterText(fs.readFileSync(path.join(EXAMPLES, `${base}.mcf`), 'utf8'), `${base}.mcf`);
    assert.deepStrictEqual(back.identifiers || {}, fromJson.identifiers || {}, `${base}.mcf identifiers`);
    assert.deepStrictEqual(back.segments.map((s) => s.action),
      fromJson.segments.map((s) => s.action), `${base}.mcf actions`);
  }
});

test('intervalsByAsset includes action only when valid, legacy shape otherwise', () => {
  const byAsset = FF.intervalsByAsset({
    identifiers: { peacock: 'asset-1' },
    segments: [
      { start: 1, end: 2, action: 'skip' },
      { start: 3, end: 4, action: 'mute', tags: ['nudity'] },
      { start: 5, end: 6, action: 'blank', tags: [] },
      { start: 7, end: 8 },
      { start: 9, end: 10, action: 'bogus' },
      { start: 11, end: 12, action: 42 },
      { start: 13, end: 14, action: null },
    ],
  });
  // Valid actions ride along (tags behavior unchanged alongside them);
  // missing/invalid actions keep the legacy {start, end} shape.
  assert.deepStrictEqual(byAsset['asset-1'], [
    { start: 1, end: 2, action: 'skip' },
    { start: 3, end: 4, action: 'mute', tags: ['nudity'] },
    { start: 5, end: 6, action: 'blank' },
    { start: 7, end: 8 },
    { start: 9, end: 10 },
    { start: 11, end: 12 },
    { start: 13, end: 14 },
  ]);
  for (const i of [3, 4, 5, 6]) {
    assert.strictEqual(
      Object.prototype.hasOwnProperty.call(byAsset['asset-1'][i], 'action'), false,
      `segment ${i} must omit action`);
  }
  // Every valid ACTIONS entry is carried through.
  for (const action of FF.ACTIONS) {
    const one = FF.intervalsByAsset({
      identifiers: { peacock: 'asset-1' },
      segments: [{ start: 1, end: 2, action }],
    });
    assert.deepStrictEqual(one['asset-1'], [{ start: 1, end: 2, action }], action);
  }
});

test('normalizeFilter preserves valid pad (rounded to ms) and intervalsByAsset carries it', () => {
  const flt = FF.normalizeFilter({
    title: 'Example',
    identifiers: { disneyplus: '11111111-2222-3333-4444-555555555555' },
    segments: [
      { start: 1, end: 2, category: 'language', level: 3, action: 'mute', pad: 0.35 },
      { start: 3, end: 4, category: 'sex', level: 2, action: 'blank', pad: 1.23456 },
      { start: 5, end: 6, category: 'sex', level: 2, action: 'blank' },
    ],
  });
  assert.strictEqual(flt.segments[0].pad, 0.35);
  assert.strictEqual(flt.segments[1].pad, 1.235);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(flt.segments[2], 'pad'), false);
  const byAsset = FF.intervalsByAsset(flt);
  assert.deepStrictEqual(byAsset['11111111-2222-3333-4444-555555555555'], [
    { start: 1, end: 2, action: 'mute', category: 'language', pad: 0.35 },
    { start: 3, end: 4, action: 'blank', category: 'sex', pad: 1.235 },
    { start: 5, end: 6, action: 'blank', category: 'sex' },
  ]);
});

test('pad 0 is preserved through normalize + intervalsByAsset', () => {
  const flt = FF.normalizeFilter({
    title: 'Example',
    identifiers: { disneyplus: '11111111-2222-3333-4444-555555555555' },
    segments: [{ start: 1, end: 2, category: 'language', level: 3, action: 'mute', pad: 0 }],
  });
  assert.strictEqual(flt.segments[0].pad, 0);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(flt.segments[0], 'pad'), true);
  const byAsset = FF.intervalsByAsset(flt);
  assert.deepStrictEqual(byAsset['11111111-2222-3333-4444-555555555555'], [
    { start: 1, end: 2, action: 'mute', category: 'language', pad: 0 },
  ]);
});

test('invalid pad (-1, 6, string, NaN) is dropped by normalize + intervalsByAsset', () => {
  for (const bad of [-1, 6, '1', NaN]) {
    const flt = FF.normalizeFilter({
      title: 'Example',
      identifiers: { disneyplus: '11111111-2222-3333-4444-555555555555' },
      segments: [{ start: 1, end: 2, category: 'language', level: 3, action: 'mute', pad: bad }],
    });
    assert.strictEqual(
      Object.prototype.hasOwnProperty.call(flt.segments[0], 'pad'), false,
      `pad ${String(bad)} must be dropped by normalizeFilter`);
    const byAsset = FF.intervalsByAsset(flt);
    assert.strictEqual(
      Object.prototype.hasOwnProperty.call(byAsset['11111111-2222-3333-4444-555555555555'][0], 'pad'), false,
      `pad ${String(bad)} must be dropped by intervalsByAsset`);
    // Also dropped when passed raw (unnormalized) to intervalsByAsset.
    const raw = FF.intervalsByAsset({
      identifiers: { disneyplus: '11111111-2222-3333-4444-555555555555' },
      segments: [{ start: 1, end: 2, action: 'mute', pad: bad }],
    });
    assert.strictEqual(
      Object.prototype.hasOwnProperty.call(raw['11111111-2222-3333-4444-555555555555'][0], 'pad'), false,
      `raw pad ${String(bad)} must be dropped by intervalsByAsset`);
  }
});

test('intervalsByAsset includes tags only when non-empty (copied)', () => {
  const srcTags = ['nudity'];
  const byAsset = FF.intervalsByAsset({
    identifiers: { peacock: 'asset-1' },
    segments: [
      { start: 1, end: 2, tags: srcTags },
      { start: 3, end: 4, tags: [] },
      { start: 5, end: 6 },
    ],
  });
  assert.deepStrictEqual(byAsset['asset-1'], [
    { start: 1, end: 2, tags: ['nudity'] },
    { start: 3, end: 4 },
    { start: 5, end: 6 },
  ]);
  assert.notStrictEqual(byAsset['asset-1'][0].tags, srcTags);
});

test('intervalsByAsset includes mapped category, omits bogus/missing category', () => {
  const byAsset = FF.intervalsByAsset({
    identifiers: { peacock: 'asset-1' },
    segments: [
      { start: 1, end: 2, category: 'nudity' },
      { start: 3, end: 4, category: 'sex' },
      { start: 5, end: 6, category: 'bogus' },
      { start: 7, end: 8 },
      { start: 9, end: 10, category: 'substance_use', action: 'mute', tags: ['substance_use'], pad: 0.5 },
    ],
  });
  assert.deepStrictEqual(byAsset['asset-1'], [
    { start: 1, end: 2, category: 'sex' },
    { start: 3, end: 4, category: 'sex' },
    { start: 5, end: 6 },
    { start: 7, end: 8 },
    { start: 9, end: 10, action: 'mute', category: 'substance', tags: ['substance_use'], pad: 0.5 },
  ]);
  // Field order is start,end,action,category,tags,pad.
  assert.deepStrictEqual(Object.keys(byAsset['asset-1'][4]),
    ['start', 'end', 'action', 'category', 'tags', 'pad']);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(byAsset['asset-1'][2], 'category'), false);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(byAsset['asset-1'][3], 'category'), false);
});

test('intervalsByAsset: prototype-polluting category names are omitted, never inherited', () => {
  const byAsset = FF.intervalsByAsset({
    identifiers: { peacock: 'asset-1' },
    segments: [
      { start: 1, end: 2, category: 'constructor' },
      { start: 3, end: 4, category: 'toString' },
      { start: 5, end: 6, category: '__proto__' },
      { start: 7, end: 8, category: 'hasOwnProperty' },
      { start: 9, end: 10, category: 42 },
    ],
  });
  assert.deepStrictEqual(byAsset['asset-1'], [
    { start: 1, end: 2 }, { start: 3, end: 4 }, { start: 5, end: 6 },
    { start: 7, end: 8 }, { start: 9, end: 10 },
  ]);
});

test('parseMcf/parseSkp reconstruct tags from the (tags: ...) note suffix', () => {
  const mcf = [
    'WEBVTT MovieContentFilter 1.1.0', 'NOTE', 'TITLE T', 'TYPE movie', '',
    '0:00:01.00 --> 0:00:02.00', 'profanity audio 1 (christ (tags: profanity:christ))', '',
    '0:00:03.00 --> 0:00:04.00', 'sex=high (tags: nudity)', '',
  ].join('\n');
  const m = FF.parseMcf(mcf);
  assert.deepStrictEqual(m.segments.map((s) => [s.note, s.tags]), [
    ['christ', ['profanity:christ']],
    ['', ['nudity']],
  ]);
  const skp = FF.parseSkp(
    '0:00:01.00 --> 0:00:02.00\nprofanity audio 1 (christ (tags: profanity:christ))\n\n{}',
    't.skp');
  assert.deepStrictEqual(skp.segments.map((s) => [s.note, s.tags]), [
    ['christ', ['profanity:christ']],
  ]);
  // Round-trip through both lossy formats preserves the tags list.
  const flt = {
    title: 'T',
    segments: [
      { start: 1, end: 2, category: 'language', level: 1, action: 'mute', note: 'christ', source: 'x', tags: ['profanity:christ'] },
      { start: 3, end: 4, category: 'sex', level: 2, action: 'blank', note: '', source: 'x', tags: ['nudity'] },
    ],
  };
  for (const fmt of ['mcf', 'skp']) {
    const back = FF.parseFilterText(FF.serializeFilter(flt, fmt), 'roundtrip.' + fmt);
    assert.deepStrictEqual(back.segments.map((s) => s.tags),
      [['profanity:christ'], ['nudity']], fmt);
  }
  // Ordinary note text ending in 'tags: x' (or a word containing it)
  // is not metadata: only the generated delimiter forms extract.
  const ordinary = FF.parseMcf([
    'WEBVTT MovieContentFilter 1.1.0', 'NOTE', 'TITLE T', 'TYPE movie', '',
    '0:00:01.00 --> 0:00:02.00', 'profanity audio 1 (contains tags: violence)', '',
    '0:00:03.00 --> 0:00:04.00', 'sex 2 (notags: x)', '',
  ].join('\n'));
  assert.deepStrictEqual(ordinary.segments.map((s) => [s.note, s.tags || []]), [
    ['contains tags: violence', []],
    ['notags: x', []],
  ]);
  // Whitespace-bearing tags round-trip whole; comma-bearing tags are
  // omitted at serialize time (they would break the delimiters).
  const odd = {
    title: 'T',
    segments: [
      { start: 1, end: 2, category: 'sex', level: 2, action: 'blank', note: '', source: 'x', tags: ['foo bar', 'a,b', 'nudity'] },
    ],
  };
  for (const fmt of ['mcf', 'skp']) {
    const back = FF.parseFilterText(FF.serializeFilter(odd, fmt), 'odd.' + fmt);
    assert.deepStrictEqual(back.segments.map((s) => s.tags), [['foo bar', 'nudity']], fmt);
  }
});
