"""Synthetic tests for content_time reconstruction (no real frames)."""

import unittest

try:
    from filtering.scanner.content_time import reconstruct, segment_chunks
except ImportError:  # run as a plain script directory
    from content_time import reconstruct, segment_chunks


def rec(t, dur, classifier=0.0):
    return {"t": t, "dur": dur, "classifier": classifier, "verifier": None}


class TestContentTime(unittest.TestCase):
    def test_ad_content_ad_content_offsets(self):
        records = []
        # Preroll ad: constant duration 35, t 0..34.
        records += [rec(t, 35.0) for t in (0, 10, 20, 34)]
        # Content chunk 1: growing dur, t to 100. Includes an in-chunk
        # rebuffer drop of 14s (50 -> 36) that must NOT split the chunk.
        records += [rec(t, 40.0 + t * 0.6) for t in (0, 25, 50)]
        records += [rec(36, 71.0), rec(75, 85.0), rec(100, 100.0)]  # dur_max = 100
        # Midroll ad: constant duration 50.
        records += [rec(t, 50.0) for t in (0, 25, 49)]
        # Content chunk 2: growing dur, dur_max 300.
        records += [rec(t, 60.0 + t) for t in (0, 40, 120)]
        records += [rec(290, 300.0)]

        mapped, table = reconstruct(records)

        self.assertEqual([row["is_ad"] for row in table],
                         [True, False, True, False])
        self.assertEqual([row["offset"] for row in table],
                         [0.0, 0.0, 100.0, 100.0])
        # Ad records excluded; only the 6 + 4 content records remain.
        self.assertEqual(len(mapped), 10)
        # Chunk-2 records land after chunk 1's full 100s.
        self.assertEqual(mapped[-1]["t"], 390.0)
        # Rebuffer duplicates inside chunk 1 keep chunk-1 offsets.
        self.assertIn(36.0, [r["t"] for r in mapped])

    def test_segmentation_drop_threshold(self):
        records = [rec(100, 120.0), rec(90, 120.0), rec(0, 35.0)]
        chunks = segment_chunks(records, drop_threshold_s=25.0)
        # 100->90 is a 10s drop (same chunk); 90->0 is a chunk boundary.
        self.assertEqual([len(c) for c in chunks], [2, 1])

    def test_dup_fragment_merges_into_following_ad(self):
        # Content chunk (dur grows to 100), then a preload-duplicate
        # fragment (const dur 100, t 20..40), then a real ad, then
        # content again. The fragment must not add a second 100s offset.
        records = [rec(t, 40.0 + t * 0.6) for t in (0, 50, 100)]
        records += [rec(t, 100.0, classifier=0.9) for t in (20, 40)]
        records += [rec(t, 50.0) for t in (0, 49)]
        records += [rec(t, 50.0 + t) for t in (0, 30)]
        mapped, table = reconstruct(records)
        self.assertEqual([row["is_ad"] for row in table], [False, True, False])
        self.assertEqual(table[1]["offset"], 100.0)  # ad chunk offset
        self.assertEqual(table[2]["offset"], 100.0)  # no double-count
        # The fragment's high score was folded into the ad chunk: excluded.
        self.assertTrue(all(r["classifier"] < 0.9 for r in mapped))

    def test_transition_fragment_merges_into_next_content(self):
        # Fragment: preload-visible start of the next content chunk
        # (t 20..45, dur still growing 35->50), then the chunk itself
        # restarts at t=20 and grows to 210.
        records = [rec(t, 35.0 + (t - 20) * 0.6, classifier=0.5)
                   for t in (20, 45)]
        records += [rec(t, 50.0 + t) for t in (20, 100, 190)]
        mapped, table = reconstruct(records)
        self.assertEqual(len(table), 1)
        self.assertEqual(table[0]["dur_max"], 240.0)
        # Fragment suspect maps at its local t in the merged chunk.
        frag = [r for r in mapped if r["classifier"] == 0.5]
        self.assertEqual([r["t"] for r in frag], [20.0, 45.0])

    def test_episode_split_resets_offset(self):
        records = [rec(t, 50.0 + t * 0.5) for t in (0, 100)]  # dur_max 100
        records += [rec(t, 50.0 + t) for t in (0, 60)]        # episode 2
        mapped, table = reconstruct(records, episode_starts=frozenset({1}))
        self.assertEqual([row["episode"] for row in table], [1, 2])
        self.assertEqual([row["offset"] for row in table], [0.0, 0.0])
        self.assertEqual(mapped[-1]["t"], 60.0)
        self.assertEqual(mapped[-1]["episode"], 2)

    def test_dup_fragment_up_to_t100_merges(self):
        # Long preload duplicate (t up to ~92, const dur == prev chunk's
        # final dur) between two content chunks, with an ad after it.
        records = [rec(t, 50.0 + t * 0.5) for t in (0, 100)]  # dur_max 100
        records += [rec(t, 100.0) for t in (20, 92)]
        records += [rec(t, 50.0) for t in (0, 49)]            # ad
        records += [rec(t, 50.0 + t) for t in (0, 30)]
        mapped, table = reconstruct(records)
        self.assertEqual([row["is_ad"] for row in table], [False, True, False])
        self.assertEqual(table[2]["offset"], 100.0)  # merged once, not twice

    def test_trailing_dup_merges_into_prev(self):
        records = [rec(t, 40.0 + t * 0.6) for t in (0, 60, 100)]
        records += [rec(t, 100.0, classifier=0.7) for t in (20, 40)]
        mapped, table = reconstruct(records)
        self.assertEqual(len(table), 1)
        self.assertEqual(table[0]["dur_max"], 100.0)
        # Trailing fragment records map with the prev chunk's offset.
        self.assertTrue(any(r["classifier"] == 0.7 for r in mapped))

    def test_preroll_durnone_chunk_is_ad(self):
        # Leading dur-None chunk sampled mid-asset (t>=30), followed by
        # its dup fragment and a real ad, then content.
        records = [rec(t, None, classifier=0.28) for t in (37, 100, 188)]
        records += [rec(t, 185.0) for t in (20, 47)]
        records += [rec(t, 50.0) for t in (0, 49)]
        records += [rec(t, 50.0 + t * 0.5) for t in (0, 50, 100)]
        mapped, table = reconstruct(records)
        self.assertEqual([row["is_ad"] for row in table], [True, True, False])
        self.assertTrue(all(r["classifier"] != 0.28 for r in mapped))

    def test_pres_t_passes_through_to_mapped_records(self):
        # C4 plumbing: mapped records keep the localize session's
        # pres_t anchors so scan_report can convert the refine plan
        # from content time to presentation coordinates.
        records = [dict(rec(t, 50.0 + t), pres_t=1000.0 + t)
                   for t in (0, 50, 100)]
        mapped, _table = reconstruct(records)
        self.assertEqual([r["pres_t"] for r in mapped],
                         [1000.0, 1050.0, 1100.0])

    def test_constant_long_chunk_is_content(self):
        # Constant dur alone does not make a long chunk an ad.
        records = [rec(t, 600.0) for t in (0, 300, 599)]
        _, table = reconstruct(records)
        self.assertFalse(table[0]["is_ad"])


if __name__ == "__main__":
    unittest.main()
