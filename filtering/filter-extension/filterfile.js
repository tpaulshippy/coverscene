// Syft filter-file parsers (pure JS mirror of filtering/filter-file/filterfile.py).
// No DOM, no chrome.* -- unit-tested with node:test (test_filterfile.js).
//
// Canonical format: Clean Movie Night native JSON ("cleanstream-filter"
// v1) as a superset -- same segments/offsets shapes CMN imports, plus
// Syft identifiers {service: playbackAssetUUID} and title/year/season/
// episode metadata. Also parses VideoSkip .skp and MovieContentFilter
// .mcf files. See ../filter-file/SPEC.md.
(function () {
  'use strict';

  var CATEGORIES = ['sex', 'violence', 'language', 'substance', 'intense', 'other'];
  var ACTIONS = ['skip', 'mute', 'blank', 'blur', 'fast'];
  var SCANNER_TAGS = [
    'nudity', 'sexual_activity', 'kissing', 'immodesty', 'violence',
    'gore', 'substance_use', 'medical_body_process', 'vulgar_gesture',
    'frightening_disturbing'
  ];
  var SCANNER_CATEGORY_MAP = {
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
    other: 'other'
  };
  var SKP_CATEGORY_WORD = {
    sex: 'sex', violence: 'violence', language: 'profanity',
    substance: 'substance', intense: 'intense', other: 'other'
  };
  var SKP_ACTION_WORD = { skip: '', mute: ' audio', blank: ' video', blur: ' blur', fast: ' fast' };
  var MCF_LEVEL_WORD = { 1: 'low', 2: 'medium', 3: 'high' };
  var MCF_LEVEL_FROM_WORD = { low: 1, medium: 2, high: 3 };
  // Service NOTE lines in .mcf headers carry identifiers (the serializer
  // emits "NOTE <SERVICE> <uuid>"); a NOTE line counts as an identifier
  // when its service is known or its value is a playback UUID.
  var MCF_IDENTIFIER_SERVICES = { peacock: true, disneyplus: true, hulu: true };
  var UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

  var ARROW_RE = /^\s*((?:\d+:)?\d{1,2}:\d{2}(?:[.,]\d+)?|\d+(?:[.,]\d+)?)\s*-+>\s*((?:\d+:)?\d{1,2}:\d{2}(?:[.,]\d+)?|\d+(?:[.,]\d+)?)/;

  function parseClock(str) {
    var parts = String(str).trim().replace(',', '.').split(':');
    var total = 0;
    for (var i = 0; i < parts.length; i++) total = total * 60 + parseFloat(parts[i]);
    return total;
  }

  function formatClock(seconds) {
    seconds = Math.max(0, +seconds || 0);
    var h = Math.floor(seconds / 3600);
    var m = Math.floor((seconds % 3600) / 60);
    var s = seconds - h * 3600 - m * 60;
    return h + ':' + String(m).padStart(2, '0') + ':' + s.toFixed(2).padStart(5, '0');
  }

  function categorize(label) {
    var l = String(label || '').toLowerCase();
    if (/sex|nud|kiss|sensual|nake/.test(l)) return 'sex';
    if (/vio|gor|blood|kill|murder|fight/.test(l)) return 'violence';
    if (/pro|cur|hat|swear|lang|slur|blasph/.test(l)) return 'language';
    if (/alc|dru|smo|booze/.test(l)) return 'substance';
    if (/fri|sca|int|horror|jump/.test(l)) return 'intense';
    if (/oth|bor/.test(l)) return 'other';
    return null;
  }

  // Category for a label whose first token is the category word: exact
  // scanner-map hit wins (underscore names like substance_use), then the
  // free-text categorize over the whole label / the token. Covers the
  // bare CMN word "substance", which categorize() alone cannot map.
  function categoryFromLabel(core) {
    var first = String(core || '').trim().split(/\s+/)[0] || '';
    return SCANNER_CATEGORY_MAP[first.toLowerCase()] || categorize(core) || categorize(first);
  }

  function actionFromLabel(label) {
    var l = String(label || '').toLowerCase();
    if (/\baud|sou|spe|wor|mut/.test(l)) return 'mute';
    if (/vid|ima|img|bla/.test(l)) return 'blank';
    if (/blu/.test(l)) return 'blur';
    if (/fas/.test(l)) return 'fast';
    return 'skip';
  }

  function clampLevel(level) {
    var n = parseInt(level, 10);
    if (!isFinite(n)) return 2;
    return Math.min(3, Math.max(1, n));
  }

  // String-only tags list from raw, or null when raw is not a list
  // (mirrors Python _valid_tags): a list keeps only its string entries
  // (preserved even if it empties); non-list drops the field entirely.
  function validTags(raw) {
    if (!Array.isArray(raw)) return null;
    return raw.filter(function (t) { return typeof t === 'string'; });
  }

  // Inverse of tagsSuffix for the lossy .skp/.mcf interchanges: pull a
  // trailing 'tags: a,b' suffix out of a parsed note back into a tags
  // list, so per-word language controls survive an export/import
  // round-trip through those formats. Only the GENERATED forms count:
  // a parenthesized '(tags: a,b)' at the end of the note (preceded by
  // start/whitespace), or a bare 'tags: a,b' as the whole note —
  // ordinary note text ending in 'tags: x' (or a word like 'notags: x')
  // is left untouched. Tokens keep internal whitespace (serializers
  // omit only delimiter-breaking tags; see tagsSuffix). Mirrors
  // _extract_tags_from_note in filterfile.py.
  function extractTagsFromNote(note) {
    var text = String(note || '');
    var m = /(?:^|\s)\(tags:\s*([^()]*?)\)\s*$/.exec(text) ||
      /^\s*tags:\s*([^()]*?)\s*$/.exec(text);
    if (!m) return { note: text, tags: [] };
    var tags = m[1].split(',').map(function (t) { return t.trim(); })
      .filter(function (t) { return t.length > 0; });
    if (!tags.length) return { note: text, tags: [] };
    return { note: text.slice(0, m.index).trim(), tags: tags };
  }

  // ' (tags: a,b)' for a non-empty string tags list, else '' (mirrors _tags_suffix).
  function tagsSuffix(tags) {
    // Tags containing ',' or parens cannot survive the suffix
    // delimiters, so they are omitted at serialize time; tags with
    // internal whitespace round-trip whole (extraction keeps them).
    var valid = (Array.isArray(tags) ? tags : []).filter(function (t) {
      return typeof t === 'string' && t && !/[(),]/.test(t);
    });
    return valid.length ? ' (tags: ' + valid.join(',') + ')' : '';
  }

  function normalizeFilter(obj, defaultAction) {
    if (!obj || !Array.isArray(obj.segments)) {
      throw new Error('Not a filter file (no "segments" array).');
    }
    var defAction = ACTIONS.indexOf(defaultAction) >= 0 ? defaultAction : 'blank';
    var segments = [];
    obj.segments.forEach(function (s) {
      if (!s || typeof s !== 'object') return;
      var start = +s.start, end = +s.end;
      if (!isFinite(start) || !isFinite(end) || end <= start || start < 0) return;
      var cat = s.category;
      if (SCANNER_CATEGORY_MAP[cat]) cat = SCANNER_CATEGORY_MAP[cat];
      else if (CATEGORIES.indexOf(cat) < 0) cat = categorize(cat) || 'other';
      var seg = {
        start: Math.round(start * 1000) / 1000,
        end: Math.round(end * 1000) / 1000,
        category: cat,
        level: clampLevel(s.level),
        action: ACTIONS.indexOf(s.action) >= 0 ? s.action : defAction,
        note: String(s.note || ''),
        source: String(s.source || 'syft')
      };
      var tags = validTags(s.tags);
      if (tags !== null) seg.tags = tags;
      if (typeof s.pad === 'number' && isFinite(s.pad) && s.pad >= 0 && s.pad <= 5) {
        seg.pad = Math.round(s.pad * 1000) / 1000;
      }
      segments.push(seg);
    });
    segments.sort(function (a, b) { return a.start - b.start; });
    var out = {
      format: 'cleanstream-filter',
      version: 1,
      title: String(obj.title || ''),
      segments: segments,
      offsets: obj.offsets && typeof obj.offsets === 'object' ? obj.offsets : {},
      anchors: Array.isArray(obj.anchors) ? obj.anchors : []
    };
    ['year', 'season', 'episode'].forEach(function (k) {
      if (obj[k] !== undefined && obj[k] !== null) out[k] = obj[k];
    });
    if (obj.identifiers && typeof obj.identifiers === 'object' && Object.keys(obj.identifiers).length) {
      out.identifiers = {};
      Object.keys(obj.identifiers).forEach(function (k) { out.identifiers[k] = String(obj.identifiers[k]); });
    }
    return out;
  }

  function intervalsByAsset(flt) {
    var out = {};
    Object.keys((flt && flt.identifiers) || {}).forEach(function (svc) {
      out[flt.identifiers[svc]] = (flt.segments || []).map(function (s) {
        var item = { start: s.start, end: s.end };
        if (ACTIONS.indexOf(s.action) >= 0) item.action = s.action;
        var cat = (typeof s.category === 'string' &&
            Object.prototype.hasOwnProperty.call(SCANNER_CATEGORY_MAP, s.category))
          ? SCANNER_CATEGORY_MAP[s.category]
          : (CATEGORIES.indexOf(s.category) >= 0 ? s.category : null);
        if (cat) item.category = cat;
        var tags = validTags(s.tags) || [];
        if (tags.length) item.tags = tags.slice();
        if (typeof s.pad === 'number' && isFinite(s.pad) && s.pad >= 0 && s.pad <= 5) {
          item.pad = Math.round(s.pad * 1000) / 1000;
        }
        return item;
      });
    });
    return out;
  }

  // ---- .skp (VideoSkip) ----------------------------------------------------
  function parseSkp(text, filename) {
    var raw = String(text).replace(/\r\n?/g, '\n');
    var noImg = raw.split('data:image/')[0];
    var braceIdx = noImg.indexOf('{');
    var body = braceIdx >= 0 ? noImg.slice(0, braceIdx) : noImg;
    var offsets = {};
    if (braceIdx >= 0) {
      var part = noImg.slice(braceIdx).trim();
      try { offsets = JSON.parse(part.slice(0, part.lastIndexOf('}') + 1)); } catch (e) { offsets = {}; }
    }
    var anchors = [];
    var firstLines = body.trim().split('\n');
    if (firstLines.length && /^\s*[\d:.]+\s*$/.test(firstLines[0]) && !ARROW_RE.test(firstLines[0])) {
      anchors.push({ t: parseClock(firstLines[0]), text: (firstLines[1] || '').trim(), kind: 'screenshot' });
    }
    var segments = [];
    var lines = body.split('\n');
    for (var i = 0; i < lines.length; i++) {
      var m = ARROW_RE.exec(lines[i]);
      if (!m) continue;
      var labelLines = [];
      var j = i + 1;
      while (j < lines.length && lines[j].trim() !== '' && !ARROW_RE.test(lines[j])) labelLines.push(lines[j++]);
      i = j - 1;
      var label = labelLines.join(' ').trim();
      if (!label || label.indexOf('//') >= 0) continue;
      var core = label.replace(/\(.*?\)/g, '').replace(/\[.*?\]/g, '');
      var cat = categoryFromLabel(core);
      if (!cat) continue;
      var lvl = /\d/.exec(core);
      var noteM = /\((.*)\)/.exec(label);
      var noteEx = extractTagsFromNote(noteM ? noteM[1].trim() : '');
      var skpSeg = {
        start: parseClock(m[1]), end: parseClock(m[2]),
        category: cat, level: lvl ? clampLevel(lvl[0]) : 2,
        action: actionFromLabel(core),
        note: noteEx.note,
        source: 'videoskip'
      };
      if (noteEx.tags.length) skpSeg.tags = noteEx.tags;
      segments.push(skpSeg);
    }
    var title = String(filename || '').replace(/\.skp$/i, '').replace(/ \[[^\]]*\]/, '').replace(/_/g, ' ').trim();
    return normalizeFilter({ title: title, segments: segments, offsets: offsets, anchors: anchors });
  }

  function serializeSkp(flt) {
    flt = normalizeFilter(flt);
    var out = '';
    (flt.anchors || []).forEach(function (a) {
      if (a.kind === 'screenshot' && !out) out += formatClock(a.t) + '\n' + (a.text || '') + '\n\n';
    });
    flt.segments.forEach(function (s) {
      if (s.source === 'auto-profanity') return;
      var note = String(s.note || '').replace(/[()]/g, '');
      // Lossy interchange: tags ride along in the note text (the
      // .json form is lossless; .skp has no tags field).
      var suffix = tagsSuffix(s.tags);
      if (suffix) {
        // With no base note, the outer "(...)" wrap below supplies the
        // parens, so use the bare "tags: a,b" text (no doubling).
        note = note ? note + suffix : suffix.trim().slice(1, -1);
      }
      out += formatClock(s.start) + ' --> ' + formatClock(s.end) + '\n' +
        (SKP_CATEGORY_WORD[s.category] || 'other') + (SKP_ACTION_WORD[s.action] || '') + ' ' + (s.level || 2) +
        (note ? ' (' + note + ')' : '') + '\n\n';
    });
    out += JSON.stringify(flt.offsets || {}) + '\n';
    return out;
  }

  // ---- .mcf (MovieContentFilter) -------------------------------------------
  function parseMcfPayload(payload, m) {
    var cat, level, note, action;
    var kv = /^([A-Za-z_]+)\s*=\s*([A-Za-z0-9]+)\s*(.*)$/.exec(payload);
    if (kv) {
      cat = SCANNER_CATEGORY_MAP[kv[1].toLowerCase()] || categorize(kv[1]) || 'other';
      level = MCF_LEVEL_FROM_WORD[kv[2].toLowerCase()] || 2;
      note = kv[3].trim();
      action = 'blank';
    } else {
      var core = payload.replace(/\(.*?\)/g, '');
      cat = categoryFromLabel(core);
      if (!cat) return null;
      var lvl = /\d/.exec(core);
      level = lvl ? clampLevel(lvl[0]) : 2;
      var noteM = /\((.*)\)/.exec(payload);
      note = noteM ? noteM[1].trim() : '';
      action = actionFromLabel(core);
    }
    var noteEx = extractTagsFromNote(note);
    var seg = {
      start: parseClock(m[1]), end: parseClock(m[2]),
      category: cat, level: level, action: action, note: noteEx.note, source: 'mcf'
    };
    if (noteEx.tags.length) seg.tags = noteEx.tags;
    return seg;
  }

  function parseMcf(text) {
    var lines = String(text).replace(/\r\n?/g, '\n').split('\n');
    var meta = {}, segments = [], identifiers = {}, inNote = false;
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i];
      if (/^\s*WEBVTT/i.test(line)) continue;
      if (line.trim() === 'NOTE') { inNote = true; continue; }
      var m = ARROW_RE.exec(line);
      if (m) {
        var body = [];
        i++;
        while (i < lines.length && lines[i].trim() !== '') body.push(lines[i++].trim());
        i--;
        var seg = parseMcfPayload(body.join(' '), m);
        if (seg) segments.push(seg);
        inNote = false;
        continue;
      }
      if (inNote && line.trim()) {
        var idm = /^NOTE\s+([A-Za-z][A-Za-z0-9_-]*)\s+(\S+)\s*$/i.exec(line.trim());
        if (idm && (MCF_IDENTIFIER_SERVICES[idm[1].toLowerCase()] || UUID_RE.test(idm[2]))) {
          identifiers[idm[1].toLowerCase()] = idm[2];
          continue;
        }
        var kv = /^([A-Za-z]+)\s+(.+)$/.exec(line.trim());
        if (kv) meta[kv[1].toUpperCase()] = kv[2].trim();
      }
    }
    var flt = { title: meta.TITLE || '', segments: segments };
    if (Object.keys(identifiers).length) flt.identifiers = identifiers;
    if (/^\d+$/.test(meta.YEAR || '')) flt.year = parseInt(meta.YEAR, 10);
    return normalizeFilter(flt);
  }

  function serializeMcf(flt) {
    flt = normalizeFilter(flt);
    var out = ['WEBVTT MovieContentFilter 1.1.0', 'NOTE'];
    if (flt.title) out.push('TITLE ' + flt.title);
    if (flt.year !== undefined) out.push('YEAR ' + flt.year);
    out.push(flt.episode !== undefined ? 'TYPE episode' : 'TYPE movie');
    Object.keys(flt.identifiers || {}).sort().forEach(function (svc) {
      out.push('NOTE ' + svc.toUpperCase() + ' ' + flt.identifiers[svc]);
    });
    out.push('');
    flt.segments.forEach(function (s) {
      out.push(formatClock(s.start) + ' --> ' + formatClock(s.end));
      var line;
      if (!s.action || s.action === 'blank') {
        line = (s.category || 'other') + '=' + (MCF_LEVEL_WORD[s.level] || 'medium');
        if (s.note) line += ' ' + String(s.note).replace(/[()]/g, '');
        // Lossy interchange, as in .skp: tags appended to the note text.
        line += tagsSuffix(s.tags);
      } else {
        // Non-blank actions ride the action-bearing cue form the parser
        // also accepts ("<category-word>[ action] <level> [(note)]",
        // e.g. "profanity audio 3"): the category=level form would force
        // every cue back to blank on import. Tags ride the note parens,
        // as in .skp.
        var noteText = String(s.note || '').replace(/[()]/g, '');
        var suffix = tagsSuffix(s.tags);
        if (suffix) noteText = noteText ? noteText + suffix : suffix.trim().slice(1, -1);
        var actWord = (SKP_ACTION_WORD[s.action] || '').trim();
        line = (SKP_CATEGORY_WORD[s.category] || s.category || 'other') +
          (actWord ? ' ' + actWord : '') + ' ' + (s.level || 2) +
          (noteText ? ' (' + noteText + ')' : '');
      }
      out.push(line, '');
    });
    return out.join('\n');
  }

  // ---- sniffing --------------------------------------------------------------
  function parseFilterText(text, filename) {
    var name = String(filename || '');
    var trimmed = String(text).trim();
    var head = trimmed.slice(0, 200);
    if (/^WEBVTT\s+MovieContentFilter/i.test(head) || /\.mcf$/i.test(name)) return parseMcf(text);
    if (/\.skp$/i.test(name) || ARROW_RE.test(trimmed.split('\n').slice(0, 4).join('\n'))) {
      return parseSkp(text, name);
    }
    return normalizeFilter(JSON.parse(trimmed));
  }

  function serializeFilter(flt, fmt) {
    if (fmt === 'skp') return serializeSkp(flt);
    if (fmt === 'mcf') return serializeMcf(flt);
    return JSON.stringify(normalizeFilter(flt), null, 2) + '\n';
  }

  globalThis.BLOODCLONE_FILTERFILE = {
    parseClock: parseClock,
    formatClock: formatClock,
    categorize: categorize,
    normalizeFilter: normalizeFilter,
    intervalsByAsset: intervalsByAsset,
    parseSkp: parseSkp,
    serializeSkp: serializeSkp,
    parseMcf: parseMcf,
    serializeMcf: serializeMcf,
    parseFilterText: parseFilterText,
    serializeFilter: serializeFilter,
    CATEGORIES: CATEGORIES,
    ACTIONS: ACTIONS,
    SCANNER_TAGS: SCANNER_TAGS,
    SCANNER_CATEGORY_MAP: SCANNER_CATEGORY_MAP
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = globalThis.BLOODCLONE_FILTERFILE;
})();
