"""Integration tests for the control-path optimizations.

Starts the real ThreadingHTTPServer + Handler.handle() on an
ephemeral localhost port with CDP stubbed at the control_server
seams (page_ws / CDP class / _ax_clock_now):

- STATE evals return canned JSON instantly via FakeCDP.
- The AX fetch (_ax_clock_now) is slowed to 0.8s and counted, so
  single-flight / stale-while-revalidate behavior is observable
  through real HTTP responses (ax_fetches / ax_age_s counters and
  per-request latency).
"""

import asyncio
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "control_server",
    Path(__file__).resolve().parent / "control_server.py")
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

EP1 = "https://www.disneyplus.com/play/11111111-1111-4111-8111-111111111111"
EP1_UUID = "11111111-1111-4111-8111-111111111111"
EP2_UUID = "22222222-2222-4222-8222-222222222222"
# Production EPISODES is empty (no titles verified); stub a synthetic
# verified set so the canned EP1 state enriches as episode 1.
cs.EPISODES = {
    1: (EP1_UUID, "Ep1", 3072),
    2: (EP2_UUID, "Ep2", 2762),
}
PEACOCK_UUID = "602fd345-3ad6-33fd-a70d-a0e059b8d38a"
PEACOCK_URL = ("https://www.peacocktv.com/watch/asset/movies/oppenheimer/"
               + PEACOCK_UUID)
# The asset DETAIL page above autoplays its trailer hero; library
# playback must navigate to the direct player URL instead.
PEACOCK_PLAY_URL = ("https://www.peacocktv.com/watch/playback/vod/_/"
                    + PEACOCK_UUID)
UNKNOWN_UUID = "11111111-1111-1111-1111-111111111111"
CANNED_STATE = {"paused": False, "t": 300.0, "dur": 500.0, "rate": 4.0,
                "url": EP1, "pres_now": None, "pres_max": None,
                "title": "Test Show | Disney+"}
AX_STUB_S = 0.8


def _orig(name):
    return getattr(cs, name, None)


