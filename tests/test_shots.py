"""The view can change inside a clip; the director's corrections and self-check."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from studio import director, gemini_director as gd
from studio.editor import captions, render, shots
from studio.editor.transcribe import Word
from tests.test_gemini import DECISION, ctx

CAM = {"kind": "webcam", "cam": [0.75, 0, 0.25, 0.3]}


class ShotTests(unittest.TestCase):
    def test_shots_cover_every_kept_second(self):
        raw = [{"from": 0, "to": 5, "view": "screen", "x": 0.3}, {"from": 5, "to": 30, "view": "cam_only", "x": 0.9}]
        out = shots.clean(raw, [[2, 8], [12, 20]], CAM, "blur_fit")
        self.assertEqual([(s["from"], s["to"], s["layout"]) for s in out],
                         [(2, 5, "game_only"), (5, 8, "cam_only"), (12, 20, "cam_only")])
        self.assertEqual(shots.main_layout(out), "cam_only")

    def test_no_flashes_and_no_webcam_views_without_a_webcam(self):
        raw = [{"from": 0, "to": 4, "view": "split"}, {"from": 4, "to": 4.5, "view": "screen"}, {"from": 4.5, "to": 10, "view": "split"}]
        out = shots.clean(raw, [[0, 10]], {"kind": "none"}, "blur_fit")
        self.assertTrue(all(s["to"] - s["from"] >= shots.MIN_SHOT and s["layout"] in ("blur_fit", "game_only") for s in out))
        self.assertEqual((out[0]["from"], out[-1]["to"]), (0, 10))
        self.assertEqual(shots.clean([], [[0, 10]], None, "blur_fit")[0]["layout"], "blur_fit")

    def test_position_moves_to_the_nearest_real_face(self):
        found = [(0, [0.25, 0.61]), (1, [0.26, 0.6]), (2, [0.25]), (3, [0.62])]
        self.assertEqual([p["x"] for p in shots.snap(found, lambda t: 0.75)], [0.605, 0.61, 0.61])
        self.assertEqual(shots.snap([(0, []), (1, []), (2, [0.7])], lambda t: 0.7), [])      # too few faces to trust

    def test_decision_with_shots_becomes_a_plan_without_a_facecam(self):
        d = {k: v for k, v in DECISION.items() if k != "layout"}
        d.update(edit_type="gameplay", edit_plan="show the crash", shots=[{"from": 0, "to": 60, "view": "screen", "x": 0.4, "why": "the crash"}],
                 caption_fixes=[{"at": 12, "heard": "hi -bear", "correct": "Hibear"}],
                 on_screen_text=[{"from": 12, "to": 15, "text": "her brother", "spot": "top"}])
        p = director.validate(gd.to_raw(d, "m", ctx()), ctx())
        self.assertEqual((p["layout"], len(p["shots"]), p["shots"][0]["x"]), ("game_only", 2, 0.4))
        self.assertEqual((p["edit_type"], len(p["caption_fixes"]), len(p["on_screen_text"])), ("gameplay", 1, 1))

    def test_misheard_words_are_fixed_only_where_they_are(self):
        ws = [Word(1, 1.5, "the"), Word(1.5, 1.8, "hi"), Word(1.8, 2.1, "-bear"), Word(40, 41, "hi")]
        out = director.fix_words(ws, [{"at": 1.6, "heard": "hi -bear", "correct": "Hibear"}, {"at": 10, "heard": "hi", "correct": "x"}])
        self.assertEqual([w.text for w in out], ["the", "Hibear", "hi"])

    def test_guests_get_captions_games_do_not(self):
        plan = {"speech": [{"from": 0, "to": 2, "who": "guest"}, {"from": 2, "to": 4, "who": "game"}]}
        self.assertEqual([w.text for w in director.streamer_words([Word(1, 1.2, "evan"), Word(3, 3.2, "npc")], plan)], ["evan"])

    def test_problem_times_are_moved_back_to_the_source(self):
        with mock.patch.object(gd, "ask", return_value=({"seen": "x", "score": 6, "problems": [
                {"at": 7, "what": "face cut off", "fix": "move left", "serious": True}]}, "m")), mock.patch.object(gd, "proxy", return_value=b""):
            c = gd.check_edit("x.mp4", {"segments": [[10, 15], [30, 40]]}, {}, "k")
        self.assertEqual(c["problems"][0]["at"], 32)

    def test_captions_move_with_the_shot(self):
        ass = captions.build_ass([Word(0, 1, "one"), Word(5, 6, "two")], 0, 10, {}, caption_y=lambda t: 300 if t < 3 else 1500,
                                 preset="clean_white", notes=[{"text": "her brother", "start": 1, "end": 3, "spot": "top"}])
        self.assertIn("pos(540,300)", ass)
        self.assertIn("pos(540,1500)", ass)
        self.assertIn("her brother", ass)

    def test_every_view_renders_and_joins_in_order(self):
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d) / "s.mp4", Path(d) / "o.mp4"
            # red screen, blue webcam box top right
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=640x360:r=30:d=12,drawbox=x=480:w=160:h=108:c=blue:t=fill",
                            "-f", "lavfi", "-i", "sine=d=12", str(src)], check=True)
            raw = [{"from": 0, "to": 2, "view": "screen", "x": 0.2}, {"from": 2, "to": 4, "view": "cam_only", "x": 0.87},
                   {"from": 4, "to": 6, "view": "screen_pip", "x": 0.2}, {"from": 6, "to": 8, "view": "detail", "box": {"x": 0.75, "y": 0, "w": 0.25, "h": 0.25}},
                   {"from": 9, "to": 10.5, "view": "split", "x": 0.2}, {"from": 10.5, "to": 12, "view": "person_full", "x": 0.2}]
            segs = [[0, 8], [9, 12]]
            plan = {"keep": [0, 12], "segments": segs, "layout": "game_only", "shots": shots.clean(raw, segs, CAM, "blur_fit"), "focus": [],
                    "zooms": [{"at": 3, "strength": 0.1, "target": "face"}], "sfx": [], "hook": None}
            render.render(src, plan, out, facecam=CAM, encoder="libx264")

            def pixel(at, x, y):
                r = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(out), "-frames:v", "1", "-f", "rawvideo",
                                    "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
                px = np.frombuffer(r, np.uint8).reshape(1920, 1080, 3)[y, x]
                return "red" if px[0] > 130 else "blue" if px[2] > 130 else str(px)
            self.assertEqual(pixel(1, 540, 960), "red")
            self.assertEqual(pixel(3, 540, 960), "blue")
            self.assertEqual((pixel(5, 200, 250), pixel(5, 540, 1200)), ("blue", "red"))
            self.assertEqual(pixel(7, 540, 960), "blue")
            self.assertEqual((pixel(8.7, 540, 300), pixel(8.7, 540, 1400)), ("blue", "red"))
            self.assertEqual(pixel(10.5, 540, 960), "red")
            self.assertAlmostEqual(render._duration(out), 11.0, delta=0.15)


if __name__ == "__main__":
    unittest.main()
