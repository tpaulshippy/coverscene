"""Synthetic tests for control_server.AbsoluteTracker (no live guest)."""

import importlib.util
import json
import os
import signal
import tempfile
import time
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "control_server",
    Path(__file__).resolve().parent / "control_server.py")
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

EP1 = "https://www.disneyplus.com/play/11111111-1111-4111-8111-111111111111"
EP2 = "https://www.disneyplus.com/play/22222222-2222-4222-8222-222222222222"
EP3 = "https://www.disneyplus.com/play/33333333-3333-4333-8333-333333333333"
EP1_UUID = "11111111-1111-4111-8111-111111111111"
EP2_UUID = "22222222-2222-4222-8222-222222222222"
EP3_UUID = "33333333-3333-4333-8333-333333333333"
# Production EPISODES is empty (no titles verified); stub a synthetic
# verified set so verified-episode branches are exercised with the
# synthetic UUIDs above.
cs.EPISODES = {
    1: (EP1_UUID, "Ep1", 3072),
    2: (EP2_UUID, "Ep2", 2762),
    3: (EP3_UUID, "Ep3", 3271),
}
OTHER_URL = ("https://www.disneyplus.com/play/"
             "44444444-4444-4444-4444-444444444444")
PEACOCK_URL = ("https://www.peacocktv.com/watch/playback/vod/_/"
               "602FD345-3AD6-33FD-A70D-A0E059B8D38A")
U1 = "11111111-1111-1111-1111-111111111111"
U2 = "22222222-2222-2222-2222-222222222222"
U3 = "33333333-3333-3333-3333-333333333333"
U4 = "44444444-4444-4444-4444-444444444444"
U9 = "99999999-9999-9999-9999-999999999999"
SHOW_TITLE = "Agents of S.H.I.E.L.D. | Disney+"
CATALOGUE_EPS = [
    {"season": 1, "episode": 1, "title": "Ep1", "runtime_min": 40,
     "play_uuid": U1},
    {"season": 1, "episode": 2, "title": "Ep2", "runtime_min": 41,
     "play_uuid": U4},
    {"season": 1, "episode": 3, "title": "Ep3", "runtime_min": 42,
     "play_uuid": U2},
]


def state(t, dur, url=EP1):
    return {"t": t, "dur": dur, "url": url, "paused": False}


class TestAbsoluteTracker(unittest.TestCase):
    def setUp(self):
        self.ax = [1000.0]
        cs.fetch_ax_clock = lambda: self.ax[0]
        self.tr = cs.AbsoluteTracker()

    def test_seed_from_ax_clock(self):
        # No seeding until the chunk is definitively content (dur > 240
        # and growing); before that abs is None (client falls back).
        abs_t, _ = self.tr.update(state(0.0, 50.0))
        self.assertIsNone(abs_t)
        abs_t, _ = self.tr.update(state(100.0, 150.0))
        self.assertIsNone(abs_t)
        abs_t, in_ad = self.tr.update(state(300.0, 500.0))
        self.assertEqual(abs_t, 1000.0)
        self.assertFalse(in_ad)
        # Restart-from-beginning heuristic: anchored far into the episode,
        # then a near-zero content-like sample (dur unknown, as on a
        # fresh play URL) drops the anchor (abs None until reseeded).
        # Ad-like samples (dur <=240) must NOT reset -- see ad test.
        abs_t, _ = self.tr.update(state(20.0, None))
        self.assertIsNone(abs_t)

    def test_ad_chunk_freezes_and_offsets(self):
        self.tr.update(state(0.0, 50.0))
        self.tr.update(state(99.0, 150.0))
        abs_t, _ = self.tr.update(state(300.0, 500.0))  # seeds: offset 700
        self.assertEqual(abs_t, 1000.0)
        abs_t, in_ad = self.tr.update(state(20.0, 50.0))   # ad chunk starts
        self.assertFalse(in_ad)  # first ad sample: provisional content
        self.assertEqual(abs_t, 1220.0)
        abs_t, in_ad = self.tr.update(state(40.0, 50.0))   # ad confirmed
        self.assertTrue(in_ad)
        self.assertEqual(abs_t, 1220.0)  # frozen at ad entry
        # Ad->content boundary: durations match (50), so the tracker keeps
        # one chunk; it flips back to content once duration grows. The ad
        # contributed 0 to the offset either way.
        abs_t, in_ad = self.tr.update(state(10.0, 50.0))   # content resumes
        self.assertEqual(abs_t, 1220.0)
        self.assertTrue(in_ad)
        abs_t, in_ad = self.tr.update(state(100.0, 150.0))
        self.assertFalse(in_ad)
        self.assertEqual(abs_t, 1300.0)  # offset 1200 (700 seed + 500 chunk)

    def test_grew_past_reported_duration_is_not_ad(self):
        # MSE chunk first reports a short finite duration (35s), then
        # duration goes unknown (Infinity/null) as the stream grows and
        # t runs well past 35: the frozen dur_max must not pin in_ad.
        self.tr.update(state(22.0, 35.0))
        _, in_ad = self.tr.update(state(30.0, 35.0))
        self.assertTrue(in_ad)
        _, in_ad = self.tr.update(state(100.0, None))
        self.assertFalse(in_ad)

    def test_unknown_duration_first_chunk_is_not_ad_by_duration(self):
        # Regression: a legitimate episode-start content chunk reports
        # dur=None until near its end, with t_min~20 from preload
        # swap-in -- indistinguishable by (t, dur) from a preroll ad,
        # so duration must not vote until finite. Unanchored -> None.
        for t in (25.0, 60.0, 120.0, 300.0):
            abs_t, in_ad = self.tr.update(state(t, None))
            self.assertFalse(in_ad)
            self.assertIsNone(abs_t)

    def test_ax_abs_interpolation(self):
        self.assertEqual(cs._ax_abs(1000.0, 200.0, 200.0), 1000.0)
        self.assertEqual(cs._ax_abs(1000.0, 200.0, 210.0), 1010.0)
        self.assertIsNone(cs._ax_abs(None, 200.0, 210.0))
        # AX readout is remaining time: position = slider_max - remaining.
        # Most common remaining (2488) -> 3012-2488 = 524; ref picks it too.
        self.assertEqual(
            cs._parse_ax_clock(["x", "41:28", "41:28", "51:12"],
                               slider_max=3012), 524)
        self.assertEqual(
            cs._parse_ax_clock(["41:28", "51:12"], slider_max=3012,
                               ref_pos=520), 524)
        # Ad-pod tie: ad countdown (0:59) vs content remaining (41:36),
        # no tracker anchor -- the slider's own value disambiguates.
        self.assertEqual(
            cs._parse_ax_clock(["0:59", "0:59", "41:36", "41:36"],
                               slider_max=3012, slider_now=515), 516)
        # Slider value wins even over a stale tracker ref.
        self.assertEqual(
            cs._parse_ax_clock(["0:59", "41:36"], slider_max=3012,
                               ref_pos=2953, slider_now=515), 516)

    def test_stall_detector_triggers_reload_once(self):
        import time
        spawned = []

        class FakeThread:
            def __init__(self, target=None, daemon=None):
                spawned.append(target)

            def start(self):
                pass

        orig = cs.threading.Thread
        cs.threading.Thread = FakeThread
        try:
            cs._STALL.update({"t": None, "since": 0.0, "last_reload": 0.0})
            cs._maybe_unstick({"t": 100.0, "paused": False})
            self.assertEqual(spawned, [])
            cs._STALL["since"] = time.monotonic() - 13
            cs._maybe_unstick({"t": 100.0, "paused": False})
            self.assertEqual(len(spawned), 1)
            # Cooldown + reset since: immediate re-call does not retrigger.
            cs._maybe_unstick({"t": 100.0, "paused": False})
            self.assertEqual(len(spawned), 1)
            # Paused resets tracking.
            cs._maybe_unstick({"t": 100.0, "paused": True})
            self.assertIsNone(cs._STALL["t"])
        finally:
            cs.threading.Thread = orig
            cs._STALL.update({"t": None, "since": 0.0, "last_reload": 0.0})

    def test_episode_reset(self):
        self.tr.update(state(0.0, 50.0))
        self.tr.update(state(300.0, 500.0))  # anchored on ep1
        self.ax[0] = 300.0
        abs_t, _ = self.tr.update(state(10.0, 50.0, url=EP2))
        self.assertIsNone(abs_t)  # reset: unanchored until dur > 240
        abs_t, _ = self.tr.update(state(300.0, 500.0, url=EP2))
        self.assertEqual(abs_t, 300.0)


