"""Automatic posting: who gets which clip when, never twice, never to an account nobody picked."""
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from studio import post_services as ps
from studio import postcopy, posting
from studio.app import create_app
from studio.post_services import Busy, PostError
from studio.store import Store
from studio.worker import Worker

ACCOUNTS = [{"id": "buffer:ig1", "platform": "instagram", "name": "lauren", "service": "buffer", "org": "o", "problem": ""},
            {"id": "zernio:tt1", "platform": "tiktok", "name": "gabbytt", "service": "zernio", "problem": ""},
            {"id": "buffer:ig2", "platform": "instagram", "name": "gabbyig", "service": "buffer", "org": "o", "problem": ""}]


class Fake:
    """A posting service that remembers what it was given."""
    label = "Fake"

    def __init__(self, name, max_waiting=1000):
        self.name, self.max_waiting = name, max_waiting
        self.made, self.deleted, self.fail, self.answers, self.found = [], [], None, {}, None

    def upload(self, account, path):
        return "media"

    request = ps.Buffer.request

    def create(self, request, key):
        if self.fail:
            e, self.fail = self.fail, None
            raise e
        self.made.append(request)
        return f"{self.name}-{len(self.made)}"

    def recover(self, account, request, key):
        return self.found

    def status(self, rows, accounts):
        return {r["service_id"]: self.answers.get(r["service_id"], {"state": "waiting"}) for r in rows}

    def delete(self, sid):
        if self.fail:
            raise self.fail
        self.deleted.append(sid)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "studio_data")
        self.addCleanup(self.store.db.close)
        self.worker = Worker(self.store)
        self.store.save_settings({"posting_on": True, "posting_accounts": ACCOUNTS, "posting_accounts_at": time.time()})
        self.buffer, self.zernio = Fake("buffer", 10), Fake("zernio")
        p = mock.patch.object(posting, "services", lambda s: {"buffer": self.buffer, "zernio": self.zernio})
        p.start()
        self.addCleanup(p.stop)
        self.p = posting.Poster(self.store, self.worker)

    def camp(self, name="Lauren", **kw):
        return self.store.save_campaign({"name": name, "platforms": ["instagram"], "accounts": {"instagram": "buffer:ig1"}, **kw})

    def clip(self, campaign="Lauren", status="approved", caption="wow #x"):
        out = self.store.output_dir() / campaign / "ready"
        out.mkdir(parents=True, exist_ok=True)
        cid = self.store.add_clip(campaign, "src.mp4", "twitch:a")
        (out / f"{cid}.mp4").write_bytes(b"video")
        self.store.update_clip(cid, status=status, out_path=str(out / f"{cid}.mp4"),
                               plan={"hook": {"text": "She lost it"}, "post": {"title": "Title", "caption": caption, "hashtags": ["#x"]}})
        return cid


