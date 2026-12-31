"""Unit tests for update_intervals.library_entry URL building.

Regression: a Peacock entry must store the direct PLAYBACK url
(/watch/playback/vod/_/<uuid>), never the /watch/asset/... detail
page -- that page's largest <video> is the trailer hero, so library
playback from it plays the trailer instead of the feature.
"""

import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "update_intervals", Path(__file__).resolve().parent / "update_intervals.py")
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

PEACOCK_UUID = "602fd345-3ad6-33fd-a70d-a0e059b8d38a"
PEACOCK_PLAYBACK = (
    f"https://www.peacocktv.com/watch/playback/vod/_/{PEACOCK_UUID}")
DISNEY_UUID = "33333333-3333-4333-8333-333333333333"


class LibraryEntryTest(unittest.TestCase):
    def test_peacock_asset_page_url_normalized_to_playback(self):
        flt = {"title": "Oppenheimer", "segments": [{}, {}, {}],
               "url": "https://www.peacocktv.com/watch/asset/movies/"
                      f"oppenheimer/{PEACOCK_UUID}"}
        entry = ui.library_entry(flt, "peacock", PEACOCK_UUID)
        self.assertEqual(entry["url"], PEACOCK_PLAYBACK)
        self.assertEqual(entry["cuts"], 3)

    def test_peacock_missing_url_defaults_to_playback(self):
        flt = {"title": "Oppenheimer", "segments": []}
        entry = ui.library_entry(flt, "peacock", PEACOCK_UUID)
        self.assertEqual(entry["url"], PEACOCK_PLAYBACK)

    def test_peacock_playback_url_passes_through(self):
        flt = {"title": "Oppenheimer", "segments": [],
               "url": PEACOCK_PLAYBACK}
        entry = ui.library_entry(flt, "peacock", PEACOCK_UUID)
        self.assertEqual(entry["url"], PEACOCK_PLAYBACK)

    def test_disney_missing_url_defaults_to_play(self):
        flt = {"title": "Some Show", "segments": [{}]}
        entry = ui.library_entry(flt, "disneyplus", DISNEY_UUID)
        self.assertEqual(
            entry["url"],
            f"https://www.disneyplus.com/play/{DISNEY_UUID}")


if __name__ == "__main__":
    unittest.main()
