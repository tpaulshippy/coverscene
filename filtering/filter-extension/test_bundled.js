// Bundled-intervals guard: intervals.js must ship with the extension and
// stay in sync with the canonical filters
// (filtering/filter-file/filters/*.json, via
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
  // A12: caption finder is a targeted DFS from the document (recursing
  // into each shadowRoot immediately, so the nested timed-text region
  // is reached before any breadth blowup), with a negative-search
  // backoff. The capped BFS queue it replaced exhausted its caps on
  // the huge player-ui shadow DOM and never reached the Hive boxes.
  assert.doesNotMatch(src, /scanQueue/);
  assert.match(src, /scanRoot\(document, 0\)/);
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
  // CoverScene caption profanity: language mute segments redact profane
  // words in DOM captions instead of hiding the whole caption line, and
  // creator mode can harvest captions to generate those mute segments.
  assert.match(src, /function redactDomCaptions/);
  assert.match(src, /currentRedactWords/);
  assert.match(src, /function harvestPoll/);
  assert.match(src, /cuesToLanguageSegments/);
  assert.match(src, /profanityTagWords|segRedactWords/);
  // A15: cached-element redact fast path (ccRedactEls) lets maintain
  // re-walk known caption boxes every pass, so a cue Hive re-renders
  // mid-line is redacted within a frame instead of leaking until the
  // next throttled full-finder search.
  assert.match(src, /ccRedactEls/);
  // A16: MutationObserver on the cached caption boxes (ccRedactObserver)
  // re-runs redaction in a microtask when Hive swaps in a brand-new cue
  // box, so it is redacted before paint instead of leaking until the
  // next throttled cold finder run; restore disconnects it.
  assert.match(src, /ccRedactObserver/);
  // A17: stable-root layer (ccRedactRoots) -- the finder records the
  // roots that yielded matches, the observer watches those roots, and
  // redaction re-queries them directly when Hive swaps the whole
  // wrapper subtree, instead of waiting on the throttled cold DFS.
  assert.match(src, /ccRedactRoots/);
  // A18: seeded bundled profanity intervals carry only profanity:<word>
  // tags (no category/level/note); creatorCloneSegment must reconstruct
  // language metadata from them instead of falling back to sex/2.
  assert.match(src, /cat = 'language'/);
  assert.match(src, /'caption-harvest'/);
  // A19: title-wide caption guard (ccGuardWords, union of profanity tags
  // over all intervals) decouples redaction from segment windows, so a
  // cue outliving its mute window never flashes plain at teardown;
  // creator mode forces it off so harvest reads plain text.
  assert.match(src, /ccGuardWords/);
  // A20: lexicon fallback in computeCcGuardWords -- a title whose mute
  // segments are untagged (predating profanity:<word> tags) arms the
  // guard with ALL CORE.PROFANITY_WORDS keys instead of no guard.
  const guardBlock = src.match(/function computeCcGuardWords[\s\S]*?\n  \}/);
  assert.ok(guardBlock && guardBlock[0].includes('PROFANITY_WORDS'),
    'computeCcGuardWords must include the lexicon fallback');
  // A21: skip actually seeks on chunked players -- out-of-chunk targets
  // go through creatorSeekPresentation (slider click, as creator Jump
  // does) via attemptSkipSeek with 1.5s maintain retries; skip mutes
  // while seeking and forces the legacy caption-hide branch in
  // maintain even under the title-wide guard.
  assert.match(src, /function attemptSkipSeek/);
  assert.match(src, /creatorSeekPresentation\(targetPres\)/);
  assert.match(src, /currentAction === 'skip' && currentSkipMatched/);
  assert.match(src, /ccForceHide/);
  const skipBlock = src.match(/else if \(action === 'skip'\) \{[\s\S]*?\n    \}\n  \}/);
  assert.ok(skipBlock && skipBlock[0].includes('savedMuted === null') && skipBlock[0].includes('attemptSkipSeek'),
    'skip branch must mute while seeking and attempt the seek');
  // A22: category filter-settings panel (Ctrl/Cmd+Shift+F) -- storage key,
  // panel builder, CORE category filtering in the playback recompute
  // path, and prefs changes reloading intervals.
  assert.match(src, /function buildFilterPanel/);
  assert.match(src, /categoryFilterPrefs/);
  const refreshBlock = src.match(/function refreshCategoryPlaybackState\(\) \{[\s\S]*?\n  \}/);
  assert.ok(refreshBlock &&
    /CORE\.filterSegmentsByCategory\(baseIntervals/.test(refreshBlock[0]) &&
    /computeCcGuardWords\(enabledBase\)/.test(refreshBlock[0]),
    'refreshCategoryPlaybackState must filter baseIntervals via CORE and guard on enabledBase');
  assert.match(src, /key === 'f'[\s\S]*?toggleFilterPanel\(\)/);
  assert.match(src, /changes\.categoryFilterPrefs/);
  assert.match(src, /enrichSegmentCategories/);
  assert.match(src, /refreshCategoryPlaybackState/);
  // Count wording is "elements" (a profanity segment is not a scene):
  // match the footer status assignment itself, not just the helper
  // ternary, so a footer regression to "scene(s)" fails here.
  assert.match(src, /filterEls\.status\.textContent = 'Filtering ' \+ active \+ ' of ' \+ total \+\s*\(total === 1 \? ' element' : ' elements'\)/);
  assert.doesNotMatch(src, /filterEls\.status\.textContent = 'Filtering ' \+ active \+ ' of ' \+ total \+\s*\(total === 1 \? ' scene'/);
  // A23: per-word language filtering -- the filter panel's severity word
  // subsection commits through the shared filterCommitDisabled helper
  // (word/group switches carry data-word/data-lang-group), and the
  // title-wide caption guard drops individually disabled words.
  assert.match(src, /summarizeLanguageWords/);
  // Scoped to the handler bodies: word/group toggles must commit
  // through filterCommitDisabled, not merely mention it elsewhere.
  const toggleWordBlock = src.match(/function filterToggleWord[\s\S]*?\n  \}/);
  assert.ok(toggleWordBlock && /filterCommitDisabled\(/.test(toggleWordBlock[0]),
    'filterToggleWord must commit through filterCommitDisabled');
  const toggleGroupBlock = src.match(/function filterToggleLanguageGroup[\s\S]*?\n  \}/);
  assert.ok(toggleGroupBlock && /filterCommitDisabled\(/.test(toggleGroupBlock[0]),
    'filterToggleLanguageGroup must commit through filterCommitDisabled');
  assert.match(src, /data-word/);
  assert.match(src, /data-lang-group/);
  assert.ok(refreshBlock && /'profanity:' \+ w/.test(refreshBlock[0]),
    'refreshCategoryPlaybackState must drop disabled profanity words from the caption guard');
  // A24: creator mode LIVE mute -- no preview toggle remains; tick
  // computes saved-interval desired ungated, then forces every
  // desired except 'mute' to null while creatorOpen (visual actions
  // suspended, mute always applies, unknown+creator never fail-black).
  // The caption guard no longer forces off on creatorOpen -- only
  // active harvesting (isHarvesting: creatorOpen && harvestOn).
  // Scoped to the tick desired-computation block (var unknown through
  // the creatorOpen gate): restoring an `if (!creatorOpen)` wrapper
  // around the matched/desired computation would keep a loose
  // gate-line match passing while mute never applied in creator
  // mode, so assert the computation is ungated and precedes the gate
  // within this block (finding 4).
  assert.doesNotMatch(src, /creatorPreviewEffects/);
  assert.doesNotMatch(src, /Preview effects/);
  const tickDesiredBlock = src.match(/(?:if \(!creatorOpen\) \{\s*)?var unknown[\s\S]*?if \(creatorOpen && desired !== 'mute'\) desired = null;/);
  assert.ok(tickDesiredBlock,
    'tick desired-computation block (var unknown through the creatorOpen gate) must exist');
  assert.ok(tickDesiredBlock[0].indexOf('matched = activeSegmentAt(contentT)') >= 0 &&
    tickDesiredBlock[0].indexOf('matched = activeSegmentAt(contentT)') <
      tickDesiredBlock[0].indexOf("if (creatorOpen && desired !== 'mute')"),
    'tick must compute matched via activeSegmentAt(contentT) ungated, before the creatorOpen gate');
  assert.match(tickDesiredBlock[0], /desired = \(!creatorOpen && intervals\.length > 0\) \? 'blank' : null;/);
  assert.doesNotMatch(tickDesiredBlock[0], /if \(!creatorOpen\) \{[\s\S]*?activeSegmentAt\(contentT\)|if \(!creatorOpen\)\s*matched = activeSegmentAt\(contentT\)/);
  assert.match(src, /var guardShouldBeOn = !!\(ccGuardWords && ccGuardWords\.length && videoEl && !videoEl\.ended && !isHarvesting\(\)\);/);
  assert.doesNotMatch(src, /var guardShouldBeOn = !!\(ccGuardWords && ccGuardWords\.length && !creatorOpen &&/);
  // A25: harvest exceptions gate on isHarvesting() (creatorOpen &&
  // harvestOn), never bare harvestOn, and closeCreatorPanel
  // finalizes the open cue then clears harvestOn so the caption
  // guard resumes once filtering does (finding 1).
  assert.match(src, /function isHarvesting\(\) \{ return !!\(creatorOpen && harvestOn\); \}/);
  assert.doesNotMatch(src, /var guardShouldBeOn = !!\(ccGuardWords && ccGuardWords\.length && videoEl && !videoEl\.ended && !harvestOn\);/);
  assert.match(src, /var useRedact = !!\(action === 'mute' && !isHarvesting\(\) &&/);
  const harvestPollBlock = src.match(/function harvestPoll\(contentT, seekedNow\) \{[\s\S]*?\n  \}/);
  assert.ok(harvestPollBlock && harvestPollBlock[0].includes('if (!isHarvesting()) return;'),
    'harvestPoll must gate on isHarvesting()');
  const closeCreatorBlock = src.match(/function closeCreatorPanel\(\) \{[\s\S]*?\n  \}/);
  assert.ok(closeCreatorBlock &&
    closeCreatorBlock[0].indexOf('harvestCloseOpen()') >= 0 &&
    closeCreatorBlock[0].indexOf('harvestCloseOpen()') < closeCreatorBlock[0].indexOf('harvestOn = false') &&
    closeCreatorBlock[0].includes('updateHarvestButton()'),
    'closeCreatorPanel must finalize the open cue, then clear harvestOn (and refresh the harvest button)');
  // A26: harvesting inside a saved mute segment leaves captions
  // readable/plain for harvestPoll -- apply does not hide text
  // tracks/DOM captions and maintain actively restores them (which
  // also covers harvest toggled on mid-segment) instead of
  // re-hiding -- while the mute branches still mute audio.
  // Non-harvest mute is unchanged (redact or hide as before) and
  // harvest toggled off mid-segment re-hides/redacts again via the
  // non-harvesting branches (finding 2).
  const applyBlock = src.match(/function applyActionEffects\(action, matched, desiredKey\) \{[\s\S]*?\n  \}/);
  assert.ok(applyBlock, 'applyActionEffects block must exist');
  assert.match(applyBlock[0], /var harvestingMute = !!\(action === 'mute' && isHarvesting\(\)\);/);
  assert.match(applyBlock[0], /if \(!harvestingMute\) \{ try \{ hideTextTracks\(\);/);
  const applyHarvestBranch = applyBlock[0].match(/else if \(harvestingMute\) \{([\s\S]*?)\n    \} else \{/);
  assert.ok(applyHarvestBranch &&
    applyHarvestBranch[1].includes('currentRedactWords = null') &&
    !applyHarvestBranch[1].includes('hideTextTracks') &&
    !applyHarvestBranch[1].includes('hideDomCaptions'),
    'applyActionEffects harvesting+mute branch must keep captions plain, not hide tracks/DOM');
  const maintainBlock = src.match(/function maintainActionEffects\(\) \{[\s\S]*?\n  \}/);
  assert.ok(maintainBlock, 'maintainActionEffects block must exist');
  assert.match(maintainBlock[0], /var harvestingMute = !!\(currentAction === 'mute' && isHarvesting\(\)\);/);
  assert.match(maintainBlock[0], /if \(harvestingMute\) \{ try \{ restoreTextTracks\(\);/);
  assert.match(maintainBlock[0], /if \(!ccForceHide && !harvestingMute && currentRedactWords/);
  const maintainHarvestBranch = maintainBlock[0].match(/else if \(harvestingMute\) \{([\s\S]*?)\n    \} else if \(currentAction\) \{/);
  assert.ok(maintainHarvestBranch &&
    maintainHarvestBranch[1].includes('restoreDomCaptions()') &&
    maintainHarvestBranch[1].includes('restoreRedactedCaptions()') &&
    !maintainHarvestBranch[1].includes('hideDomCaptions') &&
    !maintainHarvestBranch[1].includes('hideTextTracks'),
    'maintainActionEffects harvesting+mute must restore DOM/redacted captions, not re-hide them');
  // A27: desiredKey encodes creator-vs-playback state when desired
  // is non-null, so closing/opening the creator panel mid-mute
  // forces teardown+reapply (teardown clears the gray creator
  // overlay via hideOverlay+resetOverlayToBlackout) instead of
  // leaving the opaque gray overlay over resumed playback
  // (finding 3).
  const desiredKeyBlock = src.match(/var desiredKey[\s\S]*?if \(desiredKey !== currentActionKey\)/);
  assert.ok(desiredKeyBlock, 'desiredKey block must exist');
  assert.ok(/desired \+ '\|' \+ \(creatorOpen \? 'creator' : 'playback'\) \+ '\|' \+ \(matched \?/.test(desiredKeyBlock[0]),
    'desiredKey must include creator/playback state');
  assert.doesNotMatch(desiredKeyBlock[0], /var desiredKey = desired\s*\?\s*desired \+ '\|' \+ \(matched/);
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

// --- Canonical guards: filters/*.json are the single source of truth;
// intervals.js and broadcast/library.json are generated from them by
// ../filter-file/generate_bundled.py. These compare actual timestamps/fields,
// not just cut counts.
const FF = require('./filterfile.js');
const FILTERS_DIR = path.join(EXT_DIR, '..', 'filter-file', 'filters');

function loadCanonical() {
  const files = fs.readdirSync(FILTERS_DIR)
    .filter((f) => f.endsWith('.json')).sort();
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
