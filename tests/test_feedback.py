"""Reject reasons and change requests are saved, and the scout and director learn from them.
Plus: a tiny guessed facecam is not used (it blew game footage up into a blurry top half)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from fastapi.testclient import TestClient

from studio import gemini_director as gd, learn
from studio.app import create_app
from studio.editor import facecam as fc
from studio.store import Store
from studio.worker import Worker


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = Store(Path(self.tmp.name) / "sd")
        self.st.save_campaign({"name": "Foltyn GTA"})
        app = create_app(self.st, Worker(self.st), start_worker=False)
        self.client = TestClient(app)
        self.client.headers["Authorization"] = "Bearer " + app.state.auth.new_token("t")
        self.ids = []
        for hook in ("ALLIGATOR CHOSE VIOLENCE", "WRONG GUY OFFICER", "COPS EVERYWHERE"):
            cid = self.st.add_clip("Foltyn GTA", "x.mp4", "youtube:FoltynGaming3", "vod", None, {"scout": {"what": "he drives around"}})
            self.st.update_clip(cid, status="review", plan={"hook": {"text": hook}, "layout": "facecam_split", "segments": [[0, 40]],
                                                            "watched": {"summary": "he drives around for a while"}})
            self.ids.append(cid)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reject_with_reasons_is_saved_and_taught(self):
        self.client.post(f"/api/clips/{self.ids[0]}/reject", json={"tags": ["boring", "facecam"], "reason": "nothing happens for 20s"})
        self.client.post(f"/api/clips/{self.ids[1]}/reedit", json={"notes": "Bad hook. say what he actually does", "tags": ["hook"]})
        self.client.post("/api/clips/bulk", json={"ids": [self.ids[2]], "action": "reject", "tags": ["boring"], "reason": ""})
        self.assertEqual(self.st.clip(self.ids[0])["status"], "rejected")
        fb = self.client.get("/api/campaigns/foltyn-gta/feedback").json()
        self.assertEqual(len(fb), 3)
        self.assertEqual(fb[-1]["clip"]["hook"], "ALLIGATOR CHOSE VIOLENCE")

        director = learn.lessons(self.st, "Foltyn GTA")
        self.assertIn("Boring / nothing happens ×2", director)                  # the pattern, not just the list
        self.assertIn('"nothing happens for 20s"', director)
        self.assertIn('ASKED FOR CHANGES on "WRONG GUY OFFICER"', director)
        scout = learn.lessons(self.st, "Foltyn GTA", area="moment")
        self.assertIn("ALLIGATOR", scout)
        self.assertNotIn("WRONG GUY OFFICER", scout)                           # an edit complaint isn't about the moment

        prompt = gd.build_prompt({"campaign": {"name": "Foltyn GTA"}, "duration": 60, "moment": 20, "words": [],
                                  "lessons": director})
        self.assertIn("LESSONS FROM THE USER'S REVIEWS", prompt)

        self.client.delete(f"/api/feedback/{fb[0]['id']}")                     # you can take a lesson back
        self.assertEqual(len(self.client.get("/api/campaigns/foltyn-gta/feedback").json()), 2)

    def test_reject_without_reason_saves_nothing(self):
        self.client.post(f"/api/clips/{self.ids[0]}/reject")
        self.assertEqual(self.st.feedback("Foltyn GTA"), [])
        self.assertEqual(learn.lessons(self.st, "Foltyn GTA"), "")


class TinyFacecamTests(unittest.TestCase):
    def test_tiny_guess_without_a_border_means_no_facecam(self):
        frames = [np.zeros((fc.SAMPLE_H, fc.SAMPLE_W, 3), np.uint8)] * 8
        small_face = [[(10, 95, 30, 30)]] * 8                                  # a 30 px "face": guess would be ~9% wide
        with mock.patch.object(fc, "_detect", return_value=small_face), mock.patch.object(fc, "find_overlay", return_value=None):
            r = fc.detect(None, frames)
        self.assertEqual(r.kind, "none")

    def test_second_face_with_a_real_border_wins(self):
        frames = [np.zeros((fc.SAMPLE_H, fc.SAMPLE_W, 3), np.uint8)] * 8
        per_frame = [[(500, 300, 40, 40), (60, 40, 50, 50)]] * 6 + [[(500, 300, 40, 40)]] * 2   # a game "face" shows up more
        real = [0.01, 0.02, 0.21, 0.33]
        with mock.patch.object(fc, "_detect", return_value=per_frame), \
                mock.patch.object(fc, "find_overlay", side_effect=lambda f, box: real if box[0] < 100 else None):
            r = fc.detect(None, frames)
        self.assertEqual((r.kind, r.cam, r.overlay), ("webcam", real, True))


def test_the_director_is_told_about_long_silences_and_plans_the_opening():
    from studio import gemini_director as gd
    from studio.editor.transcribe import Word
    words = [Word(0, 1, "Watch"), Word(1.2, 2, "this."), Word(8, 9, "What?")]
    ctx = {"campaign": {"name": "x"}, "duration": 60, "moment": 20, "words": words, "channel": "twitch:x"}
    assert "2.0-8.0 (6.0 s)" in gd.build_prompt(ctx)
    assert "LONG SILENCES" not in gd.build_prompt({**ctx, "words": words[:2]})
    assert "LONG SILENCES" not in gd.build_prompt({**ctx, "channel": "footage:game"})
    raw = gd.to_raw({"edit_plan": "Show his face.", "opening": "He says it's stolen."}, "m", ctx)
    assert raw["_edit_plan"] == "Show his face. Opening: He says it's stolen."


if __name__ == "__main__":
    unittest.main()
