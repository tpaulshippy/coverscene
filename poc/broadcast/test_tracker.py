"""Synthetic tests for control_server.AbsoluteTracker (no live guest)."""

import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "control_server",
    Path(__file__).resolve().parent / "control_server.py")
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

EP1 = "https://www.disneyplus.com/play/2a2a3219-926d-44cc-9034-cbc35cc8b9fa"
EP2 = "https://www.disneyplus.com/play/dcf1f258-5d4b-449b-92e2-f7f41f07795d"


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


if __name__ == "__main__":
    unittest.main()