class TestAssetKeyAndFilterStatus(unittest.TestCase):
    def test_asset_key_disney_play_url(self):
        self.assertEqual(cs._asset_key(EP1), EP1_UUID)

    def test_asset_key_peacock_url_lowercases_first_uuid(self):
        self.assertEqual(cs._asset_key(PEACOCK_URL),
                         "602fd345-3ad6-33fd-a70d-a0e059b8d38a")

    def test_asset_key_first_uuid_wins(self):
        url = f"https://example.com/{EP2_UUID.upper()}/{EP1_UUID}"
        self.assertEqual(cs._asset_key(url), EP2_UUID)

    def test_asset_key_no_uuid(self):
        self.assertIsNone(cs._asset_key(
            "https://www.peacocktv.com/watch/playback/vod/_/abc"))
        self.assertIsNone(cs._asset_key("https://example.com/watch"))
        self.assertIsNone(cs._asset_key(""))
        self.assertIsNone(cs._asset_key(None))

    def _filter_state(self, payload, url=EP1):
        return {"url": url, "filter": json.dumps(payload)}

    def test_filter_status_valid_filtered(self):
        st = self._filter_state(
            {"asset": EP1_UUID, "status": "filtered", "count": 3})
        self.assertEqual(cs._filter_status_from_state(st), ("filtered", 3))

    def test_filter_status_valid_checked(self):
        st = self._filter_state(
            {"asset": EP1_UUID, "status": "checked", "count": 0})
        self.assertEqual(cs._filter_status_from_state(st), ("checked", 0))

    def test_filter_status_valid_off(self):
        # Cuts exist but every category is disabled: published as
        # "off" with the enabled count (0), distinct from "checked".
        st = self._filter_state(
            {"asset": EP1_UUID, "status": "off", "count": 0,
             "totalCount": 12})
        self.assertEqual(cs._filter_status_from_state(st), ("off", 0))

    def test_filter_status_unfiltered_passthrough(self):
        st = self._filter_state(
            {"asset": EP1_UUID, "status": "unfiltered", "count": 0})
        self.assertEqual(cs._filter_status_from_state(st),
                         ("unfiltered", 0))

    def test_filter_status_asset_mismatch(self):
        st = self._filter_state(
            {"asset": EP2_UUID, "status": "filtered", "count": 3})
        self.assertEqual(cs._filter_status_from_state(st),
                         ("unfiltered", 0))

    def test_filter_status_malformed_json(self):
        st = {"url": EP1, "filter": "{not json"}
        self.assertEqual(cs._filter_status_from_state(st),
                         ("unfiltered", 0))

    def test_filter_status_missing(self):
        self.assertEqual(cs._filter_status_from_state({"url": EP1}),
                         ("unfiltered", 0))
        self.assertEqual(
            cs._filter_status_from_state({"url": EP1, "filter": None}),
            ("unfiltered", 0))
        self.assertEqual(cs._filter_status_from_state({}),
                         ("unfiltered", 0))

    def test_filter_status_bad_status_defaults(self):
        st = self._filter_state(
            {"asset": EP1_UUID, "status": "bogus", "count": 5})
        self.assertEqual(cs._filter_status_from_state(st),
                         ("unfiltered", 0))

    def test_enrich_filter_and_has_next_fields(self):
        cs.TRACKER = cs.AbsoluteTracker()
        cs._AX_CACHE.update({"ax": None, "t_mid": None, "t2": None,
                             "wall": 0.0, "prev_ax": None})
        try:
            cs._LAST_ASSET_KEY["value"] = EP1_UUID
            cs._AX_PLAY_NEXT["value"] = True
            out = cs._enrich({
                "url": EP1, "paused": True, "t": 10.0, "dur": 50.0,
                "filter": json.dumps({"asset": EP1_UUID,
                                      "status": "filtered", "count": 2}),
            })
            self.assertEqual(out["filter_status"], "filtered")
            self.assertEqual(out["filter_count"], 2)
            self.assertTrue(out["has_next_episode"])
            self.assertEqual(out["episode"]["num"], 1)
            self.assertIn("runtime_s", out)
            # Asset change: PLAY NEXT knowledge resets to unknown and
            # a missing filter badges unfiltered/0.
            out = cs._enrich({
                "url": EP2, "paused": True, "t": 10.0, "dur": 50.0,
                "filter": None,
            })
            self.assertIsNone(out["has_next_episode"])
            self.assertEqual(out["filter_status"], "unfiltered")
            self.assertEqual(out["filter_count"], 0)
        finally:
            cs.TRACKER = cs.AbsoluteTracker()
            cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
            cs._AX_PLAY_NEXT["value"] = None

    def test_enrich_pres_max_sticky_per_asset(self):
        cs.TRACKER = cs.AbsoluteTracker()
        cs._AX_CACHE.update({"ax": None, "t_mid": None, "t2": None,
                             "wall": 0.0, "prev_ax": None})
        try:
            cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
            cs._AX_PLAY_NEXT["value"] = None
            cs._LAST_PRES_MAX["asset_key"] = None
            cs._LAST_PRES_MAX["value"] = None
            out = cs._enrich({
                "url": EP1, "paused": True, "t": 10.0, "dur": 50.0,
                "pres_max": 2562.0,
            })
            self.assertEqual(out["pres_max"], 2562.0)
            # Slider unmounted this poll: cached value replays.
            out = cs._enrich({
                "url": EP1, "paused": True, "t": 10.0, "dur": 50.0,
                "pres_max": None,
            })
            self.assertEqual(out["pres_max"], 2562.0)
            # Different asset: cache must not leak across assets.
            out = cs._enrich({
                "url": EP2, "paused": True, "t": 10.0, "dur": 50.0,
                "pres_max": None,
            })
            self.assertIsNone(out["pres_max"])
        finally:
            cs.TRACKER = cs.AbsoluteTracker()
            cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
            cs._AX_PLAY_NEXT["value"] = None
            cs._LAST_PRES_MAX["asset_key"] = None
            cs._LAST_PRES_MAX["value"] = None


