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
      [['json', '.syft.json'], ['skp', '.skp'], ['mcf', '.mcf']].forEach(function (pair) {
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
    await storageSet({ importedFilters: [], intervalsByAsset: {} });
    renderLibrary([]);
    setStatus('Removed all imported filters' + (Object.keys(byAsset).length ? ' (bundled intervals still apply).' : '.'));
  });

  storageGet(['importedFilters']).then(function (r) {
    renderLibrary(r.importedFilters || []);
  }).catch(function (e) { setStatus('Storage unavailable: ' + e, true); });
})();