class ControlPerfTestBase(unittest.TestCase):
    def setUp(self):
        self._orig_cdp = cs.CDP
        self._orig_page_ws = cs.page_ws
        self._orig_ax_now = cs._ax_clock_now
        self._orig_fetch = cs.fetch_ax_clock
        self._orig_unstick = cs._maybe_unstick
        self._orig_jw_fetch = cs._jw_fetch_catalogue

        self.ax_calls = 0
        self.page_ws_calls = 0
        self.fetch_ax_clock_calls = 0
        self.cdp_sessions = 0
        self.ax_returns_none = False
        self._count_lock = threading.Lock()
        canned = dict(CANNED_STATE)
        self.canned_state = canned

        test = self

        class FakeCDP:
            def __init__(self, url):
                self.url = url

            async def __aenter__(self):
                with test._count_lock:
                    test.cdp_sessions += 1
                return self

            async def __aexit__(self, *exc):
                return False

            async def call(self, method, **params):
                return {}

            async def eval(self, expr):
                if expr == cs.STATE_EXPR:
                    return json.dumps(canned)
                return "ok"

        async def fake_ax_now():
            with test._count_lock:
                test.ax_calls += 1
            await asyncio.sleep(AX_STUB_S)
            if test.ax_returns_none:
                # Players without AX clock nodes (e.g. Peacock):
                # every fetch parses to None.
                return None, None, None
            # ax position 1000 at video t_mid 300 (matches canned t).
            return 1000.0, 300.0, 300.0

        def fake_page_ws():
            with test._count_lock:
                test.page_ws_calls += 1
            return "ws://127.0.0.1/fake"

        def counting_fetch_ax_clock():
            with test._count_lock:
                test.fetch_ax_clock_calls += 1
            return self._orig_fetch()

        cs.CDP = FakeCDP
        cs.page_ws = fake_page_ws
        cs._ax_clock_now = fake_ax_now
        cs.fetch_ax_clock = counting_fetch_ax_clock
        # The canned state names a Disney+ show, so _enrich kicks a
        # catalogue refresh on cache miss: stub JW (never call it
        # live in tests) with an instant empty catalogue.
        cs._jw_fetch_catalogue = lambda cleaned_title: []
        # Canned t is frozen; keep the (separately tested) stall
        # watchdog from spawning a real reload thread mid-suite.
        cs._maybe_unstick = lambda state: None
        self._fake_cdp = FakeCDP

        self._reset_server_state()

        # socketserver's default listen backlog (5) is smaller than
        # the 16-way bursts below and intermittently resets connects.
        class _Server(ThreadingHTTPServer):
            request_queue_size = 64
            daemon_threads = True

        self.server = _Server(("127.0.0.1", 0), cs.Handler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._server_thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self._server_thread.start()

    def _reset_server_state(self):
        with cs._AX_COND:
            cs._AX_CACHE.update({"ax": None, "t_mid": None, "t2": None,
                                 "wall": 0.0, "prev_ax": None})
            cs._AX_FETCHING = False
            cs._AX_FETCH_COUNT = 0
            cs._AX_COND.notify_all()
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None
        with cs._SERVE_LOCK:
            cs._SERVE.update({"mode": "player", "manual": False,
                              "was_active": False})
        with cs._CATALOGUE_LOCK:
            cs._CATALOGUE.clear()
            cs._CATALOGUE_FETCHING.clear()
        cs._PAGE_WS_CACHE["url"] = None
        cs.DESIRED_RATE = 4.0
        cs._STALL.update({"t": None, "since": 0.0, "last_reload": 0.0})

    def tearDown(self):
        self._wait_until(lambda: not cs._AX_FETCHING, timeout=3)
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            cs.CDP = self._orig_cdp
            cs.page_ws = self._orig_page_ws
            cs._ax_clock_now = self._orig_ax_now
            cs.fetch_ax_clock = self._orig_fetch
            cs._jw_fetch_catalogue = self._orig_jw_fetch
            cs._maybe_unstick = self._orig_unstick
            self._reset_server_state()

    # -- HTTP helpers -------------------------------------------------
    def _request(self, path, method="GET"):
        t0 = time.perf_counter()
        attempts = 3 if method == "GET" else 1  # GETs are idempotent
        for attempt in range(attempts):
            req = urllib.request.Request(
                self.base + path,
                data=b"" if method == "POST" else None,
                method=method)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    body = json.loads(r.read().decode())
                    status = r.status
                break
            except urllib.error.HTTPError as exc:
                body = json.loads(exc.read().decode())
                status = exc.code
                break
            except (urllib.error.URLError, OSError):
                if attempt + 1 >= attempts:
                    raise
                time.sleep(0.05 * (attempt + 1))  # connect churn retry
        return {"status": status, "body": body,
                "elapsed": time.perf_counter() - t0}

    def _burst(self, n, path="/state"):
        with ThreadPoolExecutor(max_workers=n) as ex:
            return list(ex.map(lambda _i: self._request(path), range(n)))

    @staticmethod
    def _wait_until(pred, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.02)
        return pred()

    # -- (a) cold concurrent burst: one shared AX fetch ---------------
    def test_cold_concurrent_burst_single_flight(self):
        results = self._burst(16)
        elapsed = [r["elapsed"] for r in results]
        print(f"\n[cold burst] n=16 ax_calls={self.ax_calls} "
              f"elapsed min={min(elapsed):.3f} max={max(elapsed):.3f}")
        for r in results:
            self.assertEqual(r["status"], 200)
            self.assertTrue(r["body"]["ok"])
            self.assertEqual(r["body"]["ax_fetches"], 1)
            self.assertIsNotNone(r["body"]["ax_age_s"])
        # All 16 shared ONE cold fetch (no stampede).
        self.assertEqual(self.ax_calls, 1)

    # -- (a2) stale-served burst: fast, one background refresh --------
    def test_stale_burst_served_immediately_one_bg_refresh(self):
        prime = self._request("/state")
        self.assertEqual(prime["status"], 200)
        self.assertEqual(self.ax_calls, 1)

        # Age the cache beyond the TTL so the next burst is stale-served.
        with cs._AX_COND:
            cs._AX_CACHE["wall"] = time.monotonic() - 100.0

        start = time.perf_counter()
        results = self._burst(16)
        burst_wall = time.perf_counter() - start
        elapsed = [r["elapsed"] for r in results]
        print(f"\n[stale burst] n=16 ax_calls_at_burst_end={self.ax_calls} "
              f"wall={burst_wall:.3f} max_elapsed={max(elapsed):.3f}")
        for r in results:
            self.assertEqual(r["status"], 200)
            self.assertTrue(r["body"]["ok"])
            self.assertIsNotNone(r["body"]["ax_age_s"])
            # Stale served, not blocking on the 0.8s stub fetch.
            self.assertLess(r["elapsed"], 0.5)

        # Exactly one background refresh was kicked and it lands.
        self.assertTrue(self._wait_until(
            lambda: self.ax_calls == 2 and not cs._AX_FETCHING))
        self.assertEqual(self.ax_calls, 2)
        # page_ws discovery was cached: one lookup across all requests.
        self.assertEqual(self.page_ws_calls, 1)

    # -- (b) sequential within TTL: no extra AX fetches ---------------
    def test_sequential_within_ttl_no_extra_fetch(self):
        prime = self._request("/state")
        self.assertEqual(prime["body"]["ax_fetches"], 1)
        for _ in range(3):
            r = self._request("/state")
            self.assertEqual(r["status"], 200)
            self.assertEqual(r["body"]["ax_fetches"], 1)
            self.assertLess(r["body"]["ax_age_s"], cs._AX_TTL_S)
            self.assertLess(r["elapsed"], 0.5)
        self.assertEqual(self.ax_calls, 1)
        print(f"\n[sequential] ax_calls={self.ax_calls} "
              f"last_ax_age_s={r['body']['ax_age_s']:.3f}")

    # -- (b2) AX returns None (Peacock-like): negative caching ---------
    def test_none_ax_sequential_negative_cached(self):
        self.ax_returns_none = True
        results = [self._request("/state") for _ in range(4)]
        print(f"\n[none-ax sequential] ax_calls={self.ax_calls} "
              f"elapsed={[round(r['elapsed'], 3) for r in results]}")
        for r in results:
            self.assertEqual(r["status"], 200)
            self.assertTrue(r["body"]["ok"])
            self.assertIsNone(r["body"]["abs_t"])  # unanchored is fine
            self.assertIsNotNone(r["body"]["ax_age_s"])  # attempt recorded
            self.assertEqual(r["body"]["ax_fetches"], 1)
        # Exactly one AX attempt total (no seed+state double fetch,
        # no per-poll refetch); only the first poll paid the stub cost.
        self.assertEqual(self.ax_calls, 1)
        self.assertGreaterEqual(results[0]["elapsed"], 0.5)
        for r in results[1:]:
            self.assertLess(r["elapsed"], 0.5)

    def test_none_ax_burst_after_priming_fast(self):
        self.ax_returns_none = True
        prime = self._request("/state")
        self.assertEqual(prime["status"], 200)
        self.assertEqual(self.ax_calls, 1)

        results = self._burst(12)
        elapsed = [r["elapsed"] for r in results]
        print(f"\n[none-ax primed burst] n=12 ax_calls={self.ax_calls} "
              f"max_elapsed={max(elapsed):.3f}")
        for r in results:
            self.assertEqual(r["status"], 200)
            self.assertTrue(r["body"]["ok"])
            self.assertIsNotNone(r["body"]["ax_age_s"])
            self.assertEqual(r["body"]["ax_fetches"], 1)
            self.assertLess(r["elapsed"], 0.5)
        # No ageing simulated: no refetch, no background refresh.
        self.assertEqual(self.ax_calls, 1)

    def test_none_ax_cold_burst_single_attempt(self):
        # Regression for the live queueing bug: cold concurrent
        # waiters must share the one failed attempt, not re-leader
        # serially (fetches 12->22, latency staircase).
        self.ax_returns_none = True
        results = self._burst(12)
        elapsed = [r["elapsed"] for r in results]
        print(f"\n[none-ax cold burst] n=12 ax_calls={self.ax_calls} "
              f"elapsed min={min(elapsed):.3f} max={max(elapsed):.3f}")
        for r in results:
            self.assertEqual(r["status"], 200)
            self.assertEqual(r["body"]["ax_fetches"], 1)
        self.assertEqual(self.ax_calls, 1)

    def test_none_ax_invalidated_on_episode_change(self):
        self.ax_returns_none = True
        prime = self._request("/state")  # Disney EP1 baseline
        self.assertEqual(prime["status"], 200)
        self.assertEqual(self.ax_calls, 1)

        # Same URL stream switches to a non-episode player: the
        # asset-key change clears the negative entry, so the
        # next poll retries the AX fetch exactly once...
        self.canned_state["url"] = ("https://www.peacocktv.com/watch/"
                                   "playback/vod/_/abc")
        switched = self._request("/state")
        self.assertEqual(switched["status"], 200)
        self.assertEqual(self.ax_calls, 2)
        self.assertEqual(switched["body"]["ax_fetches"], 2)
        # ...and the fresh negative entry then serves within TTL.
        again = self._request("/state")
        self.assertEqual(again["status"], 200)
        self.assertEqual(self.ax_calls, 2)
        print(f"\n[none-ax ep-change] ax_calls={self.ax_calls}")

    # -- (c) toggle/play: ok + state fields, one CDP session each -----
    def test_toggle_and_play_ok_with_state_fields(self):
        prime = self._request("/state")  # anchor tracker first
        self.assertEqual(prime["status"], 200)

        with self._count_lock:
            self.cdp_sessions = 0
        page_ws_before = self.page_ws_calls

        for path, action in (("/toggle", "toggle"), ("/play", "play")):
            with self._count_lock:
                before = self.cdp_sessions
            r = self._request(path, method="POST")
            self.assertEqual(r["status"], 200)
            body = r["body"]
            self.assertTrue(body["ok"])
            self.assertEqual(body["action"], action)
            for field in ("paused", "t", "dur", "url", "abs_t", "in_ad",
                          "episode", "ax_fetches", "ax_age_s"):
                self.assertIn(field, body)
            with self._count_lock:
                sessions = self.cdp_sessions - before
            # Action + STATE eval shared one CDP session.
            self.assertEqual(sessions, 1)
        # Cached page_ws reused across the combined sessions.
        self.assertEqual(self.page_ws_calls, page_ws_before)

    # -- (b3) fresh AX in_ad evidence is one-directional ---------------
    def test_fresh_ax_does_not_clear_tracker_ad(self):
        # Ad chunk: constant short dur, t advancing across polls.
        self.canned_state["t"] = 10.0
        self.canned_state["dur"] = 50.0
        r1 = self._request("/state")
        self.assertEqual(r1["status"], 200)
        self.assertFalse(r1["body"]["in_ad"])  # 1 sample: not provisional yet

        # Poll 2: tracker goes provisional-ad (2 samples, const dur).
        # Prime exactly the live-flicker sample: fresh AX with
        # t_mid == current t and prev_ax == ax (presentation frozen).
        self.canned_state["t"] = 25.0
        with cs._AX_COND:
            cs._AX_CACHE.update({"ax": 878.0, "t_mid": 25.0, "t2": 25.0,
                                 "wall": time.monotonic() - 1.0,
                                 "prev_ax": 878.0})
        r2 = self._request("/state")
        self.assertEqual(r2["status"], 200)
        # |t - t_mid| == 0 is no ad evidence either way; the tracker's
        # provisional-ad True must survive the fresh sample.
        self.assertTrue(r2["body"]["in_ad"])

    def test_fresh_ax_content_prev_ne_ax_stays_not_ad(self):
        # Content chunk (default canned dur=500 > 240): tracker not
        # in ad, fresh AX with prev_ax != ax (presentation advanced).
        with cs._AX_COND:
            cs._AX_CACHE.update({"ax": 1000.0, "t_mid": 300.0, "t2": 300.0,
                                 "wall": time.monotonic() - 1.0,
                                 "prev_ax": 900.0})
        r = self._request("/state")
        self.assertEqual(r["status"], 200)
        self.assertFalse(r["body"]["in_ad"])
        self.assertEqual(r["body"]["abs_t"], 1000.0)

    def test_fresh_ax_strong_evidence_sets_in_ad(self):
        # Tracker says content (not ad), but presentation unchanged
        # across fetches while t is far from t_mid: AX adds evidence.
        with cs._AX_COND:
            cs._AX_CACHE.update({"ax": 1000.0, "t_mid": 200.0, "t2": 200.0,
                                 "wall": time.monotonic() - 1.0,
                                 "prev_ax": 1000.0})
        r = self._request("/state")
        self.assertEqual(r["status"], 200)
        self.assertTrue(r["body"]["in_ad"])

    # -- (b4) _ax_clock_now wake-only-if-cold (scripted FakeCDP) -------
    @staticmethod
    def _ax_tree(slider=None, names=()):
        nodes = []
        if slider is not None:
            now, maxv = slider
            # Real shapes: _slider_value reads the node's own
            # "value" dict; _slider_max reads the valuemax property.
            nodes.append({
                "role": {"value": "slider"},
                "value": {"value": now},
                "properties": [
                    {"name": "valuemax", "value": {"value": maxv}},
                ],
            })
        nodes.extend({"name": {"value": n}} for n in names)
        return {"nodes": nodes}

    def _run_scripted_ax_clock_now(self, trees, wake_s=0, poll_s=None):
        queue = list(trees)
        calls, evals = [], []
        canned = self.canned_state

        class ScriptedCDP:
            def __init__(self, url):
                self.url = url

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def call(self, method, **params):
                calls.append((method, params))
                if method == "Accessibility.getFullAXTree":
                    if not queue:
                        raise AssertionError("unexpected extra AX fetch")
                    return queue.pop(0)
                return {}

            async def eval(self, expr):
                evals.append(expr)
                if expr == cs.STATE_EXPR:
                    return json.dumps(canned)
                if expr == cs._VIEWPORT_EXPR:
                    return json.dumps({"vw": 988, "vh": 605})
                return "ok"

        old_wake = cs._AX_WAKE_S
        old_poll = getattr(cs, "_AX_POLL_S", None)
        cs._AX_WAKE_S = wake_s
        if poll_s is not None:
            cs._AX_POLL_S = poll_s
        cs.CDP = ScriptedCDP
        cs._ax_clock_now = self._orig_ax_now
        try:
            result = asyncio.run(cs._ax_clock_now())
        finally:
            cs._AX_WAKE_S = old_wake
            if old_poll is not None:
                cs._AX_POLL_S = old_poll
        return result, calls, evals

    @staticmethod
    def _count(calls, method, **params):
        return sum(1 for m, p in calls
                   if m == method and all(p.get(k) == v
                                          for k, v in params.items()))

    def test_ax_warm_no_wake_single_fetch(self):
        # Warm: slider 876/3012, remaining 35:36 (=2136 -> pos 876),
        # plus an ad-countdown name the slider_now ref must reject.
        tree = self._ax_tree(slider=(876.0, 3012.0), names=["35:36", "0:59"])
        (ax, t_mid, t2), calls, evals = self._run_scripted_ax_clock_now([tree])
        self.assertEqual(ax, 876)
        self.assertEqual(t_mid, 300.0)  # canned t both brackets
        self.assertEqual(t2, 300.0)
        self.assertEqual(self._count(calls, "Input.dispatchMouseEvent",
                                     type="mouseMoved"), 0)
        self.assertEqual(self._count(calls, "Accessibility.getFullAXTree"), 1)
        self.assertNotIn(cs._HIDE_CHROME_EXPR, evals)

    def test_ax_cold_fallback_wakes_once(self):
        cold = self._ax_tree(names=["1:42"])  # sliderless: invalid warm
        poll_cold = self._ax_tree(names=["1:42"])  # sliderless: 1st poll
        # Poll-valid: slider 516/3012, remaining 41:36 (=2496 -> pos 516).
        poll_warm = self._ax_tree(slider=(516.0, 3012.0),
                                  names=["41:36", "0:59"])
        # Final (under hidden chrome): slider 600/3012, remaining
        # 40:12 (=2412 -> pos 600). Distinct from the poll tree so the
        # assertion proves the final attempt -- not the poll result --
        # is what gets returned.
        final = self._ax_tree(slider=(600.0, 3012.0),
                              names=["40:12", "0:59"])
        # Nonzero wake deadline + tiny poll interval so the poll loop
        # runs at least twice (sliderless, then valid) well inside
        # the deadline; FakeCDP fetches are instant.
        (ax, t_mid, t2), calls, evals = self._run_scripted_ax_clock_now(
            [cold, poll_cold, poll_warm, final], wake_s=0.6, poll_s=0.001)
        self.assertEqual(ax, 600)
        self.assertEqual(t_mid, 300.0)
        self.assertEqual(t2, 300.0)
        # One centre wake + one corner park (pointer hygiene: the
        # wake point is mid-video in the broadcast if left parked).
        self.assertEqual(self._count(calls, "Input.dispatchMouseEvent",
                                     type="mouseMoved"), 2)
        moves = [p for m, p in calls
                 if m == "Input.dispatchMouseEvent"
                 and p.get("type") == "mouseMoved"]
        self.assertEqual(moves[0]["x"], cs._WAKE_POINT[0])
        self.assertEqual(moves[0]["y"], cs._WAKE_POINT[1])
        self.assertEqual((moves[-1]["x"], moves[-1]["y"]), (986, 603))
        # warm + 2 polls + final
        self.assertEqual(self._count(calls, "Accessibility.getFullAXTree"), 4)
        # pre-wake + post-poll (park-then-hide) + final
        self.assertEqual(evals.count(cs._HIDE_CHROME_EXPR), 3)

    def test_ax_still_invalid_returns_fallback_parse(self):
        # wake_s=0 (helper default): the poll loop makes its one
        # guaranteed attempt, sees the deadline has passed, and
        # falls through -- bounded/deterministic (warm + 1 poll +
        # final = 3 fetches), no reliance on wall-clock timing.
        trees = [self._ax_tree(names=["1:42"]) for _ in range(3)]
        (ax, t_mid, t2), calls, evals = self._run_scripted_ax_clock_now(trees)
        # All sliderless: final attempt's result returned as-is
        # (legacy most-common parse of "1:42"), no exception.
        self.assertEqual(ax, 102)
        self.assertEqual(t_mid, 300.0)
        # centre wake + corner park, as in the cold-success path
        self.assertEqual(self._count(calls, "Input.dispatchMouseEvent",
                                     type="mouseMoved"), 2)
        self.assertEqual(self._count(calls, "Accessibility.getFullAXTree"), 3)
        # pre-wake + post-poll + final
        self.assertEqual(evals.count(cs._HIDE_CHROME_EXPR), 3)

    def test_hide_chrome_expr_v4_style_injection_ax_safe(self):
        expr = cs._HIDE_CHROME_EXPR
        # v4: persistent stylesheet marker + version-gated reinstall,
        # including the overlay-host ::before/::after scrim rules
        # (document-level host selector + :host in its shadow root).
        self.assertIn("data-syft-chrome-hide", expr)
        self.assertIn("SYFT_CHROME_V = 5", expr)
        self.assertIn("opacity:0!important", expr)
        # v5: pointer hidden over the page (wake moves park it in a
        # corner too -- see _park_cursor -- but over the video the
        # broadcast must never show a cursor at all).
        self.assertIn("*{cursor:none!important}", expr)
        self.assertIn("main-app-controls-overlay::before", expr)
        self.assertIn("main-app-controls-overlay::after", expr)
        self.assertIn(":host::before", expr)
        self.assertIn(":host::after", expr)
        # AX-safety guard: header/footer must stay MOUNTED (opacity 0)
        # for AX clock resolution; never unmount via these properties.
        self.assertNotIn("display:none", expr)
        self.assertNotIn("visibility:hidden", expr)

    # -- (d) tracker seeding outside the lock, no double fetch --------
    def test_tracker_seeding_via_state_anchors_without_fetch_ax_clock(self):
        # Fresh tracker (reset in setUp): dur 500 > 240 content chunk.
        self.assertFalse(cs.TRACKER.anchored)
        r = self._request("/state")
        self.assertEqual(r["status"], 200)
        self.assertEqual(r["body"]["abs_t"], 1000.0)
        self.assertTrue(cs.TRACKER.anchored)
        self.assertAlmostEqual(cs.TRACKER.offset, 700.0)
        # Production seeding never calls fetch_ax_clock (which would
        # have run under TRACKER_LOCK in the old code) ...
        self.assertEqual(self.fetch_ax_clock_calls, 0)
        # ... and the /state AX branch reused the seeding fetch's
        # cache entry instead of fetching a second time.
        self.assertEqual(self.ax_calls, 1)

    def test_tracker_deferred_seed_api(self):
        tr = cs.AbsoluteTracker()
        st = {"t": 300.0, "dur": 500.0, "url": EP1, "paused": False}
        abs_t, _in_ad = tr.update(st, ax_seed=None)
        self.assertIsNone(abs_t)
        self.assertTrue(tr.needs_seed)
        info = tr.pending_seed()
        self.assertEqual(info["t"], 300.0)
        ax_abs = cs._ax_abs(1000.0, 300.0, info["t"])
        self.assertTrue(tr.seed_from_ax(ax_abs, info["t"], info["asset_key"],
                                        info["chunk_index"],
                                        info["generation"]))
        self.assertTrue(tr.anchored)
        self.assertAlmostEqual(tr.offset, 700.0)
        abs_t, _in_ad = tr.update(st, ax_seed=None)
        self.assertEqual(abs_t, 1000.0)

    def test_tracker_update_supplied_tuple_seed(self):
        tr = cs.AbsoluteTracker()
        st = {"t": 300.0, "dur": 500.0, "url": EP1, "paused": False}
        abs_t, in_ad = tr.update(st, ax_seed=(1000.0, 290.0, 300.0))
        # Interpolated to t=300: 1000 + (300-290) = 1010.
        self.assertEqual(abs_t, 1010.0)
        self.assertFalse(in_ad)
        self.assertTrue(tr.anchored)


    # -- (e) library / play-asset --------------------------------------
    def test_library_endpoint_sorted_with_status(self):
        orig_load = cs._load_library
        cs._load_library = lambda: {"schema": 1, "entries": [
            {"service": "disneyplus", "asset_id": EP2_UUID,
             "title": "Some Show", "season": 1, "episode": 2,
             "year": 2022, "cuts": 0,
             "url": f"https://www.disneyplus.com/play/{EP2_UUID}"},
            {"service": "peacock", "asset_id": PEACOCK_UUID,
             "title": "Oppenheimer", "season": None, "episode": None,
             "year": 2023, "cuts": 3, "url": PEACOCK_URL},
            {"service": "disneyplus", "asset_id": EP1_UUID,
             "title": "Some Show", "season": 1, "episode": 1,
             "year": 2022, "cuts": 1, "url": EP1},
        ]}
        try:
            r = self._request("/library")
        finally:
            cs._load_library = orig_load
        self.assertEqual(r["status"], 200)
        self.assertTrue(r["body"]["ok"])
        entries = r["body"]["entries"]
        self.assertEqual([e["title"] for e in entries],
                         ["Oppenheimer", "Some Show", "Some Show"])
        self.assertEqual([e["episode"] for e in entries], [None, 1, 2])
        self.assertEqual([e["status"] for e in entries],
                         ["filtered", "filtered", "checked"])

    def test_play_asset_bad_uuid_400_and_unknown_404(self):
        orig_goto = cs._goto_url_and_apply
        calls = []

        async def fake_goto(url, expect=None):
            calls.append((url, expect))
            return dict(self.canned_state)

        cs._goto_url_and_apply = fake_goto
        try:
            bad = self._request("/play-asset?asset=not-a-uuid",
                                method="POST")
            self.assertEqual(bad["status"], 400)
            unknown = self._request(
                f"/play-asset?asset={UNKNOWN_UUID}", method="POST")
            self.assertEqual(unknown["status"], 404)
            self.assertEqual(unknown["body"]["error"],
                             "not in filtered library")
            self.assertEqual(calls, [])
        finally:
            cs._goto_url_and_apply = orig_goto

    def test_play_asset_goto_entry_url_200(self):
        orig_goto = cs._goto_url_and_apply
        orig_load = cs._load_library
        calls = []

        async def fake_goto(url, expect=None):
            calls.append((url, expect))
            return dict(self.canned_state)

        cs._goto_url_and_apply = fake_goto
        cs._load_library = lambda: {"schema": 1, "entries": [
            {"asset_id": EP1_UUID, "title": "Some Show", "url": EP1},
            {"asset_id": PEACOCK_UUID, "title": "Oppenheimer",
             "url": PEACOCK_URL},
        ]}
        try:
            r = self._request(f"/play-asset?asset={EP1_UUID}",
                              method="POST")
            self.assertEqual(r["status"], 200)
            self.assertTrue(r["body"]["ok"])
            self.assertEqual(calls, [(EP1, EP1_UUID)])
            self.assertEqual(r["body"]["episode"]["num"], 1)
            calls.clear()
            r = self._request(f"/play-asset?asset={PEACOCK_UUID}",
                              method="POST")
            self.assertEqual(r["status"], 200)
            # Asset-page URL normalized to the playback URL (the asset
            # page would play its trailer hero, not the feature).
            self.assertEqual(calls, [(PEACOCK_PLAY_URL, PEACOCK_UUID)])
        finally:
            cs._goto_url_and_apply = orig_goto
            cs._load_library = orig_load

    def test_play_asset_peacock_missing_url_uses_playback_url(self):
        orig_goto = cs._goto_url_and_apply
        orig_load = cs._load_library
        calls = []

        async def fake_goto(url, expect=None):
            calls.append((url, expect))
            return dict(self.canned_state)

        cs._goto_url_and_apply = fake_goto
        cs._load_library = lambda: {"schema": 1, "entries": [
            {"asset_id": PEACOCK_UUID, "service": "peacock",
             "title": "Oppenheimer", "url": None},
        ]}
        try:
            r = self._request(f"/play-asset?asset={PEACOCK_UUID}",
                              method="POST")
            self.assertEqual(r["status"], 200)
            self.assertEqual(calls, [(PEACOCK_PLAY_URL, PEACOCK_UUID)])
        finally:
            cs._goto_url_and_apply = orig_goto
            cs._load_library = orig_load

    # -- (f) scan-state / catalogue ------------------------------------
    def _request_raw(self, path):
        req = urllib.request.Request(self.base + path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return (resp.status, resp.headers.get_content_type(),
                        resp.read().decode())
        except urllib.error.HTTPError as exc:
            return (exc.code, exc.headers.get_content_type(),
                    exc.read().decode())

    def test_scan_state_slug_validation_passthrough_missing_corrupt(self):
        orig_runs = cs._scan_runs_dir
        with tempfile.TemporaryDirectory() as td:
            cs._scan_runs_dir = lambda: Path(td)
            try:
                (Path(td) / "myshow.scan-state.json").write_text(json.dumps(
                    {"asset_id": UNKNOWN_UUID, "phase": "done",
                     "progress": 50}))
                (Path(td) / "badshow.scan-state.json").write_text("{nope")
                ok = self._request("/scan-state?slug=myshow")
                self.assertEqual(ok["status"], 200)
                self.assertTrue(ok["body"]["ok"])
                self.assertEqual(ok["body"]["phase"], "done")
                self.assertEqual(ok["body"]["progress"], 50)
                missing = self._request("/scan-state?slug=nosuch")
                self.assertEqual(missing["status"], 404)
                self.assertEqual(missing["body"]["error"],
                                 "no scan state for slug")
                bad = self._request("/scan-state?slug=Bad%20Slug!")
                self.assertEqual(bad["status"], 400)
                corrupt = self._request("/scan-state?slug=badshow")
                self.assertEqual(corrupt["status"], 502)
            finally:
                cs._scan_runs_dir = orig_runs

    def test_scan_active_discovery(self):
        orig_runs = cs._scan_runs_dir
        try:
            # 1. No scan files -> inactive, nulls, empty scans/discoverable.
            with tempfile.TemporaryDirectory() as td:
                cs._scan_runs_dir = lambda: Path(td)
                r = self._request("/scan-active")
                self.assertEqual(r["status"], 200)
                self.assertTrue(r["body"]["ok"])
                self.assertFalse(r["body"]["active"])
                self.assertIsNone(r["body"]["slug"])
                self.assertIsNone(r["body"]["phase"])
                self.assertIsNone(r["body"]["updated_at"])
                self.assertEqual(r["body"]["scans"], [])
                self.assertEqual(r["body"]["discoverable"], [])
            # 2. One fresh localize file -> active, top level mirrors it.
            with tempfile.TemporaryDirectory() as td:
                cs._scan_runs_dir = lambda: Path(td)
                (Path(td) / "myshow.scan-state.json").write_text(json.dumps(
                    {"phase": "localize",
                     "updated_at": "2026-12-30T00:00:00Z",
                     "service": "disney", "asset_id": UNKNOWN_UUID}))
                r = self._request("/scan-active")
                self.assertEqual(r["status"], 200)
                self.assertTrue(r["body"]["ok"])
                self.assertTrue(r["body"]["active"])
                self.assertEqual(r["body"]["slug"], "myshow")
                self.assertEqual(r["body"]["phase"], "localize")
                self.assertEqual(r["body"]["updated_at"],
                                 "2026-12-30T00:00:00Z")
                self.assertEqual(r["body"]["scans"], [{
                    "slug": "myshow", "phase": "localize",
                    "updated_at": "2026-12-30T00:00:00Z",
                    "service": "disney", "asset_id": UNKNOWN_UUID}])
                # Fresh scans are also discoverable (duplication is fine).
                self.assertEqual(r["body"]["discoverable"],
                                 r["body"]["scans"])
            # 3. Done (fresh) and corrupt files ignored everywhere; a
            # stale localize file is not active but IS discoverable, so
            # the top-level slug/phase fall back to it.
            with tempfile.TemporaryDirectory() as td:
                cs._scan_runs_dir = lambda: Path(td)
                (Path(td) / "doneshow.scan-state.json").write_text(
                    json.dumps({"phase": "done",
                                "updated_at": "2026-12-30T00:00:00Z"}))
                stale = Path(td) / "staleshow.scan-state.json"
                stale.write_text(json.dumps({"phase": "localize"}))
                old = time.time() - 1000
                os.utime(stale, (old, old))
                (Path(td) / "badshow.scan-state.json").write_text("{nope")
                r = self._request("/scan-active")
                self.assertEqual(r["status"], 200)
                self.assertTrue(r["body"]["ok"])
                self.assertFalse(r["body"]["active"])
                self.assertEqual(r["body"]["slug"], "staleshow")
                self.assertEqual(r["body"]["phase"], "localize")
                self.assertIsNone(r["body"]["updated_at"])
                self.assertEqual(r["body"]["scans"], [])
                self.assertEqual(r["body"]["discoverable"], [{
                    "slug": "staleshow", "phase": "localize",
                    "updated_at": None, "service": None,
                    "asset_id": None}])
            # 4. Two active files -> newest mtime first, top slug = newest.
            with tempfile.TemporaryDirectory() as td:
                cs._scan_runs_dir = lambda: Path(td)
                older = Path(td) / "oldershow.scan-state.json"
                older.write_text(json.dumps(
                    {"phase": "localize",
                     "updated_at": "2026-12-30T00:00:00Z"}))
                newer = Path(td) / "newershow.scan-state.json"
                newer.write_text(json.dumps(
                    {"phase": "running",
                     "updated_at": "2026-12-30T00:10:00Z"}))
                now = time.time()
                os.utime(older, (now - 100, now - 100))
                os.utime(newer, (now - 10, now - 10))
                r = self._request("/scan-active")
                self.assertEqual(r["status"], 200)
                self.assertTrue(r["body"]["ok"])
                self.assertTrue(r["body"]["active"])
                self.assertEqual(r["body"]["slug"], "newershow")
                self.assertEqual(r["body"]["phase"], "running")
                self.assertEqual(r["body"]["updated_at"],
                                 "2026-12-30T00:10:00Z")
                self.assertEqual(
                    [s["slug"] for s in r["body"]["scans"]],
                    ["newershow", "oldershow"])
                self.assertEqual(
                    [s["slug"] for s in r["body"]["discoverable"]],
                    ["newershow", "oldershow"])
            # 5. Stale in-progress refine (mtime >900s via os.utime) ->
            # inactive with empty scans, but top-level slug/phase/
            # updated_at mirror it and discoverable contains it (the
            # monitor-reload-after-a-killed/traverse-gap-run case).
            with tempfile.TemporaryDirectory() as td:
                cs._scan_runs_dir = lambda: Path(td)
                stale = Path(td) / "refineshow.scan-state.json"
                stale.write_text(json.dumps(
                    {"phase": "refine",
                     "updated_at": "2026-12-30T01:00:00Z",
                     "service": "disney", "asset_id": UNKNOWN_UUID}))
                old = time.time() - 1000
                os.utime(stale, (old, old))
                r = self._request("/scan-active")
                self.assertEqual(r["status"], 200)
                self.assertTrue(r["body"]["ok"])
                self.assertFalse(r["body"]["active"])
                self.assertEqual(r["body"]["scans"], [])
                self.assertEqual(r["body"]["slug"], "refineshow")
                self.assertEqual(r["body"]["phase"], "refine")
                self.assertEqual(r["body"]["updated_at"],
                                 "2026-12-30T01:00:00Z")
                self.assertEqual(r["body"]["discoverable"], [{
                    "slug": "refineshow", "phase": "refine",
                    "updated_at": "2026-12-30T01:00:00Z",
                    "service": "disney", "asset_id": UNKNOWN_UUID}])
            # 6. Stale done-phase state alone -> slug None, discoverable [].
            with tempfile.TemporaryDirectory() as td:
                cs._scan_runs_dir = lambda: Path(td)
                stale = Path(td) / "doneshow.scan-state.json"
                stale.write_text(json.dumps(
                    {"phase": "done",
                     "updated_at": "2026-12-30T01:00:00Z"}))
                old = time.time() - 1000
                os.utime(stale, (old, old))
                r = self._request("/scan-active")
                self.assertEqual(r["status"], 200)
                self.assertTrue(r["body"]["ok"])
                self.assertFalse(r["body"]["active"])
                self.assertIsNone(r["body"]["slug"])
                self.assertIsNone(r["body"]["phase"])
                self.assertIsNone(r["body"]["updated_at"])
                self.assertEqual(r["body"]["scans"], [])
                self.assertEqual(r["body"]["discoverable"], [])
            # 7. Fresh preferred over stale: a fresh localize file plus
            # a stale refine file -> top-level slug is the FRESH one
            # (fresh list wins over the discoverable fallback). Note a
            # stale file's mtime is by definition older than any fresh
            # file's, so the fresh file carries the newer mtime here;
            # freshness, not discoverable ordering, picks the slug.
            with tempfile.TemporaryDirectory() as td:
                cs._scan_runs_dir = lambda: Path(td)
                fresh = Path(td) / "freshshow.scan-state.json"
                fresh.write_text(json.dumps(
                    {"phase": "localize",
                     "updated_at": "2026-12-30T00:00:00Z",
                     "service": "disney", "asset_id": UNKNOWN_UUID}))
                stale = Path(td) / "refineshow.scan-state.json"
                stale.write_text(json.dumps(
                    {"phase": "refine",
                     "updated_at": "2026-12-30T02:00:00Z",
                     "service": "disney", "asset_id": UNKNOWN_UUID}))
                now = time.time()
                os.utime(fresh, (now - 100, now - 100))
                os.utime(stale, (now - 1000, now - 1000))
                r = self._request("/scan-active")
                self.assertEqual(r["status"], 200)
                self.assertTrue(r["body"]["ok"])
                self.assertTrue(r["body"]["active"])
                self.assertEqual(r["body"]["slug"], "freshshow")
                self.assertEqual(r["body"]["phase"], "localize")
                self.assertEqual(r["body"]["updated_at"],
                                 "2026-12-30T00:00:00Z")
                self.assertEqual(
                    [s["slug"] for s in r["body"]["scans"]],
                    ["freshshow"])
                self.assertEqual(
                    [s["slug"] for s in r["body"]["discoverable"]],
                    ["freshshow", "refineshow"])
        finally:
            cs._scan_runs_dir = orig_runs

    def test_catalogue_endpoint(self):
        orig_for_title = cs._catalogue_for_title
        eps = [{"season": 1, "episode": 1, "title": "A",
                "runtime_min": 40, "play_uuid": UNKNOWN_UUID}]
        seen = []

        def fake_for_title(title, allow_fetch=False):
            seen.append((title, allow_fetch))
            return list(eps)

        cs._catalogue_for_title = fake_for_title
        try:
            r = self._request(
                "/catalogue?title=Agents+of+S.H.I.E.L.D.+%7C+Disney%2B")
            self.assertEqual(r["status"], 200)
            self.assertTrue(r["body"]["ok"])
            self.assertEqual(r["body"]["title"], "Agents of S.H.I.E.L.D.")
            self.assertEqual(r["body"]["count"], 1)
            self.assertEqual(r["body"]["episodes"], eps)
            self.assertEqual(seen, [("Agents of S.H.I.E.L.D.", True)])
            cs._catalogue_for_title = lambda title, allow_fetch=False: None
            failed = self._request("/catalogue?title=Whatever")
            self.assertEqual(failed["status"], 502)
            self.assertEqual(failed["body"]["error"],
                             "catalogue lookup failed")
        finally:
            cs._catalogue_for_title = orig_for_title

    # -- (g) scan spawn + monitor ---------------------------------------
    def _stub_popen(self, calls):
        orig_popen = cs.subprocess.Popen

        def fake_popen(args, **kwargs):
            calls.append((list(args), dict(kwargs),
                          getattr(kwargs.get("stdout"), "name", None)))
            return object()

        cs.subprocess.Popen = fake_popen
        return orig_popen

    def test_scan_spawn_url_param_and_active_409(self):
        orig_runs = cs._scan_runs_dir
        calls = []
        orig_popen = self._stub_popen(calls)
        with tempfile.TemporaryDirectory() as td:
            cs._scan_runs_dir = lambda: Path(td)
            try:
                r = self._request(
                    f"/scan?slug=my-show&url={PEACOCK_URL}", method="POST")
                self.assertEqual(r["status"], 202)
                self.assertTrue(r["body"]["ok"])
                self.assertEqual(r["body"]["slug"], "my-show")
                self.assertEqual(r["body"]["service"], "peacock")
                self.assertEqual(r["body"]["url"], PEACOCK_URL)
                self.assertTrue(r["body"]["log"].endswith("my-show-scan.log"))
                self.assertEqual(len(calls), 1)
                args, kwargs, stdout_name = calls[0]
                self.assertEqual(args[0], "sh")
                self.assertTrue(args[1].endswith("scan_title.sh"))
                self.assertEqual(args[2:], ["--slug", "my-show",
                                            "--service", "peacock",
                                            "--url", PEACOCK_URL])
                self.assertTrue(kwargs["start_new_session"])
                self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
                self.assertTrue(stdout_name.endswith("my-show-scan.log"))
                # Fresh active scan-state for the slug -> 409, no spawn.
                (Path(td) / "busy.scan-state.json").write_text(json.dumps(
                    {"asset_id": UNKNOWN_UUID, "phase": "running"}))
                conflict = self._request(
                    f"/scan?slug=busy&url={PEACOCK_URL}", method="POST")
                self.assertEqual(conflict["status"], 409)
                self.assertEqual(conflict["body"]["error"],
                                 "scan already active for slug")
                self.assertEqual(len(calls), 1)
            finally:
                cs._scan_runs_dir = orig_runs
                cs.subprocess.Popen = orig_popen

    def test_scan_spawn_catalogue_resolution_derives_slug(self):
        orig_runs = cs._scan_runs_dir
        orig_for_title = cs._catalogue_for_title
        calls = []
        orig_popen = self._stub_popen(calls)
        eps = [{"season": 1, "episode": 2, "title": "B",
                "runtime_min": 41, "play_uuid": EP2_UUID}]
        seen = []

        def fake_for_title(title, allow_fetch=False):
            seen.append((title, allow_fetch))
            return list(eps)

        cs._catalogue_for_title = fake_for_title
        with tempfile.TemporaryDirectory() as td:
            cs._scan_runs_dir = lambda: Path(td)
            try:
                r = self._request(
                    "/scan?title=Agents+of+S.H.I.E.L.D.&season=1&episode=2",
                    method="POST")
                self.assertEqual(r["status"], 202)
                self.assertEqual(r["body"]["slug"], "agents-of-s-h-i-e-l-d")
                self.assertEqual(r["body"]["service"], "disney")
                self.assertEqual(
                    r["body"]["url"],
                    f"https://www.disneyplus.com/play/{EP2_UUID}")
                self.assertEqual(seen, [("Agents of S.H.I.E.L.D.", True)])
                self.assertEqual(len(calls), 1)
                self.assertIn("--slug", calls[0][0])
            finally:
                cs._scan_runs_dir = orig_runs
                cs._catalogue_for_title = orig_for_title
                cs.subprocess.Popen = orig_popen

    def test_scan_monitor_get_serves_file_and_404(self):
        orig_path = cs._scan_monitor_path
        with tempfile.TemporaryDirectory() as td:
            try:
                cs._scan_monitor_path = lambda: Path(td) / "missing.html"
                status, ctype, body = self._request_raw("/scan")
                self.assertEqual(status, 404)
                self.assertIn("not found", body)
                monitor = Path(td) / "scan_monitor.html"
                monitor.write_text("<html>scan monitor</html>")
                cs._scan_monitor_path = lambda: monitor
                status, ctype, body = self._request_raw("/scan")
                self.assertEqual(status, 200)
                self.assertEqual(ctype, "text/html")
                self.assertIn("scan monitor", body)
            finally:
                cs._scan_monitor_path = orig_path

    def test_scan_stop_validation_notfound_and_stopped(self):
        orig_stop = cs._stop_scan_processes
        calls = []

        def fake_stop(slug):
            calls.append(slug)
            return []
        cs._stop_scan_processes = fake_stop
        try:
            bad = self._request("/scan-stop?slug=Bad%20Slug!",
                                method="POST")
            self.assertEqual(bad["status"], 400)
            self.assertFalse(bad["body"]["ok"])
            self.assertEqual(bad["body"]["error"], "invalid slug")
            self.assertEqual(calls, [])
            missing = self._request("/scan-stop", method="POST")
            self.assertEqual(missing["status"], 400)
            self.assertEqual(calls, [])

            none_ran = self._request("/scan-stop?slug=stop-show",
                                     method="POST")
            self.assertEqual(none_ran["status"], 404)
            self.assertFalse(none_ran["body"]["ok"])
            self.assertEqual(
                none_ran["body"]["error"],
                "no running scan processes for slug")
            self.assertEqual(calls, ["stop-show"])

            cs._stop_scan_processes = lambda slug: [4242, 4243]
            ok = self._request("/scan-stop?slug=stop-show",
                               method="POST")
            self.assertEqual(ok["status"], 200)
            self.assertTrue(ok["body"]["ok"])
            self.assertEqual(ok["body"]["slug"], "stop-show")
            self.assertEqual(ok["body"]["stopped"], [4242, 4243])
        finally:
            cs._stop_scan_processes = orig_stop

    def test_scan_restart_registry_entry_path(self):
        orig_stop = cs._stop_scan_processes
        orig_spawn = cs._spawn_scan
        stopped_calls = []
        spawn_calls = []

        class FakeProc:
            pid = 4242

            def poll(self):
                return None

        def fake_stop(slug):
            stopped_calls.append(slug)
            cs._SCAN_PROCS.pop(slug, None)
            return [4242]

        def fake_spawn(slug, url, service, profile):
            spawn_calls.append((slug, url, service, profile))
            return object()
        cs._SCAN_PROCS["restart-show"] = {
            "proc": FakeProc(), "url": PEACOCK_URL,
            "service": "peacock", "profile": "prof1"}
        cs._stop_scan_processes = fake_stop
        cs._spawn_scan = fake_spawn
        try:
            bad = self._request("/scan-restart?slug=Bad%20Slug!",
                                method="POST")
            self.assertEqual(bad["status"], 400)
            self.assertEqual(stopped_calls, [])
            self.assertEqual(spawn_calls, [])

            r = self._request("/scan-restart?slug=restart-show",
                              method="POST")
            self.assertEqual(r["status"], 202)
            self.assertTrue(r["body"]["ok"])
            self.assertEqual(r["body"]["slug"], "restart-show")
            self.assertEqual(r["body"]["url"], PEACOCK_URL)
            self.assertEqual(r["body"]["service"], "peacock")
            self.assertEqual(stopped_calls, ["restart-show"])
            self.assertEqual(
                spawn_calls,
                [("restart-show", PEACOCK_URL, "peacock", "prof1")])
        finally:
            cs._stop_scan_processes = orig_stop
            cs._spawn_scan = orig_spawn
            cs._SCAN_PROCS.pop("restart-show", None)

    def test_scan_restart_disney_state_derived_path(self):
        orig_runs = cs._scan_runs_dir
        orig_stop = cs._stop_scan_processes
        orig_spawn = cs._spawn_scan
        stopped_calls = []
        spawn_calls = []

        def fake_stop(slug):
            stopped_calls.append(slug)
            return []

        def fake_spawn(slug, url, service, profile):
            spawn_calls.append((slug, url, service, profile))
            return object()
        cs._stop_scan_processes = fake_stop
        cs._spawn_scan = fake_spawn
        cs._SCAN_PROCS.pop("restart-disney", None)
        with tempfile.TemporaryDirectory() as td:
            cs._scan_runs_dir = lambda: Path(td)
            try:
                (Path(td) / "restart-disney.scan-state.json").write_text(
                    json.dumps({"service": "disneyplus",
                                "asset_id": EP1_UUID,
                                "phase": "running"}))
                r = self._request("/scan-restart?slug=restart-disney",
                                  method="POST")
                self.assertEqual(r["status"], 202)
                self.assertTrue(r["body"]["ok"])
                expected_url = (
                    f"https://www.disneyplus.com/play/{EP1_UUID}")
                self.assertEqual(r["body"]["url"], expected_url)
                self.assertEqual(r["body"]["service"], "disney")
                self.assertEqual(stopped_calls, ["restart-disney"])
                self.assertEqual(
                    spawn_calls,
                    [("restart-disney", expected_url, "disney", "")])
            finally:
                cs._scan_runs_dir = orig_runs
                cs._stop_scan_processes = orig_stop
                cs._spawn_scan = orig_spawn
                cs._SCAN_PROCS.pop("restart-disney", None)

    def test_scan_restart_no_registry_no_state_409(self):
        orig_runs = cs._scan_runs_dir
        orig_stop = cs._stop_scan_processes
        orig_spawn = cs._spawn_scan
        stopped_calls = []
        spawn_calls = []

        def fake_stop(slug):
            stopped_calls.append(slug)
            return []

        def fake_spawn(slug, url, service, profile):
            spawn_calls.append((slug, url, service, profile))
            return object()
        cs._stop_scan_processes = fake_stop
        cs._spawn_scan = fake_spawn
        cs._SCAN_PROCS.pop("restart-none", None)
        cs._SCAN_PROCS.pop("restart-peacock", None)
        with tempfile.TemporaryDirectory() as td:
            cs._scan_runs_dir = lambda: Path(td)
            try:
                r = self._request("/scan-restart?slug=restart-none",
                                  method="POST")
                self.assertEqual(r["status"], 409)
                self.assertFalse(r["body"]["ok"])
                self.assertEqual(
                    r["body"]["error"],
                    "cannot restart: scan was not started by the "
                    "control server and its URL cannot be derived "
                    "(use Stop, then Start scan)")
                # A non-Disney state cannot derive a URL either.
                (Path(td) / "restart-peacock.scan-state.json").write_text(
                    json.dumps({"service": "peacock",
                                "asset_id": PEACOCK_UUID,
                                "phase": "running"}))
                r2 = self._request("/scan-restart?slug=restart-peacock",
                                   method="POST")
                self.assertEqual(r2["status"], 409)
                self.assertEqual(stopped_calls, [])
                self.assertEqual(spawn_calls, [])
            finally:
                cs._scan_runs_dir = orig_runs
                cs._stop_scan_processes = orig_stop
                cs._spawn_scan = orig_spawn
                cs._SCAN_PROCS.pop("restart-none", None)
                cs._SCAN_PROCS.pop("restart-peacock", None)

    def test_control_restart_schedules_once(self):
        orig_schedule = cs._schedule_control_restart
        calls = []
        cs._schedule_control_restart = lambda: calls.append(1)
        try:
            r = self._request("/control-restart", method="POST")
            self.assertEqual(r["status"], 200)
            self.assertTrue(r["body"]["ok"])
            self.assertTrue(r["body"]["restarting"])
            self.assertEqual(calls, [1])
        finally:
            cs._schedule_control_restart = orig_schedule


    def test_promote_validation_missing_success_and_failure(self):
        orig_runs = cs._scan_runs_dir
        orig_run = cs.subprocess.run
        calls = []
        summary = {"ok": True, "slug": "myshow", "cuts": 1,
                   "segments": [{"start": 1003.0, "end": 1014.0,
                                 "category": "sex", "tags": ["kissing"]}],
                   "promoted_file": "myshow.promoted.syft.json",
                   "pushed": True, "registry": True}

        def fake_run_factory(returncode=0, stdout="", stderr=""):
            def fake_run(args, **kwargs):
                calls.append((list(args), dict(kwargs)))
                return subprocess.CompletedProcess(
                    list(args), returncode=returncode,
                    stdout=stdout, stderr=stderr)
            return fake_run

        with tempfile.TemporaryDirectory() as td:
            cs._scan_runs_dir = lambda: Path(td)
            # Default fake succeeds; validation/404 must never call it.
            cs.subprocess.run = fake_run_factory(
                stdout=json.dumps(summary) + "\n")
            try:
                bad = self._request("/promote?slug=Bad%20Slug!",
                                    method="POST")
                self.assertEqual(bad["status"], 400)
                self.assertFalse(bad["body"]["ok"])
                self.assertEqual(bad["body"]["error"], "invalid slug")
                missing_slug = self._request("/promote", method="POST")
                self.assertEqual(missing_slug["status"], 400)
                self.assertEqual(calls, [])

                missing = self._request("/promote?slug=myshow",
                                        method="POST")
                self.assertEqual(missing["status"], 404)
                self.assertFalse(missing["body"]["ok"])
                self.assertEqual(missing["body"]["error"],
                                 "no scan artifacts for slug myshow")
                self.assertEqual(calls, [])

                # Only one artifact present is still a 404.
                (Path(td) / "myshow.asset.json").write_text("{}", encoding="utf-8")
                partial = self._request("/promote?slug=myshow",
                                        method="POST")
                self.assertEqual(partial["status"], 404)
                self.assertEqual(calls, [])

                (Path(td) / "myshow.syft.json").write_text("{}", encoding="utf-8")
                ok = self._request("/promote?slug=myshow", method="POST")
                self.assertEqual(ok["status"], 200)
                self.assertTrue(ok["body"]["ok"])
                self.assertEqual(ok["body"]["slug"], "myshow")
                self.assertEqual(ok["body"]["cuts"], 1)
                self.assertEqual(ok["body"]["segments"],
                                 summary["segments"])
                self.assertTrue(ok["body"]["pushed"])
                self.assertTrue(ok["body"]["registry"])
                self.assertEqual(len(calls), 1)
                args, kwargs = calls[0]
                import sys as _sys
                self.assertEqual(args[0], _sys.executable)
                self.assertTrue(args[1].endswith("promote_filter.py"))
                self.assertEqual(args[1], str(cs._scan_promote_path()))
                self.assertEqual(
                    args[2:],
                    ["--slug", "myshow", "--runs-dir", td, "--apply"])
                self.assertTrue(kwargs["capture_output"])
                self.assertTrue(kwargs["text"])
                self.assertEqual(kwargs["timeout"], 180)

                # Subprocess failure (rc != 0) -> 502 with the tail.
                cs.subprocess.run = fake_run_factory(
                    returncode=2,
                    stdout=json.dumps({"ok": False, "slug": "myshow",
                                       "error": "nope"}) + "\n",
                    stderr="boom: missing refine json")
                failed = self._request("/promote?slug=myshow",
                                       method="POST")
                self.assertEqual(failed["status"], 502)
                self.assertFalse(failed["body"]["ok"])
                self.assertIn("boom: missing refine json",
                              failed["body"]["error"])

                # Unparseable last stdout line (rc 0) -> 502 as well.
                cs.subprocess.run = fake_run_factory(
                    returncode=0, stdout="not json\n", stderr="")
                unparsed = self._request("/promote?slug=myshow",
                                         method="POST")
                self.assertEqual(unparsed["status"], 502)
                self.assertFalse(unparsed["body"]["ok"])
                self.assertIn("not json", unparsed["body"]["error"])
            finally:
                cs._scan_runs_dir = orig_runs
                cs.subprocess.run = orig_run

    # -- (h) serve-mode ---------------------------------------------------
    def test_serve_mode_get_post_copies_and_manual(self):
        orig_monitor_path = cs._scan_monitor_path
        orig_serve_env = os.environ.get("SERVE_DIR")
        with tempfile.TemporaryDirectory() as td:
            serve_dir = Path(td)
            monitor = serve_dir / "scan_monitor.html"
            monitor.write_text("SCANMONITOR")
            os.environ["SERVE_DIR"] = td
            cs._scan_monitor_path = lambda: monitor
            try:
                got = self._request("/serve-mode")
                self.assertEqual(got["status"], 200)
                self.assertTrue(got["body"]["ok"])
                self.assertEqual(got["body"]["mode"], "player")
                self.assertFalse(got["body"]["manual"])
                self.assertIsInstance(got["body"]["scan_active"], bool)

                bad = self._request("/serve-mode?mode=bogus",
                                    method="POST")
                self.assertEqual(bad["status"], 400)
                missing = self._request("/serve-mode", method="POST")
                self.assertEqual(missing["status"], 400)

                posted = self._request("/serve-mode?mode=scan",
                                       method="POST")
                self.assertEqual(posted["status"], 200)
                self.assertEqual(posted["body"]["mode"], "scan")
                self.assertTrue(posted["body"]["manual"])
                self.assertEqual((serve_dir / "index.html").read_text(),
                                 "SCANMONITOR")

                got = self._request("/serve-mode")
                self.assertEqual(got["body"]["mode"], "scan")
                self.assertTrue(got["body"]["manual"])

                state = self._request("/state")
                self.assertEqual(state["status"], 200)
                self.assertEqual(state["body"]["serve_mode"], "scan")

                posted = self._request("/serve-mode?mode=player",
                                       method="POST")
                self.assertEqual(posted["status"], 200)
                self.assertEqual(posted["body"]["mode"], "player")
                self.assertTrue(posted["body"]["manual"])
                self.assertEqual(
                    (serve_dir / "index.html").read_bytes(),
                    cs._serve_player_path().read_bytes())
            finally:
                cs._scan_monitor_path = orig_monitor_path
                if orig_serve_env is None:
                    os.environ.pop("SERVE_DIR", None)
                else:
                    os.environ["SERVE_DIR"] = orig_serve_env


class DirectSeekTargetTest(unittest.TestCase):
    """direct_seek_target: chunked dur (<< pres_max) must fall through
    to the bar-click path; whole-asset dur takes the direct set."""

    def test_chunked_disney_dur_rejected(self):
        # Verified live bug: dur is the chunk asset duration, target
        # 1150 + (chunk - 2562) went negative and clamped to chunk start.
        self.assertIsNone(cs.direct_seek_target(1150.0, 600.0, 2562.0))
        self.assertIsNone(cs.direct_seek_target(1150.0, 2531.0, 2562.0))

    def test_whole_asset_offset_allowed(self):
        # Peacock whole-asset: dur slightly above pres_max.
        self.assertAlmostEqual(
            cs.direct_seek_target(100.0, 11018.8, 10824.0), 294.8)
        # Small negative offset within tolerance is still direct.
        self.assertAlmostEqual(
            cs.direct_seek_target(100.0, 2550.0, 2562.0), 88.0)
        # Boundary: dur == pres_max - 30 exactly is allowed.
        self.assertAlmostEqual(
            cs.direct_seek_target(100.0, 2532.0, 2562.0), 70.0)

    def test_missing_or_nonfinite_rejected(self):
        self.assertIsNone(cs.direct_seek_target(100.0, None, 2562.0))
        self.assertIsNone(cs.direct_seek_target(100.0, 2562.0, None))
        self.assertIsNone(cs.direct_seek_target(100.0, float("inf"), 2562.0))
        self.assertIsNone(cs.direct_seek_target(100.0, 2562.0, float("nan")))
        self.assertIsNone(cs.direct_seek_target(100.0, "2562", 2562.0))
        self.assertIsNone(cs.direct_seek_target(100.0, True, 2562.0))


if __name__ == "__main__":
    unittest.main()
