// BloodClone Overlay -- prototype content script (MV3, vanilla JS).
//
// Blacks out + mutes the streaming <video> (Peacock/Disney+/Hulu)
// during precomputed nudity intervals (content-time seconds, see
// intervals.js). No network requests,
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
  var TEST_PARAM = 'bloodclone-test';

  var assetId = null;
  var baseIntervals = []; // bundled or storage-override intervals for assetId
  var hasFilterList = false; // a list exists for assetId (bundled and/or storage), even if empty
  var intervals = [];     // baseIntervals + optional one-off test interval
  var testInterval = null;
  var testCreated = false; // guard: create the test interval only once per page load

  var videoEl = null;
  var overlay = null;
  var isActive = false;
  var savedMuted = null; // null = we did not change muted; boolean = value to restore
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
  var lastContentT = null;    // last mapped content time (seed drift check)
  var lastSliderVal = null;   // last seen aria-valuenow (freshness gate)
  var sliderStalePolls = 0;   // consecutive polls with unchanged valuenow
  var lastPollPlayerT = null; // playerT at previous poll (seed compensation)
  var lastPollWallT = null;   // performance.now() at previous poll
  var remainEl = null;        // cached remaining-time readout element
  var lastRemainText = null;  // last seen remaining-time text
  var savedTrackModes = null; // [{track, mode}] while we hide text tracks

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
  // asset when it holds a non-empty array for the current asset.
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
      baseIntervals = stored.length > 0 ? stored : bundled;
      hasFilterList = hasList;
      recomputeIntervals();
      log('intervals loaded', {
        assetId: assetId,
        count: baseIntervals.length,
        intervals: baseIntervals,
        source: stored.length > 0 ? 'storage' : 'bundled'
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

  // ---- interval check ----------------------------------------------------
  // t is CONTENT time (post ad-mapping), not video.currentTime.
  function isIntervalActive(t) {
    if (CORE) return CORE.isIntervalActiveAt(t, intervals, PAD);
    return intervals.some(function (iv) {
      return t >= iv.start - PAD && t <= iv.end + PAD;
    });
  }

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
  // inside a blackout. Hide all text tracks while active, restore after.
  // (Players using DOM-rendered captions instead of textTracks may still
  // leak caption text -- see README limitations.)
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

  // ---- overlay -----------------------------------------------------------
  function createOverlay() {
    var el = document.createElement('div');
    el.id = 'bloodclone-overlay';
    el.style.background = '#000';
    el.style.pointerEvents = 'none';
    el.style.zIndex = '2147483647';
    el.style.display = 'none';
    return el;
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

  function restoreAudio() {
    // Only restore if we were the ones who muted it.
    if (savedMuted !== null && videoEl) {
      try { videoEl.muted = savedMuted; } catch (e) { /* ignore */ }
    }
    savedMuted = null;
  }

  // ---- test mode ---------------------------------------------------------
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
        if (isActive) {
          isActive = false;
          hideOverlay();
          restoreAudio();
          restoreTextTracks();
          log('inactive (no video)');
        }
        return;
      }
      if (videoEl.ended) {
        if (isActive) {
          isActive = false;
          log('inactive (ended)', { t: videoEl.currentTime });
        }
        hideOverlay();
        restoreAudio();
        restoreTextTracks();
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
      if (mapped && mapped.resynced) {
        log('mapper resync (unexplained discontinuity)', { offset: mapped.offset, contentT: contentT });
      }
      maybeCreateTestInterval(contentT);

      // Fail policy: unknown position on a known/filtered asset -> fail
      // BLACK (a leaked frame is the failure we exist to prevent). No
      // intervals for this asset -> fail open, never black out a movie
      // we have no data for. Paused-inside-interval stays blacked out:
      // the still frame itself is the leak.
      var unknown = typeof contentT !== 'number' || !isFinite(contentT);
      var active = unknown ? intervals.length > 0 : isIntervalActive(contentT);
      if (active && !isActive) {
        isActive = true;
        if (!videoEl.muted) {
          savedMuted = videoEl.muted; // false
          videoEl.muted = true;
        }
        hideTextTracks();
        if (overlay) overlay.style.display = 'block';
        positionOverlay();
        log('active (blackout + mute)', { t: contentT, playerT: videoEl.currentTime, unknown: unknown, assetId: assetId });
      } else if (!active && isActive) {
        isActive = false;
        hideOverlay();
        restoreAudio();
        restoreTextTracks();
        log('inactive', { t: contentT });
      } else if (active && overlay) {
        overlay.style.display = 'block';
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
    if (videoEl && savedMuted !== null) {
      try { videoEl.muted = savedMuted; } catch (e) { /* ignore */ }
      savedMuted = null;
    }
    videoEl = v;
    isActive = false;
    restoreTextTracks();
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
          log('WARNING picture-in-picture entered: overlay bypassed while muted audio still applies');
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
          videoEl = null;
          isActive = false;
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
    if (videoEl && savedMuted !== null) {
      try { videoEl.muted = savedMuted; } catch (e) { /* ignore */ }
      savedMuted = null;
    }
    videoEl = null;
    isActive = false;
    restoreTextTracks();
    pendingSeek = false;
    cachedAd = false;
    sliderEl = null;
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
    // Refresh the ad signal twice a second (mapper boundary error stays
    // well inside PAD) and re-parent the overlay on fullscreen changes.
    setInterval(function () { probeAdSignal(); pollSlider(); }, 500);
    try {
      document.addEventListener('fullscreenchange', function () {
        if (videoEl) { ensureOverlay(); positionOverlay(); }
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
