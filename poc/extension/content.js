// BloodClone Overlay -- prototype content script (MV3, vanilla JS).
//
// Blacks out + mutes the Peacock <video> during precomputed nudity
// intervals (content-time seconds, see intervals.js). No network requests,
// no external dependencies. Everything is wrapped so this script never
// throws into the page.
//
// TODO(ad-pod mapping): Peacock ad pods break the correspondence between
// video.currentTime and movie content time. The single isIntervalActive(t)
// helper below is where an ad/content-time mapper would plug in later;
// reading currentTime every animation frame already re-syncs after seeks.
(function () {
  'use strict';

  var PAD = 1.0; // seconds of padding applied on both sides of each interval
  var TEST_PARAM = 'bloodclone-test';

  var assetId = null;
  var baseIntervals = []; // bundled or storage-override intervals for assetId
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

  function log() {
    try {
      var args = ['[bloodclone]'];
      for (var i = 0; i < arguments.length; i++) args.push(arguments[i]);
      console.debug.apply(console, args);
    } catch (e) { /* never throw into the page */ }
  }

  // ---- asset id ----------------------------------------------------------
  // Peacock URL shapes seen so far:
  //   /watch/playback/vod/_/<uuid>
  //   /watch/asset/movies/<slug>/<uuid>
  //   /watch/asset/tv/<slug>/<uuid>
  // Generic rule: first UUID-like path segment wins.
  function parseAssetId(pathname) {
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
  function loadIntervals(done) {
    var bundled = sane(lookupAsset(globalThis.BLOODCLONE_INTERVALS, assetId));
    function apply(storageList) {
      var stored = sane(storageList);
      baseIntervals = stored.length > 0 ? stored : bundled;
      recomputeIntervals();
      log('intervals loaded', {
        assetId: assetId,
        count: baseIntervals.length,
        intervals: baseIntervals,
        source: stored.length > 0 ? 'storage' : 'bundled'
      });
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
  // Single helper where ad-pod content-time mapping would later plug in.
  function isIntervalActive(t) {
    return intervals.some(function (iv) {
      return t >= iv.start - PAD && t <= iv.end + PAD;
    });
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
      if (parent) {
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
  function maybeCreateTestInterval() {
    if (testCreated || !videoEl || videoEl.paused || videoEl.currentTime <= 0) return;
    var search = '';
    try { search = location.search || ''; } catch (e) { return; }
    if (search.indexOf(TEST_PARAM) === -1) return;
    var start = videoEl.currentTime + 8;
    testInterval = { start: start, end: videoEl.currentTime + 28 };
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
          log('inactive (no video)');
        }
        return;
      }
      if (videoEl.paused || videoEl.ended) {
        if (isActive) {
          isActive = false;
          log('inactive (paused/ended)', { t: videoEl.currentTime });
        }
        hideOverlay();
        restoreAudio();
        return;
      }

      ensureOverlay();
      positionOverlay();
      maybeCreateTestInterval();

      var t = videoEl.currentTime;
      var active = isIntervalActive(t);
      if (active && !isActive) {
        isActive = true;
        if (!videoEl.muted) {
          savedMuted = videoEl.muted; // false
          videoEl.muted = true;
        }
        if (overlay) overlay.style.display = 'block';
        positionOverlay();
        log('active (blackout + mute)', { t: t, assetId: assetId });
      } else if (!active && isActive) {
        isActive = false;
        hideOverlay();
        restoreAudio();
        log('inactive', { t: t });
      } else if (active && overlay) {
        overlay.style.display = 'block';
      }
    } catch (e) { /* swallow: never throw into the page, no per-frame logs */ }
  }

  // ---- video discovery: polling + MutationObserver -----------------------
  function findVideo() {
    try { return document.querySelector('video'); } catch (e) { return null; }
  }

  function attachVideo(v) {
    if (!v || videoEl === v) return;
    if (videoEl && savedMuted !== null) {
      try { videoEl.muted = savedMuted; } catch (e) { /* ignore */ }
      savedMuted = null;
    }
    videoEl = v;
    isActive = false;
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
    testInterval = null; // old test window is meaningless for a new asset;
    // testCreated stays true: the test interval is created once per page load
    recomputeIntervals();
    if (overlay) {
      try { overlay.remove(); } catch (e) { /* ignore */ }
      overlay = null;
    }
    assetId = parseAssetId(location.pathname);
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
