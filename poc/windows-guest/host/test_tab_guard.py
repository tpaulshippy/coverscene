"""Unit tests for tab_guard's pure decisions (pick_player / decide).

Live-target shapes mirror the real incident: a Disney+ player page
plus a spare about:blank page (plus iframe/browser_ui noise that
must never be treated as tabs).
"""

import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "tab_guard", Path(__file__).resolve().parent / "tab_guard.py")
tg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tg)

PLAYER = {"id": "player1", "type": "page",
          "url": "https://www.disneyplus.com/play/aa7147ba-9fb1"}
BLANK = {"id": "blank1", "type": "page", "url": "about:blank"}
NEWTAB = {"id": "nt1", "type": "page", "url": "chrome://newtab/"}
OTHER = {"id": "other1", "type": "page",
         "url": "https://example.com/help"}
IFRAME = {"id": "fr1", "type": "iframe",
          "url": "https://login.disney.com/bridge"}
BROWSER_UI = {"id": "omni1", "type": "browser_ui",
              "url": "chrome://omnibox-popup.top-chrome/"}


class PickPlayerTest(unittest.TestCase):
    def test_picks_streaming_host_page(self):
        self.assertEqual(
            tg.pick_player([BLANK, PLAYER])["id"], "player1")

    def test_no_claim_without_streaming_page(self):
        self.assertIsNone(tg.pick_player([BLANK, NEWTAB, OTHER]))
        self.assertIsNone(tg.pick_player([]))

    def test_sticky_claim_survives_transient_blank_url(self):
        # Mid-navigation the claimed target's URL transits about:blank;
        # the claim must stick to it, not jump to another streaming tab.
        claimed = {"id": "player1", "type": "page", "url": "about:blank"}
        other_player = {"id": "player2", "type": "page",
                        "url": "https://www.hulu.com/watch/x"}
        self.assertEqual(
            tg.pick_player([other_player, claimed], "player1")["id"],
            "player1")

    def test_stale_claim_falls_back_to_streaming_page(self):
        self.assertEqual(
            tg.pick_player([BLANK, PLAYER], "gone")["id"], "player1")


class DecideTest(unittest.TestCase):
    def test_no_player_no_action(self):
        a = tg.decide([BLANK, OTHER], hidden_ticks=99)
        self.assertEqual(a, {"player_id": None, "close_ids": [],
                             "front": False})

    def test_under_grace_no_action(self):
        a = tg.decide([PLAYER, BLANK], "player1",
                      hidden_ticks=2, visible_ticks=0, grace_ticks=3)
        self.assertEqual(a["close_ids"], [])
        self.assertFalse(a["front"])

    def test_sustained_hidden_fronts_and_closes_spare_blank(self):
        a = tg.decide([PLAYER, BLANK, IFRAME, BROWSER_UI], "player1",
                      hidden_ticks=3, grace_ticks=3)
        self.assertTrue(a["front"])
        self.assertEqual(a["close_ids"], ["blank1"])

    def test_sustained_visible_closes_lurking_blank_without_front(self):
        a = tg.decide([PLAYER, BLANK, NEWTAB], "player1",
                      visible_ticks=3, grace_ticks=3)
        self.assertFalse(a["front"])
        self.assertEqual(a["close_ids"], ["blank1", "nt1"])

    def test_nonblank_tab_never_closed_but_player_fronted(self):
        a = tg.decide([PLAYER, OTHER], "player1",
                      hidden_ticks=5, grace_ticks=3)
        self.assertTrue(a["front"])
        self.assertEqual(a["close_ids"], [])

    def test_claimed_player_itself_never_closed(self):
        # Claimed target transiting about:blank mid-navigation is the
        # player, not a spare.
        claimed = {"id": "player1", "type": "page", "url": "about:blank"}
        a = tg.decide([claimed, BLANK], "player1",
                      hidden_ticks=3, grace_ticks=3)
        self.assertEqual(a["close_ids"], ["blank1"])

    def test_only_page_never_closed(self):
        only = {"id": "player1", "type": "page", "url": "about:blank"}
        a = tg.decide([only], "player1", hidden_ticks=9, grace_ticks=3)
        self.assertEqual(a["close_ids"], [])


class SpareBlankTest(unittest.TestCase):
    def test_blank_spellings(self):
        for url in ("", "about:blank", "chrome://newtab/",
                    "chrome://newtab"):
            self.assertTrue(
                tg.is_spare_blank({"type": "page", "url": url}), url)

    def test_real_pages_not_blank(self):
        for url in ("https://www.disneyplus.com/play/x",
                    "chrome://omnibox-popup.top-chrome/"):
            self.assertFalse(
                tg.is_spare_blank({"type": "page", "url": url}), url)


class VncParkHelpersTest(unittest.TestCase):
    def test_parse_vnc_password_from_log_line(self):
        line = "vnc://:s3cret-pw@127.0.0.1:5901 something"
        self.assertEqual(tg.parse_vnc_password(line), "s3cret-pw")

    def test_parse_vnc_password_absent(self):
        self.assertIsNone(tg.parse_vnc_password("no url here"))
        self.assertIsNone(tg.parse_vnc_password(""))
        self.assertIsNone(tg.parse_vnc_password(None))

    def test_corner_point_is_display_bottom_right(self):
        self.assertEqual(tg.corner_point(1280, 800), (1279, 799))
        self.assertEqual(tg.corner_point(1, 1), (0, 0))


if __name__ == "__main__":
    unittest.main()