class MusicTests(Base):
    def test_a_clip_without_the_required_music_never_goes_out(self):
        camp = self.camp(needs_music=True)
        cid = self.clip()
        self.p.tick()
        self.assertEqual(self.buffer.made, [])
        row = self.p.rows()[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("background music", row["error"])
        clip = self.store.clip(cid)
        with self.assertRaises(PostError):
            self.p.text_for(clip, camp, "instagram")
        clip["plan"]["music"] = True
        self.assertIn("#x", self.p.text_for(clip, camp, "instagram")[1])


class PlanTests(Base):
    def test_platforms_come_from_the_brief_until_set(self):
        g = posting.guess_platforms
        self.assertEqual(g({"brief": "POSTING\n- TikTok and Instagram Reels only."}), ["instagram", "tiktok"])
        self.assertEqual(g({"brief": "- Instagram Reels only."}), ["instagram"])
        self.assertEqual(g({"platform_tags": {"youtube": "@a", "tiktok": "@b"}}), ["youtube", "tiktok"])
        self.assertEqual(g({"brief": "clip funny moments"}), [])
        self.assertEqual(posting.platforms_of({"platforms": [], "brief": "Instagram only"}), [])

    def test_nothing_without_an_account_picked_or_approval(self):
        self.camp(accounts={})
        self.clip()
        self.camp("Gabby", platforms=["instagram"], accounts={"instagram": "buffer:ig2", "tiktok": "zernio:tt1"})
        self.clip("Gabby", status="review")
        self.p.tick()
        self.assertEqual(self.buffer.made + self.zernio.made, [])
        self.clip("Gabby")                                # tiktok has an account but the campaign doesn't post there
        self.p.tick()
        self.assertEqual(([r["channelId"] for r in self.buffer.made], self.zernio.made), (["ig2"], []))

    def test_one_every_30_minutes_taking_turns(self):
        self.camp()
        self.camp("Gabby", accounts={"instagram": "buffer:ig2"})
        for name in ("Lauren", "Lauren", "Lauren", "Gabby", "Gabby"):
            self.clip(name)
        self.p.tick()
        rows = self.p.rows("1 ORDER BY due")
        self.assertEqual([r["account"] for r in rows], ["buffer:ig1", "buffer:ig2", "buffer:ig1", "buffer:ig2", "buffer:ig1"])
        gaps = [b["due"] - a["due"] for a, b in zip(rows, rows[1:])]
        self.assertTrue(all(1795 <= g <= 1805 for g in gaps), gaps)
        self.assertGreaterEqual(rows[0]["due"], time.time() + 100)

    def test_the_best_clip_goes_out_first(self):
        self.camp()
        ids = [self.clip() for _ in range(3)]
        for cid, score in zip(ids, (6, 9, 7)):
            self.store.update_clip(cid, plan={**self.store.clip(cid)["plan"], "quality": 5, "check": {"score": score}})
        self.p.tick()
        self.assertEqual([r["clip_id"] for r in self.p.rows("1 ORDER BY due")], [ids[1], ids[2], ids[0]])

    def test_clips_saved_at_the_same_moment_go_out_in_order(self):
        self.camp()
        ids = [self.clip() for _ in range(3)]
        self.store.db.execute("UPDATE clips SET updated=1000")
        self.store.db.commit()
        self.p.tick()
        self.assertEqual([r["clip_id"] for r in self.p.rows("1 ORDER BY due")], ids)

    def test_free_plan_queue_daily_cap_and_12_hours_ahead(self):
        self.camp()
        for _ in range(14):
            self.clip()
        self.p.tick()
        self.assertEqual(len(self.buffer.made), 10)
        self.buffer.max_waiting = 1000
        self.store.save_settings({"post_per_account_day": 12})
        self.p.tick()
        self.assertEqual(len(self.buffer.made), 12)
        self.store.save_settings({"post_per_account_day": 100})
        for _ in range(20):
            self.clip()
        self.p.tick()
        self.assertLessEqual(max(r["due"] for r in self.p.rows("due IS NOT NULL")), time.time() + posting.AHEAD + 5)

    def test_links_with_a_time_limit_only_go_out_while_the_pc_is_on(self):
        m = posting.submit_minutes
        self.assertEqual([m({"url": "https://contentrewards.com/c/campaigns/1"}), m({"url": "https://reachclipping.com/x"}),
                          m({"submit_minutes": 45, "url": "https://www.contentrewards.com/c"}), m({"url": "https://notcontentrewards.com"})], [30, 0, 45, 0])
        self.camp(url="https://contentrewards.com/c/campaigns/1")
        for _ in range(4):
            self.clip()
        self.p.tick()
        self.assertEqual(len(self.buffer.made), 1)
        self.p.tick()                                     # the next one waits for its own turn
        self.assertEqual(len(self.buffer.made), 1)
        self.assertLessEqual(self.p.rows("due IS NOT NULL")[0]["due"], time.time() + posting.SOON + 5)
        self.p.tick(time.time() + 1800)
        self.assertEqual(len(self.buffer.made), 2)

    def test_posting_hours_and_a_gap_left_by_them_is_used(self):
        for h, t, ok in (([9, 17], 12, True), ([9, 17], 17, False), ([22, 4], 23, True), ([22, 4], 3, True), ([22, 4], 12, False), (None, 3, True)):
            ts = time.mktime((2026, 12, 23, t, 5, 0, 0, 0, -1))
            self.assertEqual(posting.hours_ok({"post_hours": h}, ts), ok, (h, t))
        start = (time.localtime().tm_hour + 5) % 24
        self.camp(post_hours=[start, (start + 2) % 24])
        self.clip()
        self.p.tick()
        later = self.p.rows()[0]["due"]
        self.assertGreater(later, time.time() + 3 * 3600)
        self.camp("Gabby", accounts={"instagram": "buffer:ig2"})
        self.clip("Gabby")
        self.p.tick()
        self.assertLess(self.p.rows("campaign='Gabby'")[0]["due"], time.time() + 3600)

    def test_missing_required_text_stops_the_post(self):
        self.camp(required_text=["#LaurenHamden"])
        self.clip()
        self.p.tick()
        self.assertEqual(self.buffer.made, [])
        self.assertIn("#LaurenHamden", self.p.rows()[0]["error"])

    def test_paused_campaign_problem_account_and_off_switch(self):
        self.camp(active=False)
        self.clip()
        self.p.tick()
        self.camp(slug="lauren", active=True)
        self.store.save_settings({"posting_accounts": [{**ACCOUNTS[0], "problem": "Sign in again"}]})
        self.p.tick()
        self.store.save_settings({"posting_accounts": ACCOUNTS, "posting_on": False})
        self.p.tick()
        self.assertEqual(self.buffer.made, [])


class NeverTwiceTests(Base):
    def test_unclear_answer_is_looked_up_not_sent_again(self):
        self.camp()
        self.clip()
        self.buffer.fail = Busy("timed out", 180, unsure=True)
        self.p.tick()
        self.assertEqual(self.p.rows()[0]["status"], "sending")
        self.buffer.found = "abc"                         # it had arrived after all
        self.p.tick(time.time() + 400)
        r = self.p.rows()[0]
        self.assertEqual((r["status"], r["service_id"], self.buffer.made), ("sent", "abc", []))

    def test_unclear_answer_that_never_arrived_goes_back_in_line(self):
        self.camp()
        self.clip()
        self.buffer.fail = Busy("timed out", 180, unsure=True)
        self.p.tick()
        self.p.tick(time.time() + 400)
        self.p.tick(time.time() + 800)
        self.assertEqual(len(self.buffer.made), 1)

    def test_no_internet_never_uses_up_the_tries(self):
        self.camp()
        self.clip()
        with mock.patch.object(self.buffer, "upload", side_effect=Busy("no connection", 1, offline=True)):
            for i in range(20):
                self.p.tick(time.time() + i * 10)
        self.assertEqual(self.p.rows()[0]["status"], "waiting")

    def test_live_clip_gets_link_and_moves_to_posted_only_when_live_everywhere(self):
        self.camp("Gabby", platforms=["instagram", "tiktok"], accounts={"instagram": "buffer:ig2", "tiktok": "zernio:tt1"}, submit_minutes=30)
        cid = self.clip("Gabby")
        self.p.tick()
        self.buffer.answers["buffer-1"] = {"state": "posted", "url": "https://instagram.com/reel/1", "at": time.time()}
        later = time.time() + 7200
        self.p.tick(later)
        self.assertEqual(self.store.clip(cid)["status"], "approved")
        self.zernio.answers["zernio-1"] = {"state": "posted", "url": None}             # TikTok's link comes later
        self.p.tick(later + 1000)
        self.assertEqual(self.store.clip(cid)["status"], "posted")
        self.zernio.answers["zernio-1"] = {"state": "posted", "url": "https://tiktok.com/1"}
        self.p.tick(later + 3000)
        self.assertEqual(self.p.rows("platform='tiktok'")[0]["url"], "https://tiktok.com/1")
        self.assertEqual(len(self.buffer.made + self.zernio.made), 2)
        self.assertEqual(self.p.to_submit(), 2)
        ig = next(x for x in self.p.overview()["posts"] if x["platform"] == "instagram")
        self.assertAlmostEqual(ig["submit_by"] - ig["posted_at"], 1800)
        n = self.p.numbers()
        self.assertEqual((n["live"], n["week"], n["line"], n["partly"], n["by_hand"]), (2, 2, 0, 0, 0))
        # too late to hand in: off the list, still marked as missed; an unclear answer stays on it
        self.p.update(ig["id"], posted_at=time.time() - 1900, submit_state="failed")
        self.assertEqual((self.p.to_submit(), next(x["missed"] for x in self.p.overview()["posts"] if x["id"] == ig["id"])), (1, True))
        self.assertTrue(any("not handed in" in t for _, t, _ in self.p.problems()))
        self.p.update(ig["id"], posted_at=time.time() - 2 * 86400)
        self.assertFalse(any("not handed in" in t for _, t, _ in self.p.problems()))
        self.p.update(ig["id"], submit_state="unsure")
        self.assertEqual(self.p.to_submit(), 2)

    def test_numbers_count_posts_partly_out_and_by_hand(self):
        self.camp("Gabby", platforms=["instagram", "tiktok"], accounts={"instagram": "buffer:ig2", "tiktok": "zernio:tt1"})
        cid, hand = self.clip("Gabby"), self.clip("Gabby")
        self.store.update_clip(hand, status="posted")
        self.p.plan()
        self.p.update(self.p.rows("clip_id=? AND platform='instagram'", (cid,))[0]["id"], status="posted", posted_at=time.time())
        n = self.p.numbers()
        self.assertEqual((n["live"], n["week"], n["line"], n["partly"], n["by_hand"]), (2, 2, 1, 1, 1))
        self.assertEqual(n["campaigns"]["Gabby"], {"live": 2, "line": 1, "partly": 1})

    def test_failed_on_the_platform_shows_why_and_can_be_retried(self):
        self.camp()
        self.clip()
        self.p.tick()
        self.buffer.answers["buffer-1"] = {"state": "failed", "error": "Video too long"}
        self.p.tick(time.time() + 7200)
        r = self.p.rows()[0]
        self.assertEqual((r["status"], r["error"]), ("failed", "Video too long"))
        self.p.retry(r["id"])
        self.p.tick()
        self.assertEqual(len(self.buffer.made), 2)


    def test_daily_limit_rests_the_account_and_frees_the_slots(self):
        self.camp()
        self.camp("Gabby", accounts={"instagram": "buffer:ig2"})
        a = self.clip()
        self.p.tick()
        self.clip("Gabby")
        self.clip()
        self.buffer.answers["buffer-1"] = {"state": "failed", "error": "This post would go over this channel's daily posting limit, so it wasn't published."}
        self.p.tick(time.time() + 1500)
        r = self.p.rows("clip_id=?", (a,))[0]
        self.assertEqual((r["status"], r["due"]), ("waiting", None))
        self.assertEqual([m["channelId"] for m in self.buffer.made], ["ig1", "ig2"])        # nothing more to the full account
        self.p.tick(time.time() + 4 * 3600)                                                  # ... until it may post again
        self.assertEqual([m["channelId"] for m in self.buffer.made].count("ig1"), 3)

    def test_only_mild_clips_go_to_tiktok_when_asked(self):
        self.camp(platforms=["instagram", "tiktok"], accounts={"instagram": "buffer:ig1", "tiktok": "zernio:tt1"}, tiktok_mild=True)
        bad, mild = self.clip(), self.clip()
        self.store.update_clip(bad, words=[[0, 1, "balls"], [1, 2, "out"]])
        self.store.update_clip(mild, words=[[0, 1, "Dickens"], [1, 2, "likes"], [2, 3, "cocktails"]])
        self.p.plan()
        rows = {(r["clip_id"], r["platform"]): r for r in self.p.rows()}
        camp = self.store.campaign("lauren")
        self.assertEqual([self.p.off_tiktok(rows[k], camp) for k in ((bad, "tiktok"), (bad, "instagram"), (mild, "tiktok"))], ["balls out", "", ""])
        self.assertTrue(any("kept off TikTok" in (x["error"] or "") for x in self.p.overview()["posts"]))
        now = time.time()
        for i in range(8):
            self.p.tick(now + i * 900)
        self.assertEqual((self.p.row(rows[bad, "tiktok"]["id"])["status"], len(self.zernio.made)), ("waiting", 1))
        self.p.update(rows[bad, "tiktok"]["id"], status="failed")
        with self.assertRaises(PostError):
            self.p.retry(rows[bad, "tiktok"]["id"])

    def test_an_unclear_failure_is_never_posted_again_by_itself(self):
        """TikTok had taken the clip down; Buffer only said the media "hit some delays". Posting it again was a second strike."""
        self.camp()
        cid, now = self.clip(), time.time()
        self.buffer.answers = {"buffer-1": {"state": "failed", "error": "The media for this post hit some delays while processing. Please retry the post"}}
        self.p.tick(now)
        now = self.p.rows("clip_id=?", (cid,))[0]["retry_at"] + 1
        self.p.check(now, posting.services(self.store.settings()))
        r = self.p.rows("clip_id=?", (cid,))[0]
        self.assertEqual((r["status"], "violation" in r["error"]), ("failed", True))
        self.p.tick(now + 1800)
        self.assertEqual(len(self.buffer.made), 1)

    def test_tiktok_asking_for_a_day_off_loses_no_clips(self):
        self.camp()
        first, second, now = self.clip(), self.clip(), time.time()
        self.p.tick(now)
        r = self.p.rows("status='sent'")[0]
        self.buffer.answers = {r["service_id"]: {"state": "failed", "error": "TikTok has detected a large number of posts published through the API for this channel. Wait 24 hours before trying to publish again."}}
        self.p.check(r["retry_at"] + 1, posting.services(self.store.settings()))
        self.assertEqual(self.p.row(r["id"])["status"], "waiting")
        self.assertAlmostEqual(self.store.settings()["account_pause"][r["account"]] - r["retry_at"], posting.DAY, delta=5)
        mine = lambda: {x["id"] for x in self.p.rows("status IN ('sending','sent')") if x["account"] == r["account"]}
        before = mine()                # handed over before TikTok said no
        self.p.tick(r["retry_at"] + 3600)
        self.assertEqual(mine() - before, set())

    def test_a_full_account_rests_only_until_its_oldest_post_makes_room(self):
        self.camp()
        now = time.time()
        old, new, r = [self.clip() for _ in range(3)]
        self.p.plan()
        row = lambda c: self.p.rows("clip_id=?", (c,))[0]
        rest = lambda: (self.p._daily_limit(row(r), "daily posting limit", now), self.store.settings()["account_pause"][row(r)["account"]] - now)[1]
        self.p.update(row(new)["id"], status="posted", due=now - 4 * 3600, posted_at=now - 4 * 3600)
        self.p.update(row(old)["id"], status="posted", due=now - 22 * 3600, posted_at=now - 22 * 3600)
        self.assertAlmostEqual(rest(), 2 * 3600 + 600, delta=5)
        self.p.update(row(old)["id"], due=now - 86390, posted_at=now - 86390)        # seconds short of a day: not refused again at once
        self.assertAlmostEqual(rest(), 1800, delta=5)

    def test_a_campaign_that_ends_soon_posts_first(self):
        self.camp()
        self.camp("Soon", post_first=True)
        self.clip()
        time.sleep(0.02)
        late = self.clip("Soon")
        self.p.plan()
        row, _ = self.p.next_up(time.time(), posting.services(self.store.settings()))
        self.assertEqual(row["clip_id"], late if isinstance(late, int) else late["id"])

    def test_a_slot_is_free_a_day_after_the_post_was_live_not_after_its_plan(self):
        self.camp()
        self.store.save_settings({"post_per_account_day": 1})
        a, b = self.clip(), self.clip()
        self.p.plan()
        now, live = time.time(), time.time() - 86400 + 900
        self.p.update(self.p.rows("clip_id=?", (a,))[0]["id"], status="posted", due=live - 120, posted_at=live)
        nxt = self.p.next_up(now, posting.services(self.store.settings()))
        self.assertEqual(nxt[0]["clip_id"], b)
        self.assertGreaterEqual(nxt[1], live + posting.DAY)

    def test_the_services_own_limit_per_platform(self):
        self.buffer.per_day = {"instagram": 2}
        self.camp()
        for _ in range(4):
            self.clip()
        self.p.tick()
        self.assertEqual(len(self.buffer.made), 2)


class TakeBackTests(Base):
    def test_rejecting_or_editing_cancels_the_scheduled_post(self):
        self.camp()
        a, b = self.clip(), self.clip()
        self.p.tick()
        app = create_app(self.store, self.worker, start_worker=False)
        c = TestClient(app, headers={"Authorization": "Bearer " + app.state.auth.new_token("t")})
        self.assertEqual(c.post(f"/api/clips/{a}/reject").status_code, 200)
        self.assertEqual(self.buffer.deleted, ["buffer-1"])
        self.assertEqual(c.post(f"/api/clips/{b}/edit", json={"post_caption": "new", "rerender": False}).status_code, 200)
        self.p.tick()
        self.assertIn("new", self.buffer.made[-1]["text"])
        self.assertEqual([r["clip_id"] for r in self.p.rows()], [b])
        self.buffer.fail = Busy("no connection")           # can't cancel: the clip stays as it is, and you're told
        r = c.post(f"/api/clips/{b}/reject")
        self.assertEqual((r.status_code, self.store.clip(b)["status"]), (409, "approved"))

    def test_off_cancels_everything_and_keys_stay_masked(self):
        self.camp()
        self.clip()
        self.p.tick()
        app = create_app(self.store, self.worker, start_worker=False)
        c = TestClient(app, headers={"Authorization": "Bearer " + app.state.auth.new_token("t")})
        self.assertEqual(c.post("/api/posting/off").json(), {"cancelled": 1, "errors": []})
        self.assertEqual(self.p.rows()[0]["status"], "waiting")
        c.put("/api/settings", json={"buffer_api_key": "abcdefghijklmnopqrstu", "posting_on": True, "post_every_minutes": "45"})
        s = c.get("/api/settings").json()
        self.assertNotIn("hijkl", s["buffer_api_key"])
        self.assertEqual((s["posting_on"], s["post_every_minutes"]), (False, 45))
        self.assertEqual(c.get("/api/posting").json()["campaigns"][0]["accounts"], {"instagram": "lauren"})
        self.assertEqual(c.post("/api/posting/on").status_code, 200)


class TwoLoginTests(Base):
    def test_both_logins_post_side_by_side(self):
        second = Fake("zernio2")
        accounts = ACCOUNTS + [{"id": "zernio2:tt9", "platform": "tiktok", "name": "hamzah", "service": "zernio2", "problem": ""}]
        self.store.save_settings({"posting_accounts": accounts, "post_every_minutes": 5})
        self.camp("Gabby", platforms=["tiktok"], accounts={"tiktok": "zernio:tt1"}, submit_minutes=0)
        self.camp("Hamzah", platforms=["tiktok"], accounts={"tiktok": "zernio2:tt9"})
        self.clip("Gabby"), self.clip("Hamzah")
        with mock.patch.object(posting, "services", lambda s: {"zernio": self.zernio, "zernio2": second}):
            self.p.tick()
            rows = {r["campaign"]: r for r in self.p.rows()}
            self.assertEqual(([m["channelId"] for m in self.zernio.made], [m["channelId"] for m in second.made]), (["tt1"], ["tt9"]))
            second.answers["zernio2-1"] = {"state": "posted", "url": "https://t/9"}
            self.p.check(rows["Hamzah"]["retry_at"] + 1, posting.services({}))
            self.assertEqual({r["campaign"]: r["status"] for r in self.p.rows()}, {"Hamzah": "posted", "Gabby": "sent"})
            self.p.take_back(rows["Gabby"]["clip_id"])
            self.assertEqual((self.zernio.deleted, second.deleted), (["zernio-1"], []))

    def test_keys(self):
        svcs = ps.services({"buffer_api_key": "a", "zernio_api_key": "b", "buffer2_api_key": "a", "zernio2_api_key": "c"})
        self.assertEqual({n: s.name for n, s in svcs.items()}, {"buffer": "buffer", "zernio": "zernio", "zernio2": "zernio2"})     # the same key twice is one login
        self.assertEqual((svcs["zernio"].h["Authorization"], svcs["zernio2"].h["Authorization"]), ("Bearer b", "Bearer c"))
        app = create_app(self.store, self.worker, start_worker=False)
        c = TestClient(app, headers={"Authorization": "Bearer " + app.state.auth.new_token("t")})
        c.put("/api/settings", json={"zernio2_api_key": "abcdefghijklmnopqrstu"})
        shown = c.get("/api/settings").json()["zernio2_api_key"]
        self.assertNotIn("hijkl", shown)
        c.put("/api/settings", json={"zernio2_api_key": shown})          # the masked one coming back changes nothing
        self.assertEqual(self.store.settings()["zernio2_api_key"], "abcdefghijklmnopqrstu")

    def test_an_account_seen_by_two_keys_counts_once(self):
        one, two = Fake("zernio"), Fake("zernio2")
        one.accounts = lambda: [{**ACCOUNTS[1]}]
        two.accounts = lambda: [{**ACCOUNTS[1], "id": "zernio2:tt1", "service": "zernio2"}, {**ACCOUNTS[1], "id": "zernio2:tt9", "service": "zernio2"}]
        with mock.patch.object(posting, "services", lambda s: {"zernio": one, "zernio2": two}):
            self.assertEqual([a["id"] for a in self.p.refresh_accounts()["accounts"]], ["zernio:tt1", "zernio2:tt9"])


class TextTests(unittest.TestCase):
    def test_no_leftover_times(self):
        for a, b in (("A machine? [0:15]", "A machine?"), ("Better version? (71s)", "Better version?"), ("GTA (2026) at 3:15", "GTA (2026) at 3:15")):
            self.assertEqual(postcopy.for_platform({"post": {"title": a, "caption": "c"}}, {}, "youtube")[0], b)

    def test_text_per_platform(self):
        plan = {"hook": {"text": "h"}, "post": {"title": "<Big> win", "caption": "c @yt", "hashtags": ["#a"]}}
        camp = {"platform_tags": {"youtube": "@yt", "tiktok": "@tt"}}
        title, text = postcopy.for_platform(plan, camp, "youtube")
        self.assertEqual(title, "Big win")
        self.assertTrue(text.startswith("@yt\n"))
        self.assertTrue(postcopy.for_platform(plan, camp, "tiktok")[1].startswith("@tt\n"))
        long = {"post": {"title": "t", "caption": "x" * 3000, "hashtags": ["#keep"]}}
        text = postcopy.for_platform(long, {}, "instagram")[1]
        self.assertLessEqual(len(text), 2200)
        self.assertTrue(text.endswith("#keep"))


class Server(BaseHTTPRequestHandler):
    """Answers like the documented Buffer and Zernio APIs."""
    seen: list = []
    leg, job = "pending", "succeeded"

    def _go(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        Server.seen.append((self.command, self.path, dict(self.headers), body))
        code, out = 200, {}
        if self.path == "/uploads":
            code, out = 201, {"id": "asset1", "status": "ready"}
        elif self.path == "/gql":
            q = json.loads(body)["query"]
            if "organizations" in q:
                out = {"data": {"account": {"organizations": [{"id": "o1"}]}}}
            elif "channels" in q:
                ch = {"id": "c1", "name": "x", "displayName": None, "service": "instagram", "type": "profile", "isDisconnected": False, "isLocked": False, "isQueuePaused": False}
                out = {"data": {"channels": [ch, {**ch, "id": "c2", "type": "business"}, {**ch, "service": "twitter"}]}}
            elif "createPost" in q:
                out = {"data": {"createPost": {"message": "Text is too long"} if "bad" in body.decode() else {"post": {"id": "p1"}}}}
            elif "posts(" in q:
                out = {"data": {"posts": {"edges": [{"node": {"id": "p1", "text": "hi", "dueAt": "2026-12-23T10:00:00.000Z", "status": "sent",
                       "externalLink": "https://ig/1", "sentAt": "2026-12-23T10:00:05Z", "error": None}}], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}
            else:
                out = {"data": {"deletePost": {"__typename": "DeletePostSuccess"}}}
        elif self.path == "/v2/media/uploads":
            code, out = 201, {"id": "u1", "uploadUrl": f"http://127.0.0.1:{self.server.server_port}/put", "url": "https://cdn/x.mp4"}
        elif self.path.endswith("/complete"):
            out = {"id": "u1", "url": "https://cdn/x.mp4", "status": "completed"}
        elif self.path == "/v2/posts":
            code, out = 201, {"id": "z1"}
        elif self.path == "/v2/posts/z1":
            out = {"platforms": [{"status": "published", "platformPostUrl": None, "publishedAt": "2026-12-23T10:00:00Z", "error": None}]}
        elif self.path == "/v2/posts/yt" and self.command == "GET":
            out = {"platforms": [{"platform": "youtube", "status": Server.leg, "platformPostUrl": "https://yt/1", "publishedAt": "2026-12-23T09:50:00Z"}]}
        elif self.path == "/v2/posts/yt/platform-deletions":
            code, out = 202, {"id": "j1", "status": "queued"}
        elif self.path == "/v2/jobs/j1":
            out = {"id": "j1", "status": Server.job, "errors": [{"code": "x", "message": "no permission"}] if Server.job == "failed" else []}
        elif self.path == "/v2/posts/zz":
            code, out = 404, {"error": {"code": "post_not_found", "message": "Post not found"}}
        elif self.path == "/slow":
            code = 429
        self.send_response(code)
        if code == 429:
            self.send_header("Retry-After", "77")
        self.end_headers()
        self.wfile.write(json.dumps(out).encode())

    do_GET = do_POST = do_PUT = do_DELETE = _go

    def log_message(self, *a):
        pass


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        Server.seen = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.video = Path(tmp.name) / "v.mp4"
        self.video.write_bytes(b"12345")

    def test_buffer(self):
        b = ps.Buffer("k")
        b.API, b.UP = self.url + "/gql", self.url + "/uploads"
        acc = b.accounts()
        self.assertEqual([(a["id"], bool(a["problem"])) for a in acc], [("buffer:c1", True), ("buffer:c2", False)])
        self.assertEqual(b.upload(acc[1], self.video), "asset1")
        _, _, h, body = Server.seen[-1]
        self.assertEqual((body, h["Upload-Length"], h["Tus-Resumable"]), (b"12345", "5", "1.0.0"))
        due = ps.from_iso("2026-12-23T10:00:00Z")
        req = b.request(acc[1], "asset1", "hi", "", due, {})
        self.assertEqual(req["dueAt"], "2026-12-23T10:00:00.000Z")
        self.assertEqual(b.create(req, "k"), "p1")
        self.assertEqual(b.recover(acc[1], req, "k"), "p1")
        with self.assertRaisesRegex(PostError, "too long"):
            b.create({**req, "text": "bad"}, "k")
        rows = [{"account": "buffer:c2", "service_id": i, "due": due} for i in ("p1", "p9")]
        st = b.status(rows, {a["id"]: a for a in acc})
        self.assertEqual((st["p1"]["state"], st["p1"]["url"], st["p9"]["state"]), ("posted", "https://ig/1", "gone"))
        b.delete("p1")

    def test_zernio(self):
        z = ps.Zernio("secret")
        z.API = self.url + "/v2"
        acc = {"id": "zernio:a", "platform": "tiktok"}
        self.assertEqual(z.upload(acc, self.video), "https://cdn/x.mp4")
        put = next(s for s in Server.seen if s[0] == "PUT")
        self.assertNotIn("Authorization", put[2])
        req = z.request(acc, "https://cdn/x.mp4", "t", "", 1.0, {"paid_label": True})
        self.assertEqual(req["platforms"][0]["platformOptions"]["commercialContentType"], "brand_content")
        self.assertEqual(z.create(req, "key1"), "z1")
        self.assertEqual(Server.seen[-1][2].get("Idempotency-Key") or Server.seen[-1][2].get("Idempotency-key"), "key1")
        st = z.status([{"service_id": "z1"}, {"service_id": "zz"}], {})
        self.assertEqual((st["z1"]["state"], st["z1"]["url"], st["zz"]["state"]), ("posted", None, "gone"))

    def test_second_login_names_its_accounts(self):
        b = ps.Buffer("k", True)
        b.API = self.url + "/gql"
        self.assertEqual([(a["id"], a["service"]) for a in b.accounts()], [("buffer2:c1", "buffer2"), ("buffer2:c2", "buffer2")])

    def test_zernio_youtube_is_uploaded_early(self):
        z = ps.Zernio("secret")
        z.API, z.POLL = self.url + "/v2", 0
        due = ps.from_iso("2026-12-23T10:00:00Z")
        Server.leg = "published"                 # uploaded 10 minutes early: live from its time on, not before
        st = z.status([{"service_id": "yt", "platform": "youtube", "due": due}], {})
        self.assertEqual((st["yt"]["state"], st["yt"]["at"]), ("posted", due))
        calls = lambda: [(s[0], s[1]) for s in Server.seen]
        Server.job = "succeeded"
        z.delete("yt")                           # taken back after the upload: removed from YouTube
        self.assertIn(("POST", "/v2/posts/yt/platform-deletions"), calls())
        self.assertNotIn(("DELETE", "/v2/posts/yt"), calls())
        Server.job = "failed"
        with self.assertRaisesRegex(PostError, "no permission"):
            z.delete("yt")
        Server.leg = "uploading"
        with self.assertRaises(Busy):
            z.delete("yt")
        Server.leg = "pending"
        z.delete("yt")
        self.assertIn(("DELETE", "/v2/posts/yt"), calls())
        for msg in ("The user has exceeded the number of videos they may upload", "uploadLimitExceeded", "daily posting limit", "Daily cap reached"):
            self.assertTrue(posting.DAILY.search(msg), msg)

    def test_rate_limit_and_no_connection(self):
        with self.assertRaises(Busy) as e:
            ps.http("GET", self.url + "/slow", {})
        self.assertEqual((e.exception.after, e.exception.unsure), (77, False))
        with self.assertRaises(Busy) as e:
            ps.http("GET", "http://127.0.0.1:9/x", {}, timeout=3)
        self.assertTrue(e.exception.unsure and e.exception.offline)


if __name__ == "__main__":
    unittest.main()
