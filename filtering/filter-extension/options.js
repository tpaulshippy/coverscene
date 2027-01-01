// Options page: import/export filter files (product 1's input surface).
//
// Imports land in chrome.storage.local:
//   intervalsByAsset  {assetUUID: [{start,end}]}  -- the content.js contract
//   importedFilters   [normalized filter, ...]    -- the library below
// Importing a file whose identifiers carry a playback asset UUID makes
// it apply on that title immediately (content.js re-reads storage on
// change). Files without identifiers (e.g. CMN/VideoSkip title-keyed
// files) are kept in the library; use the asset-ID field to apply one
// manually.
(function () {
  'use strict';

  var FF = globalThis.BLOODCLONE_FILTERFILE;
  var CORE = globalThis.BLOODCLONE_CORE || null; // core.js, loaded before this script
  var CATEGORY_ORDER_FALLBACK = ['nudity', 'sexual_activity', 'kissing', 'immodesty', 'sex', 'violence', 'gore', 'substance_use', 'language', 'frightening_disturbing', 'medical_body_process', 'vulgar_gesture', 'other'];
  var CATEGORY_LABELS_FALLBACK = {
    nudity: 'Nudity', sexual_activity: 'Sexual activity', kissing: 'Kissing',
    immodesty: 'Immodesty', sex: 'Sex', violence: 'Violence', gore: 'Gore',
    substance_use: 'Substance use', language: 'Language',
    frightening_disturbing: 'Frightening / disturbing',
    medical_body_process: 'Medical / body process',
    vulgar_gesture: 'Vulgar gesture', other: 'Other'
  };
  var UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
  var statusEl = document.getElementById('status');
  var libraryEl = document.getElementById('library');

  function setStatus(msg, isError) {
    statusEl.textContent = msg || '';
    statusEl.className = isError ? 'error' : '';
  }

  function storageGet(keys) {
    return new Promise(function (resolve) {
      chrome.storage.local.get(keys, function (r) { resolve(r || {}); });
    });
  }

  function storageSet(obj) {
    return new Promise(function (resolve) { chrome.storage.local.set(obj, resolve); });
  }

  // Like storageSet, but rejects when the write reports an error.
  function storageSetChecked(obj) {
    return new Promise(function (resolve, reject) {
      try {
        chrome.storage.local.set(obj, function () {
          try {
            if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.lastError) {
              reject(new Error(chrome.runtime.lastError.message || 'storage error'));
              return;
            }
          } catch (e) { /* fall through to resolve */ }
          resolve();
        });
      } catch (e) { reject(e); }
    });
  }

  // ---- category prefs (all-titles defaults) -------------------------------
  // Storage shape: { disabled: [...global], byAsset: {assetId: [...]} }.
  // CORE helpers win when present, with local fallbacks.
  function categoryOrder() {
    if (CORE && Array.isArray(CORE.FILTER_CATEGORY_ORDER) && CORE.FILTER_CATEGORY_ORDER.length) {
      var out = [];
      CORE.FILTER_CATEGORY_ORDER.forEach(function (k) {
        if (typeof k === 'string' && k && out.indexOf(k) < 0) out.push(k);
      });
      if (out.length) return out;
    }
    return CATEGORY_ORDER_FALLBACK.slice();
  }

  function categoryLabel(key) {
    if (CORE && CORE.FILTER_CATEGORY_LABELS &&
        typeof CORE.FILTER_CATEGORY_LABELS[key] === 'string' && CORE.FILTER_CATEGORY_LABELS[key]) {
      return CORE.FILTER_CATEGORY_LABELS[key];
    }
    return CATEGORY_LABELS_FALLBACK[key] || String(key || '');
  }

  // Per-word language keys ('profanity:<word>') ride along in the same
  // disabled lists: category keys first in canonical order, then
  // profanity keys alphabetically (mirrors the core normalize contract).
  function normalizeProfanityWordLocal(word) {
    if (typeof word !== 'string') return '';
    return word.trim().toLowerCase().replace(/'$/, '');
  }

  function profanityDisabledKeyFor(word) {
    if (CORE && typeof CORE.profanityDisabledKey === 'function') {
      try {
        var coreKey = CORE.profanityDisabledKey(word);
        if (typeof coreKey === 'string' && coreKey) return coreKey;
      } catch (e) { /* fall through to the local key */ }
    }
    var normalized = normalizeProfanityWordLocal(word);
    if (!/^[a-z0-9][a-z0-9'-]*$/.test(normalized)) return null;
    return 'profanity:' + normalized;
  }

  function wordSeverityLevelFor(word) {
    if (CORE && typeof CORE.wordSeverityLevel === 'function') {
      try {
        var level = CORE.wordSeverityLevel(word);
        if (level === 1 || level === 2 || level === 3 || level === null) return level;
      } catch (e) { /* fall through to the raw lexicon lookup */ }
    }
    var normalized = normalizeProfanityWordLocal(word);
    var lexicon = (CORE && CORE.PROFANITY_WORDS && typeof CORE.PROFANITY_WORDS === 'object')
      ? CORE.PROFANITY_WORDS : null;
    if (lexicon && Object.prototype.hasOwnProperty.call(lexicon, normalized)) {
      var raw = lexicon[normalized];
      if (raw === 1 || raw === 2 || raw === 3) return raw;
    }
    return null;
  }

  function languageSeverityGroups() {
    if (CORE && Array.isArray(CORE.LANGUAGE_SEVERITY_GROUPS) && CORE.LANGUAGE_SEVERITY_GROUPS.length) {
      var out = [];
      CORE.LANGUAGE_SEVERITY_GROUPS.forEach(function (g) {
        if (!g || typeof g !== 'object') return;
        var level = (g.level === null || g.level === undefined) ? null : Number(g.level);
        if (level !== null && !isFinite(level)) level = null;
        out.push({
          level: level,
          label: (typeof g.label === 'string' && g.label) ? g.label :
            (level === 3 ? 'Strong' : level === 2 ? 'Moderate' : level === 1 ? 'Mild' : 'Other')
        });
      });
      if (out.length) return out;
    }
    return [
      { level: 3, label: 'Strong' },
      { level: 2, label: 'Moderate' },
      { level: 1, label: 'Mild' },
      { level: null, label: 'Other' }
    ];
  }

  // All lexicon words grouped by severity (present-only groups, words
  // alphabetical within a group). No counts: this page has no title.
  function languageWordGroups() {
    var lexicon = (CORE && CORE.PROFANITY_WORDS && typeof CORE.PROFANITY_WORDS === 'object' &&
                   !Array.isArray(CORE.PROFANITY_WORDS)) ? CORE.PROFANITY_WORDS : {};
    var words = Object.keys(lexicon).map(function (w) {
      return normalizeProfanityWordLocal(w);
    }).filter(function (w) {
      return /^[a-z0-9][a-z0-9'-]*$/.test(w);
    }).sort();
    var deduped = [];
    words.forEach(function (w) {
      if (deduped.indexOf(w) < 0) deduped.push(w);
    });
    var byLevel = {};
    var out = [];
    languageSeverityGroups().forEach(function (def) {
      var key = def.level === null ? 'other' : String(def.level);
      var group = { level: def.level, label: def.label, words: [] };
      byLevel[key] = group;
      out.push(group);
    });
    deduped.forEach(function (w) {
      var level = wordSeverityLevelFor(w);
      var key = level === null ? 'other' : String(level);
      if (!byLevel[key]) {
        byLevel[key] = { level: null, label: 'Other', words: [] };
        out.push(byLevel[key]);
      }
      if (byLevel[key].words.indexOf(w) < 0) byLevel[key].words.push(w);
    });
    return out.filter(function (g) { return g.words.length > 0; });
  }

  function normalizeDisabledCategoryList(list) {
    var source = list;
    if (CORE && typeof CORE.normalizeDisabledCategoryList === 'function') {
      try {
        var normalized = CORE.normalizeDisabledCategoryList(Array.isArray(list) ? list.slice() : list);
        if (Array.isArray(normalized)) source = normalized;
      } catch (e) { source = list; }
    }
    var order = categoryOrder();
    var out = [];
    var profanity = [];
    var merged = [];
    if (Array.isArray(source)) merged = merged.concat(source);
    if (Array.isArray(list)) merged = merged.concat(list);
    merged.forEach(function (k) {
      if (typeof k !== 'string') return;
      var trimmed = k.trim();
      var m = trimmed.match(/^profanity:(.+)$/i);
      if (m) {
        var word = normalizeProfanityWordLocal(m[1]);
        if (/^[a-z0-9][a-z0-9'-]*$/.test(word)) {
          var profanityKey = 'profanity:' + word;
          if (profanity.indexOf(profanityKey) < 0) profanity.push(profanityKey);
        }
        return;
      }
      var categoryKey = trimmed.toLowerCase();
      if (order.indexOf(categoryKey) >= 0 && out.indexOf(categoryKey) < 0) out.push(categoryKey);
    });
    out.sort(function (a, b) { return order.indexOf(a) - order.indexOf(b); });
    profanity.sort();
    return out.concat(profanity);
  }

  function normalizeCategoryPrefs(raw) {
    var prefs = { disabled: [], byAsset: {} };
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return prefs;
    prefs.disabled = normalizeDisabledCategoryList(raw.disabled);
    if (raw.byAsset && typeof raw.byAsset === 'object' && !Array.isArray(raw.byAsset)) {
      Object.keys(raw.byAsset).forEach(function (id) {
        // Skip malformed (non-array) entries rather than manufacturing
        // a filter-everything override from them (matches content.js).
        if (id && Array.isArray(raw.byAsset[id])) {
          prefs.byAsset[id] = normalizeDisabledCategoryList(raw.byAsset[id]);
        }
      });
    }
    return prefs;
  }

  function withCategoryToggled(list, key, enabled) {
    var canonicalKey = key;
    if (typeof key === 'string' && /^profanity:/i.test(key.trim())) {
      canonicalKey = profanityDisabledKeyFor(key.trim().slice('profanity:'.length)) || key;
    }
    if (CORE && typeof CORE.withCategoryToggled === 'function') {
      try {
        var toggled = CORE.withCategoryToggled(Array.isArray(list) ? list.slice() : list, key, !!enabled);
        if (Array.isArray(toggled)) {
          var reconciled = normalizeDisabledCategoryList(toggled);
          // Older core builds strip profanity keys; reconcile locally
          // (a no-op with a core that already honours the key).
          var reconciledIdx = reconciled.indexOf(canonicalKey);
          if (enabled) {
            if (reconciledIdx >= 0) reconciled.splice(reconciledIdx, 1);
          } else if (reconciledIdx < 0 &&
              (categoryOrder().indexOf(canonicalKey) >= 0 ||
               /^profanity:/.test(String(canonicalKey || '')))) {
            reconciled.push(canonicalKey);
          }
          return normalizeDisabledCategoryList(reconciled);
        }
      } catch (e) { /* fall through to the local toggle */ }
    }
    var out = normalizeDisabledCategoryList(list);
    var idx = out.indexOf(canonicalKey);
    if (enabled) {
      if (idx >= 0) out.splice(idx, 1);
    } else if (idx < 0 &&
        (categoryOrder().indexOf(canonicalKey) >= 0 ||
         /^profanity:/.test(String(canonicalKey || '')))) {
      out.push(canonicalKey);
    }
    return normalizeDisabledCategoryList(out);
  }

  function renderCategoryPrefs(prefs) {
    var container = document.getElementById('categoryPrefs');
    if (!container) return;
    var disabled = normalizeDisabledCategoryList(prefs && prefs.disabled);
    container.textContent = '';
    categoryOrder().forEach(function (key) {
      var label = categoryLabel(key);
      var row = document.createElement('label');
      row.className = 'cat-pref';
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.setAttribute('data-cat', key);
      cb.checked = disabled.indexOf(key) < 0;
      cb.setAttribute('aria-label', 'Filter ' + String(label).toLowerCase() + ' elements');
      cb.addEventListener('change', function () {
        onCategoryToggle(key, !!cb.checked, cb).catch(function (e) {
          setStatus('Couldn\u2019t save that setting: ' + (e && e.message ? e.message : e), true);
        });
      });
      row.appendChild(cb);
      var span = document.createElement('span');
      span.textContent = label;
      row.appendChild(span);
      container.appendChild(row);
    });
  }

  function renderLanguageWords(prefs) {
    var container = document.getElementById('languageWords');
    if (!container) return;
    var disabled = normalizeDisabledCategoryList(prefs && prefs.disabled);
    var masterOff = disabled.indexOf('language') >= 0;
    container.textContent = '';
    if (masterOff) container.classList.add('is-off');
    else container.classList.remove('is-off');
    languageWordGroups().forEach(function (group) {
      var levelKey = group.level === null ? 'other' : String(group.level);
      var wrap = document.createElement('div');
      wrap.className = 'language-group';
      wrap.setAttribute('data-lang-group', levelKey);
      var enabledCount = 0;
      group.words.forEach(function (w) {
        var wk = profanityDisabledKeyFor(w);
        if (!wk || disabled.indexOf(wk) < 0) enabledCount++;
      });
      var header = document.createElement('label');
      header.className = 'cat-pref language-group-pref';
      var groupCb = document.createElement('input');
      groupCb.type = 'checkbox';
      groupCb.setAttribute('data-lang-group', levelKey);
      groupCb.checked = group.words.length > 0 && enabledCount === group.words.length;
      groupCb.indeterminate = enabledCount > 0 && enabledCount < group.words.length;
      groupCb.disabled = masterOff;
      groupCb.setAttribute('aria-label',
        'Filter ' + String(group.label).toLowerCase() + ' language words');
      var groupWords = group.words.slice();
      groupCb.addEventListener('change', function () {
        onLanguageGroupToggle(levelKey, groupWords.slice(), !!groupCb.checked, groupCb)
          .catch(function (e) {
            setStatus('Couldn\u2019t save that setting: ' + (e && e.message ? e.message : e), true);
          });
      });
      header.appendChild(groupCb);
      var groupSpan = document.createElement('span');
      groupSpan.textContent = group.label;
      header.appendChild(groupSpan);
      var groupCount = document.createElement('span');
      groupCount.className = 'language-group-count';
      groupCount.textContent = group.words.length + (group.words.length === 1 ? ' word' : ' words');
      header.appendChild(groupCount);
      wrap.appendChild(header);
      group.words.forEach(function (w) {
        var wk2 = profanityDisabledKeyFor(w);
        var wordOff = wk2 ? disabled.indexOf(wk2) >= 0 : false;
        var row = document.createElement('label');
        row.className = 'cat-pref language-word-pref';
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.setAttribute('data-word', w);
        cb.checked = !wordOff;
        cb.disabled = masterOff;
        cb.setAttribute('aria-label', 'Filter the word ' + w);
        cb.addEventListener('change', function () {
          onLanguageWordToggle(w, !!cb.checked, cb).catch(function (e) {
            setStatus('Couldn\u2019t save that setting: ' + (e && e.message ? e.message : e), true);
          });
        });
        row.appendChild(cb);
        var span = document.createElement('span');
        span.textContent = w;
        row.appendChild(span);
        wrap.appendChild(row);
      });
      container.appendChild(wrap);
    });
  }

  // Serialize preference read-modify-writes: two rapid toggles must not
  // both read the same snapshot and lose one's change. Each toggle
  // enqueues its storage round-trip behind the previous toggle's.
  var categoryPrefsChain = Promise.resolve();
  function enqueueCategoryPrefsUpdate(task) {
    var run = categoryPrefsChain.then(task, task);
    categoryPrefsChain = run.then(function () {}, function () {});
    return run;
  }

  // Update existing checkboxes in place (no re-render) so keyboard
  // focus on the toggled box survives the save. Also syncs the language
  // word boxes, group tri-states, and the master-off dimming/disabled
  // state of the language words container.
  function syncCategoryPrefs(prefs) {
    var disabled = normalizeDisabledCategoryList(prefs && prefs.disabled);
    var container = document.getElementById('categoryPrefs');
    if (container) {
      var boxes = container.querySelectorAll('input[data-cat]');
      for (var i = 0; i < boxes.length; i++) {
        boxes[i].checked = disabled.indexOf(boxes[i].getAttribute('data-cat')) < 0;
      }
    }
    var langContainer = document.getElementById('languageWords');
    if (!langContainer) return;
    var masterOff = disabled.indexOf('language') >= 0;
    if (masterOff) langContainer.classList.add('is-off');
    else langContainer.classList.remove('is-off');
    var wordBoxes = langContainer.querySelectorAll('input[data-word]');
    for (var wi = 0; wi < wordBoxes.length; wi++) {
      var wkey = profanityDisabledKeyFor(wordBoxes[wi].getAttribute('data-word'));
      wordBoxes[wi].checked = wkey ? disabled.indexOf(wkey) < 0 : true;
      wordBoxes[wi].disabled = masterOff;
    }
    var wraps = langContainer.querySelectorAll('.language-group');
    for (var gi = 0; gi < wraps.length; gi++) {
      var groupCb = wraps[gi].querySelector('input[data-lang-group]');
      if (!groupCb) continue;
      var wrapWordBoxes = wraps[gi].querySelectorAll('input[data-word]');
      if (!wrapWordBoxes.length) continue;
      var enabledCount = 0;
      for (var gw = 0; gw < wrapWordBoxes.length; gw++) {
        if (wrapWordBoxes[gw].checked) enabledCount++;
      }
      groupCb.checked = enabledCount === wrapWordBoxes.length;
      groupCb.indeterminate = enabledCount > 0 && enabledCount < wrapWordBoxes.length;
      groupCb.disabled = masterOff;
    }
  }

  function onCategoryToggle(key, checked, cb) {
    return enqueueCategoryPrefsUpdate(async function () {
      try {
        var r = await storageGet(['categoryFilterPrefs']);
        var prefs = normalizeCategoryPrefs(r.categoryFilterPrefs);
        var newDisabled = withCategoryToggled(prefs.disabled, key, checked);
        var newPrefs = { disabled: newDisabled, byAsset: prefs.byAsset };
        await storageSetChecked({ categoryFilterPrefs: newPrefs });
        syncCategoryPrefs(newPrefs);
        setStatus('Saved. Applies to all titles without their own setting.');
      } catch (e) {
        if (cb) cb.checked = !checked; // revert to the pre-toggle state
        throw e;
      }
    });
  }

  function onLanguageWordToggle(word, checked, cb) {
    return enqueueCategoryPrefsUpdate(async function () {
      try {
        var r = await storageGet(['categoryFilterPrefs']);
        var prefs = normalizeCategoryPrefs(r.categoryFilterPrefs);
        var key = profanityDisabledKeyFor(word);
        var newDisabled = key ? withCategoryToggled(prefs.disabled, key, checked) : prefs.disabled;
        var newPrefs = { disabled: newDisabled, byAsset: prefs.byAsset };
        await storageSetChecked({ categoryFilterPrefs: newPrefs });
        syncCategoryPrefs(newPrefs);
        setStatus('Saved. Applies to all titles without their own setting.');
      } catch (e) {
        // Re-sync from storage so the word box and its group tri-state
        // return to the pre-toggle state (best-effort).
        try {
          var currentWordPrefs = await storageGet(['categoryFilterPrefs']);
          syncCategoryPrefs(normalizeCategoryPrefs(currentWordPrefs.categoryFilterPrefs));
        } catch (ignored) {
          if (cb) cb.checked = !checked;
        }
        throw e;
      }
    });
  }

  function onLanguageGroupToggle(levelKey, words, checked, cb) {
    return enqueueCategoryPrefsUpdate(async function () {
      try {
        var r = await storageGet(['categoryFilterPrefs']);
        var prefs = normalizeCategoryPrefs(r.categoryFilterPrefs);
        var newDisabled = prefs.disabled;
        (Array.isArray(words) ? words : []).forEach(function (w) {
          var key = profanityDisabledKeyFor(w);
          if (key) newDisabled = withCategoryToggled(newDisabled, key, checked);
        });
        var newPrefs = { disabled: newDisabled, byAsset: prefs.byAsset };
        await storageSetChecked({ categoryFilterPrefs: newPrefs });
        syncCategoryPrefs(newPrefs);
        setStatus('Saved. Applies to all titles without their own setting.');
      } catch (e) {
        // Re-sync from storage so group tri-state and word boxes return
        // to the pre-toggle state (best-effort).
        try {
          var currentGroupPrefs = await storageGet(['categoryFilterPrefs']);
          syncCategoryPrefs(normalizeCategoryPrefs(currentGroupPrefs.categoryFilterPrefs));
        } catch (ignored) {
          if (cb) cb.checked = !checked;
        }
        throw e;
      }
    });
  }

  function filterKey(flt) {
    return (flt.title || '') + '|' + JSON.stringify(flt.identifiers || {});
  }

  function download(name, text) {
    var url = URL.createObjectURL(new Blob([text], { type: 'text/plain' }));
    var a = document.createElement('a');
    a.href = url;
    a.download = name;
    a.click();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  function slugify(flt) {
    var base = (flt.title || 'filter').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
    if (flt.season != null && flt.episode != null) base += '-s' + flt.season + 'e' + flt.episode;
    return base || 'filter';
  }

  function renderLibrary(filters) {
    libraryEl.textContent = '';
    if (!filters.length) {
      var p = document.createElement('p');
      p.className = 'hint';
      p.textContent = 'None imported yet.';
      libraryEl.appendChild(p);
      return;
    }
    filters.forEach(function (flt, idx) {
      var box = document.createElement('div');
      box.className = 'filter';
      var h = document.createElement('h2');
      h.textContent = flt.title || '(untitled filter)';
      box.appendChild(h);
      var meta = document.createElement('div');
      meta.className = 'meta';
      var ids = Object.keys(flt.identifiers || {}).map(function (svc) {
        return svc + ': ' + flt.identifiers[svc];
      }).join(' · ');
      meta.textContent = flt.segments.length + ' segment(s)' + (ids ? ' — ' + ids : ' — no asset ID (won’t auto-apply)');
      box.appendChild(meta);
      [['json', '.json'], ['skp', '.skp'], ['mcf', '.mcf']].forEach(function (pair) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = 'Export ' + pair[0];
        btn.addEventListener('click', function () {
          download(slugify(flt) + pair[1], FF.serializeFilter(flt, pair[0]));
        });
        box.appendChild(btn);
      });
      var del = document.createElement('button');
      del.type = 'button';
      del.textContent = 'Remove';
      del.addEventListener('click', async function () {
        var r = await storageGet(['importedFilters', 'intervalsByAsset']);
        var list = (r.importedFilters || []).filter(function (_f, i) { return i !== idx; });
        var byAsset = r.intervalsByAsset || {};
        var removed = (r.importedFilters || [])[idx];
        if (removed) {
          Object.keys(FF.intervalsByAsset(removed)).forEach(function (id) { delete byAsset[id]; });
        }
        // Per-title category overrides (categoryFilterPrefs.byAsset)
        // deliberately survive removal: they are keyed by the title's
        // asset UUID, independent of the imported-filter library --
        // bundled intervals for the same title still apply, and a
        // later re-import picks the same settings back up. Only the
        // in-player "Reset this title" deletes an override.
        await storageSet({ importedFilters: list, intervalsByAsset: byAsset });
        renderLibrary(list);
        setStatus('Removed.');
      });
      box.appendChild(del);
      libraryEl.appendChild(box);
    });
  }

  async function importFile(file) {
    var text = await file.text();
    var flt = FF.parseFilterText(text, file.name);
    if (!flt.title) flt.title = file.name.replace(/\.[^.]+$/, '').replace(/_/g, ' ');
    var override = document.getElementById('assetOverride').value.trim();
    if (override) {
      var m = override.match(UUID_RE);
      if (!m) throw new Error('Asset ID field is not a UUID.');
      flt.identifiers = { manual: m[0].toLowerCase() };
    }
    var r = await storageGet(['importedFilters', 'intervalsByAsset']);
    var list = (r.importedFilters || []).filter(function (f) { return filterKey(f) !== filterKey(flt); });
    list.push(flt);
    var byAsset = Object.assign({}, r.intervalsByAsset);
    var applied = FF.intervalsByAsset(flt);
    Object.keys(applied).forEach(function (id) { byAsset[id] = applied[id]; });
    await storageSet({ importedFilters: list, intervalsByAsset: byAsset });
    renderLibrary(list);
    var appliedAssets = Object.keys(applied);
    setStatus(
      appliedAssets.length
        ? 'Imported “' + (flt.title || file.name) + '”: ' + flt.segments.length +
          ' segment(s) apply to asset ' + appliedAssets.join(', ') + '.'
        : 'Imported “' + (flt.title || file.name) + '” into the library. It has no asset ID, ' +
          'so it won’t auto-apply — re-import with the asset-ID field filled to apply it.');
  }

  document.getElementById('file').addEventListener('change', function (ev) {
    var file = ev.target.files && ev.target.files[0];
    if (!file) return;
    importFile(file).catch(function (e) {
      setStatus('Import failed: ' + (e && e.message ? e.message : e), true);
    });
    ev.target.value = '';
  });

  document.getElementById('clearAll').addEventListener('click', async function () {
    var r = await storageGet(['importedFilters']);
    var byAsset = {};
    (r.importedFilters || []).forEach(function (flt) {
      Object.assign(byAsset, FF.intervalsByAsset(flt));
    });
    // categoryFilterPrefs is independent of the filter library (see
    // Remove above): clearing imported filters leaves both the
    // all-titles defaults and per-title overrides untouched.
    await storageSet({ importedFilters: [], intervalsByAsset: {} });
    renderLibrary([]);
    setStatus('Removed all imported filters' + (Object.keys(byAsset).length ? ' (bundled intervals still apply).' : '.'));
  });

  storageGet(['importedFilters', 'categoryFilterPrefs']).then(function (r) {
    renderLibrary(r.importedFilters || []);
    var normalizedPrefs = normalizeCategoryPrefs(r.categoryFilterPrefs);
    renderCategoryPrefs(normalizedPrefs);
    renderLanguageWords(normalizedPrefs);
  }).catch(function (e) { setStatus('Storage unavailable: ' + e, true); });
})();
