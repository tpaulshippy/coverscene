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
    if (Array.isArray(source)) {
      source.forEach(function (k) {
        if (typeof k === 'string' && order.indexOf(k) >= 0 && out.indexOf(k) < 0) out.push(k);
      });
    }
    out.sort(function (a, b) { return order.indexOf(a) - order.indexOf(b); });
    return out;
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
    if (CORE && typeof CORE.withCategoryToggled === 'function') {
      try {
        var toggled = CORE.withCategoryToggled(Array.isArray(list) ? list.slice() : list, key, !!enabled);
        if (Array.isArray(toggled)) return normalizeDisabledCategoryList(toggled);
      } catch (e) { /* fall through to the local toggle */ }
    }
    var out = normalizeDisabledCategoryList(list);
    var idx = out.indexOf(key);
    if (enabled) {
      if (idx >= 0) out.splice(idx, 1);
    } else if (idx < 0 && categoryOrder().indexOf(key) >= 0) {
      out.push(key);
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
  // focus on the toggled box survives the save.
  function syncCategoryPrefs(prefs) {
    var container = document.getElementById('categoryPrefs');
    if (!container) return;
    var disabled = normalizeDisabledCategoryList(prefs && prefs.disabled);
    var boxes = container.querySelectorAll('input[data-cat]');
    for (var i = 0; i < boxes.length; i++) {
      boxes[i].checked = disabled.indexOf(boxes[i].getAttribute('data-cat')) < 0;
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
    renderCategoryPrefs(normalizeCategoryPrefs(r.categoryFilterPrefs));
  }).catch(function (e) { setStatus('Storage unavailable: ' + e, true); });
})();
