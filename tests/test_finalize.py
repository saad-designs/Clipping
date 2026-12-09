"""Doing everything from the dashboard: campaign from a link, find more clips, longer clips,
re-edit many, earlier versions, updates/restart, the Problems page."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from studio import campaign_draft, health, sweep, worker as worker_mod
from studio.app import create_app
from studio.store import Store
from studio.worker import Worker

BRIEF = """Gabby Golf Girl Clipping Campaign
Clip Gabby's streams: https://www.twitch.tv/gabbygolfgirl and https://www.youtube.com/@gabbygolfgirl/videos
She must be the focus. Clips 15-60 seconds. Every caption needs #gabbygolfgirl and must tag @gabbygolfgirl.
Her best moments only, nothing negative about her."""


class DraftTests(unittest.TestCase):
    def test_rules_find_channels_tags_length_pronoun(self):
        d = campaign_draft.quick(BRIEF)
        self.assertEqual([(c["platform"], c["login"]) for c in d["channels"]], [("twitch", "gabbygolfgirl"), ("youtube", "gabbygolfgirl")])
        self.assertIn("#gabbygolfgirl", d["required_text"])
        self.assertIn("@gabbygolfgirl", d["required_text"])
        self.assertEqual((d["min_seconds"], d["max_seconds"]), (15, 60))
        self.assertEqual(d["pronoun"], "she")

    def test_links_that_arent_channels_are_ignored(self):
        self.assertEqual(campaign_draft.channels_in("https://www.youtube.com/watch?v=abc https://twitch.tv/videos/123"), [])

    def test_draft_without_gemini_still_fills_the_basics(self):
        d = campaign_draft.draft("", BRIEF, key="")
        self.assertEqual(d["name"], "Gabby Golf Girl")
        self.assertEqual(len(d["channels"]), 2)
        self.assertTrue(any("No Gemini key" in n for n in d["_notes"]))
        with self.assertRaises(ValueError):
            campaign_draft.draft("", "too short", key="")

    def test_gemini_answer_is_merged_and_names_only_guessed_without_links(self):
        g = {"name": "Gabby", "brief": "WHAT TO CLIP\n- her", "streamer_name": "Gabby", "handles": ["gabbygolfgirl"],
             "channels": [], "required_text": ["#gabbygolfgirl"], "banned": "nothing negative", "pronoun": "she",
             "games": [], "platforms": ["TikTok"], "missing": ["rules after joining"], "max_seconds": 90}
        with mock.patch.object(campaign_draft, "with_gemini", return_value=g), \
                mock.patch.object(campaign_draft, "twitch_exists", return_value=True) as tw:
            d = campaign_draft.draft("", BRIEF, key="k")
            tw.assert_not_called()                        # the brief names channels: no guessing
            self.assertEqual(d["max_seconds"], 90)
            self.assertEqual(d["brief"], "WHAT TO CLIP\n- her")
            self.assertTrue(any("rules after joining" in n for n in d["_notes"]))
            d = campaign_draft.draft("", "Gabby Golf Girl campaign. " * 10, key="k")
            self.assertIn(("twitch", "gabbygolfgirl"), [(c["platform"], c["login"]) for c in d["channels"]])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "studio_data")
        self.store.save_settings({"output_dir": str(self.root / "Campaigns")})
        self.store.save_campaign({"name": "Gabby", "channels": [{"platform": "twitch", "login": "gabby"}]})
        self.worker = Worker(self.store)
        app = create_app(self.store, self.worker, start_worker=False)
        self.client = TestClient(app)
        self.client.headers["Authorization"] = "Bearer " + app.state.auth.new_token("test")

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def clip(self, name="twitch_111_500.mp4", status="review", meta=None, plan=None):
        src = self.store.root / "clips" / name
        src.write_bytes(b"src")
        cid = self.store.add_clip("Gabby", str(src), "twitch:gabby", "vod", None,
                                  meta or {"vod": "https://www.twitch.tv/videos/111", "vod_time": 500, "moment_offset": 40})
        out = self.root / "Campaigns" / "Gabby" / "review" / f"c{cid}.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"edit one")
        self.store.update_clip(cid, status=status, out_path=str(out), plan=plan or {"hook": {"text": "FIRST"}, "keep": [0, 30], "layout": "blur_fit"})
        return cid


class MoreTests(Base):
    def test_more_skips_existing_moments_and_lowers_the_bar_on_checked_streams(self):
        self.clip("twitch_111_500.mp4")
        self.clip("twitch_111_900_long.mp4")
        self.store.mark_vod("twitch:111:Gabby")
        vods = [{"id": "111", "created": 200, "title": "a"}, {"id": "222", "created": 100, "title": "b"}]
        calls = []

        def fake_clip_vod(store, camp, ch, v, clips, top, on_status, avoid=(), min_score=None):
            calls.append((v["id"], top, sorted(avoid), min_score))
            return 2
        with mock.patch.object(sweep, "list_vods", return_value=(vods, [])), mock.patch.object(sweep, "clip_vod", fake_clip_vod):
            r = sweep.more(self.store, "Gabby", want=3)
        self.assertEqual(calls[0], ("111", 3, [500.0, 900.0], 5))     # checked stream: next-best (score 5+)
        self.assertEqual(calls[1], ("222", 1, [], None))               # new stream: the normal bar
        self.assertEqual(r["new_clips"], 4)
        self.assertIn("twitch:222:Gabby", self.store.seen_vods())

    def test_endpoint(self):
        with mock.patch.object(self.worker, "find_more") as fm:
            self.assertEqual(self.client.post("/api/campaigns/gabby/more", json={"want": 5, "days": 30}).status_code, 200)
            fm.assert_called_once_with("Gabby", 5, 30)
        self.store.save_campaign({"name": "Empty"})
        self.assertEqual(self.client.post("/api/campaigns/empty/more", json={}).status_code, 400)


class VersionTests(Base):
    def test_reedit_keeps_the_old_edit_and_it_can_come_back(self):
        cid = self.clip()
        c = self.store.clip(cid)
        self.worker.keep_version(c)
        self.worker.keep_version(c)                      # same edit twice: kept once
        self.assertEqual(len(self.worker.versions(cid)), 1)
        Path(c["out_path"]).write_bytes(b"edit two")
        self.store.update_clip(cid, plan={"hook": {"text": "SECOND"}, "keep": [0, 20]})
        v = self.client.get(f"/api/clips/{cid}/versions").json()
        self.assertEqual(v[0]["hook"], "FIRST")
        self.assertEqual(TestClient(self.client.app).get(v[0]["url"]).content, b"edit one")      # signed link plays
        r = self.client.post(f"/api/clips/{cid}/versions/{v[0]['n']}/use").json()
        self.assertEqual(r["plan"]["hook"]["text"], "FIRST")
        self.assertEqual(Path(r["out_path"]).read_bytes(), b"edit one")
        self.assertEqual([x["hook"] for x in self.worker.versions(cid)], ["SECOND"])          # the swapped-out one is kept

    def test_bulk_reedit(self):
        a, b = self.clip("twitch_111_1.mp4"), self.clip("twitch_111_200.mp4", status="approved")
        r = self.client.post("/api/clips/bulk", json={"ids": [a, b], "action": "reedit", "notes": "no zooms"}).json()
        self.assertEqual(r["done"], [a])
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual((self.store.clip(a)["status"], self.store.clip(a)["notes"]), ("queued", "no zooms"))
        self.assertEqual(self.client.post("/api/clips/bulk", json={"ids": [a], "action": "reedit"}).json()["errors"][0]["error"],
                         "only clips in review (or turned down) can be re-edited")


class ExtendTests(Base):
    def test_more_footage_moves_every_time_to_the_new_file(self):
        cid = self.clip(meta={"vod": "https://www.twitch.tv/videos/111", "vod_time": 500, "moment_offset": 40,
                              "scout": {"start": 30, "peak": 40, "end": 50, "what": "x"}, "loudness": [[0, 1]]})

        def fake_hls(url, start, stop, out):
            self.assertEqual((start, stop), (430, 460 + 30 + 20))     # 30 s before the old start (460), 20 after its end
            Path(out).write_bytes(b"longer")
            return 428.0                                                  # segments start a bit earlier
        with mock.patch.object(sweep, "media_url", return_value="m3u8"), mock.patch.object(sweep, "hls_section", fake_hls), \
                mock.patch.object(sweep, "has_video", return_value=True), mock.patch.object(worker_mod, "probe", return_value=(30.0, True)):
            meta = worker_mod.extend_clip(self.store, cid, 30, 20)
        self.assertEqual(meta["moment_offset"], 72.0)                    # the moment is still at stream time 500
        self.assertEqual(meta["scout"]["peak"], 72.0)
        self.assertNotIn("loudness", meta)
        self.assertTrue(self.store.clip(cid)["src_path"].endswith("twitch_111_500_long.mp4"))

    def test_endpoint_queues_a_job(self):
        cid = self.clip()
        self.assertEqual(self.client.post(f"/api/clips/{cid}/extend", json={}).status_code, 400)
        r = self.client.post(f"/api/clips/{cid}/extend", json={"before": 30, "after": 0, "notes": "show the setup"})
        self.assertEqual(r.json()["status"], "queued")
        self.assertEqual(self.worker.jobs[-1]["kind"], "extend")
        up = self.clip("upload.mp4", meta={"source": "upload"})
        self.assertEqual(self.client.post(f"/api/clips/{up}/extend", json={"after": 10}).status_code, 400)


class HealthTests(Base):
    def test_problems_say_what_is_wrong(self):
        self.store.save_settings({"director": "gemini", "gemini_api_key": ""})
        cid = self.clip()
        self.store.update_clip(cid, status="failed", error="RuntimeError: boom")
        self.store.save_campaign({"name": "Empty"})
        titles = [p["title"] for p in self.client.get("/api/problems").json()]
        self.assertIn("Gemini is picked but has no key", titles)
        self.assertIn("1 clip failed", titles)
        self.assertIn("Empty has no streamers", titles)
        self.assertGreaterEqual(self.client.get("/api/state").json()["problems"]["errors"], 1)

    def test_restart_needs_the_supervisor(self):
        self.assertEqual(self.client.post("/api/restart").status_code, 409)


if __name__ == "__main__":
    unittest.main()