class TestHandleEpisodeDelta(unittest.TestCase):
    def setUp(self):
        self._orig_eval_js = cs.eval_js
        self._orig_goto = cs._goto_and_apply
        self._orig_play_next = cs._play_next_async
        self._orig_catalogue = cs._catalogue_for_title
        self._orig_is_playable = cs._is_playable_asset
        self._orig_active_scan = cs._active_scan_asset_keys
        self.goto_calls = []
        self.play_next_calls = 0
        self.catalogue_calls = []
        self.eval_calls = []
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None
        cs._AX_CACHE.update({"ax": None, "t_mid": None, "t2": None,
                             "wall": 0.0, "prev_ax": None})

    def tearDown(self):
        cs.eval_js = self._orig_eval_js
        cs._goto_and_apply = self._orig_goto
        cs._play_next_async = self._orig_play_next
        cs._catalogue_for_title = self._orig_catalogue
        cs._is_playable_asset = self._orig_is_playable
        cs._active_scan_asset_keys = self._orig_active_scan
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None

    def _stub(self, cur_url, goto_url=None, play_next_url=None,
              play_next_exc=None, cur_title=None, catalogue=None,
              stub_catalogue=False, playable=None, scan_keys=None):
        test = self

        async def fake_eval_js(expr):
            test.eval_calls.append(expr)
            return json.dumps({"url": cur_url, "title": cur_title,
                               "paused": False,
                               "t": 10.0, "dur": 50.0})

        async def fake_goto(uuid):
            test.goto_calls.append(uuid)
            return {"url": goto_url, "paused": True,
                    "t": 10.0, "dur": 50.0}

        async def fake_play_next():
            test.play_next_calls += 1
            if play_next_exc is not None:
                raise play_next_exc
            return {"url": play_next_url, "paused": True,
                    "t": 10.0, "dur": 50.0}

        def fake_catalogue(title, allow_fetch=False):
            test.catalogue_calls.append((title, allow_fetch))
            return catalogue

        cs.eval_js = fake_eval_js
        cs._goto_and_apply = fake_goto
        cs._play_next_async = fake_play_next
        if stub_catalogue:
            cs._catalogue_for_title = fake_catalogue
        if playable is not None:
            playable_set = {str(u).lower() for u in playable}
            cs._is_playable_asset = (
                lambda ak: bool(ak) and str(ak).lower() in playable_set)
        if scan_keys is not None:
            scan_set = {str(u).lower() for u in scan_keys}
            cs._active_scan_asset_keys = lambda: set(scan_set)

    def test_delta_zero_rejected(self):
        self._stub(EP1)
        code, body = cs._handle_episode({"delta": ["0"]})
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "delta must be nonzero")
        self.assertEqual(self.goto_calls, [])
        self.assertEqual(self.play_next_calls, 0)

    def test_delta_magnitude_rejected(self):
        self._stub(EP1)
        code, body = cs._handle_episode({"delta": ["2"]})
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "delta must be 1 or -1")
        self.assertEqual(self.goto_calls, [])
        self.assertEqual(self.play_next_calls, 0)

    def test_delta_prev_at_ep1_catalogue_unavailable(self):
        # EP1 has no verified previous; the Disney catalogue path
        # (no title in this stub -> no catalogue) answers 404
        # catalogue-unavailable, replacing the pass-1 400.
        self._stub(EP1)
        code, body = cs._handle_episode({"delta": ["-1"]})
        self.assertEqual(code, 404)
        self.assertEqual(body["error"],
                         "episode catalogue unavailable for this title")
        self.assertEqual(self.goto_calls, [])
        self.assertEqual(self.play_next_calls, 0)

    def test_delta_prev_outside_verified_unavailable(self):
        self._stub(PEACOCK_URL)
        code, body = cs._handle_episode({"delta": ["-1"]})
        self.assertEqual(code, 400)
        self.assertIn("previous episode unavailable", body["error"])
        self.assertEqual(self.play_next_calls, 0)

    def test_delta_next_verified_goto(self):
        self._stub(EP1, goto_url=EP2, playable={EP1_UUID, EP2_UUID, EP3_UUID})
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.goto_calls, [EP2_UUID])
        self.assertEqual(self.play_next_calls, 0)
        self.assertEqual(body["episode"]["num"], 2)

    def test_delta_prev_verified_goto(self):
        self._stub(EP2, goto_url=EP1, playable={EP1_UUID, EP2_UUID, EP3_UUID})
        code, body = cs._handle_episode({"delta": ["-1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.goto_calls, [EP1_UUID])
        self.assertEqual(body["episode"]["num"], 1)

    def test_delta_next_at_ep3_uses_play_next(self):
        self._stub(EP3, play_next_url=OTHER_URL)
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.goto_calls, [])
        self.assertEqual(self.play_next_calls, 1)
        self.assertIsNone(body["episode"])  # outside the verified set
        self.assertIsNone(body["has_next_episode"])  # reset for new asset

    def test_delta_next_outside_verified_uses_play_next(self):
        self._stub(PEACOCK_URL, play_next_url=OTHER_URL)
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.play_next_calls, 1)
        self.assertEqual(self.goto_calls, [])

    def test_delta_next_no_button_404(self):
        self._stub(EP3, play_next_exc=cs._PlayNextNotFound("no button"))
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 404)
        self.assertEqual(body, {"ok": False, "action": "episode",
                                "error": "no PLAY NEXT button "
                                         "(no next episode)"})

    def test_delta_prev_generic_catalogue_goto(self):
        # Current = CATALOGUE_EPS[1] (U4); prev is U1.
        self._stub(OTHER_URL, goto_url=f"https://www.disneyplus.com/play/{U1}",
                   cur_title=SHOW_TITLE, catalogue=list(CATALOGUE_EPS),
                   stub_catalogue=True, playable={U1, U4, U2})
        code, body = cs._handle_episode({"delta": ["-1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.goto_calls, [U1])
        self.assertEqual(self.play_next_calls, 0)
        self.assertEqual(body["url"],
                         f"https://www.disneyplus.com/play/{U1}")

    def test_delta_next_generic_catalogue_goto(self):
        # Current = CATALOGUE_EPS[1] (U4); next is U2.
        self._stub(OTHER_URL, goto_url=f"https://www.disneyplus.com/play/{U2}",
                   cur_title=SHOW_TITLE, catalogue=list(CATALOGUE_EPS),
                   stub_catalogue=True, playable={U1, U4, U2})
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.goto_calls, [U2])
        self.assertEqual(self.play_next_calls, 0)
        self.assertEqual(self.catalogue_calls,
                         [("Agents of S.H.I.E.L.D.", True)])

    def test_delta_prev_first_episode_404(self):
        self._stub(f"https://www.disneyplus.com/play/{U1}",
                   cur_title=SHOW_TITLE, catalogue=list(CATALOGUE_EPS),
                   stub_catalogue=True, playable={U1, U4, U2})
        code, body = cs._handle_episode({"delta": ["-1"]})
        self.assertEqual(code, 404)
        self.assertEqual(body["error"], "no filtered previous episode")
        self.assertEqual(self.goto_calls, [])
        self.assertEqual(self.play_next_calls, 0)

    def test_delta_next_last_episode_404_no_play_next(self):
        self._stub(f"https://www.disneyplus.com/play/{U2}",
                   play_next_url=OTHER_URL, cur_title=SHOW_TITLE,
                   catalogue=list(CATALOGUE_EPS), stub_catalogue=True,
                   playable={U1, U4, U2})
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 404)
        self.assertEqual(body["error"], "no filtered next episode")
        self.assertEqual(self.goto_calls, [])
        self.assertEqual(self.play_next_calls, 0)  # PLAY NEXT not tried

    def test_delta_next_catalogue_miss_uses_play_next(self):
        self._stub(OTHER_URL, play_next_url=EP1, cur_title=SHOW_TITLE,
                   catalogue=None, stub_catalogue=True)
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.goto_calls, [])
        self.assertEqual(self.play_next_calls, 1)

    def test_delta_prev_catalogue_miss_404(self):
        self._stub(OTHER_URL, cur_title=SHOW_TITLE,
                   catalogue=None, stub_catalogue=True)
        code, body = cs._handle_episode({"delta": ["-1"]})
        self.assertEqual(code, 404)
        self.assertEqual(body["error"],
                         "episode catalogue unavailable for this title")
        self.assertEqual(self.goto_calls, [])
        self.assertEqual(self.play_next_calls, 0)

    def test_delta_next_catalogue_walk_skips_unplayable(self):
        eps = list(CATALOGUE_EPS) + [
            {"season": 1, "episode": 4, "title": "Ep4", "runtime_min": 43,
             "play_uuid": U3}]
        # Current U4 (idx 1); next U2 is unplayable, U3 after it is not.
        self._stub(OTHER_URL,
                   goto_url=f"https://www.disneyplus.com/play/{U3}",
                   cur_title=SHOW_TITLE, catalogue=eps,
                   stub_catalogue=True, playable={U1, U4, U3})
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.goto_calls, [U3])
        self.assertEqual(self.play_next_calls, 0)

    def test_delta_next_verified_unplayable_falls_to_catalogue(self):
        # EP2 (verified next from EP1) is removed from the library;
        # the catalogue walk from EP1 skips it and lands on EP3.
        eps = [
            {"season": 1, "episode": 1, "title": "A", "runtime_min": 40,
             "play_uuid": EP1_UUID},
            {"season": 1, "episode": 2, "title": "B", "runtime_min": 41,
             "play_uuid": EP2_UUID},
            {"season": 1, "episode": 3, "title": "C", "runtime_min": 42,
             "play_uuid": EP3_UUID},
        ]
        self._stub(EP1, goto_url=EP3, cur_title=SHOW_TITLE, catalogue=eps,
                   stub_catalogue=True,
                   playable={EP1_UUID, EP3_UUID})
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.goto_calls, [EP3_UUID])
        self.assertEqual(self.play_next_calls, 0)

    def test_play_next_unplayable_unscanned_pauses(self):
        landed = f"https://www.disneyplus.com/play/{U2}"
        self._stub(OTHER_URL, play_next_url=landed, cur_title=SHOW_TITLE,
                   catalogue=None, stub_catalogue=True, playable=set(),
                   scan_keys=set())
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.play_next_calls, 1)
        pause_exprs = [e for e in self.eval_calls if "v.pause()" in e]
        self.assertEqual(len(pause_exprs), 1)

    def test_play_next_unplayable_but_scanning_no_pause(self):
        landed = f"https://www.disneyplus.com/play/{U2}"
        self._stub(OTHER_URL, play_next_url=landed, cur_title=SHOW_TITLE,
                   catalogue=None, stub_catalogue=True, playable=set(),
                   scan_keys={U2})
        code, body = cs._handle_episode({"delta": ["1"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.play_next_calls, 1)
        self.assertFalse(any("v.pause()" in e for e in self.eval_calls))

    def test_n_outside_verified_unchanged(self):
        self._stub(EP1)
        code, body = cs._handle_episode({"n": ["4"]})
        self.assertEqual(code, 400)
        self.assertIn("outside verified set", body["error"])
        self.assertEqual(self.goto_calls, [])


class TestJustWatchHelpers(unittest.TestCase):
    def test_clean_show_title(self):
        self.assertEqual(
            cs._clean_show_title("Agents of S.H.I.E.L.D. | Disney+"),
            "Agents of S.H.I.E.L.D.")
        self.assertEqual(
            cs._clean_show_title("Watch Example - Disney+"),
            "Example")
        self.assertEqual(cs._clean_show_title("Some Show - Peacock"),
                         "Some Show")
        self.assertEqual(cs._clean_show_title("watch the bear | Hulu"),
                         "the bear")
        self.assertEqual(cs._clean_show_title("  Plain Title  "),
                         "Plain Title")
        self.assertEqual(cs._clean_show_title(None), "")
        self.assertEqual(cs._clean_show_title(""), "")

    def _edges(self):
        return [
            {"node": {"id": "ts999",
                      "content": {"title": "Agents of Something Else"}}},
            {"node": {"id": "ts5",
                      "content": {"title": "Marvel's Agents of S.H.I.E.L.D."}}},
            {"node": {"id": "ts7",
                      "content": {"title": "Agents of S.H.I.E.L.D."}}},
        ]

    def test_pick_show_exact_beats_earlier_containment(self):
        self.assertEqual(
            cs._jw_pick_show(self._edges(), "Agents of S.H.I.E.L.D."),
            "ts7")

    def test_pick_show_marvels_prefix_containment(self):
        edges = [e for e in self._edges()
                 if e["node"]["id"] in ("ts999", "ts5")]
        self.assertEqual(
            cs._jw_pick_show(edges, "Agents of S.H.I.E.L.D."), "ts5")

    def test_pick_show_no_match(self):
        self.assertIsNone(
            cs._jw_pick_show(self._edges(), "Completely Unrelated"))
        self.assertIsNone(cs._jw_pick_show([], "Agents of S.H.I.E.L.D."))
        self.assertIsNone(cs._jw_pick_show(None, "Agents of S.H.I.E.L.D."))
        self.assertIsNone(cs._jw_pick_show(self._edges(), ""))

    def test_episodes_from_details(self):
        def offer(**kw):
            base = {"package": {"packageId": 337, "shortName": "dnp"}}
            base.update(kw)
            return base

        def ep(title, season, episode, runtime, offers):
            return {"content": {"title": title, "runtime": runtime,
                                "seasonNumber": season,
                                "episodeNumber": episode},
                    "offers": offers}

        data = {"node": {"seasons": [
            {"episodes": [
                # Season 0 special: skipped even with a Disney offer.
                ep("Special", 0, 1, 10,
                   [offer(deeplinkURL=f"https://www.disneyplus.com/play/{U9}")]),
                # S1E2 out of order; deeplink preferred over a
                # different play UUID in standardWebURL.
                ep("Ep2", 1, 2, 42,
                   [offer(deeplinkURL=f"https://www.disneyplus.com/play/{U2}",
                          standardWebURL=f"https://www.disneyplus.com/play/{U9}")]),
                # Entity-only standardWebURL: skipped.
                ep("Ep1 entity", 1, 1, 41,
                   [offer(standardWebURL="https://www.disneyplus.com/browse/entity-abc")]),
                # Affiliate-wrapped standardWebURL: ?u= unwrap.
                ep("Ep3", 1, 3, 43,
                   [offer(standardWebURL="https://go.bn5x.net/click?u="
                                         "https%3A%2F%2Fwww.disneyplus.com"
                                         f"%2Fplay%2F{U3}&x=1")]),
                # Duplicate of S1E2's uuid: deduped.
                ep("Ep2 dup", 1, 2, 42,
                   [offer(deeplinkURL=f"https://www.disneyplus.com/play/{U2}")]),
                # Non-Disney offer only: skipped.
                ep("Ep4 Netflix", 1, 4, 44,
                   [{"deeplinkURL": "https://www.netflix.com/watch/123",
                     "package": {"packageId": 8, "shortName": "nfx"}}]),
                # Hulu-on-Disney+ bundle: dnp offer is the series entity
                # (no play UUID) but the Hulu watch UUID is the guest's
                # disneyplus.com/play/ UUID (bundle shape, verified
                # live against JW).
                ep("Ep5 HuluBundle", 1, 5, 45,
                   [offer(deeplinkURL="https://www.disneyplus.com/browse/"
                                      "entity-abc"),
                    {"deeplinkURL": f"https://www.hulu.com/watch/{U9}",
                     "standardWebURL": f"https://www.hulu.com/watch/{U9}",
                     "package": {"packageId": 15, "shortName": "hlu"}}]),
            ]},
            {"episodes": [
                ep("S2E1", 2, 1, 44,
                   [offer(deeplinkURL=f"https://www.disneyplus.com/play/{U4}")]),
            ]},
        ]}}
        self.assertEqual(cs._jw_episodes_from_details(data), [
            {"season": 1, "episode": 2, "title": "Ep2", "runtime_min": 42,
             "play_uuid": U2},
            {"season": 1, "episode": 3, "title": "Ep3", "runtime_min": 43,
             "play_uuid": U3},
            {"season": 1, "episode": 5, "title": "Ep5 HuluBundle",
             "runtime_min": 45, "play_uuid": U9},
            {"season": 2, "episode": 1, "title": "S2E1", "runtime_min": 44,
             "play_uuid": U4},
        ])

    def test_episodes_from_details_empty_shapes(self):
        self.assertEqual(cs._jw_episodes_from_details(None), [])
        self.assertEqual(cs._jw_episodes_from_details({}), [])
        self.assertEqual(
            cs._jw_episodes_from_details({"data": {"node": {}}}), [])


class TestCatalogueCache(unittest.TestCase):
    def setUp(self):
        self._orig_fetch = cs._jw_fetch_catalogue
        self.fetch_calls = []
        self.fetch_result = list(CATALOGUE_EPS)
        self.fetch_exc = None

        def fake_fetch(cleaned_title):
            self.fetch_calls.append(cleaned_title)
            if self.fetch_exc is not None:
                raise self.fetch_exc
            return list(self.fetch_result)

        cs._jw_fetch_catalogue = fake_fetch
        with cs._CATALOGUE_LOCK:
            cs._CATALOGUE.clear()
            cs._CATALOGUE_FETCHING.clear()

    def tearDown(self):
        cs._jw_fetch_catalogue = self._orig_fetch
        with cs._CATALOGUE_LOCK:
            cs._CATALOGUE.clear()
            cs._CATALOGUE_FETCHING.clear()

    def test_allow_fetch_false_miss_never_fetches(self):
        self.assertIsNone(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", False))
        self.assertEqual(self.fetch_calls, [])

    def test_fetch_then_fresh_hit_served_from_cache(self):
        eps = cs._catalogue_for_title(SHOW_TITLE, allow_fetch=True)
        self.assertEqual(eps, CATALOGUE_EPS)
        self.assertEqual(self.fetch_calls, ["Agents of S.H.I.E.L.D."])
        # Fresh hit: neither mode refetches.
        self.assertEqual(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", True),
            CATALOGUE_EPS)
        self.assertEqual(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", False),
            CATALOGUE_EPS)
        self.assertEqual(len(self.fetch_calls), 1)

    def test_fetch_failure_negative_cached(self):
        self.fetch_exc = RuntimeError("boom")
        self.assertIsNone(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", True))
        self.assertEqual(len(self.fetch_calls), 1)
        # Fresh negative: no refetch even when fetching is allowed.
        self.assertIsNone(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", True))
        self.assertIsNone(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", False))
        self.assertEqual(len(self.fetch_calls), 1)

    def test_fetch_empty_negative_cached(self):
        self.fetch_result = []
        self.assertEqual(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", True), [])
        self.assertEqual(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", False), [])
        self.assertEqual(len(self.fetch_calls), 1)

    def test_kick_fetches_in_background_once(self):
        self.assertTrue(cs._catalogue_kick(SHOW_TITLE))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if cs._catalogue_for_title("Agents of S.H.I.E.L.D.", False):
                break
            time.sleep(0.01)
        self.assertEqual(
            cs._catalogue_for_title("Agents of S.H.I.E.L.D.", False),
            CATALOGUE_EPS)
        self.assertEqual(self.fetch_calls, ["Agents of S.H.I.E.L.D."])
        # Fresh hit: a second kick is a no-op.
        self.assertFalse(cs._catalogue_kick(SHOW_TITLE))
        time.sleep(0.05)
        self.assertEqual(len(self.fetch_calls), 1)


class TestEnrichCatalogue(unittest.TestCase):
    def setUp(self):
        self._orig_kick = cs._catalogue_kick
        self.kick_calls = []
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None
        cs._AX_CACHE.update({"ax": None, "t_mid": None, "t2": None,
                             "wall": 0.0, "prev_ax": None})
        with cs._CATALOGUE_LOCK:
            cs._CATALOGUE.clear()
            cs._CATALOGUE_FETCHING.clear()

    def tearDown(self):
        cs._catalogue_kick = self._orig_kick
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None
        with cs._CATALOGUE_LOCK:
            cs._CATALOGUE.clear()
            cs._CATALOGUE_FETCHING.clear()

    def _seed(self, episodes):
        with cs._CATALOGUE_LOCK:
            cs._CATALOGUE["agentsofshield"] = {
                "fetched_at": time.monotonic(),
                "episodes": episodes,
                "node_id": "ts5",
            }

    def _state(self, url):
        return {"url": url, "title": SHOW_TITLE, "paused": True,
                "t": 10.0, "dur": 50.0}

    def test_enrich_catalogue_middle_episode(self):
        eps = [
            {"season": 1, "episode": 1, "title": "A", "runtime_min": 40,
             "play_uuid": U1},
            {"season": 1, "episode": 2, "title": "B", "runtime_min": 41,
             "play_uuid": EP1_UUID},
            {"season": 2, "episode": 1, "title": "C", "runtime_min": 42,
             "play_uuid": U3},
        ]
        self._seed(eps)
        cs._AX_PLAY_NEXT["value"] = False  # catalogue must override AX
        out = cs._enrich(self._state(EP1))
        self.assertEqual(out["episode_catalogue"],
                         {"season": 1, "episode": 2, "index": 1,
                          "count": 3})
        self.assertTrue(out["has_prev_episode"])
        self.assertTrue(out["has_next_episode"])

    def test_enrich_catalogue_last_episode_no_next(self):
        self._seed(list(CATALOGUE_EPS))  # U2 is last
        cs._AX_PLAY_NEXT["value"] = True  # catalogue overrides to False
        out = cs._enrich(
            self._state(f"https://www.disneyplus.com/play/{U2}"))
        self.assertEqual(out["episode_catalogue"],
                         {"season": 1, "episode": 3, "index": 2,
                          "count": 3})
        self.assertTrue(out["has_prev_episode"])
        self.assertFalse(out["has_next_episode"])

    def test_enrich_catalogue_miss_kicks(self):
        cs._catalogue_kick = lambda title: self.kick_calls.append(title)
        out = cs._enrich(self._state(EP1))
        self.assertIsNone(out["episode_catalogue"])
        self.assertIsNone(out["has_prev_episode"])
        self.assertEqual(self.kick_calls, ["Agents of S.H.I.E.L.D."])

    def test_enrich_catalogue_present_uuid_absent_no_kick(self):
        self._seed(list(CATALOGUE_EPS))  # EP1 uuid not in it
        cs._catalogue_kick = lambda title: self.kick_calls.append(title)
        out = cs._enrich(self._state(EP1))
        self.assertIsNone(out["episode_catalogue"])
        self.assertIsNone(out["has_prev_episode"])
        self.assertEqual(self.kick_calls, [])

    def test_enrich_non_disney_no_catalogue(self):
        cs._catalogue_kick = lambda title: self.kick_calls.append(title)
        out = cs._enrich({"url": PEACOCK_URL, "title": SHOW_TITLE,
                          "paused": True, "t": 10.0, "dur": 50.0})
        self.assertIsNone(out["episode_catalogue"])
        self.assertIsNone(out["has_prev_episode"])
        self.assertEqual(self.kick_calls, [])


class TestLibrary(unittest.TestCase):
    def setUp(self):
        self._orig_load = cs._load_library

    def tearDown(self):
        cs._load_library = self._orig_load

    def test_library_path(self):
        path = cs._library_path()
        self.assertEqual(path.name, "library.json")
        self.assertEqual(path.parent,
                         Path(cs.__file__).resolve().parent)

    def test_load_library_tmp_path_missing_and_corrupt(self):
        entries = [{"service": "disneyplus", "asset_id": EP1_UUID,
                    "title": "Some Show", "season": 1, "episode": 1,
                    "cuts": 1, "url": EP1}]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "library.json"
            path.write_text(json.dumps({"schema": 1, "entries": entries}))
            self.assertEqual(cs._load_library(path),
                             {"schema": 1, "entries": entries})
            self.assertEqual(cs._load_library(Path(td) / "missing.json"),
                             {"schema": 1, "entries": []})
            path.write_text("{corrupt")
            self.assertEqual(cs._load_library(path),
                             {"schema": 1, "entries": []})
            path.write_text(json.dumps({"nope": 1}))
            self.assertEqual(cs._load_library(path),
                             {"schema": 1, "entries": []})

    def test_index_and_playable_with_stubbed_load(self):
        cs._load_library = lambda: {"schema": 1, "entries": [
            {"asset_id": EP1_UUID.upper(), "title": "X"},
            {"title": "no asset id"},
            "junk",
        ]}
        index = cs._library_index()
        self.assertIn(EP1_UUID, index)
        self.assertTrue(cs._is_playable_asset(EP1_UUID))
        self.assertTrue(cs._is_playable_asset(EP1_UUID.upper()))
        self.assertFalse(cs._is_playable_asset(U1))
        self.assertFalse(cs._is_playable_asset(None))
        self.assertFalse(cs._is_playable_asset(""))

    def test_play_url_for_entry_peacock_asset_page_normalized(self):
        # Regression: the Peacock asset DETAIL page's largest <video>
        # is the trailer hero -- playing it there never starts the
        # feature. Asset-page (and missing Peacock) URLs must become
        # the direct playback URL; other URLs pass through.
        uuid = "602fd345-3ad6-33fd-a70d-a0e059b8d38a"
        playback = f"https://www.peacocktv.com/watch/playback/vod/_/{uuid}"
        self.assertEqual(
            cs._play_url_for_entry(
                {"service": "peacock", "asset_id": uuid,
                 "url": "https://www.peacocktv.com/watch/asset/movies/"
                        f"oppenheimer/{uuid}"}, uuid),
            playback)
        self.assertEqual(
            cs._play_url_for_entry(
                {"service": "peacock", "asset_id": uuid, "url": None},
            uuid),
            playback)
        self.assertEqual(
            cs._play_url_for_entry(
                {"service": "peacock", "asset_id": uuid, "url": playback},
            uuid),
            playback)
        disney = f"https://www.disneyplus.com/play/{EP1_UUID}"
        self.assertEqual(
            cs._play_url_for_entry(
                {"service": "disneyplus", "asset_id": EP1_UUID,
                 "url": disney}, EP1_UUID),
            disney)
        # No url, no service: historical Disney+ fallback preserved.
        self.assertEqual(
            cs._play_url_for_entry({"asset_id": EP1_UUID}, EP1_UUID),
            f"https://www.disneyplus.com/play/{EP1_UUID}")

    def test_seeded_library_file(self):
        data = cs._load_library()
        self.assertEqual(data["schema"], 1)
        canonical_dir = (Path(__file__).resolve().parent.parent
                         / "filter-file" / "filters")
        canonical_files = sorted(canonical_dir.glob("*.json"))
        self.assertTrue(canonical_files,
                        f"no canonical filters in {canonical_dir}")
        canonical_ids = set()
        for path in canonical_files:
            flt = json.loads(path.read_text(encoding="utf-8"))
            identifiers = flt.get("identifiers") or {}
            self.assertEqual(len(identifiers), 1, path.name)
            canonical_ids.add(next(iter(identifiers.values())))
        self.assertEqual(len(data["entries"]), len(canonical_files))
        ids = {e["asset_id"] for e in data["entries"]}
        self.assertEqual(ids, canonical_ids)
        for uuid in ids:
            self.assertTrue(cs._is_playable_asset(uuid))


class TestScanActiveEnrich(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        cs._scan_runs_dir = lambda: self.runs_dir
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None
        cs._AX_CACHE.update({"ax": None, "t_mid": None, "t2": None,
                             "wall": 0.0, "prev_ax": None})

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None
        self._tmp.cleanup()

    def _write(self, slug, data, age_s=0):
        path = self.runs_dir / f"{slug}.scan-state.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        if age_s:
            old = time.time() - age_s
            os.utime(path, (old, old))
        return path

    def _enrich_url(self, url):
        return cs._enrich({"url": url, "paused": True,
                           "t": 10.0, "dur": 50.0})

    def test_active_scan_asset_keys_and_enrich(self):
        self._write("show-a", {"asset_id": EP1_UUID.upper(),
                               "phase": "localizing"})
        self._write("show-b", {"asset_id": EP2_UUID, "phase": "done"})
        self._write("show-c", {"asset_id": EP3_UUID,
                               "phase": "running"}, age_s=1000)
        self._write("show-d", "{corrupt")
        self.assertEqual(cs._active_scan_asset_keys(), {EP1_UUID})
        self.assertTrue(self._enrich_url(EP1)["scan_active"])
        self.assertFalse(self._enrich_url(EP2)["scan_active"])
        self.assertFalse(self._enrich_url(EP3)["scan_active"])
        self.assertFalse(self._enrich_url(PEACOCK_URL)["scan_active"])
        self.assertFalse(
            self._enrich_url("https://example.com/no-uuid")["scan_active"])

    def test_scan_runs_dir_env(self):
        cs._scan_runs_dir = self._orig_runs_dir
        old = os.environ.get("SCAN_RUNS_DIR")
        os.environ["SCAN_RUNS_DIR"] = str(self.runs_dir)
        try:
            self.assertEqual(cs._scan_runs_dir(), self.runs_dir)
        finally:
            if old is None:
                del os.environ["SCAN_RUNS_DIR"]
            else:
                os.environ["SCAN_RUNS_DIR"] = old


class TestScanStartEnv(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._orig_active = cs._scan_is_active_for_slug
        self._orig_popen = cs.subprocess.Popen
        self._orig_procs = dict(cs._SCAN_PROCS)
        self._orig_seconds = os.environ.get("SCAN_SECONDS")
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        self.captured = {}
        cs._SCAN_PROCS.clear()
        cs._scan_runs_dir = lambda: self.runs_dir
        cs._scan_is_active_for_slug = lambda slug: False

        def fake_popen(*args, **kwargs):
            self.captured["args"] = args
            self.captured["kwargs"] = kwargs
            return object()
        cs.subprocess.Popen = fake_popen

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        cs._scan_is_active_for_slug = self._orig_active
        cs.subprocess.Popen = self._orig_popen
        cs._SCAN_PROCS.clear()
        cs._SCAN_PROCS.update(self._orig_procs)
        if self._orig_seconds is None:
            os.environ.pop("SCAN_SECONDS", None)
        else:
            os.environ["SCAN_SECONDS"] = self._orig_seconds
        self._tmp.cleanup()

    def _start(self, url):
        return cs._handle_scan_start(
            {"title": ["Show X"], "slug": ["show-x"], "url": [url]})

    def test_disney_no_scan_seconds_forcing(self):
        # Disney play pass runs to episode end by default (no wall-
        # clock cap): _handle_scan_start must NOT inject SCAN_SECONDS;
        # Popen env=None inheritance leaves any user-set value alone
        # and scan_title.sh defaults to 0 = whole episode.
        os.environ.pop("SCAN_SECONDS", None)
        status, body = self._start(EP1)
        self.assertEqual(status, 202)
        self.assertNotIn("env", self.captured["kwargs"])
        self.assertIsNone(self.captured["kwargs"].get("env"))

    def test_disney_env_scan_seconds_respected(self):
        # A user-set server env SCAN_SECONDS is inherited naturally
        # (env=None), never overridden with a forced default.
        os.environ["SCAN_SECONDS"] = "123"
        status, _ = self._start(EP1)
        self.assertEqual(status, 202)
        self.assertIsNone(self.captured["kwargs"].get("env"))

    def test_peacock_gets_no_scan_seconds_default(self):
        os.environ.pop("SCAN_SECONDS", None)
        status, body = self._start(PEACOCK_URL)
        self.assertEqual(status, 202)
        self.assertEqual(body["service"], "peacock")
        self.assertIsNone(self.captured["kwargs"].get("env"))


class _FakeScanProc:
    def __init__(self, pid=424242):
        self.pid = pid
        self.exit_code = None

    def poll(self):
        return self.exit_code


class TestScanRegistryAndSpawn(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._orig_active = cs._scan_is_active_for_slug
        self._orig_popen = cs.subprocess.Popen
        self._orig_procs = dict(cs._SCAN_PROCS)
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        self.captured = []
        self.proc = _FakeScanProc()
        cs._SCAN_PROCS.clear()
        cs._scan_runs_dir = lambda: self.runs_dir
        cs._scan_is_active_for_slug = lambda slug: False

        def fake_popen(*args, **kwargs):
            self.captured.append((args, kwargs))
            return self.proc
        cs.subprocess.Popen = fake_popen

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        cs._scan_is_active_for_slug = self._orig_active
        cs.subprocess.Popen = self._orig_popen
        cs._SCAN_PROCS.clear()
        cs._SCAN_PROCS.update(self._orig_procs)
        self._tmp.cleanup()

    def test_scan_start_registers_and_scan_proc_prunes(self):
        status, body = cs._handle_scan_start(
            {"slug": ["show-x"], "url": [EP1]})
        self.assertEqual(status, 202)
        entry = cs._SCAN_PROCS["show-x"]
        self.assertIs(entry["proc"], self.proc)
        self.assertEqual(entry["url"], EP1)
        self.assertEqual(entry["service"], "disney")
        self.assertEqual(entry["profile"], "")
        self.assertIs(cs._scan_proc("show-x"), entry)
        self.proc.exit_code = 0
        self.assertIsNone(cs._scan_proc("show-x"))
        self.assertNotIn("show-x", cs._SCAN_PROCS)

    def test_scan_start_rejected_when_registry_live_despite_no_state(self):
        # Regression: the state-file check alone misses a just-spawned
        # scan (no state file written yet), so a second /scan for the
        # same slug must be rejected from the live registry instead
        # of spawning a competing scanner.
        status, _ = cs._handle_scan_start(
            {"slug": ["show-x"], "url": [EP1]})
        self.assertEqual(status, 202)
        status, body = cs._handle_scan_start(
            {"slug": ["show-x"], "url": [EP1]})
        self.assertEqual(status, 409)
        self.assertFalse(body["ok"])
        self.assertEqual(len(self.captured), 1)

    def test_scan_launch_metadata_restored_after_registry_loss(self):
        # Regression: a control-server execv restart loses the
        # in-memory registry while the scan process survives; the
        # persisted launch metadata must restore its entry (incl.
        # Peacock URL/profile, underivable from the state file),
        # and prune once the pid is gone.
        orig_alive = cs._pid_alive
        cs._pid_alive = lambda pid: pid == 424242
        try:
            cs._spawn_scan("show-restore", PEACOCK_URL, "peacock", "prof1")
            sidecar = self.runs_dir / "show-restore.scan-launch.json"
            self.assertTrue(sidecar.exists())
            cs._SCAN_PROCS.clear()  # simulate the execv registry loss
            entry = cs._scan_proc("show-restore")
            self.assertIsNotNone(entry)
            self.assertEqual(entry["url"], PEACOCK_URL)
            self.assertEqual(entry["service"], "peacock")
            self.assertEqual(entry["profile"], "prof1")
            self.assertEqual(entry["proc"].pid, 424242)
            self.assertIsNone(entry["proc"].poll())
            cs._pid_alive = lambda pid: False
            self.assertIsNone(cs._scan_proc("show-restore"))
            self.assertNotIn("show-restore", cs._SCAN_PROCS)
            self.assertFalse(sidecar.exists())
        finally:
            cs._pid_alive = orig_alive

    def test_spawn_scan_argv_session_no_env_profile(self):
        proc = cs._spawn_scan("show-y", EP1, "disney", "prof1")
        self.assertIs(proc, self.proc)
        (args, kwargs), = self.captured
        argv = args[0]
        self.assertEqual(argv[0], "sh")
        self.assertTrue(argv[1].endswith("scan_title.sh"))
        self.assertEqual(argv[2:], ["--slug", "show-y",
                                    "--service", "disney",
                                    "--url", EP1,
                                    "--profile", "prof1"])
        self.assertTrue(kwargs["start_new_session"])
        self.assertNotIn("env", kwargs)
        self.assertTrue(
            getattr(kwargs["stdout"], "name", "").endswith(
                "show-y-scan.log"))
        self.assertEqual(cs._SCAN_PROCS["show-y"]["profile"], "prof1")

    def test_spawn_scan_no_profile_arg_when_unset(self):
        cs._spawn_scan("show-z", PEACOCK_URL, "peacock", "")
        (args, kwargs), = self.captured
        self.assertNotIn("--profile", args[0])
        self.assertEqual(args[0][2:], ["--slug", "show-z",
                                       "--service", "peacock",
                                       "--url", PEACOCK_URL])
        self.assertNotIn("env", kwargs)


class TestScanPidsFromPs(unittest.TestCase):
    PS_TEXT = "\n".join([
        "  4241 sh /x/scanner/scan_title.sh --slug myshow --service disney --url https://example.invalid/play/x",
        "    1 sh /x/scanner/scan_title.sh --slug myshow",
        "  4242 python3 /x/scanner/live_sample.py --scan-state /x/myshow.scan-state.json --scan-phase localize --scan-slug myshow --url https://example.invalid",
        "  9999 python3 /x/broadcast/control_server.py --bind 100.0.0.1 --port 8081",
        "  7777 python3 /x/scanner/live_sample.py --scan-slug myshow",
        "  4243 python3 /x/scanner/refine_window.py --slug myshow --attach --seek-start 10",
        "  5001 python3 /x/scanner/live_sample.py --scan-slug othershow",
        "  5002 sh /x/scanner/scan_title.sh --slug myshow-2 --service disney",
        "  5003 python3 /x/scanner/refine_window.py --slug othershow",
        "  5004 python3 /x/other.py --slug myshow",
        "garbage line without a pid",
        "",
    ])

    def test_matches_children_first_excluding_self_and_pid1(self):
        # self_pid=7777 drops the extra live_sample line; pid 1 and
        # the control server line never match; myshow-2 (prefix) and
        # other slugs do not match. Children (live_sample/refine)
        # sort before the scan_title shell despite input order.
        pids = cs._scan_pids_from_ps(self.PS_TEXT, "myshow",
                                     self_pid=7777)
        self.assertEqual(pids, [4242, 4243, 4241])

    def test_default_self_exclusion_and_empty(self):
        self.assertEqual(cs._scan_pids_from_ps("", "myshow"), [])
        pids = cs._scan_pids_from_ps(self.PS_TEXT, "othershow",
                                     self_pid=7777)
        self.assertEqual(pids, [5001, 5003])


class TestStopScanProcessesRegistry(unittest.TestCase):
    def setUp(self):
        self._orig_procs = dict(cs._SCAN_PROCS)
        self._orig_ps_text = cs._scan_ps_text
        self._orig_killpg = cs.os.killpg
        cs._SCAN_PROCS.clear()
        cs._scan_ps_text = lambda: ""

    def tearDown(self):
        cs._scan_ps_text = self._orig_ps_text
        cs.os.killpg = self._orig_killpg
        cs._SCAN_PROCS.clear()
        cs._SCAN_PROCS.update(self._orig_procs)

    def test_registry_killpg_term_and_entry_removed(self):
        proc = _FakeScanProc(pid=4242)
        cs._SCAN_PROCS["myshow"] = {
            "proc": proc, "url": EP1, "service": "disney", "profile": ""}
        calls = []

        def fake_killpg(pgid, sig):
            calls.append((pgid, sig))
            proc.exit_code = 0
        cs.os.killpg = fake_killpg
        stopped = cs._stop_scan_processes("myshow")
        self.assertEqual(stopped, [4242])
        self.assertEqual(calls, [(4242, signal.SIGTERM)])
        self.assertNotIn("myshow", cs._SCAN_PROCS)


class TestServeTransition(unittest.TestCase):
    def test_table(self):
        cases = [
            # (mode, manual, was_active, active) -> expected
            (("player", False, False, True), ("scan", False, True)),
            (("scan", False, True, False), ("player", False, False)),
            (("scan", False, True, True), ("scan", False, True)),
            (("player", False, False, False), ("player", False, False)),
            # Manual player during a scan: stays, manual kept...
            (("player", True, True, True), ("player", True, True)),
            # ...and manual resets on the end edge (mode already player).
            (("player", True, True, False), ("player", False, False)),
            # Manual player set while IDLE must not poison the next
            # scan: the start edge overrides it (manual mid-scan, the
            # row above with was_active=True, still sticks).
            (("player", True, False, True), ("scan", False, True)),
            # Manual scan: sticks through both edges.
            (("scan", True, False, False), ("scan", True, False)),
            (("scan", True, False, True), ("scan", True, True)),
            (("scan", True, True, False), ("scan", False, False)),
            (("scan", True, True, True), ("scan", True, True)),
        ]
        for inp, expected in cases:
            with self.subTest(inp=inp):
                self.assertEqual(cs._serve_transition(*inp), expected)

    def test_manual_scan_idle_sticks_through_edges(self):
        # Manual scan while idle, then a whole scan start+end cycle:
        # mode stays scan throughout; manual clears at the end edge.
        mode, manual, was = "scan", True, False
        mode, manual, was = cs._serve_transition(mode, manual, was, True)
        self.assertEqual((mode, manual, was), ("scan", True, True))
        mode, manual, was = cs._serve_transition(mode, manual, was, False)
        self.assertEqual((mode, manual, was), ("scan", False, False))

    def test_auto_cycle(self):
        mode, manual, was = "player", False, False
        mode, manual, was = cs._serve_transition(mode, manual, was, True)
        self.assertEqual((mode, manual, was), ("scan", False, True))
        mode, manual, was = cs._serve_transition(mode, manual, was, False)
        self.assertEqual((mode, manual, was), ("player", False, False))


class TestServeApply(unittest.TestCase):
    def setUp(self):
        self._orig_monitor_path = cs._scan_monitor_path
        self._orig_serve_env = os.environ.get("SERVE_DIR")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.serve_dir = self.root / "serve" / "deep"  # missing: created
        self.monitor = self.root / "scan_monitor.html"
        self.monitor.write_text("SCANPAGE")
        os.environ["SERVE_DIR"] = str(self.serve_dir)
        cs._scan_monitor_path = lambda: self.monitor

    def tearDown(self):
        cs._scan_monitor_path = self._orig_monitor_path
        if self._orig_serve_env is None:
            os.environ.pop("SERVE_DIR", None)
        else:
            os.environ["SERVE_DIR"] = self._orig_serve_env
        self._tmp.cleanup()

    def test_serve_dir_env_and_default(self):
        self.assertEqual(cs._serve_dir(), self.serve_dir)
        del os.environ["SERVE_DIR"]
        self.assertEqual(cs._serve_dir(),
                         Path.home() / ".cache" / "syft-restream"
                         / "hls-live")

    def test_apply_scan_then_player(self):
        self.assertTrue(cs._apply_serve_mode("scan"))
        index = self.serve_dir / "index.html"
        self.assertEqual(index.read_text(), "SCANPAGE")
        self.assertEqual(list(self.serve_dir.glob("index.html.tmp-*")), [])
        self.assertTrue(cs._apply_serve_mode("player"))
        self.assertEqual(index.read_bytes(),
                         cs._serve_player_path().read_bytes())
        self.assertEqual(list(self.serve_dir.glob("index.html.tmp-*")), [])

    def test_apply_failures_return_false_never_raise(self):
        self.assertFalse(cs._apply_serve_mode("bogus"))
        cs._scan_monitor_path = lambda: self.root / "missing.html"
        self.assertFalse(cs._apply_serve_mode("scan"))
        self.assertFalse((self.serve_dir / "index.html").exists())
        self.assertEqual(list(self.serve_dir.glob("index.html.tmp-*"))
                         if self.serve_dir.exists() else [], [])


class TestServeWatcherTick(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._orig_monitor_path = cs._scan_monitor_path
        self._orig_serve_env = os.environ.get("SERVE_DIR")
        self._orig_serve = dict(cs._SERVE)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir()
        self.serve_dir = self.root / "serve"
        self.monitor = self.root / "scan_monitor.html"
        self.monitor.write_text("SCANPAGE")
        cs._scan_runs_dir = lambda: self.runs_dir
        cs._scan_monitor_path = lambda: self.monitor
        os.environ["SERVE_DIR"] = str(self.serve_dir)
        with cs._SERVE_LOCK:
            cs._SERVE.update({"mode": "player", "manual": False,
                              "was_active": False})
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        cs._scan_monitor_path = self._orig_monitor_path
        if self._orig_serve_env is None:
            os.environ.pop("SERVE_DIR", None)
        else:
            os.environ["SERVE_DIR"] = self._orig_serve_env
        with cs._SERVE_LOCK:
            cs._SERVE.update(self._orig_serve)
        cs.TRACKER = cs.AbsoluteTracker()
        cs._LAST_ASSET_KEY["value"] = cs._AX_ASSET_UNSET
        cs._AX_PLAY_NEXT["value"] = None
        self._tmp.cleanup()

    def _write_state(self, phase):
        (self.runs_dir / "show.scan-state.json").write_text(
            json.dumps({"asset_id": U1, "phase": phase}))

    def test_auto_switch_on_scan_start_and_end(self):
        self.assertEqual(cs._serve_watch_tick(), "player")
        self._write_state("running")
        self.assertTrue(cs._any_scan_active())
        self.assertEqual(cs._serve_watch_tick(), "scan")
        self.assertEqual((self.serve_dir / "index.html").read_text(),
                         "SCANPAGE")
        self.assertEqual(cs._serve_watch_tick(), "scan")  # steady
        self._write_state("done")
        self.assertFalse(cs._any_scan_active())
        self.assertEqual(cs._serve_watch_tick(), "player")
        self.assertEqual((self.serve_dir / "index.html").read_bytes(),
                         cs._serve_player_path().read_bytes())
        self.assertFalse(cs._SERVE["manual"])

    def test_manual_player_sticks_during_scan_then_resets(self):
        self._write_state("running")
        # Establish the scan first (start edge consumed, was_active
        # true) so the manual player choice below is genuinely
        # mid-scan; a manual player set while still was_active=False
        # is the idle case the start edge overrides (see table test).
        self.assertEqual(cs._serve_watch_tick(), "scan")
        cs._serve_set_mode("player", True)
        self.assertEqual(cs._serve_watch_tick(), "player")
        self.assertTrue(cs._SERVE["manual"])
        self._write_state("done")
        self.assertEqual(cs._serve_watch_tick(), "player")
        self.assertFalse(cs._SERVE["manual"])  # reset on the end edge

    def test_enrich_reports_serve_mode(self):
        with cs._SERVE_LOCK:
            cs._SERVE["mode"] = "scan"
        out = cs._enrich({"url": EP1, "paused": True,
                          "t": 10.0, "dur": 50.0})
        self.assertEqual(out["serve_mode"], "scan")

    def test_no_watcher_thread_started_at_import(self):
        self.assertIsNone(cs._SERVE_THREAD)


if __name__ == "__main__":
    unittest.main()
