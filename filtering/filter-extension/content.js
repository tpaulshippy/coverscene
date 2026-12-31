// BloodClone Overlay -- prototype content script (MV3, vanilla JS).
//
// Applies each segment's action (skip/mute/blank/blur/fast) to the
// streaming <video> (Peacock/Disney+/Hulu) during precomputed intervals
// (content-time seconds, see intervals.js). No network requests,
// no external dependencies. Everything is wrapped so this script never
// throws into the page.
//
// Ad-pod mapping lives in core.js (createContentMapper): player time =
// content time + cumulative ad duration. content.js feeds it observations
// (currentTime, wall clock, a DOM-heuristic ad flag, seek events) every
// animation frame and tests intervals against the returned content time.
// The ad-flag heuristic and the discontinuity compensation still need
// verification against a live Peacock player (see README limitations).
(function () {
  'use strict';

  var PAD = 1.0; // seconds of padding applied on both sides of each interval
  var FAST_PLAYBACK_RATE = 8; // playbackRate used by 'fast' segments
  var TEST_PARAM = 'bloodclone-test';

  var assetId = null;
  var baseIntervals = []; // bundled or storage-override intervals for assetId
  var hasFilterList = false; // a list exists for assetId (bundled and/or storage), even if empty
  var intervals = [];     // baseIntervals + optional one-off test interval
  var testInterval = null;
  var testCreated = false; // guard: create the test interval only once per page load

  var videoEl = null;
  var overlay = null;
  // Playback action state (see teardownActionEffects): the normalized
  // action currently applied to videoEl plus the desired-action key
  // (action|start|end) it belongs to, and the prior values we changed so
  // teardown can restore exactly those. null triplet = nothing applied.
  var currentAction = null;
  var currentActionKey = null;
  var savedMuted = null; // null = we did not change muted; boolean = value to restore
  var savedFilter = null; // null = we did not change style.filter; string = prior value
  var savedRate = null; // null = we did not change playbackRate; number = prior value
  var skipAttemptKey = null; // desired key a skip seek was already attempted for
  var overlayLabelEl = null; // action chip inside the overlay (creator indicator mode)
  var indicatorKey = null; // last creator-indicator key shown (action|start|end, or blank|unknown)
  var creatorHighlightIdx = -1; // editor row highlighted by the indicator (-1 = none); cache so ticks only touch DOM on change
  var lastHref = location.href;
  var pollTimer = null;
  var observer = null;
  var rafStarted = false;

  // Pure logic (core.js, loaded before this script). Fallbacks keep the
  // prototype working if core.js is ever dropped from the manifest.
  var CORE = globalThis.BLOODCLONE_CORE || null;
  var mapper = CORE ? CORE.createContentMapper() : null;
  var cachedAd = false;       // last DOM-probe ad verdict, refreshed on a timer
  var pendingSeek = false;    // a 'seeked' event fired since the last tick
  var sliderEl = null;        // cached Timeline slider element (Disney+)
  var creatorPresentationDuration = NaN; // Timeline aria-valuemax (full presentation seconds) once seen; NaN = never seen. NOT videoEl.duration: on chunked players (Disney+) that is only the ~44s chunk length, while segment times are presentation/content time.
  var lastContentT = null;    // last mapped content time (seed drift check)
  var lastSliderVal = null;   // last seen aria-valuenow (freshness gate)
  var sliderStalePolls = 0;   // consecutive polls with unchanged valuenow
  var lastPollPlayerT = null; // playerT at previous poll (seed compensation)
  var lastPollWallT = null;   // performance.now() at previous poll
  var remainEl = null;        // cached remaining-time readout element
  var lastRemainText = null;  // last seen remaining-time text
  var savedTrackModes = null; // [{track, mode}] while we hide text tracks
  var ccHiddenEls = []; // [{el, priorDisplay}] DOM-caption elements we set display:none on
  var ccLastSearchMs = 0; // performance.now() of the last DOM-caption finder run (maintain throttle)
  var ccLastSearchFound = false; // last finder run matched any caption el (negative-search backoff)

  // Creator mode (manual scan + mark panel, see creator section below).
  // creatorOpen also suspends filtering in tick() so the scene being
  // marked stays visible.
  var FF = globalThis.BLOODCLONE_FILTERFILE || null; // filterfile.js, loaded before this script
  var creatorOpen = false;
  var creatorPanel = null;
  var creatorEls = {};        // named panel elements, filled by buildCreatorPanel()
  var creatorSegments = [];   // editor model, kept in sync from the row DOM
  var creatorBaseFilter = null; // matching importedFilters entry at load time (metadata for save/export)
  var pendingStart = null;    // mapped content time of a pending start mark
  var creatorLastDeleted = null; // {index, segment} single-level undo
  var creatorLoadedForAsset = {}; // sentinel: nothing loaded yet (never === an assetId/null)
  var creatorLoadSeq = 0;     // guards stale async editor loads across SPA navigations
  var creatorTitleDirty = false; // user typed in the title field before the lazy load landed
  var creatorStatusKind = ''; // '', 'error', 'warning', or 'ok' (validation clears only its own)
  var creatorLastReadoutMs = 0;
  var creatorWired = false;   // keyboard listener installed once

  function log() {
    try {
      var args = ['[bloodclone]'];
      for (var i = 0; i < arguments.length; i++) args.push(arguments[i]);
      console.debug.apply(console, args);
    } catch (e) { /* never throw into the page */ }
  }

  // ---- asset id ----------------------------------------------------------
  // Playback URL shapes (first UUID-like segment wins on all of them):
  //   Peacock:  /watch/playback/vod/_/<uuid>, /watch/asset/movies/<slug>/<uuid>,
  //             /watch/asset/tv/<slug>/<uuid>
  //   Disney+:  /play/<uuid>, /video/<uuid> (playback; episode-level UUID),
  //             /browse/entity-<uuid> (details)
  //   Hulu:     /watch/<uuid> (playback; per-episode), /series/<slug>-<uuid>,
  //             /movie/<slug>-<uuid> (details)
  // NOTE: key intervals by the UUID seen DURING playback (the console log
  // prints it). Details-page UUIDs are not interchangeable: a Disney+
  // /browse/entity- id can differ from the /play/ deeplink id, and a Hulu
  // /series/ id is show-level, not an episode. See README.
  function parseAssetId(pathname) {
    if (CORE) return CORE.parseAssetId(pathname);
    var m = String(pathname || '').match(
      /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i
    );
    return m ? m[0].toLowerCase() : null;
  }

  function lookupAsset(map, id) {
    if (!map || !id) return undefined;
    if (Array.isArray(map[id])) return map[id];
    var keys = Object.keys(map);
    for (var i = 0; i < keys.length; i++) {
      if (keys[i].toLowerCase() === id.toLowerCase() && Array.isArray(map[keys[i]])) {
        return map[keys[i]];
      }
    }
    return undefined;
  }

  function sane(list) {
    if (CORE) return CORE.saneIntervals(list);
    if (!Array.isArray(list)) return [];
    return list.filter(function (iv) {
      return iv && typeof iv.start === 'number' && typeof iv.end === 'number' && iv.end >= iv.start;
    });
  }

  function recomputeIntervals() {
    intervals = testInterval ? baseIntervals.concat([testInterval]) : baseIntervals.slice();
  }

  // ---- intervals: bundled, with storage override -------------------------
  // Storage (chrome.storage.local `intervalsByAsset`, same shape) wins per
  // asset when it holds an array for the current asset — including an empty
  // one, so the creator panel can save "no cuts" for a title.
  // Publish the merged-list status to the shared DOM (dataset on <html>)
  // so the host control server (main-world CDP) can read it in /state and
  // the player page can badge Filtered / Checked-no-cuts / Unfiltered.
  // Count/status reflect baseIntervals (pre-test-interval), not the test
  // interval added by recomputeIntervals().
  function publishFilterStatus() {
    try {
      var count = baseIntervals.length;
      var status = count > 0 ? 'filtered' : (hasFilterList ? 'checked' : 'unfiltered');
      document.documentElement.dataset.bloodcloneFilter = JSON.stringify({
        asset: assetId,
        status: status,
        count: count
      });
    } catch (e) { /* never throw into the page */ }
  }

  function loadIntervals(done) {
    var bundledRaw = lookupAsset(globalThis.BLOODCLONE_INTERVALS, assetId);
    var bundledHit = bundledRaw !== undefined;
    var bundled = sane(bundledRaw);
    function apply(storageList) {
      var storedHit = storageList !== undefined;
      var hasList = bundledHit || storedHit;
      var stored = sane(storageList);
      baseIntervals = storedHit ? stored : bundled;
      hasFilterList = hasList;
      recomputeIntervals();
      log('intervals loaded', {
        assetId: assetId,
        count: baseIntervals.length,
        intervals: baseIntervals,
        source: storedHit ? 'storage' : 'bundled'
      });
      publishFilterStatus();
      if (done) done();
    }
    try {
      if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.local) {
        chrome.storage.local.get('intervalsByAsset', function (result) {
          if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.lastError) {
            apply(undefined);
            return;
          }
          apply(result ? lookupAsset(result.intervalsByAsset, assetId) : undefined);
        });
      } else {
        apply(undefined);
      }
    } catch (e) {
      apply(undefined);
    }
  }

  // Segment matching for playback actions lives in activeSegmentAt()
  // (overlay/effects section below): CORE.activeSegmentAt when present,
  // else a local first-match loop over intervals, PAD-inflated.

  // ---- ad-signal probe (heuristic, needs live verification) --------------
  // Snapshot = player-container text + nearby class attributes + known
  // ad-bar selectors. Players render ad chrome ("Ad 1 of 2", resume
  // countdown; Disney+/Hulu: "Ad" badge + countdown) in the player UI;
  // core.detectAd classifies it. Polled on a timer, not per frame.
  // Selector hits (live-calibrated on Hulu, inferred on Disney+ -- that
  // player partly renders in shadow DOM, so document.querySelector can
  // miss it there) must be visibly rendered to count. Deliberately NOT
  // matched: always-present upcoming-break markers such as Hulu's
  // `[data-testid="adBreak"]` / `.TimelineAdBreaks`.
  var AD_SELECTORS = [
    '.AdUnitView__adBarContainer',
    '.AdPlayer:not(.AdPlayer--hidden)',
    '[data-automationid="ad-overlay"]',
    '[data-testid="ad-badge"]',
    '[data-testid="ad-countdown"]',
    '.Timeline__playhead--ad' // modifier class present only while an ad plays
  ];

  function probeAdSignal() {
    if (!CORE || !videoEl) return;
    try {
      var container = videoEl.parentElement;
      for (var i = 0; i < 2 && container && container.parentElement; i++) {
        container = container.parentElement;
      }
      var text = container ? String(container.textContent || '').slice(0, 2000) : '';
      var classNames = '';
      var node = videoEl;
      for (var j = 0; j < 4 && node; j++) {
        if (typeof node.className === 'string') classNames += ' ' + node.className;
        node = node.parentElement;
      }
      var adSelectorHit = false;
      var scope = container || document;
      for (var k = 0; k < AD_SELECTORS.length && !adSelectorHit; k++) {
        var hits = scope.querySelectorAll ? scope.querySelectorAll(AD_SELECTORS[k]) : [];
        for (var h = 0; h < hits.length; h++) {
          if (hits[h].getClientRects && hits[h].getClientRects().length > 0) {
            adSelectorHit = true;
            break;
          }
        }
      }
      var verdict = CORE.detectAd({ text: text, classNames: classNames, adSelectorHit: adSelectorHit });
      if (verdict.isAd !== cachedAd) {
        log('ad signal ->', verdict.isAd, verdict.reason || '');
      }
      cachedAd = verdict.isAd;
    } catch (e) { /* probe is best-effort */ }
  }

  // ---- absolute-position seeding (Disney+ chunked playback) ----------------
  // Disney+ resets video.currentTime per ~44s chunk, so accumulated
  // mapper offsets alone lose absolute alignment across seeks and
  // mid-episode resumes. Absolute references, in priority order:
  // (1) the remaining-time readout (recomputed accurately when
  // controls mount/seek/chunk-load, frozen at the content position
  // during ad pods; accurate to ~1s); (2) the Timeline slider
  // aria-valuenow (segment-floor, stepwise). Seed the mapper from
  // whichever is fresh; intervals are interpreted in presentation
  // (slider) coordinates under this seeding.
  function findSlider() {
    try {
      var roots = [document];
      var fallback = null;
      for (var i = 0; i < roots.length; i++) {
        var cands = roots[i].querySelectorAll ? roots[i].querySelectorAll('[role="slider"]') : [];
        for (var k = 0; k < cands.length; k++) {
          var el = cands[k];
          var r = el.getBoundingClientRect();
          if (r.width < 100) continue; // skip volume thumbs / hidden clones
          if (el.getAttribute('data-qa') === 'progress-bar.seekableRange') return el;
          if (!fallback) fallback = el;
        }
        var all = roots[i].querySelectorAll ? roots[i].querySelectorAll('*') : [];
        for (var j = 0; j < all.length; j++) if (all[j].shadowRoot) roots.push(all[j].shadowRoot);
      }
      return fallback;
    } catch (e) { /* ignore */ }
    return null;
  }
  function findRemaining() {
    try {
      var roots = [document];
      for (var i = 0; i < roots.length; i++) {
        var all = roots[i].querySelectorAll ? roots[i].querySelectorAll('*') : [];
        for (var j = 0; j < all.length; j++) {
          var el = all[j];
          if (el.shadowRoot) roots.push(el.shadowRoot);
          if (el.children.length === 0 && typeof el.className === 'string'
              && el.className.includes('time-remaining-indicator')) return el;
        }
      }
    } catch (e) { /* ignore */ }
    return null;
  }
  function pollSlider() {
    if (!videoEl || !mapper || !mapper.seed) return;
    var prevPollPlayerT = lastPollPlayerT;
    var prevPollWallT = lastPollWallT;
    lastPollPlayerT = videoEl.currentTime;
    lastPollWallT = performance.now();
    try {
      if (!sliderEl || !sliderEl.isConnected) sliderEl = findSlider();
      if (!sliderEl) return;
      // Primary reference: remaining-time readout (see header).
      if (!remainEl || !remainEl.isConnected) remainEl = findRemaining();
      var sliderMax = parseFloat(sliderEl.getAttribute('aria-valuemax'));
      // Full presentation duration (even on chunked players whose
      // video.duration is chunk-local). Creator validation bounds segment
      // times against this; stored before any early return below.
      if (isFinite(sliderMax) && sliderMax > 0) creatorPresentationDuration = sliderMax;
      if (remainEl && isFinite(sliderMax)) {
        var rtxt = (remainEl.textContent || '').trim();
        var rm = rtxt.match(/^(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
        if (rm && rtxt !== lastRemainText) {
          lastRemainText = rtxt;
          var remSecs = rm[3] ? (+rm[1]) * 3600 + (+rm[2]) * 60 + (+rm[3]) : (+rm[1]) * 60 + (+rm[2]);
          var pos = sliderMax - remSecs + 0.5; // readout truncates; midpoint bias
          if (lastContentT === null || Math.abs(pos - lastContentT) > 2) {
            mapper.seed(pos, videoEl.currentTime);
            lastContentT = pos;
            log('mapper seeded from remaining text', { presentation: pos, playerT: videoEl.currentTime });
            return;
          }
        }
      }
      var now = parseFloat(sliderEl.getAttribute('aria-valuenow'));
      if (!isFinite(now)) return;
      // aria-valuenow updates only at chunk loads (stepwise, sometimes
      // backward to the new chunk's start). Seed ONLY on a fresh
      // change: at that moment valuenow ~= chunk-start presentation
      // and playerT ~= small, so offset alignment error is ~1-2s.
      // Seeding from a stale frozen value pins content time behind
      // true presentation (observed ~13s blackout lag).
      if (now === lastSliderVal) {
        // Frozen valuenow: drop the cached element and refind next
        // poll, but KEEP lastSliderVal -- otherwise the same frozen
        // value looks fresh again after refind and reseeds content
        // time backward every ~2s, pinning it below true position.
        if (++sliderStalePolls >= 4) { sliderEl = null; sliderStalePolls = 0; }
        return;
      }
      var prevVal = lastSliderVal;
      sliderStalePolls = 0;
      lastSliderVal = now;
      // Seed on: first sight; forward drift >5s (content lagging,
      // e.g. after a swap drop); or a seek-like valuenow drop >=8s
      // (user skip / chunk jump). Segment-floor backward steps
      // (<8s) and stale values never seed backward.
      var seekBackward = prevVal !== null && (prevVal - now) >= 8;
      if (lastContentT === null || (now - lastContentT) > 5 || seekBackward) {
        // Compensate segment-floor lag: valuenow is the segment-start
        // presentation, and the segment began sometime since the
        // previous poll -- add back playerT elapsed since then
        // (capped, only when polls were consecutive) so seeded
        // content time tracks true position within ~1s instead of
        // lagging by up to a segment (~6s, the intermittent-leak bug).
        var compensate = 0;
        if (prevPollPlayerT !== null && prevPollWallT !== null
            && (performance.now() - prevPollWallT) <= 1500) {
          compensate = Math.min(2, Math.max(0, videoEl.currentTime - prevPollPlayerT));
        }
        var seedT = now + compensate;
        mapper.seed(seedT, videoEl.currentTime);
        lastContentT = seedT;
        log('mapper seeded from slider', { presentation: now, seedT: seedT, playerT: videoEl.currentTime });
      }
    } catch (e) { /* ignore */ }
  }

  // ---- text tracks ---------------------------------------------------------
  // Subtitles/captions render over the video; never leave them visible
  // inside a filtered segment. Hide all text tracks while active,
  // restore after. Players with DOM-rendered captions (Disney+ shadow
  // DOM; video.textTracks empty there) are handled just below.
  function hideTextTracks() {
    if (savedTrackModes || !videoEl || !videoEl.textTracks) return;
    try {
      savedTrackModes = [];
      for (var i = 0; i < videoEl.textTracks.length; i++) {
        var track = videoEl.textTracks[i];
        savedTrackModes.push({ track: track, mode: track.mode });
        if (track.mode !== 'disabled') track.mode = 'hidden';
      }
    } catch (e) { savedTrackModes = null; }
  }

  function restoreTextTracks() {
    if (!savedTrackModes) return;
    savedTrackModes.forEach(function (saved) {
      try { saved.track.mode = saved.mode; } catch (e) { /* ignore */ }
    });
    savedTrackModes = null;
  }

  // ---- DOM captions (Disney+ shadow DOM) -----------------------------------
  // Disney+ renders captions as DOM inside shadow DOM
  // (DISNEY-WEB-PLAYER-UI > TIMED-TEXT-OVERRIDE-REGION >
  // .hive-subtitle-renderer-wrapper > .hive-subtitle-renderer-cue-*) and
  // video.textTracks is empty, so hideTextTracks() is a no-op there.
  // Document CSS cannot pierce the shadow root; verified live (CDP) that
  // setting the wrapper's inline display:none removes the cues and
  // restoring the prior inline display brings them back. Mirror the
  // text-track contract: save prior display, set 'none', restore after.
  function ccNowMs() {
    try {
      return (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
    } catch (e) {
      return Date.now();
    }
  }

  function ccHasCaptionClass(el) {
    if (!el || typeof el.className !== 'string') return false;
    var parts = el.className.split(/\s+/);
    return parts.indexOf('hive-subtitle-renderer-wrapper') >= 0 ||
      parts.indexOf('hive-subtitle-renderer-cue-positioning-box') >= 0;
  }

  // Shadow-piercing finder. Targeted seeding only: shadow roots of
  // <disney-web-player-ui> hosts (BFS through nested shadow roots inside
  // that player subtree, capped) plus a targeted Hive-class query of
  // the document light DOM. There is deliberately no whole-document '*'
  // scan: on players without Hive DOM captions (Peacock/Hulu, where the
  // textTracks path above is primary) that scan found nothing every
  // time, and maintainActionEffects now also backs negative searches
  // off (see ccLastSearchFound) instead of repeating them at 2Hz.
  function findDomCaptionEls() {
    var matched = [];
    var seen = [];
    function scanQueue(queue, maxRoots, maxEls, expand) {
      var scanned = 0;
      for (var qi = 0; qi < queue.length && qi < maxRoots; qi++) {
        var root = queue[qi];
        if (!root || typeof root.querySelectorAll !== 'function') continue;
        var all = null;
        try { all = root.querySelectorAll('*'); } catch (e) { continue; }
        if (!all) continue;
        for (var j = 0; j < all.length && scanned < maxEls; j++, scanned++) {
          var el = all[j];
          if (!el) continue;
          try {
            if (expand && el.shadowRoot && queue.indexOf(el.shadowRoot) < 0) {
              queue.push(el.shadowRoot);
            }
          } catch (e) { /* ignore odd hosts */ }
          if (ccHasCaptionClass(el) && seen.indexOf(el) < 0) {
            seen.push(el);
            matched.push(el);
          }
        }
        if (scanned >= maxEls) break;
      }
    }
    try {
      var seedRoots = [];
      try {
        if (typeof document.querySelectorAll === 'function') {
          var hosts = document.querySelectorAll('disney-web-player-ui');
          for (var h = 0; h < hosts.length; h++) {
            try { if (hosts[h] && hosts[h].shadowRoot) seedRoots.push(hosts[h].shadowRoot); } catch (e) { /* ignore */ }
          }
        }
      } catch (e) { /* ignore */ }
      if (seedRoots.length) scanQueue(seedRoots, 50, 30000, true);
      // Light DOM: targeted class query only (no '*' materialization).
      try {
        var lightEls = document.querySelectorAll(
          '.hive-subtitle-renderer-wrapper,.hive-subtitle-renderer-cue-positioning-box');
        for (var li = 0; li < lightEls.length; li++) {
          var lel = lightEls[li];
          if (lel && ccHasCaptionClass(lel) && seen.indexOf(lel) < 0) {
            seen.push(lel);
            matched.push(lel);
          }
        }
      } catch (e) { /* ignore */ }
    } catch (e) { /* finder is best-effort */ }
    return matched;
  }

  function hideDomCaptions() {
    try {
      ccLastSearchMs = ccNowMs(); // every finder run re-arms the maintain throttle
      var els = findDomCaptionEls();
      ccLastSearchFound = els.length > 0;
      for (var i = 0; i < els.length; i++) {
        var el = els[i];
        var already = false;
        for (var k = 0; k < ccHiddenEls.length; k++) {
          if (ccHiddenEls[k].el === el) { already = true; break; }
        }
        if (already || !el || !el.style) continue;
        try {
          var prior = typeof el.style.display === 'string' ? el.style.display : '';
          el.style.display = 'none';
          ccHiddenEls.push({ el: el, priorDisplay: prior });
        } catch (e) { /* ignore this element */ }
      }
    } catch (e) { /* never throw into the page */ }
  }

  function restoreDomCaptions() {
    if (!ccHiddenEls.length) return;
    try {
      ccHiddenEls.forEach(function (rec) {
        // Restore regardless of connectedness: styling a detached node
        // is harmless, and a detached-then-reattached node gets its
        // prior display back either way.
        try { if (rec.el && rec.el.style) rec.el.style.display = rec.priorDisplay || ''; } catch (e) { /* ignore */ }
      });
    } catch (e) { /* ignore */ }
    ccHiddenEls = [];
  }

  // ---- overlay -----------------------------------------------------------
  function styleOverlayLabelEl(el) {
    el.style.position = 'absolute';
    el.style.top = '14px';
    el.style.left = '14px';
    el.style.maxWidth = 'calc(100% - 28px)';
    el.style.padding = '6px 12px';
    el.style.borderRadius = '999px';
    el.style.background = 'rgba(10,10,14,.72)';
    el.style.color = '#f5f1e8';
    el.style.font = '600 13px/1.3 system-ui,-apple-system,"Segoe UI",sans-serif';
    el.style.letterSpacing = '.04em';
    el.style.whiteSpace = 'nowrap';
    el.style.overflow = 'hidden';
    el.style.textOverflow = 'ellipsis';
    el.style.pointerEvents = 'none';
    el.style.display = 'none';
  }

  function createOverlay() {
    var el = document.createElement('div');
    el.id = 'bloodclone-overlay';
    el.style.background = '#000';
    el.style.pointerEvents = 'none';
    el.style.zIndex = '2147483647';
    el.style.display = 'none';
    // Action chip for creator indicator mode (gray overlay while the
    // panel is open). Hidden/empty by default; real playback never shows it.
    var label = document.createElement('div');
    styleOverlayLabelEl(label);
    el.appendChild(label);
    overlayLabelEl = label;
    return el;
  }

  function ensureOverlayLabel() {
    if (!overlay) return null;
    try {
      if (overlayLabelEl && overlayLabelEl.parentElement === overlay) return overlayLabelEl;
      if (!overlayLabelEl) {
        overlayLabelEl = document.createElement('div');
        styleOverlayLabelEl(overlayLabelEl);
      }
      overlay.appendChild(overlayLabelEl);
    } catch (e) { /* ignore */ }
    return overlayLabelEl;
  }

  // Reset the shared overlay to pure-blackout defaults and clear indicator
  // state. teardownActionEffects calls this on every transition, so a
  // gray indicator can never leak into the next real blank/skip.
  function resetOverlayToBlackout() {
    indicatorKey = null;
    if (!overlay) return;
    try {
      overlay.style.background = '#000';
      if (overlayLabelEl) {
        overlayLabelEl.style.display = 'none';
        overlayLabelEl.textContent = '';
      }
    } catch (e) { /* ignore */ }
  }

  function ensureOverlay() {
    if (!videoEl) return null;
    var parent = videoEl.parentElement;
    if (overlay && !overlay.isConnected) overlay = null;
    if (!overlay) {
      overlay = createOverlay();
    }
    try {
      var fsEl = null;
      try { fsEl = document.fullscreenElement; } catch (e) { /* ignore */ }
      if (fsEl && !(fsEl.contains && fsEl.contains(overlay))) {
        // Fullscreen subtree must contain the overlay or it disappears.
        // positionOverlay() sizes it to the video rect relative to fsEl.
        fsEl.appendChild(overlay);
        overlay.style.position = 'absolute';
        if (window.getComputedStyle(fsEl).position === 'static') {
          fsEl.style.position = 'relative';
        }
      } else if (parent && !(fsEl && fsEl.contains && fsEl.contains(overlay))) {
        // Append inside the player container so the overlay survives
        // fullscreen (fullscreen keeps that subtree rendered).
        if (overlay.parentElement !== parent) parent.appendChild(overlay);
        overlay.style.position = 'absolute';
        // Absolute coords below are relative to the parent's rect, so the
        // parent must be a positioning context.
        if (window.getComputedStyle(parent).position === 'static') {
          parent.style.position = 'relative';
        }
      } else if (document.body) {
        // Fallback: no parent to attach to -> fixed overlay matched to the
        // video rect in positionOverlay().
        if (overlay.parentElement !== document.body) document.body.appendChild(overlay);
        overlay.style.position = 'fixed';
      }
    } catch (e) { /* positioning is best-effort */ }
    return overlay;
  }

  function positionOverlay() {
    if (!overlay || !videoEl) return;
    try {
      var vr = videoEl.getBoundingClientRect();
      if (overlay.style.position === 'fixed') {
        overlay.style.left = vr.left + 'px';
        overlay.style.top = vr.top + 'px';
      } else if (overlay.parentElement) {
        var pr = overlay.parentElement.getBoundingClientRect();
        overlay.style.left = (vr.left - pr.left) + 'px';
        overlay.style.top = (vr.top - pr.top) + 'px';
      }
      overlay.style.width = vr.width + 'px';
      overlay.style.height = vr.height + 'px';
    } catch (e) { /* best-effort */ }
  }

  function hideOverlay() {
    if (overlay) overlay.style.display = 'none';
  }

  // ---- per-segment playback actions ---------------------------------------
  // tick() computes a desired action per frame and applies effects on
  // transitions; teardownActionEffects() is the single restore path.
  function isValidPlaybackAction(action) {
    return action === 'skip' || action === 'mute' || action === 'blank' ||
      action === 'blur' || action === 'fast';
  }

  function normalizedPlaybackAction(action) {
    return isValidPlaybackAction(action) ? action : 'blank';
  }

  // Matched segment at content time t (with PAD), or null. Prefers
  // CORE.activeSegmentAt (overlap precedence lives in core); the local
  // fallback is first-match in list order. `list` defaults to the saved
  // playback intervals; the creator indicator passes creatorSegments so
  // its preview reflects unsaved edits/new marks (what will be saved).
  function activeSegmentAt(t, list) {
    var pool = Array.isArray(list) ? list : intervals;
    if (CORE && typeof CORE.activeSegmentAt === 'function') {
      try {
        var matched = CORE.activeSegmentAt(t, pool, PAD);
        return (matched && typeof matched === 'object') ? matched : null;
      } catch (e) { /* fall through to the local matcher */ }
    }
    for (var i = 0; i < pool.length; i++) {
      var iv = pool[i];
      if (!iv || typeof iv.start !== 'number' || typeof iv.end !== 'number' ||
          !isFinite(iv.start) || !isFinite(iv.end) || iv.end < iv.start) continue;
      if (t >= iv.start - PAD && t <= iv.end + PAD) return iv;
    }
    return null;
  }

  // Single restore path: undo every effect applyActionEffects may have
  // set, then clear action state. Must run while videoEl still points at
  // the element the effects were applied to (attachVideo/reset call it
  // before swapping/resetting videoEl).
  function teardownActionEffects() {
    hideOverlay();
    resetOverlayToBlackout(); // gray creator indicator never survives a transition
    try { updateCreatorRowHighlight(null); } catch (e) { /* ignore */ }
    if (videoEl) {
      if (savedMuted !== null) {
        try { videoEl.muted = savedMuted; } catch (e) { /* ignore */ }
        savedMuted = null;
      }
      if (savedFilter !== null) {
        try { videoEl.style.filter = savedFilter; } catch (e) { /* ignore */ }
        savedFilter = null;
      }
      if (savedRate !== null) {
        try { videoEl.playbackRate = savedRate; } catch (e) { /* ignore */ }
        savedRate = null;
      }
    } else {
      savedMuted = null;
      savedFilter = null;
      savedRate = null;
    }
    restoreTextTracks();
    restoreDomCaptions();
    currentAction = null;
    currentActionKey = null;
    skipAttemptKey = null;
  }

  function applyActionEffects(action, matched, desiredKey) {
    if (!videoEl || !action) return;
    try { hideTextTracks(); } catch (e) { /* ignore */ }
    try { hideDomCaptions(); } catch (e) { /* ignore */ }
    if (action === 'blank') {
      if (overlay) {
        overlay.style.background = '#000'; // explicit: never inherit creator-indicator gray
        overlay.style.display = 'block';
      }
      positionOverlay();
    } else if (action === 'blur') {
      hideOverlay();
      try {
        if (savedFilter === null) savedFilter = videoEl.style.filter || '';
        videoEl.style.filter = savedFilter ? savedFilter + ' blur(24px)' : 'blur(24px)';
      } catch (e) { /* ignore */ }
    } else if (action === 'mute') {
      hideOverlay();
      try {
        // Always save the prior boolean (even when already muted) so
        // maintainActionEffects can reapply mute if the player unmutes
        // itself mid-segment; teardown restores the saved value.
        if (savedMuted === null) savedMuted = videoEl.muted;
        videoEl.muted = true;
      } catch (e) { /* ignore */ }
    } else if (action === 'fast') {
      hideOverlay();
      try {
        if (savedRate === null) savedRate = videoEl.playbackRate;
        videoEl.playbackRate = FAST_PLAYBACK_RATE;
      } catch (e) { /* ignore */ }
    } else if (action === 'skip') {
      // One seek per segment entry (transition-gated by tick), then the
      // blank overlay covers us until the seek lands / we leave the
      // segment -- maintainActionEffects keeps it shown every frame.
      if (matched && typeof matched.end === 'number' && isFinite(matched.end)) {
        skipAttemptKey = desiredKey;
        try {
          var off = 0;
          try { off = (mapper && typeof mapper.offset === 'function') ? mapper.offset() : 0; } catch (e) { off = 0; }
          if (typeof off !== 'number' || !isFinite(off)) off = 0;
          var dur = (typeof videoEl.duration === 'number' && isFinite(videoEl.duration) && videoEl.duration > 0)
            ? videoEl.duration : Infinity;
          var targetPlayer = Math.min(dur, Math.max(0, matched.end + PAD + 0.05 + off));
          videoEl.currentTime = targetPlayer;
        } catch (e) { /* overlay fallback below still covers the segment */ }
      }
      if (overlay) {
        overlay.style.background = '#000'; // skip fallback is a true blackout, not indicator gray
        overlay.style.display = 'block';
      }
      positionOverlay();
    }
  }

  // Per-frame upkeep while staying in the same action+segment: re-assert
  // effects a player may have knocked out (overlay visibility, unmute,
  // rate reset, filter rewrite) without re-saving priors.
  function maintainActionEffects() {
    if (!videoEl || !currentAction) return;
    try { hideTextTracks(); } catch (e) { /* ignore */ }
    // DOM captions: reassert display:none on every cached+connected
    // node each pass (the player may rewrite inline display mid-segment),
    // and re-search only when nothing is cached+connected (player
    // recreated its cue DOM mid-segment). Searches throttle to 2Hz, and
    // negative searches (nothing found, nothing cached) back off to
    // 5s so caption-less players don't re-scan repeatedly. Cached+
    // connected targets are never re-searched per frame.
    try {
      for (var ci = 0; ci < ccHiddenEls.length; ci++) {
        try {
          if (ccHiddenEls[ci].el && ccHiddenEls[ci].el.isConnected) {
            ccHiddenEls[ci].el.style.display = 'none';
          }
        } catch (e) { /* ignore */ }
      }
      var ccNeedsSearch = ccHiddenEls.length === 0;
      if (!ccNeedsSearch) {
        var anyConnected = false;
        for (var ci2 = 0; ci2 < ccHiddenEls.length; ci2++) {
          if (ccHiddenEls[ci2].el && ccHiddenEls[ci2].el.isConnected) { anyConnected = true; break; }
        }
        ccNeedsSearch = !anyConnected;
      }
      var ccMinSearchMs = (!ccHiddenEls.length && !ccLastSearchFound && ccLastSearchMs) ? 5000 : 500;
      if (ccNeedsSearch && ccNowMs() - ccLastSearchMs >= ccMinSearchMs) hideDomCaptions();
    } catch (e) { /* ignore */ }
    try {
      if (currentAction === 'blank' || currentAction === 'skip') {
        if (overlay) overlay.style.display = 'block';
      } else if (currentAction === 'blur') {
        if (savedFilter !== null && String(videoEl.style.filter || '').indexOf('blur(24px)') < 0) {
          videoEl.style.filter = savedFilter ? savedFilter + ' blur(24px)' : 'blur(24px)';
        }
      } else if (currentAction === 'mute') {
        if (savedMuted !== null && videoEl.muted !== true) videoEl.muted = true;
      } else if (currentAction === 'fast') {
        if (videoEl.playbackRate !== FAST_PLAYBACK_RATE) videoEl.playbackRate = FAST_PLAYBACK_RATE;
      }
    } catch (e) { /* ignore */ }
  }

  // ---- creator indicator overlay -------------------------------------------
  // While the creator panel is open, real effects stay suspended (desired
  // null -> teardown restored audio/tracks/filter/rate) so the maker sees
  // the scene. This indicator reuses the blackout overlay element in
  // translucent gray with an action chip, so the maker can see *that* a
  // segment matches here and *what kind* of edit it would make, without
  // any real effect: no mute, blur, rate, seek, or black. Skip segments
  // show the SKIP chip only -- never a seek while editing.
  function updateCreatorRowHighlight(matched) {
    try {
      var idx = -1;
      if (matched && Array.isArray(creatorSegments) &&
          typeof matched.start === 'number' && isFinite(matched.start) &&
          typeof matched.end === 'number' && isFinite(matched.end)) {
        for (var i = 0; i < creatorSegments.length; i++) {
          var s = creatorSegments[i];
          if (!s || typeof s.start !== 'number' || !isFinite(s.start) ||
              typeof s.end !== 'number' || !isFinite(s.end)) continue;
          if (Math.abs(s.start - matched.start) <= 0.01 && Math.abs(s.end - matched.end) <= 0.01) {
            idx = i;
            break;
          }
        }
      }
      if (idx === creatorHighlightIdx) return; // DOM untouched unless the highlighted row changes
      creatorHighlightIdx = idx;
      if (!creatorEls.list) return;
      var cards = creatorEls.list.querySelectorAll('.bloodclone-creator-seg');
      for (var k = 0; k < cards.length; k++) {
        var ci = parseInt(cards[k].getAttribute('data-index'), 10);
        if (ci === idx) cards[k].classList.add('bloodclone-creator-seg--current');
        else cards[k].classList.remove('bloodclone-creator-seg--current');
      }
    } catch (e) { /* highlight is best-effort */ }
  }

  function updateCreatorIndicator(contentT) {
    try {
      if (!creatorOpen || !overlay) return;
      var matched = null;
      var action = null;
      var key = null;
      var label = '';
      var unknown = typeof contentT !== 'number' || !isFinite(contentT);
      if (unknown) {
        if (creatorSegments.length > 0) {
          action = 'blank';
          key = 'blank|unknown';
          label = 'BLANK';
        }
      } else {
        matched = activeSegmentAt(contentT, creatorSegments);
        if (matched) {
          action = normalizedPlaybackAction(matched.action);
          key = action + '|' + matched.start + '|' + matched.end;
          label = action.toUpperCase();
          if (typeof matched.start === 'number' && isFinite(matched.start) &&
              typeof matched.end === 'number' && isFinite(matched.end)) {
            label += ' \u00b7 ' + creatorFormatClock(matched.start) + ' \u2192 ' + creatorFormatClock(matched.end);
          }
        }
      }
      if (!action) {
        // No match at the playhead: clear indicator + highlight. The
        // gray styling itself is reset by teardown on the next real
        // transition; here we only hide (display toggling per frame
        // follows the existing overlay pattern).
        if (overlay.style.display !== 'none') overlay.style.display = 'none';
        indicatorKey = null;
        updateCreatorRowHighlight(null);
        return;
      }
      overlay.style.background = 'rgb(115,118,125)'; // opaque gray: content blocked while editing, label chip stays readable
      overlay.style.display = 'block';
      positionOverlay();
      if (key !== indicatorKey) {
        indicatorKey = key;
        var chip = ensureOverlayLabel();
        if (chip) {
          chip.textContent = label;
          chip.style.display = 'block';
        }
      }
      updateCreatorRowHighlight(matched);
    } catch (e) { /* indicator is best-effort */ }
  }

  // ---- creator mode: manual scan + mark panel ------------------------------
  // Shortcut-only creator mode (Ctrl/Cmd+Shift+M toggles the panel; nothing
  // is rendered over the player while it is closed) for hand-marking this
  // title's segments.
  // Marks always use lastContentT (mapped content time from tick()), never
  // raw video.currentTime, so ad pods / Disney+ seeding stay correct.
  // While the panel is open tick() suspends filtering (creatorOpen), so the
  // maker can watch the exact frames being marked. Saving writes both
  // storage keys in one set(); the existing onChanged listener then reloads
  // intervals live. CORE helpers from the parallel core lane
  // (parseTimestamp/sortSegments/validateSegmentTimes/findOverlaps) are used
  // when present at call time, with FF/Math fallbacks.
  var CREATOR_ACTIONS_FALLBACK = ['skip', 'mute', 'blank', 'blur', 'fast'];
  var CREATOR_CMN_CATEGORIES_FALLBACK = ['sex', 'violence', 'language', 'substance', 'intense', 'other'];
  // Scanner taxonomy (the picker's primary options). FF.SCANNER_TAGS /
  // FF.SCANNER_CATEGORY_MAP from filterfile.js win when that lane lands;
  // these identical fallbacks keep the panel correct either way. Per
  // filter-file/SPEC.md, `category` is the CMN-collapsed bucket and the
  // scanner words live in segment `tags` (e.g. sex + ["nudity"]).
  var CREATOR_SCANNER_TAGS_FALLBACK = ['nudity', 'sexual_activity', 'kissing', 'immodesty', 'violence', 'gore', 'substance_use', 'medical_body_process', 'vulgar_gesture', 'frightening_disturbing'];
  var CREATOR_SCANNER_CATEGORY_MAP_FALLBACK = {
    nudity: 'sex', sexual_activity: 'sex', kissing: 'sex', immodesty: 'sex',
    violence: 'violence', gore: 'violence',
    substance_use: 'substance',
    medical_body_process: 'other', vulgar_gesture: 'other',
    frightening_disturbing: 'intense',
    language: 'language', profanity: 'language',
    sex: 'sex', substance: 'substance', drugs: 'substance',
    intense: 'intense', other: 'other'
  };
  var creatorSaving = false; // one in-flight storage write at a time

  var CREATOR_CSS = [
    '.bloodclone-creator-panel,.bloodclone-creator-panel *{box-sizing:border-box;}',
    '.bloodclone-creator-panel{position:fixed;right:16px;bottom:16px;z-index:2147483647;width:min(360px,calc(100vw - 24px));max-height:calc(100vh - 32px);display:flex;flex-direction:column;overflow:hidden;border-radius:16px;border:1px solid rgba(255,255,255,.14);background:#121218;color:#f5f1e8;font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;box-shadow:0 24px 60px rgba(0,0,0,.65),0 4px 16px rgba(0,0,0,.5);color-scheme:dark;}',
    '.bloodclone-creator-panel[hidden],.bloodclone-creator-panel [hidden]{display:none!important;}',
    '.bloodclone-creator-head{display:flex;align-items:flex-start;gap:10px;padding:14px 16px 10px;border-bottom:1px solid rgba(255,255,255,.09);}',
    '.bloodclone-creator-head-title{font-size:16px;font-weight:700;letter-spacing:.01em;}',
    '.bloodclone-creator-head-sub{margin-top:2px;font-size:11px;color:#a39e93;word-break:break-all;}',
    '.bloodclone-creator-close{margin-left:auto;flex:0 0 auto;width:36px;height:36px;border-radius:9px;border:1px solid rgba(255,255,255,.12);background:#1b1b23;color:#f5f1e8;font-size:18px;line-height:1;cursor:pointer;}',
    '.bloodclone-creator-close:hover{background:#262632;}',
    '.bloodclone-creator-body{overflow-y:auto;padding:12px 16px 14px;flex:1 1 auto;min-height:0;}',
    '.bloodclone-creator-foot{flex:0 0 auto;padding:10px 16px 14px;border-top:1px solid rgba(255,255,255,.09);background:#16161e;}',
    '.bloodclone-creator-label{display:block;margin:0 0 5px;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#a39e93;}',
    '.bloodclone-creator-input,.bloodclone-creator-select{width:100%;min-height:38px;padding:7px 9px;border-radius:8px;border:1px solid #2e2e3a;background:#0b0b10;color:#f5f1e8;font:13px/1.3 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}',
    '.bloodclone-creator-input.bloodclone-creator-is-invalid,.bloodclone-creator-select.bloodclone-creator-is-invalid{border-color:#ff6b5e;box-shadow:0 0 0 1px #ff6b5e inset;background:rgba(255,107,94,.08);}',
    '.bloodclone-creator-now{display:flex;align-items:flex-end;gap:10px;margin-top:12px;padding:10px 12px;border-radius:10px;background:#17171f;border:1px solid rgba(255,255,255,.08);}',
    '.bloodclone-creator-now-main{min-width:0;}',
    '.bloodclone-creator-now-time{font:700 22px/1.1 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:#ffb224;white-space:nowrap;}',
    '.bloodclone-creator-pending{margin-left:auto;text-align:right;font-size:11px;color:#a39e93;white-space:nowrap;}',
    '.bloodclone-creator-pending b{display:block;font:600 12px/1.3 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:#f5f1e8;}',
    '.bloodclone-creator-section{margin-top:14px;}',
    '.bloodclone-creator-hint{margin:8px 0 0;font-size:11.5px;line-height:1.5;color:#8f8a7d;}',
    '.bloodclone-creator-hint code{font:600 11px ui-monospace,Menlo,Consolas,monospace;color:#d8d2c2;background:#1e1e28;border:1px solid #2e2e3a;border-radius:4px;padding:0 4px;}',
    '.bloodclone-creator-btn{min-height:40px;padding:8px 10px;border-radius:9px;border:1px solid #34343f;background:#1b1b23;color:#f5f1e8;font:600 13px/1.2 system-ui,-apple-system,"Segoe UI",sans-serif;cursor:pointer;transition:background .12s ease,border-color .12s ease;}',
    '.bloodclone-creator-btn:hover{background:#262632;border-color:#454556;}',
    '.bloodclone-creator-btn:disabled{opacity:.45;cursor:not-allowed;}',
    '.bloodclone-creator-btn--primary{background:#ffb224;border-color:#ffb224;color:#1d1503;}',
    '.bloodclone-creator-btn--primary:hover{background:#ffc04d;border-color:#ffc04d;}',
    '.bloodclone-creator-btn--primary:disabled{background:#8a6d2c;border-color:#8a6d2c;}',
    '.bloodclone-creator-btn--mark-start{border-color:rgba(255,178,36,.6);background:rgba(255,178,36,.13);}',
    '.bloodclone-creator-btn--mark-end{border-color:rgba(255,107,94,.55);background:rgba(255,107,94,.12);}',
    '.bloodclone-creator-btn--step{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}',
    '.bloodclone-creator-grid2{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px;}',
    '.bloodclone-creator-grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:8px;}',
    '.bloodclone-creator-grid3{display:grid;grid-template-columns:1.4fr .7fr 1fr;gap:8px;}',
    '.bloodclone-creator-wide{width:100%;}',
    '.bloodclone-creator-segs-head{display:flex;align-items:center;gap:8px;margin-top:16px;}',
    '.bloodclone-creator-segs-title{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#a39e93;}',
    '.bloodclone-creator-segs-count{font-size:11px;color:#8f8a7d;}',
    '.bloodclone-creator-undo{margin-left:auto;min-height:32px;padding:4px 10px;border-radius:8px;border:1px solid rgba(255,178,36,.55);background:transparent;color:#ffb224;font:600 12px system-ui,sans-serif;cursor:pointer;}',
    '.bloodclone-creator-seg{margin-top:10px;padding:10px;border-radius:11px;background:#17171f;border:1px solid rgba(255,255,255,.09);}',
    '.bloodclone-creator-seg.bloodclone-creator-seg--current{outline:2px solid #ffb224;outline-offset:-1px;box-shadow:0 0 0 3px rgba(255,178,36,.22);}',
    '.bloodclone-creator-seg-head{display:flex;align-items:center;gap:8px;margin-bottom:8px;}',
    '.bloodclone-creator-seg-idx{font:700 12px ui-monospace,Menlo,Consolas,monospace;color:#ffb224;}',
    '.bloodclone-creator-seg-range{font-size:11px;color:#8f8a7d;}',
    '.bloodclone-creator-seg-actions{margin-left:auto;display:flex;gap:6px;}',
    '.bloodclone-creator-smallbtn{min-height:34px;padding:5px 10px;border-radius:8px;border:1px solid #34343f;background:#1e1e28;color:#f5f1e8;font:600 12px system-ui,sans-serif;cursor:pointer;}',
    '.bloodclone-creator-smallbtn:hover{background:#2a2a38;}',
    '.bloodclone-creator-smallbtn--danger{color:#ffb1a8;}',
    '.bloodclone-creator-field{min-width:0;}',
    '.bloodclone-creator-field .bloodclone-creator-label{font-size:10px;margin-bottom:3px;}',
    '.bloodclone-creator-note{margin-top:8px;}',
    '.bloodclone-creator-empty{margin-top:10px;padding:12px;border-radius:10px;border:1px dashed #34343f;color:#a39e93;font-size:12.5px;}',
    '.bloodclone-creator-status{min-height:2.5em;margin-bottom:10px;padding:7px 10px;border-radius:8px;font-size:12.5px;line-height:1.4;color:#c9c3b2;background:transparent;}',
    '.bloodclone-creator-status{border:1px solid transparent;}',
    '.bloodclone-creator-status.bloodclone-creator-is-error{color:#ffd9d3;background:rgba(255,107,94,.14);border:1px solid rgba(255,107,94,.4);}',
    '.bloodclone-creator-status.bloodclone-creator-is-warning{color:#ffe1a1;background:rgba(255,178,36,.13);border:1px solid rgba(255,178,36,.4);}',
    '.bloodclone-creator-status.bloodclone-creator-is-ok{color:#b7f0c9;background:rgba(94,234,160,.12);border:1px solid rgba(94,234,160,.35);}',
    '.bloodclone-creator-export-row{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:8px;}',
    '.bloodclone-creator-export-label{display:block;margin-top:12px;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#a39e93;}',
    '.bloodclone-creator-panel .bloodclone-creator-btn:focus-visible,.bloodclone-creator-panel .bloodclone-creator-close:focus-visible,.bloodclone-creator-panel .bloodclone-creator-smallbtn:focus-visible,.bloodclone-creator-panel .bloodclone-creator-undo:focus-visible{outline:3px solid #ffb224;outline-offset:2px;}',
    '.bloodclone-creator-panel .bloodclone-creator-input:focus,.bloodclone-creator-panel .bloodclone-creator-select:focus{outline:2px solid #ffb224;outline-offset:0;border-color:#ffb224;}',
    '.bloodclone-creator-panel:focus{outline:none;}',
    '.bloodclone-creator-panel:focus-visible{outline:2px solid #ffb224;outline-offset:-2px;}',
    '@media (max-width:480px){.bloodclone-creator-panel{right:8px;left:8px;bottom:8px;width:auto;max-height:calc(100vh - 16px);}.bloodclone-creator-grid3{grid-template-columns:1fr 1fr;}.bloodclone-creator-grid3 .bloodclone-creator-field:last-child{grid-column:1/-1;}}',
    '@media (max-height:560px){.bloodclone-creator-panel{max-height:calc(100vh - 16px);}}'
  ].join('\n');

  function creatorPad2(n) {
    var s = String(n);
    return s.length < 2 ? '0' + s : s;
  }

  function creatorFormatClock(seconds) {
    var sec = typeof seconds === 'number' && isFinite(seconds) ? seconds : NaN;
    if (FF && typeof FF.formatClock === 'function') {
      try { return FF.formatClock(isFinite(sec) ? sec : 0); } catch (e) { /* fall through */ }
    }
    if (!isFinite(sec)) return '0:00:00.00';
    sec = Math.max(0, sec);
    var h = Math.floor(sec / 3600);
    var m = Math.floor((sec % 3600) / 60);
    var s = sec - h * 3600 - m * 60;
    var sText = s.toFixed(2);
    if (sText.length < 5) sText = '0' + sText;
    return h + ':' + creatorPad2(m) + ':' + sText;
  }

  // Strict clock parsing for editor fields: CORE.parseTimestamp when the
  // parallel core lane has landed, else a strict FF.parseClock wrapper
  // (FF.parseClock alone would parseFloat partial junk like "12:3x").
  function creatorParseTime(raw) {
    var text = String(raw === undefined || raw === null ? '' : raw).trim();
    if (!text) return NaN;
    if (CORE && typeof CORE.parseTimestamp === 'function') {
      try {
        var v = CORE.parseTimestamp(text);
        if (typeof v === 'number') return v;
      } catch (e) { /* fall through to the strict local parser */ }
    }
    if (!/^(?:\d+(?:[.,]\d+)?|\d+:\d{1,2}(?:[.,]\d+)?|\d+:\d{1,2}:\d{1,2}(?:[.,]\d+)?)$/.test(text)) return NaN;
    var parts = text.replace(',', '.').split(':');
    for (var i = 1; i < parts.length; i++) {
      if (parseFloat(parts[i]) >= 60) return NaN;
    }
    if (FF && typeof FF.parseClock === 'function') {
      try { return FF.parseClock(text); } catch (e) { return NaN; }
    }
    var total = 0;
    for (var j = 0; j < parts.length; j++) total = total * 60 + parseFloat(parts[j]);
    return total;
  }

  // CMN bucket list, used only to validate a segment's `category` when
  // cloning (the picker itself is tag-based, see creatorTagOptions).
  function creatorCmnCategories() {
    if (FF && Array.isArray(FF.CATEGORIES) && FF.CATEGORIES.length) return FF.CATEGORIES.slice();
    return CREATOR_CMN_CATEGORIES_FALLBACK.slice();
  }

  function creatorScannerTags() {
    if (FF && Array.isArray(FF.SCANNER_TAGS) && FF.SCANNER_TAGS.length) return FF.SCANNER_TAGS.slice();
    return CREATOR_SCANNER_TAGS_FALLBACK.slice();
  }

  function creatorCategoryForTag(tag) {
    var v = null;
    if (FF && FF.SCANNER_CATEGORY_MAP && typeof FF.SCANNER_CATEGORY_MAP === 'object' &&
        typeof FF.SCANNER_CATEGORY_MAP[tag] === 'string') {
      v = FF.SCANNER_CATEGORY_MAP[tag];
    } else {
      v = CREATOR_SCANNER_CATEGORY_MAP_FALLBACK[tag];
    }
    return (typeof v === 'string' && v) ? v : null;
  }

  // Picker options: scanner tags first (raw words, e.g. "nudity"), then the
  // legacy CMN-only buckets the scanner taxonomy cannot express.
  function creatorTagOptions() {
    var opts = creatorScannerTags();
    ['language', 'other'].forEach(function (legacy) {
      if (opts.indexOf(legacy) < 0) opts.push(legacy);
    });
    return opts;
  }

  function creatorStringTags(tags) {
    var out = [];
    if (!Array.isArray(tags)) return out;
    for (var i = 0; i < tags.length; i++) {
      if (typeof tags[i] === 'string') out.push(tags[i]);
    }
    return out;
  }

  // What the Category picker shows for a segment: tags[0] when it is a
  // picker option, else the default tag for its CMN category.
  function creatorDisplayTag(seg) {
    seg = seg || {};
    var opts = creatorTagOptions();
    var first = Array.isArray(seg.tags) && seg.tags.length ? seg.tags[0] : null;
    if (typeof first === 'string' && opts.indexOf(first) >= 0) return first;
    var byCategory = {
      sex: 'nudity', violence: 'violence', substance: 'substance_use',
      intense: 'frightening_disturbing', language: 'language', other: 'other'
    };
    var derived = byCategory[seg.category];
    if (derived) return derived;
    return opts.indexOf('nudity') >= 0 ? 'nudity' : opts[0];
  }

  // Apply an explicit picker choice to a segment's tags+category. Scanner
  // tags are replaced by the single picked tag and the CMN category
  // follows it. The legacy buckets clear tags. Loaded multi-tag segments
  // keep their full tags only while untouched: callers must invoke this
  // only for an actual selection change (see creatorCollectRows), never
  // on generic row sync.
  function creatorApplyTagSelection(seg, value) {
    if (!seg) return seg;
    var scannerTags = creatorScannerTags();
    if (scannerTags.indexOf(value) >= 0) {
      seg.tags = [value];
      seg.category = creatorCategoryForTag(value) || seg.category || 'sex';
    } else if (value === 'language' || value === 'other') {
      seg.tags = [];
      seg.category = value;
    }
    return seg;
  }

  function creatorActions() {
    if (FF && Array.isArray(FF.ACTIONS) && FF.ACTIONS.length) return FF.ACTIONS.slice();
    return CREATOR_ACTIONS_FALLBACK.slice();
  }

  function creatorServiceKey() {
    try {
      var host = String(location.hostname || '').toLowerCase();
      if (host.indexOf('peacocktv.com') !== -1) return 'peacock';
      if (host.indexOf('disneyplus.com') !== -1) return 'disneyplus';
      if (host.indexOf('hulu.com') !== -1) return 'hulu';
    } catch (e) { /* ignore */ }
    return 'manual';
  }

  function creatorDefaultTitle() {
    try {
      var t = String(document.title || '').trim();
      t = t.split('|')[0];
      t = t.replace(/\s*[-\u2013\u2014\u00b7]\s*(peacock|disney\+|hulu)\s*$/i, '');
      t = t.replace(/\s+/g, ' ').trim();
      return t || 'Manual filter';
    } catch (e) {
      return 'Manual filter';
    }
  }

  function creatorSlugify(title) {
    var base = String(title || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
    return base || 'filter';
  }

  function creatorStorageAvailable() {
    try {
      return typeof chrome !== 'undefined' && !!chrome.storage && !!chrome.storage.local;
    } catch (e) {
      return false;
    }
  }

  function creatorSetStatus(msg, kind) {
    creatorStatusKind = kind || '';
    var el = creatorEls.status;
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'bloodclone-creator-status' +
      (kind === 'error' ? ' bloodclone-creator-is-error' :
        kind === 'warning' ? ' bloodclone-creator-is-warning' :
        kind === 'ok' ? ' bloodclone-creator-is-ok' : '');
  }

  function creatorUpdatePendingReadout() {
    if (!creatorEls.pending) return;
    creatorEls.pending.textContent = pendingStart === null
      ? 'No start marked'
      : creatorFormatClock(pendingStart);
  }

  function creatorUpdatePlayButton() {
    if (!creatorEls.playBtn) return;
    var label = videoEl && !videoEl.paused ? 'Pause' : 'Play';
    if (creatorEls.playBtn.textContent !== label) creatorEls.playBtn.textContent = label;
  }

  // Throttled (~4Hz) live readout, driven from tick() so it tracks the
  // mapped content time even while paused/stepping.
  function updateCreatorReadout(contentT) {
    if (!creatorOpen || !creatorPanel) return;
    var nowMs = 0;
    try { nowMs = (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now(); } catch (e) { nowMs = Date.now(); }
    if (nowMs - creatorLastReadoutMs < 250) return;
    creatorLastReadoutMs = nowMs;
    try {
      if (creatorEls.now) {
        creatorEls.now.textContent = (typeof contentT === 'number' && isFinite(contentT))
          ? creatorFormatClock(contentT) : '--:--:--.--';
      }
      creatorUpdatePendingReadout();
      creatorUpdatePlayButton();
    } catch (e) { /* readout is best-effort */ }
  }

  function creatorStep(delta) {
    try {
      if (!videoEl) { creatorSetStatus('No video found yet — start playback, then step.', 'error'); return; }
      var current = typeof videoEl.currentTime === 'number' ? videoEl.currentTime : 0;
      var dur = (typeof videoEl.duration === 'number' && isFinite(videoEl.duration) && videoEl.duration > 0) ? videoEl.duration : Infinity;
      var next = Math.min(dur, Math.max(0, current + delta));
      videoEl.currentTime = next;
      creatorLastReadoutMs = 0; // refresh the readout on the very next tick
    } catch (e) { creatorSetStatus('Could not step playback.', 'error'); }
  }

  // Best-effort presentation-timeline seek for chunked players (Disney+):
  // clicking the Timeline slider at the target's fraction of the full
  // presentation duration. Only used when the target lies outside the
  // current chunk (where assigning chunk-local videoEl.currentTime is
  // known-wrong); returns false when no usable slider exists so the
  // caller falls back to a direct currentTime assign. Unverified live
  // against every player build -- synthetic pointer events may be
  // ignored by some slider implementations.
  function creatorSeekPresentation(presentationT) {
    try {
      if (!sliderEl || !sliderEl.isConnected) sliderEl = findSlider();
      if (!sliderEl || typeof sliderEl.dispatchEvent !== 'function') return false;
      var max = parseFloat(sliderEl.getAttribute('aria-valuemax'));
      if (!isFinite(max) || max <= 0) max = creatorPresentationDuration;
      if (!isFinite(max) || max <= 0 || presentationT < 0 || presentationT > max) return false;
      var rect = (typeof sliderEl.getBoundingClientRect === 'function')
        ? sliderEl.getBoundingClientRect() : null;
      if (!rect || !(rect.width > 0)) return false;
      var ratio = Math.min(1, Math.max(0, presentationT / max));
      var x = rect.left + ratio * rect.width;
      var y = rect.top + rect.height / 2;
      var down = null;
      if (typeof PointerEvent === 'function') {
        down = new PointerEvent('pointerdown', {
          bubbles: true, clientX: x, clientY: y,
          pointerId: 1, pointerType: 'mouse', isPrimary: true
        });
      } else if (typeof MouseEvent === 'function') {
        down = new MouseEvent('pointerdown', { bubbles: true, clientX: x, clientY: y });
      }
      if (!down) return false;
      sliderEl.dispatchEvent(down);
      try {
        var up = (typeof PointerEvent === 'function')
          ? new PointerEvent('pointerup', {
              bubbles: true, clientX: x, clientY: y,
              pointerId: 1, pointerType: 'mouse', isPrimary: true
            })
          : new MouseEvent('pointerup', { bubbles: true, clientX: x, clientY: y });
        sliderEl.dispatchEvent(up);
      } catch (e) { /* pointerdown alone may already have sought */ }
      return true;
    } catch (e) { /* fall back to currentTime */ }
    return false;
  }

  function creatorTogglePlay() {
    try {
      if (!videoEl) { creatorSetStatus('No video found yet — start playback first.', 'error'); return; }
      if (videoEl.paused) {
        var p = videoEl.play();
        if (p && typeof p.catch === 'function') {
          p.catch(function () { creatorSetStatus('Playback was blocked — press play in the player.', 'error'); });
        }
      } else {
        videoEl.pause();
      }
      creatorUpdatePlayButton();
    } catch (e) { creatorSetStatus('Could not toggle playback.', 'error'); }
  }

  function creatorMarkStart() {
    if (typeof lastContentT !== 'number' || !isFinite(lastContentT)) {
      creatorSetStatus('No mapped time yet — let the title play a moment, then mark the start.', 'error');
      return;
    }
    pendingStart = Math.max(0, lastContentT);
    creatorUpdatePendingReadout();
    creatorSetStatus('Start marked at ' + creatorFormatClock(pendingStart) + '. Scrub to the end, then Mark end (or press ]).', 'ok');
  }

  function creatorMarkEnd() {
    if (pendingStart === null) {
      creatorSetStatus('Mark a start first ([ or Mark start), then mark the end.', 'error');
      return;
    }
    if (typeof lastContentT !== 'number' || !isFinite(lastContentT)) {
      creatorSetStatus('No mapped time yet — let the title play a moment, then mark the end.', 'error');
      return;
    }
    var end = Math.max(0, lastContentT);
    if (end <= pendingStart) {
      creatorSetStatus('End (' + creatorFormatClock(end) + ') must be after the start (' +
        creatorFormatClock(pendingStart) + '). Scrub forward, or mark a new start.', 'error');
      return;
    }
    if (creatorLoadedForAsset !== assetId) {
      // The lazy load would overwrite a just-pushed segment; keep the
      // pending start and let the maker retry Mark end once it lands.
      creatorSetStatus('Still loading the current filter \u2014 mark the end again in a moment.', 'error');
      return;
    }
    creatorSegments.push({
      start: pendingStart, end: end,
      category: 'sex', tags: ['nudity'], level: 2, action: 'blank', note: '', source: 'syft-manual'
    });
    pendingStart = null;
    creatorUpdatePendingReadout();
    creatorRenderSegments();
    if (creatorValidate({}).valid) {
      creatorSetStatus('Marked a segment ending at ' + creatorFormatClock(end) + '. Adjust its details below, then Save.', 'ok');
    }
    try {
      var cards = creatorEls.list ? creatorEls.list.querySelectorAll('.bloodclone-creator-seg') : [];
      var lastCard = cards[cards.length - 1];
      if (lastCard && lastCard.scrollIntoView) lastCard.scrollIntoView({ block: 'nearest' });
    } catch (e) { /* best-effort */ }
  }

  function creatorCloneSegment(s, forceManualSource) {
    s = s || {};
    var cats = creatorCmnCategories();
    var acts = creatorActions();
    var tags = creatorStringTags(s.tags); // fresh copy; non-string entries dropped
    var cat;
    if (cats.indexOf(s.category) >= 0) {
      cat = s.category;
    } else {
      // Derive the CMN bucket from the first scanner tag (then from a
      // tag-word sitting in `category` itself), else the defaults.
      var derived = (tags.length ? creatorCategoryForTag(tags[0]) : null) ||
        creatorCategoryForTag(s.category);
      cat = (derived && cats.indexOf(derived) >= 0)
        ? derived : (forceManualSource ? 'sex' : 'other');
    }
    var lvl = parseInt(s.level, 10);
    if (!isFinite(lvl)) lvl = 2;
    lvl = Math.min(3, Math.max(1, lvl));
    return {
      start: +s.start,
      end: +s.end,
      category: cat,
      tags: tags,
      level: lvl,
      action: acts.indexOf(s.action) >= 0 ? s.action : 'blank',
      note: String(s.note || ''),
      source: String(s.source || (forceManualSource ? 'syft-manual' : 'syft'))
    };
  }

  function creatorFindImportedIndex(list, id) {
    if (!Array.isArray(list) || !id) return -1;
    var needle = String(id).toLowerCase();
    for (var i = 0; i < list.length; i++) {
      var ids = (list[i] && list[i].identifiers) || {};
      var keys = Object.keys(ids);
      for (var k = 0; k < keys.length; k++) {
        if (String(ids[keys[k]]).toLowerCase() === needle) return i;
      }
    }
    return -1;
  }

  // Read the editor rows back into the model (the DOM is what the maker
  // sees, so the DOM wins). Also refreshes each card's range label.
  function creatorCollectRows() {
    var out = [];
    if (!creatorEls.list) return out;
    var rows = creatorEls.list.querySelectorAll('.bloodclone-creator-seg');
    for (var r = 0; r < rows.length; r++) {
      var row = rows[r];
      var idx = parseInt(row.getAttribute('data-index'), 10);
      if (!isFinite(idx) || idx < 0) idx = r;
      var seg = creatorSegments[idx] || {
        category: 'sex', tags: ['nudity'], level: 2, action: 'blank', note: '', source: 'syft-manual'
      };
      creatorSegments[idx] = seg;
      var startEl = row.querySelector('[data-field="start"]');
      var endEl = row.querySelector('[data-field="end"]');
      var catEl = row.querySelector('[data-field="category"]');
      var lvlEl = row.querySelector('[data-field="level"]');
      var actEl = row.querySelector('[data-field="action"]');
      var noteEl = row.querySelector('[data-field="note"]');
      seg.startText = startEl ? startEl.value : '';
      seg.endText = endEl ? endEl.value : '';
      seg.start = creatorParseTime(seg.startText);
      seg.end = creatorParseTime(seg.endText);
      // Category picker: mutate tags/category only when the shown value
      // actually differs from the segment's derived display tag. Untouched
      // rows (generic syncs from time/note typing) therefore never
      // collapse a loaded multi-tag segment via the picker.
      if (catEl && catEl.value && catEl.value !== creatorDisplayTag(seg)) {
        creatorApplyTagSelection(seg, catEl.value);
      }
      if (lvlEl) seg.level = parseInt(lvlEl.value, 10);
      if (actEl) seg.action = actEl.value;
      if (noteEl) seg.note = noteEl.value;
      if (startEl) startEl.classList.remove('bloodclone-creator-is-invalid');
      if (endEl) endEl.classList.remove('bloodclone-creator-is-invalid');
      if (startEl) startEl.removeAttribute('aria-invalid');
      if (endEl) endEl.removeAttribute('aria-invalid');
      var rangeEl = row.querySelector('[data-field="range"]');
      if (rangeEl) {
        rangeEl.textContent = (isFinite(seg.start) && isFinite(seg.end) && seg.end >= seg.start)
          ? (Math.round((seg.end - seg.start) * 10) / 10) + 's range' : '';
      }
      out.push({
        start: seg.start, end: seg.end,
        startText: seg.startText, endText: seg.endText,
        category: seg.category, tags: creatorStringTags(seg.tags),
        level: seg.level, action: seg.action,
        note: seg.note, source: seg.source || 'syft-manual',
        _row: row, _startEl: startEl, _endEl: endEl
      });
    }
    return out;
  }

  function creatorFindOverlaps(list) {
    var valid = [];
    for (var i = 0; i < list.length; i++) {
      if (isFinite(list[i].start) && isFinite(list[i].end) && list[i].end > list[i].start) {
        valid.push({ start: list[i].start, end: list[i].end });
      }
    }
    if (CORE && typeof CORE.findOverlaps === 'function') {
      try {
        var r = CORE.findOverlaps(valid.slice());
        if (Array.isArray(r)) return r;
        if (r && typeof r.length === 'number') {
          var arr = [];
          for (var k = 0; k < r.length; k++) arr.push(r[k]);
          return arr;
        }
        if (r === true) return [{}];
      } catch (e) { /* fall through to the local check */ }
    }
    var sorted = valid.slice().sort(function (a, b) { return a.start - b.start || a.end - b.end; });
    var pairs = [];
    for (var j = 1; j < sorted.length; j++) {
      if (sorted[j].start < sorted[j - 1].end) pairs.push([sorted[j - 1], sorted[j]]);
    }
    return pairs;
  }

  function creatorCoreValid(start, end, duration) {
    if (!CORE || typeof CORE.validateSegmentTimes !== 'function') return true;
    if (!(typeof duration === 'number' && isFinite(duration))) return true;
    try {
      var r = CORE.validateSegmentTimes(start, end, duration);
      if (r === false) return false;
      if (typeof r === 'string' && r) return false;
      if (r && typeof r === 'object' && (r.ok === false || r.valid === false || r.error)) return false;
      return true;
    } catch (e) {
      return true; // own checks above already ran; never let the helper block a save
    }
  }

  function creatorSortSegments(list) {
    var copy = list.slice();
    if (CORE && typeof CORE.sortSegments === 'function') {
      try {
        var r = CORE.sortSegments(copy);
        if (Array.isArray(r)) copy = r;
      } catch (e) { /* fall through */ }
    }
    copy = copy.slice().sort(function (a, b) { return a.start - b.start || a.end - b.end; });
    return copy;
  }

  // Validate every row against the DOM. Blocks Save (disabled + error
  // status) on bad times; overlaps only warn. With updateStatus:false the
  // caller's status message is left alone unless there is a problem.
  function creatorValidate(options) {
    options = options || {};
    var raws = creatorCollectRows();
    var errors = [];
    var firstInvalid = null;
    // Bound against the slider's presentation duration, NEVER
    // videoEl.duration: on Disney+ chunked playback that is only the
    // current ~44s chunk, so correct content-time marks (e.g. past
    // 1:58:00) would be flagged "past the end of the title". Until a
    // slider has been seen this stays NaN and the bound checks below
    // (and creatorCoreValid) are skipped entirely. Step clamping still
    // uses videoEl.duration (relative steps in player time); Jump now
    // clamps against this presentation duration instead (see the Jump
    // handler / creatorSeekPresentation).
    var duration = (typeof creatorPresentationDuration === 'number' && isFinite(creatorPresentationDuration) && creatorPresentationDuration > 0)
      ? creatorPresentationDuration : NaN;

    function fail(el, msg) {
      errors.push(msg);
      if (el) {
        el.classList.add('bloodclone-creator-is-invalid');
        el.setAttribute('aria-invalid', 'true');
        if (!firstInvalid) firstInvalid = el;
      }
    }

    raws.forEach(function (raw, i) {
      var n = i + 1;
      var startOk = String(raw.startText || '').trim() !== '' && isFinite(raw.start);
      var endOk = String(raw.endText || '').trim() !== '' && isFinite(raw.end);
      if (!startOk) fail(raw._startEl, 'Segment ' + n + ': enter a valid start time (for example 0:12:34.50).');
      if (!endOk) fail(raw._endEl, 'Segment ' + n + ': enter a valid end time (for example 0:12:42.50).');
      if (startOk && raw.start < 0) fail(raw._startEl, 'Segment ' + n + ': start cannot be negative.');
      if (startOk && endOk) {
        if (raw.end <= raw.start) {
          fail(raw._endEl, 'Segment ' + n + ': end must be after start.');
        } else {
          if (isFinite(duration) && raw.start > duration) {
            fail(raw._startEl, 'Segment ' + n + ': start is past the end of the title.');
          }
          if (isFinite(duration) && raw.end > duration) {
            fail(raw._endEl, 'Segment ' + n + ': end is past the end of the title.');
          }
          if (!creatorCoreValid(raw.start, raw.end, duration)) {
            fail(raw._endEl, 'Segment ' + n + ': those times are outside the title.');
          }
        }
      }
    });

    // Overlaps only warn (Save stays allowed); a blocking error takes the
    // status line first.
    var overlaps = raws.length ? creatorFindOverlaps(raws) : [];

    if (errors.length) {
      if (options.updateStatus !== false) creatorSetStatus(errors[0], 'error');
    } else if (overlaps.length) {
      creatorSetStatus('Warning: ' + overlaps.length + ' overlapping segment pair(s) — overlapping scenes still blank. Saving is allowed.', 'warning');
    } else if (creatorStatusKind === 'error' || creatorStatusKind === 'warning') {
      creatorSetStatus('', '');
    }

    if (creatorEls.saveBtn) creatorEls.saveBtn.disabled = errors.length > 0;
    return { segments: raws, valid: errors.length === 0, errors: errors, overlaps: overlaps, firstInvalid: firstInvalid };
  }

  function creatorCleanSegments(raws) {
    return creatorSortSegments(raws.map(function (r) {
      var clean = {
        start: r.start, end: r.end,
        category: r.category, level: r.level, action: r.action,
        note: String(r.note || ''), source: String(r.source || 'syft-manual')
      };
      var tags = creatorStringTags(r.tags);
      if (tags.length) clean.tags = tags; // omitted when empty, so legacy buckets stay bare
      return clean;
    }));
  }

  function creatorEl(tag, className, text) {
    var el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = text;
    return el;
  }

  function creatorMakeSelect(className, values, current, ariaLabel) {
    var sel = creatorEl('select', className);
    sel.setAttribute('aria-label', ariaLabel || '');
    values.forEach(function (v) {
      var opt = document.createElement('option');
      opt.value = String(v);
      opt.textContent = String(v);
      sel.appendChild(opt);
    });
    sel.value = String(current);
    return sel;
  }

  function creatorRenderSegments() {
    var list = creatorEls.list;
    if (!list) return;
    creatorHighlightIdx = -1; // fresh cards carry no highlight class; let the indicator re-apply it
    list.textContent = '';
    if (creatorEls.count) {
      creatorEls.count.textContent = creatorSegments.length
        ? '(' + creatorSegments.length + ')' : '';
    }
    if (creatorEls.undoBtn) {
      creatorEls.undoBtn.hidden = !creatorLastDeleted;
    }
    if (!creatorSegments.length) {
      var empty = creatorEl('div', 'bloodclone-creator-empty',
        'No segments yet. Play the title, press [ (or Mark start) at the first frame to hide, and ] (or Mark end) when it ends.');
      list.appendChild(empty);
      return;
    }
    creatorSegments.forEach(function (seg, idx) {
      var card = creatorEl('div', 'bloodclone-creator-seg');
      card.setAttribute('data-index', String(idx));

      var head = creatorEl('div', 'bloodclone-creator-seg-head');
      head.appendChild(creatorEl('span', 'bloodclone-creator-seg-idx', '#' + (idx + 1)));
      var range = creatorEl('span', 'bloodclone-creator-seg-range');
      range.setAttribute('data-field', 'range');
      range.textContent = (isFinite(seg.start) && isFinite(seg.end) && seg.end >= seg.start)
        ? (Math.round((seg.end - seg.start) * 10) / 10) + 's range' : '';
      head.appendChild(range);
      var actionsWrap = creatorEl('div', 'bloodclone-creator-seg-actions');

      var jumpBtn = creatorEl('button', 'bloodclone-creator-smallbtn bloodclone-creator-jump', 'Jump');
      jumpBtn.type = 'button';
      jumpBtn.setAttribute('aria-label', 'Jump to segment ' + (idx + 1) + ' start');
      jumpBtn.addEventListener('click', function () {
        creatorCollectRows();
        var current = creatorSegments[idx];
        if (!current || !isFinite(current.start)) {
          creatorValidate({});
          creatorSetStatus('Segment ' + (idx + 1) + ': fix the start time before jumping.', 'error');
          return;
        }
        try {
          if (!videoEl) return;
          var off = (mapper && typeof mapper.offset === 'function') ? mapper.offset() : 0;
          if (typeof off !== 'number' || !isFinite(off)) off = 0;
          var chunkDur = (typeof videoEl.duration === 'number' && isFinite(videoEl.duration) && videoEl.duration > 0)
            ? videoEl.duration : Infinity;
          var presDur = (typeof creatorPresentationDuration === 'number' && isFinite(creatorPresentationDuration) && creatorPresentationDuration > 0)
            ? creatorPresentationDuration : NaN;
          var rawTarget = current.start + off;
          // Clamp to the presentation end (translated to player time),
          // NOT to the chunk-local duration: on chunked players
          // videoEl.duration is only the current ~44s chunk, so the old
          // clamp sent out-of-chunk targets to 0 or the chunk end.
          // Without any presentation duration known, keep the old
          // chunk-local clamp as the safe bound.
          var maxPlayer = isFinite(presDur) ? Math.max(0, presDur + off) : chunkDur;
          var targetPlayer = Math.min(maxPlayer, Math.max(0, rawTarget));
          var chunked = isFinite(presDur) && isFinite(chunkDur) && presDur > chunkDur + 1;
          var outOfChunk = rawTarget < 0 || rawTarget > chunkDur;
          if (!(chunked && outOfChunk && creatorSeekPresentation(current.start))) {
            videoEl.currentTime = targetPlayer;
          }
        } catch (e) { creatorSetStatus('Could not jump to that segment.', 'error'); }
      });

      var delBtn = creatorEl('button', 'bloodclone-creator-smallbtn bloodclone-creator-smallbtn--danger', 'Delete');
      delBtn.type = 'button';
      delBtn.setAttribute('aria-label', 'Delete segment ' + (idx + 1));
      delBtn.addEventListener('click', function () {
        creatorCollectRows();
        var removed = creatorSegments[idx];
        if (!removed) return;
        creatorSegments.splice(idx, 1);
        creatorLastDeleted = { index: idx, segment: Object.assign({}, removed) };
        creatorRenderSegments();
        if (creatorValidate({}).valid) {
          creatorSetStatus('Deleted segment ' + (idx + 1) + '. Use Undo to bring it back.', 'ok');
        }
        if (creatorEls.undoBtn) {
          try { creatorEls.undoBtn.focus(); } catch (e) { /* ignore */ }
        }
      });

      actionsWrap.appendChild(jumpBtn);
      actionsWrap.appendChild(delBtn);
      head.appendChild(actionsWrap);
      card.appendChild(head);

      // Deliberately does NOT touch seg.tags/seg.category: the Category
      // picker is applied in creatorCollectRows, and only when its value
      // differs from the segment's derived display tag.
      function syncFromRow() {
        seg.startText = startInput.value;
        seg.endText = endInput.value;
        seg.start = creatorParseTime(seg.startText);
        seg.end = creatorParseTime(seg.endText);
        seg.level = parseInt(lvlSel.value, 10);
        seg.action = actSel.value;
        seg.note = noteInput.value;
      }

      var timesRow = creatorEl('div', 'bloodclone-creator-grid2');
      var startField = creatorEl('div', 'bloodclone-creator-field');
      startField.appendChild(creatorEl('span', 'bloodclone-creator-label', 'Start'));
      var startInput = creatorEl('input', 'bloodclone-creator-input');
      startInput.type = 'text';
      startInput.setAttribute('data-field', 'start');
      startInput.setAttribute('aria-label', 'Segment ' + (idx + 1) + ' start time');
      startInput.setAttribute('autocomplete', 'off');
      startInput.setAttribute('spellcheck', 'false');
      startInput.value = seg.startText !== undefined && seg.startText !== null && seg.startText !== ''
        ? seg.startText : (isFinite(seg.start) ? creatorFormatClock(seg.start) : '');
      startField.appendChild(startInput);
      timesRow.appendChild(startField);

      var endField = creatorEl('div', 'bloodclone-creator-field');
      endField.appendChild(creatorEl('span', 'bloodclone-creator-label', 'End'));
      var endInput = creatorEl('input', 'bloodclone-creator-input');
      endInput.type = 'text';
      endInput.setAttribute('data-field', 'end');
      endInput.setAttribute('aria-label', 'Segment ' + (idx + 1) + ' end time');
      endInput.setAttribute('autocomplete', 'off');
      endInput.setAttribute('spellcheck', 'false');
      endInput.value = seg.endText !== undefined && seg.endText !== null && seg.endText !== ''
        ? seg.endText : (isFinite(seg.end) ? creatorFormatClock(seg.end) : '');
      endField.appendChild(endInput);
      timesRow.appendChild(endField);
      card.appendChild(timesRow);

      var metaRow = creatorEl('div', 'bloodclone-creator-grid3');
      metaRow.style.marginTop = '8px';
      var catField = creatorEl('div', 'bloodclone-creator-field');
      catField.appendChild(creatorEl('span', 'bloodclone-creator-label', 'Category'));
      var catSel = creatorMakeSelect('bloodclone-creator-select', creatorTagOptions(),
        creatorDisplayTag(seg), 'Segment ' + (idx + 1) + ' category');
      catSel.setAttribute('data-field', 'category');
      catField.appendChild(catSel);
      metaRow.appendChild(catField);

      var lvlField = creatorEl('div', 'bloodclone-creator-field');
      lvlField.appendChild(creatorEl('span', 'bloodclone-creator-label', 'Level'));
      var lvlSel = creatorMakeSelect('bloodclone-creator-select', [1, 2, 3],
        isFinite(seg.level) ? seg.level : 2, 'Segment ' + (idx + 1) + ' level');
      lvlSel.setAttribute('data-field', 'level');
      lvlField.appendChild(lvlSel);
      metaRow.appendChild(lvlField);

      var actField = creatorEl('div', 'bloodclone-creator-field');
      actField.appendChild(creatorEl('span', 'bloodclone-creator-label', 'Action'));
      var actSel = creatorMakeSelect('bloodclone-creator-select', creatorActions(),
        creatorActions().indexOf(seg.action) >= 0 ? seg.action : 'blank', 'Segment ' + (idx + 1) + ' action');
      actSel.setAttribute('data-field', 'action');
      actField.appendChild(actSel);
      metaRow.appendChild(actField);
      card.appendChild(metaRow);

      var noteField = creatorEl('div', 'bloodclone-creator-field bloodclone-creator-note');
      noteField.appendChild(creatorEl('span', 'bloodclone-creator-label', 'Note'));
      var noteInput = creatorEl('input', 'bloodclone-creator-input');
      noteInput.type = 'text';
      noteInput.setAttribute('data-field', 'note');
      noteInput.setAttribute('aria-label', 'Segment ' + (idx + 1) + ' note');
      noteInput.setAttribute('autocomplete', 'off');
      noteInput.value = String(seg.note || '');
      noteField.appendChild(noteInput);
      card.appendChild(noteField);

      [startInput, endInput].forEach(function (timeInput) {
        timeInput.addEventListener('input', function () {
          syncFromRow();
          creatorValidate({});
        });
        timeInput.addEventListener('change', function () {
          syncFromRow();
          if (isFinite(seg.start) && timeInput === startInput) {
            startInput.value = creatorFormatClock(seg.start);
            seg.startText = startInput.value;
          }
          if (isFinite(seg.end) && timeInput === endInput) {
            endInput.value = creatorFormatClock(seg.end);
            seg.endText = endInput.value;
          }
          creatorValidate({});
        });
      });
      [catSel, lvlSel, actSel].forEach(function (sel) {
        sel.addEventListener('change', function () {
          syncFromRow();
          creatorValidate({});
        });
      });
      noteInput.addEventListener('input', function () { syncFromRow(); });

      list.appendChild(card);
    });
  }

  function creatorUndoDelete() {
    if (!creatorLastDeleted) return;
    var at = Math.min(creatorLastDeleted.index, creatorSegments.length);
    creatorSegments.splice(at, 0, Object.assign({}, creatorLastDeleted.segment));
    creatorLastDeleted = null;
    creatorRenderSegments();
    if (creatorValidate({}).valid) {
      creatorSetStatus('Restored segment ' + (at + 1) + '.', 'ok');
    }
  }

  function creatorSeedFromBase(sourceList) {
    creatorBaseFilter = null;
    // Seed from iv itself: bundled/storage intervals carry action/tags
    // (+ possibly full segment fields), and forcing blank nudity here
    // would convert skip/mute cuts to blank on save.
    creatorSegments = sane(sourceList).map(function (iv) {
      return creatorCloneSegment(iv, true);
    });
  }

  // Lazy editor load (on first open per asset): full segments from a
  // matching importedFilters entry win; otherwise seed from baseIntervals.
  function creatorLoadEditor() {
    var seq = ++creatorLoadSeq;
    function finishLocally(storageNote) {
      if (seq !== creatorLoadSeq) return;
      creatorLoadedForAsset = assetId;
      if (creatorEls.title && !creatorTitleDirty) creatorEls.title.value = creatorDefaultTitle();
      creatorRenderSegments();
      creatorValidate({ updateStatus: false });
      if (storageNote) creatorSetStatus(storageNote, 'warning');
    }
    if (!creatorStorageAvailable()) {
      creatorSeedFromBase(baseIntervals);
      finishLocally('Storage unavailable — you can export your edits, but saving in place is off.');
      return;
    }
    try {
      chrome.storage.local.get(['importedFilters'], function (result) {
        if (seq !== creatorLoadSeq) return; // navigated away mid-load
        try {
          if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.lastError) {
            creatorSeedFromBase(baseIntervals);
            finishLocally('Storage unavailable — you can export your edits, but saving in place is off.');
            return;
          }
          result = result || {};
          var list = Array.isArray(result.importedFilters) ? result.importedFilters : [];
          var matchIdx = creatorFindImportedIndex(list, assetId);
          if (matchIdx >= 0) {
            var match = list[matchIdx] || {};
            creatorBaseFilter = Object.assign({}, match);
            var segs = null;
            if (FF && typeof FF.normalizeFilter === 'function') {
              try {
                segs = FF.normalizeFilter(Object.assign({}, match)).segments;
              } catch (e) { segs = null; }
            }
            if (!segs) {
              segs = (Array.isArray(match.segments) ? match.segments : []).map(function (s) {
                return creatorCloneSegment(s, false);
              });
            } else {
              segs = segs.map(function (s) { return creatorCloneSegment(s, false); });
            }
            creatorSegments = segs;
            if (creatorEls.title && !creatorTitleDirty) {
              creatorEls.title.value = String(match.title || creatorDefaultTitle());
            }
          } else {
            // Seed from baseIntervals: exactly what is filtering this title
            // right now (storage override already folded in by loadIntervals).
            creatorSeedFromBase(baseIntervals);
            if (creatorEls.title && !creatorTitleDirty) {
              creatorEls.title.value = creatorDefaultTitle();
            }
          }
          creatorLoadedForAsset = assetId;
          creatorRenderSegments();
          creatorValidate({});
          log('creator editor loaded', { assetId: assetId, segments: creatorSegments.length });
        } catch (e) {
          creatorSeedFromBase(baseIntervals);
          finishLocally('Storage unavailable — you can export your edits, but saving in place is off.');
        }
      });
    } catch (e) {
      creatorSeedFromBase(baseIntervals);
      finishLocally('Storage unavailable — you can export your edits, but saving in place is off.');
    }
  }

  function creatorCandidateBase(baseFilter) {
    var base = baseFilter ? Object.assign({}, baseFilter) : {};
    var typedTitle = creatorEls.title ? String(creatorEls.title.value || '').trim() : '';
    if (creatorEls.title) base.title = typedTitle || creatorDefaultTitle();
    else if (!base.title) base.title = creatorDefaultTitle();
    if (assetId) {
      base.identifiers = Object.assign({}, base.identifiers || {});
      base.identifiers[creatorServiceKey()] = assetId;
    }
    return base;
  }

  function creatorSave() {
    if (!assetId) {
      creatorSetStatus('No asset ID detected for this page, so this title cannot be saved in place. Use Export instead.', 'error');
      return;
    }
    if (creatorLoadedForAsset !== assetId) {
      creatorSetStatus('Still loading the current filter \u2014 try Save again in a moment.', 'error');
      return;
    }
    if (creatorSaving) return;
    if (!FF || typeof FF.normalizeFilter !== 'function') {
      creatorSetStatus('Filter helpers are unavailable on this page. Export is unavailable too.', 'error');
      return;
    }
    var check = creatorValidate({});
    if (!check.valid) {
      if (check.firstInvalid) {
        try { check.firstInvalid.focus(); } catch (e) { /* ignore */ }
      }
      return;
    }
    if (!creatorStorageAvailable()) {
      creatorSetStatus('Storage unavailable — export your filter instead.', 'error');
      return;
    }
    creatorSaving = true;
    if (creatorEls.saveBtn) creatorEls.saveBtn.disabled = true;
    var savingAssetId = assetId;
    var clean = creatorCleanSegments(check.segments);
    try {
      chrome.storage.local.get(['intervalsByAsset', 'importedFilters'], function (result) {
        try {
          if (savingAssetId !== assetId) { creatorSaving = false; return; } // navigated away mid-save
          if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.lastError) {
            creatorSaving = false;
            creatorValidate({ updateStatus: false });
            creatorSetStatus('Storage unavailable — export your filter instead.', 'error');
            return;
          }
          result = result || {};
          var existingByAsset = (result.intervalsByAsset && typeof result.intervalsByAsset === 'object')
            ? result.intervalsByAsset : {};
          var existingList = Array.isArray(result.importedFilters) ? result.importedFilters.slice() : [];
          var matchIdx = creatorFindImportedIndex(existingList, assetId);
          var base = creatorCandidateBase(matchIdx >= 0 ? existingList[matchIdx] : creatorBaseFilter);
          base.segments = clean;
          var normalized;
          try {
            normalized = FF.normalizeFilter(base, 'blank');
          } catch (e) {
            creatorSaving = false;
            creatorValidate({ updateStatus: false });
            creatorSetStatus('Could not save: ' + (e && e.message ? e.message : 'invalid filter'), 'error');
            return;
          }
          normalized.identifiers = Object.assign({}, normalized.identifiers || {});
          normalized.identifiers[creatorServiceKey()] = assetId;
          var byAsset = Object.assign({}, existingByAsset);
          byAsset[assetId] = normalized.segments.map(function (s) {
            var item = { start: s.start, end: s.end };
            if (Array.isArray(s.tags) && s.tags.length) item.tags = s.tags.slice();
            if (isValidPlaybackAction(s.action)) item.action = s.action;
            return item;
          });
          var newList = existingList.slice();
          if (matchIdx >= 0) newList[matchIdx] = normalized;
          else newList.push(normalized);
          chrome.storage.local.set(
            { intervalsByAsset: byAsset, importedFilters: newList },
            function () {
              creatorSaving = false;
              if (savingAssetId !== assetId) return; // write landed for the old title; don't repaint the new editor
              try {
                if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.lastError) {
                  creatorValidate({ updateStatus: false });
                  creatorSetStatus('Save failed — storage unavailable. Export your filter instead.', 'error');
                  return;
                }
                creatorBaseFilter = Object.assign({}, normalized);
                creatorSegments = normalized.segments.map(function (s) {
                  return creatorCloneSegment(s, false);
                });
                creatorLoadedForAsset = assetId;
                creatorRenderSegments();
                creatorValidate({ updateStatus: false });
                creatorSetStatus('Saved ' + normalized.segments.length + ' segment(s) \u2014 applies now', 'ok');
                log('creator filter saved', { assetId: assetId, count: normalized.segments.length });
              } catch (e) {
                creatorSaving = false;
                try { creatorValidate({ updateStatus: false }); } catch (ignored) { /* ignore */ }
                /* never throw into the page */
              }
            }
          );
        } catch (e) {
          creatorSaving = false;
          creatorValidate({ updateStatus: false });
          creatorSetStatus('Save failed — storage unavailable. Export your filter instead.', 'error');
        }
      });
    } catch (e) {
      creatorSaving = false;
      creatorValidate({ updateStatus: false });
      creatorSetStatus('Storage unavailable — export your filter instead.', 'error');
    }
  }

  function creatorExport(fmt) {
    if (creatorLoadedForAsset !== assetId) {
      creatorSetStatus('Still loading the current filter \u2014 export again in a moment.', 'error');
      return;
    }
    if (!FF || typeof FF.serializeFilter !== 'function') {
      creatorSetStatus('Filter helpers are unavailable on this page, so export is unavailable.', 'error');
      return;
    }
    var check = creatorValidate({});
    if (!check.valid) {
      creatorSetStatus('Fix the highlighted time(s) before exporting.', 'error');
      if (check.firstInvalid) {
        try { check.firstInvalid.focus(); } catch (e) { /* ignore */ }
      }
      return;
    }
    try {
      var base = creatorCandidateBase(creatorBaseFilter);
      base.segments = creatorCleanSegments(check.segments);
      var normalized = FF.normalizeFilter(base, 'blank');
      var ext = fmt === 'skp' ? '.skp' : fmt === 'mcf' ? '.mcf' : '.syft.json';
      var mime = fmt === 'json' || !fmt ? 'application/json' : 'text/plain';
      var slug = creatorSlugify(normalized.title || base.title);
      if (normalized.season != null && normalized.episode != null) {
        slug += '-s' + normalized.season + 'e' + normalized.episode;
      }
      var name = slug + ext;
      var text = FF.serializeFilter(normalized, fmt);
      var url = URL.createObjectURL(new Blob([text], { type: mime }));
      var a = creatorEl('a');
      a.href = url;
      a.download = name;
      a.style.display = 'none';
      if (creatorPanel) creatorPanel.appendChild(a);
      else if (document.body) document.body.appendChild(a);
      a.click();
      try { a.remove(); } catch (e) { /* ignore */ }
      setTimeout(function () { try { URL.revokeObjectURL(url); } catch (e) { /* ignore */ } }, 1000);
      creatorSetStatus('Exported ' + name + ' (current edits, saved or not).', 'ok');
    } catch (e) {
      creatorSetStatus('Export failed: ' + (e && e.message ? e.message : 'unknown error'), 'error');
    }
  }

  function ensureCreatorStyles() {
    try {
      if (document.getElementById('bloodclone-creator-styles')) return;
      var style = creatorEl('style');
      style.id = 'bloodclone-creator-styles';
      style.textContent = CREATOR_CSS;
      (document.head || document.documentElement).appendChild(style);
    } catch (e) { /* styles are best-effort */ }
  }

  function reparentCreatorNodes() {
    try {
      var parent = null;
      try { parent = document.fullscreenElement; } catch (e) { parent = null; }
      if (!parent) parent = document.body;
      if (!parent) return;
      if (creatorPanel && creatorPanel.parentElement !== parent) parent.appendChild(creatorPanel);
    } catch (e) { /* re-parenting is best-effort */ }
  }

  function buildCreatorPanel() {
    if (creatorPanel) return creatorPanel;
    ensureCreatorStyles();

    var panel = creatorEl('div', 'bloodclone-creator-panel');
    panel.hidden = true;
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', 'Create filter');
    panel.setAttribute('tabindex', '-1');

    var head = creatorEl('div', 'bloodclone-creator-head');
    var headLeft = creatorEl('div');
    headLeft.appendChild(creatorEl('div', 'bloodclone-creator-head-title', 'Create filter'));
    var assetLine = creatorEl('div', 'bloodclone-creator-head-sub');
    assetLine.textContent = 'Asset: ' + (assetId || 'none detected');
    headLeft.appendChild(assetLine);
    head.appendChild(headLeft);
    var closeBtn = creatorEl('button', 'bloodclone-creator-close', '\u00d7');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'Close creator panel');
    closeBtn.addEventListener('click', function () { closeCreatorPanel(); });
    head.appendChild(closeBtn);
    panel.appendChild(head);

    var body = creatorEl('div', 'bloodclone-creator-body');

    var titleLabel = creatorEl('label', 'bloodclone-creator-label', 'Title');
    titleLabel.setAttribute('for', 'bloodclone-creator-title');
    body.appendChild(titleLabel);
    var titleInput = creatorEl('input', 'bloodclone-creator-input');
    titleInput.id = 'bloodclone-creator-title';
    titleInput.type = 'text';
    titleInput.value = creatorDefaultTitle();
    titleInput.setAttribute('autocomplete', 'off');
    titleInput.addEventListener('input', function () { creatorTitleDirty = true; });
    body.appendChild(titleInput);

    var nowCard = creatorEl('div', 'bloodclone-creator-now');
    var nowMain = creatorEl('div', 'bloodclone-creator-now-main');
    nowMain.appendChild(creatorEl('span', 'bloodclone-creator-label', 'Now (content time)'));
    var nowEl = creatorEl('div', 'bloodclone-creator-now-time', '--:--:--.--');
    nowMain.appendChild(nowEl);
    nowCard.appendChild(nowMain);
    var pendingWrap = creatorEl('div', 'bloodclone-creator-pending');
    pendingWrap.appendChild(creatorEl('span', null, 'Pending start'));
    var pendingEl = creatorEl('b', null, 'No start marked');
    pendingWrap.appendChild(pendingEl);
    nowCard.appendChild(pendingWrap);
    body.appendChild(nowCard);

    body.appendChild(creatorEl('p', 'bloodclone-creator-hint',
      'Gray overlay = a segment matches here, with its would-be action. Filtering stays off while you edit \u2014 close the panel to preview the real effect.'));

    var scanSection = creatorEl('div', 'bloodclone-creator-section');
    scanSection.appendChild(creatorEl('span', 'bloodclone-creator-label', 'Scan the title'));
    var playBtn = creatorEl('button', 'bloodclone-creator-btn bloodclone-creator-wide', 'Play');
    playBtn.type = 'button';
    playBtn.setAttribute('aria-label', 'Play or pause (creator scan)');
    playBtn.addEventListener('click', function () { creatorTogglePlay(); });
    scanSection.appendChild(playBtn);

    var markRow = creatorEl('div', 'bloodclone-creator-grid2');
    var markStartBtn = creatorEl('button', 'bloodclone-creator-btn bloodclone-creator-btn--mark-start', 'Mark start');
    markStartBtn.type = 'button';
    markStartBtn.addEventListener('click', function () { creatorMarkStart(); });
    markRow.appendChild(markStartBtn);
    var markEndBtn = creatorEl('button', 'bloodclone-creator-btn bloodclone-creator-btn--mark-end', 'Mark end');
    markEndBtn.type = 'button';
    markEndBtn.addEventListener('click', function () { creatorMarkEnd(); });
    markRow.appendChild(markEndBtn);
    scanSection.appendChild(markRow);

    var stepRow = creatorEl('div', 'bloodclone-creator-grid4');
    [['-5s', -5], ['-1s', -1], ['+1s', 1], ['+5s', 5]].forEach(function (pair) {
      var btn = creatorEl('button', 'bloodclone-creator-btn bloodclone-creator-btn--step', pair[0]);
      btn.type = 'button';
      btn.setAttribute('aria-label', 'Step ' + (pair[1] > 0 ? 'forward ' : 'back ') + Math.abs(pair[1]) + ' seconds');
      btn.addEventListener('click', (function (delta) {
        return function () { creatorStep(delta); };
      }(pair[1])));
      stepRow.appendChild(btn);
    });
    scanSection.appendChild(stepRow);

    var hints = creatorEl('p', 'bloodclone-creator-hint');
    hints.appendChild(document.createTextNode('Keys while scanning: '));
    var codeTexts = [['[', ' mark start  '], [']', ' mark end  '], [',', ' step back 1s  '], ['.', ' step forward 1s']];
    codeTexts.forEach(function (pair) {
      var code = creatorEl('code', null, pair[0]);
      hints.appendChild(code);
      hints.appendChild(document.createTextNode(pair[1]));
    });
    hints.appendChild(document.createTextNode('Shortcut-only: Ctrl/Cmd+Shift+M shows or hides this panel. Marks use the player\u2019s content time, so ad breaks are already accounted for.'));
    scanSection.appendChild(hints);
    body.appendChild(scanSection);

    var segsHead = creatorEl('div', 'bloodclone-creator-segs-head');
    segsHead.appendChild(creatorEl('span', 'bloodclone-creator-segs-title', 'Segments'));
    var countEl = creatorEl('span', 'bloodclone-creator-segs-count', '');
    segsHead.appendChild(countEl);
    var undoBtn = creatorEl('button', 'bloodclone-creator-undo', 'Undo');
    undoBtn.type = 'button';
    undoBtn.hidden = true;
    undoBtn.setAttribute('aria-label', 'Undo last segment deletion');
    undoBtn.addEventListener('click', function () { creatorUndoDelete(); });
    segsHead.appendChild(undoBtn);
    body.appendChild(segsHead);

    var actionHint = creatorEl('p', 'bloodclone-creator-hint',
      'Playback honors this action: skip seeks past the segment, mute silences audio only, blank blacks the picture, blur blurs the video, fast plays it at high speed.');
    body.appendChild(actionHint);

    var list = creatorEl('div');
    body.appendChild(list);
    panel.appendChild(body);

    var foot = creatorEl('div', 'bloodclone-creator-foot');
    var statusEl = creatorEl('div', 'bloodclone-creator-status');
    statusEl.setAttribute('aria-live', 'polite');
    statusEl.setAttribute('aria-atomic', 'true');
    foot.appendChild(statusEl);

    var saveBtn = creatorEl('button', 'bloodclone-creator-btn bloodclone-creator-btn--primary bloodclone-creator-wide', 'Save filter');
    saveBtn.type = 'button';
    saveBtn.setAttribute('aria-label', 'Save this filter for the current title');
    saveBtn.addEventListener('click', function () { creatorSave(); });
    foot.appendChild(saveBtn);

    var exportLabel = creatorEl('span', 'bloodclone-creator-export-label', 'Export current edits');
    foot.appendChild(exportLabel);
    var exportRow = creatorEl('div', 'bloodclone-creator-export-row');
    [['json', '.syft.json', 'Export as Syft JSON'],
      ['skp', '.skp', 'Export as VideoSkip skp'],
      ['mcf', '.mcf', 'Export as MovieContentFilter mcf']].forEach(function (spec) {
      var btn = creatorEl('button', 'bloodclone-creator-btn', spec[1]);
      btn.type = 'button';
      btn.setAttribute('aria-label', spec[2]);
      btn.addEventListener('click', (function (fmt) {
        return function () { creatorExport(fmt); };
      }(spec[0])));
      exportRow.appendChild(btn);
    });
    foot.appendChild(exportRow);
    panel.appendChild(foot);

    creatorPanel = panel;
    creatorEls = {
      asset: assetLine, title: titleInput, now: nowEl, pending: pendingEl,
      playBtn: playBtn, markStartBtn: markStartBtn, markEndBtn: markEndBtn,
      list: list, count: countEl, undoBtn: undoBtn,
      status: statusEl, saveBtn: saveBtn, closeBtn: closeBtn
    };
    creatorUpdatePendingReadout();
    return panel;
  }

  function openCreatorPanel() {
    try {
      creatorOpen = true;
      buildCreatorPanel();
      if (creatorEls.asset) {
        creatorEls.asset.textContent = 'Asset: ' + (assetId || 'none detected');
      }
      if (creatorPanel) creatorPanel.hidden = false;
      reparentCreatorNodes();
      creatorLastReadoutMs = 0;
      updateCreatorReadout(lastContentT);
      creatorUpdatePlayButton();
      creatorUpdatePendingReadout();
      if (creatorLoadedForAsset !== assetId) {
        creatorLoadEditor();
      } else {
        creatorRenderSegments();
        creatorValidate({ updateStatus: false });
      }
      try { if (creatorPanel) creatorPanel.focus(); } catch (e) { /* ignore */ }
      log('creator panel opened', { assetId: assetId });
    } catch (e) { log('creator panel open failed', e); }
  }

  function closeCreatorPanel() {
    var hadFocusInside = false;
    try {
      hadFocusInside = !!(creatorPanel && document.activeElement &&
        creatorPanel.contains(document.activeElement));
    } catch (e) { /* ignore */ }
    creatorOpen = false;
    pendingStart = null;
    creatorUpdatePendingReadout();
    try {
      // Shortcut-only: nothing outside the panel to return focus to, so
      // drop focus from the closing panel (reopening refocuses it).
      if (hadFocusInside && document.activeElement && document.activeElement.blur) {
        try { document.activeElement.blur(); } catch (e) { /* ignore */ }
      }
      if (creatorPanel) creatorPanel.hidden = true;
      reparentCreatorNodes();
    } catch (e) { /* ignore */ }
  }

  function toggleCreatorPanel() {
    if (creatorOpen) closeCreatorPanel();
    else openCreatorPanel();
  }

  function resetCreatorForNavigation() {
    creatorLoadSeq++; // any in-flight editor load now lands stale and is dropped
    creatorSegments = [];
    creatorBaseFilter = null;
    pendingStart = null;
    creatorLastDeleted = null;
    creatorLoadedForAsset = {};
    creatorTitleDirty = false;
    creatorSetStatus('', '');
    try {
      if (creatorEls.title) creatorEls.title.value = '';
    } catch (e) { /* ignore */ }
    closeCreatorPanel();
    try { creatorRenderSegments(); } catch (e) { /* ignore */ }
  }

  function creatorIsTypingTarget(el) {
    if (!el) return false;
    try {
      var tag = el.tagName ? String(el.tagName).toUpperCase() : '';
      return tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || !!el.isContentEditable;
    } catch (e) {
      return false;
    }
  }

  function creatorOnKeyDown(e) {
    try {
      var key = e && e.key ? String(e.key) : '';
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && (key === 'm' || key === 'M')) {
        e.preventDefault();
        toggleCreatorPanel();
        return;
      }
      if (!creatorOpen || e.ctrlKey || e.metaKey || e.altKey) return;
      if (creatorIsTypingTarget(document.activeElement) || creatorIsTypingTarget(e.target)) return;
      if (key === '[') { e.preventDefault(); creatorMarkStart(); }
      else if (key === ']') { e.preventDefault(); creatorMarkEnd(); }
      else if (key === ',') { e.preventDefault(); creatorStep(-1); }
      else if (key === '.') { e.preventDefault(); creatorStep(1); }
    } catch (err) { /* keyboard aids are best-effort */ }
  }

  function initCreator() {
    // Shortcut-only: install the toggle listener now; styles and the panel
    // DOM itself are built lazily on first open (buildCreatorPanel).
    if (!creatorWired) {
      creatorWired = true;
      try {
        document.addEventListener('keydown', creatorOnKeyDown, false);
      } catch (e) { /* ignore */ }
    }
  }

  // ---------------------------------------------------------------- test mode ---------------------------------------------------------
  // ?bloodclone-test (or &bloodclone-test): once playback is actually
  // running at a positive position (i.e. after Peacock's resume-seek),
  // black out [now+8, now+28] in addition to real intervals, exactly once
  // per page load. Anchoring on readyState alone would expire instantly
  // when currentTime is still 0 before the resume seek lands.
  function maybeCreateTestInterval(contentT) {
    if (testCreated || !videoEl || videoEl.paused || videoEl.currentTime <= 0) return;
    var search = '';
    try { search = location.search || ''; } catch (e) { return; }
    if (search.indexOf(TEST_PARAM) === -1) return;
    // Anchor in content time so the test window survives ad mapping.
    var now = (typeof contentT === 'number' && isFinite(contentT)) ? contentT : videoEl.currentTime;
    var start = now + 8;
    testInterval = { start: start, end: now + 28 };
    testCreated = true; // once per page load, even across SPA navigations
    recomputeIntervals();
    log('test interval created', { assetId: assetId, start: testInterval.start, end: testInterval.end });
  }

  // ---- main loop ---------------------------------------------------------
  function tick() {
    requestAnimationFrame(tick);
    try {
      if (!videoEl || !videoEl.isConnected) {
        var wasActionNoVideo = currentAction !== null;
        teardownActionEffects(); // idempotent; restores on the (detached) element if we held state
        if (wasActionNoVideo) log('inactive (no video)');
        return;
      }
      if (videoEl.ended) {
        var wasActionEnded = currentAction !== null;
        teardownActionEffects();
        if (wasActionEnded) log('inactive (ended)', { t: videoEl.currentTime });
        return;
      }

      // If the attached element is (or became) invisible while a larger
      // player exists -- e.g. a hidden preload <video> swapped for the
      // real one without a DOM mutation we observed -- re-attach.
      var vr0 = videoEl.getBoundingClientRect();
      if (vr0.width === 0 || vr0.height === 0) {
        var better = findVideo();
        if (better && better !== videoEl) attachVideo(better);
      }

      ensureOverlay();
      positionOverlay();

      // Map player time -> content time through any ad pods (core.js).
      var seekedNow = pendingSeek;
      pendingSeek = false;
      var mapped = mapper ? mapper.update({
        playerT: videoEl.currentTime,
        wallT: (typeof performance !== 'undefined' && performance.now) ? performance.now() / 1000 : null,
        playing: !videoEl.paused,
        ad: cachedAd,
        seeked: seekedNow
      }) : null;
      var contentT = mapped ? mapped.contentT : videoEl.currentTime;
      lastContentT = contentT;
      updateCreatorReadout(contentT); // throttled inside; no-ops while closed
      if (mapped && mapped.resynced) {
        log('mapper resync (unexplained discontinuity)', { offset: mapped.offset, contentT: contentT });
      }
      maybeCreateTestInterval(contentT);

      // Fail policy: unknown position on a known/filtered asset -> fail
      // BLACK (a leaked frame is the failure we exist to prevent). No
      // intervals for this asset -> fail open, never black out a movie
      // we have no data for. Paused-inside-segment keeps its action
      // applied: the still frame itself is the leak. Creator mode
      // suspends all of it (desired null -> teardown restores) so the
      // maker can see the exact scene being marked.
      var unknown = typeof contentT !== 'number' || !isFinite(contentT);
      var matched = null;
      var desired = null;
      if (!creatorOpen) {
        if (unknown) {
          desired = intervals.length > 0 ? 'blank' : null;
        } else {
          matched = activeSegmentAt(contentT);
          desired = matched ? normalizedPlaybackAction(matched.action) : null;
        }
      }
      var desiredKey = desired
        ? desired + '|' + (matched ? (matched.start + '|' + matched.end) : 'unknown')
        : null;
      if (desiredKey !== currentActionKey) {
        // Transition (enter/leave/switch segment or action): restore the
        // previous effects first, then apply the new action. Null desired
        // (outside any segment, creator open, unknown+unfiltered) is a
        // pure teardown.
        teardownActionEffects();
        if (desired) {
          currentAction = desired;
          currentActionKey = desiredKey;
          applyActionEffects(desired, matched, desiredKey);
          log('action', { action: desired, t: contentT, playerT: videoEl.currentTime, unknown: unknown, assetId: assetId });
        } else {
          log('inactive', { t: contentT });
        }
      } else if (desired) {
        maintainActionEffects();
      }
      if (creatorOpen) {
        // Indicator runs AFTER the transition/teardown handling above.
        // Handoff on panel close is seamless for the same reason: the
        // frame creatorOpen flips false, desired becomes the real action,
        // desiredKey differs from the null key, teardown resets the
        // overlay to black and clears indicator state, and the real
        // action applies -- all before this line is reached, and the
        // indicator (creatorOpen-gated) never runs again that frame.
        updateCreatorIndicator(contentT);
      }
    } catch (e) { /* swallow: never throw into the page, no per-frame logs */ }
  }

  // ---- video discovery: polling + MutationObserver -----------------------
  // Pick the LARGEST visible <video>, not the first: the Disney+ player
  // keeps a hidden 0x0 preload <video> first in the DOM (verified live
  // 2026-12-28 on Agents of S.H.I.E.L.D. playback), and querySelector
  // would attach the overlay to that instead of the real player.
  function findVideo() {
    try {
      var vids = document.querySelectorAll('video');
      var best = null;
      var bestArea = -1;
      for (var i = 0; i < vids.length; i++) {
        var r = vids[i].getBoundingClientRect();
        var area = r.width * r.height;
        if (area > bestArea) { bestArea = area; best = vids[i]; }
      }
      return best;
    } catch (e) { return null; }
  }

  function attachVideo(v) {
    if (!v || videoEl === v) return;
    teardownActionEffects(); // restore muted/filter/rate/tracks on the OLD element before swapping
    videoEl = v;
    // PiP renders the raw <video> without our overlay -- a visual bypass.
    // Prevent it where the platform honours disablePictureInPicture;
    // where it does not, the enterpictureinpicture listener below at
    // least logs the bypass. Casting to a remote device cannot be
    // prevented from a content script either way (see README).
    try { v.disablePictureInPicture = true; } catch (e) { /* ignore */ }
    try {
      if (!v.dataset.bloodcloneWired) {
        v.dataset.bloodcloneWired = '1';
        v.addEventListener('seeked', function () { pendingSeek = true; });
        v.addEventListener('enterpictureinpicture', function () {
          log('WARNING picture-in-picture entered: overlay bypassed');
        });
      }
    } catch (e) { /* ignore */ }
    if (overlay) { // stale overlay belongs to the previous player's container
      try { overlay.remove(); } catch (e) { /* ignore */ }
      overlay = null;
    }
    log('video found', { assetId: assetId });
    ensureOverlay();
    maybeCreateTestInterval();
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function startVideoWatch() {
    var existing = findVideo();
    if (existing) attachVideo(existing);
    if (!existing && pollTimer === null) {
      pollTimer = setInterval(function () {
        var v = findVideo();
        if (v) {
          attachVideo(v);
          stopPolling();
        }
      }, 250);
    }
    if (!observer && typeof MutationObserver !== 'undefined' && document.documentElement) {
      observer = new MutationObserver(function () {
        var v = findVideo();
        if (v && v !== videoEl) {
          attachVideo(v);
          stopPolling();
        } else if (!v && videoEl && !videoEl.isConnected) {
          teardownActionEffects();
          videoEl = null;
          if (overlay) {
            try { overlay.remove(); } catch (e) { /* ignore */ }
            overlay = null;
          }
        }
      });
      observer.observe(document.documentElement, { childList: true, subtree: true });
    }
  }

  // ---- SPA navigation ----------------------------------------------------
  // The Peacock player page persists across in-player navigations, so poll
  // location.href once a second and re-resolve asset + video on change.
  function resetForNavigation() {
    resetCreatorForNavigation(); // panel closes cleanly
    teardownActionEffects(); // restore muted/filter/rate/tracks on the old element before dropping it
    videoEl = null;
    pendingSeek = false;
    cachedAd = false;
    sliderEl = null;
    creatorPresentationDuration = NaN; // per-title; stale slider max must not bound the next asset
    lastContentT = null;
    lastSliderVal = null;
    sliderStalePolls = 0;
    lastPollPlayerT = null;
    lastPollWallT = null;
    remainEl = null;
    lastRemainText = null;
    if (mapper) mapper.reset(); // ad offset is per-asset/playback session
    testInterval = null; // old test window is meaningless for a new asset;
    // testCreated stays true: the test interval is created once per page load
    recomputeIntervals();
    if (overlay) {
      try { overlay.remove(); } catch (e) { /* ignore */ }
      overlay = null;
    }
    assetId = parseAssetId(location.pathname);
    try { delete document.documentElement.dataset.bloodcloneFilter; } catch (e) { /* ignore */ }
    log('urlchange / re-init', { href: location.href, assetId: assetId });
    loadIntervals(function () { startVideoWatch(); });
  }

  setInterval(function () {
    try {
      if (location.href !== lastHref) {
        lastHref = location.href;
        resetForNavigation();
      }
    } catch (e) { /* ignore */ }
  }, 1000);

  // ---- storage changes ---------------------------------------------------
  try {
    if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.onChanged) {
      chrome.storage.onChanged.addListener(function (changes, areaName) {
        if (areaName === 'local' && changes && changes.intervalsByAsset) {
          loadIntervals();
        }
      });
    }
  } catch (e) { /* storage is optional */ }

  // ---- init --------------------------------------------------------------
  function init() {
    assetId = parseAssetId(location.pathname);
    log('init', { href: location.href, assetId: assetId });
    loadIntervals();
    startVideoWatch();
    initCreator(); // shortcut-only creator mode; panel/editor state load lazily on open
    // Refresh the ad signal twice a second (mapper boundary error stays
    // well inside PAD) and re-parent the overlay on fullscreen changes.
    setInterval(function () { probeAdSignal(); pollSlider(); }, 500);
    try {
      document.addEventListener('fullscreenchange', function () {
        if (videoEl) { ensureOverlay(); positionOverlay(); }
        reparentCreatorNodes();
      });
    } catch (e) { /* ignore */ }
    if (!rafStarted) {
      rafStarted = true;
      requestAnimationFrame(tick);
    }
  }

  try {
    init();
  } catch (e) {
    try { console.debug('[bloodclone]', 'init failed', e); } catch (ignored) { /* ignore */ }
  }
})();
