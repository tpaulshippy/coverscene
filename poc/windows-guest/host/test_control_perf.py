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

EP1 = "https://www.disneyplus.com/play/2a2a3219-926d-44cc-9034-cbc35cc8b9fa"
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
        cs._LAST_EP_NUM["value"] = cs._AX_EP_UNSET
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
        # episode-number change clears the negative entry, so the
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
        self.assertTrue(tr.seed_from_ax(ax_abs, info["t"], info["ep_num"],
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


if __name__ == "__main__":
    unittest.main()
