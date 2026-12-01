"""YouTube uploads (heatmap, scout pieces from one low-res file) and per-platform first-line tags."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import postcopy, scan, sweep
from studio.store import Store

FOLTYN = {"platform_tags": {"instagram": "@realfoltyn", "youtube": "@FoltynFamily", "tiktok": "@klfoltyn"}}
PLAN = {"post": {"title": "He Broke Every Law", "caption": "cops had no chance 😂 @FoltynFamily",
                 "hashtags": ["#gta6", "@realfoltyn", "#foltyn"]}}


class CaptionTests(unittest.TestCase):
    def test_one_caption_per_platform_with_its_tag_first(self):
        caps = postcopy.captions(PLAN, FOLTYN)
        self.assertEqual(set(caps), {"instagram", "youtube", "tiktok"})
        for plat, tag in FOLTYN["platform_tags"].items():
            lines = caps[plat].splitlines()
            self.assertEqual(lines[0], tag)                              # tag on the FIRST line
            others = [t for t in FOLTYN["platform_tags"].values() if t != tag]
            self.assertFalse(any(o in caps[plat] for o in others), caps[plat])   # no other platform's tag
            self.assertEqual(caps[plat].count(tag), 1)                   # and not twice
            self.assertIn("#gta6 #foltyn", caps[plat])
            self.assertIn("cops had no chance", caps[plat])

    def test_without_platform_tags_nothing_changes(self):
        caps = postcopy.captions(PLAN, {})
        self.assertEqual(list(caps), ["all"])
        self.assertTrue(caps["all"].startswith("He Broke Every Law"))

    def test_caption_file_has_every_platform(self):
        f = postcopy.caption_file(PLAN, FOLTYN)
        for name in ("INSTAGRAM", "YOUTUBE SHORTS", "TIKTOK"):
            self.assertIn(f"===== {name} =====", f)


class HeatmapTests(unittest.TestCase):
    def test_peaks_skip_the_intro_and_stay_apart(self):
        hm = [[0, 20, 1.0], [400, 420, 0.9], [420, 440, 0.88], [900, 920, 0.7], [1500, 1520, 0.3]]
        self.assertEqual([p[0] for p in sweep.heatmap_peaks(hm, 3)], [400, 900])
        h = scan.hints(300, 1500, [], [], hm)
        self.assertIn("01:40 (0.90)", h)                             # 400 s is 1:40 into this piece

    def test_youtube_scout_cuts_pieces_from_one_low_file(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d) / "sd")
            v = {"id": "abc", "url": "https://www.youtube.com/watch?v=abc", "duration": 1500.0, "heatmap": []}
            low_calls, cuts = [], []

            def fake_low(url, dest):
                low_calls.append(url)
                dest.write_bytes(b"x")
                return dest

            def fake_tiny(src, start=None, length=None):
                cuts.append((start, length))
                return b"v"
            piece = {"summary": "s", "moments": [{"start": "01:00", "peak": "01:10", "end": "01:30", "what": "w", "why": "y", "score": 8}], "_model": "m"}
            with mock.patch.object(scan, "youtube_low", side_effect=fake_low), mock.patch.object(scan, "tiny", side_effect=fake_tiny), \
                    mock.patch.object(scan, "scan_piece", return_value=piece), mock.patch.object(scan, "low_url") as hls:
                found = scan.scan_vod(st, "k", v, [(0.0, 1500.0)], {}, "foltyn", [], [])
            hls.assert_not_called()                                    # YouTube isn't fetched piece by piece
            self.assertEqual(cuts[0], (0.0, 1200.0))
            self.assertEqual(round(found[0]["at"]), 70)
            self.assertFalse((st.root / "scans" / "abc.low.mp4").exists())   # deleted once every piece is done


if __name__ == "__main__":
    unittest.main()
