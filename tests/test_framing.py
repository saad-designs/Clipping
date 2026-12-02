"""Full-screen camera framing (the crop follows the streamer) and webcams tucked into a corner."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from studio.editor import facecam, render


def frames(corner: bool):
    rng = np.random.default_rng(1)
    out = []
    for _ in range(8):
        f = np.full((540, 960, 3), 245 if corner else 90, np.uint8)
        if corner:
            f[:170, :303] = rng.integers(40, 120, 3)
        out.append(f)
    return out


class CornerCamTests(unittest.TestCase):
    def test_box_over_a_still_page(self):
        x, y, w, h = facecam.find_corner_cam(frames(True))
        self.assertEqual((x, y), (0, 0))
        self.assertAlmostEqual(w, 303 / 960, delta=0.02)
        self.assertAlmostEqual(h, 170 / 540, delta=0.02)

    def test_needs_a_face_inside(self):
        fs = frames(True)
        self.assertIsNone(facecam.corner_result(fs, [[] for _ in fs]))
        self.assertIsNone(facecam.corner_result(fs, [[(700, 400, 60, 60)] for _ in fs]))
        self.assertTrue(facecam.corner_result(fs, [[(100, 60, 40, 40)] for _ in fs]).overlay)

    def test_door_edge_is_not_a_webcam(self):
        fs = frames(False)
        for f in fs:
            f[:, :298] = 160            # one tall edge, no bottom border
        self.assertIsNone(facecam.find_corner_cam(fs))


class FollowTests(unittest.TestCase):
    def test_expression_maps_jump_cuts_to_output_time(self):
        t = render.Timeline([[10, 14], [20, 24]])
        e = render.focus_expr([{"t": 10, "x": 0.2}, {"t": 14, "x": 0.2}, {"t": 20, "x": 0.8}], t)

        def value(sec):
            return eval(e, {"t": sec, "gte": lambda a, b: a >= b, "lt": lambda a, b: a < b})
        self.assertAlmostEqual(value(1), 0.2)
        self.assertAlmostEqual(value(4.1), 0.8)      # jumps at the cut, no slow pan
        self.assertAlmostEqual(value(9), 0.8)
        self.assertEqual(render.focus_expr([], t), "0.5")

    def test_crop_shows_the_followed_side(self):
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d) / "s.mp4", Path(d) / "o.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=640x360:d=2,drawbox=x=320:w=320:h=360:c=blue:t=fill",
                            str(src)], check=True)
            plan = {"keep": [0, 2], "segments": [[0, 2]], "layout": "follow", "focus": [{"t": 0, "x": 0.1}, {"t": 1.9, "x": 0.95}],
                    "zooms": [], "sfx": [], "hook": None}
            render.render(src, plan, out, encoder="libx264")

            def pixel(at):
                raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(out), "-frames:v", "1",
                                      "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
                return np.frombuffer(raw, np.uint8).reshape(1920, 1080, 3)[960, 540]
            self.assertGreater(pixel(0.1)[0], 150)
            self.assertGreater(pixel(1.8)[2], 150)

    def test_cam_only_shows_just_the_webcam(self):
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d) / "s.mp4", Path(d) / "o.mp4"
            # green page; webcam box top left: red on its left half, blue on its right half
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                            "color=lime:s=640x360:d=2,drawbox=w=100:h=112:c=red:t=fill,drawbox=x=100:w=100:h=112:c=blue:t=fill",
                            str(src)], check=True)
            plan = {"keep": [0, 2], "segments": [[0, 2]], "layout": "cam_only", "focus": [{"t": 0, "x": 0.3}],
                    "zooms": [], "sfx": [], "hook": None}
            render.render(src, plan, out, facecam={"cam": [0, 0, 200 / 640, 112 / 360]}, encoder="libx264")
            raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(out), "-frames:v", "1",
                                  "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
            im = np.frombuffer(raw, np.uint8).reshape(1920, 1080, 3)
            self.assertGreater(im[960, 800][2], 150)                       # followed to the right half
            self.assertLess(im[::40, ::40, 1].max(), 100)                  # no page anywhere


if __name__ == "__main__":
    unittest.main()
