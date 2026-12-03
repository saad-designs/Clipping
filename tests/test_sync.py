"""The picture must stay with the voice, and a frozen camera must be noticed."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from studio.editor import livecam, render


class SyncTests(unittest.TestCase):
    def test_jump_cuts_stay_in_time_when_the_stream_drops_frames(self):
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d) / "s.mp4", Path(d) / "o.mp4"
            # "60 fps" stream with a third of its frames missing; black turns white at 8 s
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=black:s=320x180:r=60:d=12",
                            "-f", "lavfi", "-i", "sine=d=12", "-vf", "drawbox=c=white:t=fill:enable='gte(t,8)',select='mod(n,3)'",
                            "-fps_mode", "vfr", "-enc_time_base", "1/60", str(src)], check=True)
            plan = {"keep": [0, 11], "segments": [[0, 2], [4, 11]], "layout": "game_only", "zooms": [], "sfx": [], "hook": None}
            render.render(src, plan, out, encoder="libx264")
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-vf", "scale=9:16,format=gray", "-f", "rawvideo", "-"],
                                 capture_output=True).stdout
            mid = np.frombuffer(raw, np.uint8).reshape(-1, 16, 9)[:, 8, 4]
            self.assertAlmostEqual(int(np.argmax(mid > 128)) / 30, 6.0, delta=0.12)     # 8 s in the stream = 6 s in the cut


class LiveCameraTests(unittest.TestCase):
    def test_short_pauses_are_fine_long_ones_count(self):
        self.assertEqual(livecam.frozen_seconds([0.0] * 10 + [1.0] * 20), 0)
        self.assertAlmostEqual(livecam.frozen_seconds([1.0] * 5 + [0.0] * 30), 2.0)

    def test_frozen_webcam_over_a_moving_game(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "s.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:d=4:r=30",
                            "-vf", "drawbox=w=200:h=112:c=gray:t=fill", str(src)], check=True)
            cam = {"kind": "webcam", "cam": [0, 0, 200 / 640, 112 / 360]}
            self.assertTrue(livecam.is_frozen(src, [[0, 4]], cam))
            self.assertFalse(livecam.is_frozen(src, [[0, 4]], {"kind": "camera", "cam": None}))
            self.assertFalse(livecam.is_frozen(src, [[0, 4]], {"kind": "none"}))


if __name__ == "__main__":
    unittest.main()
