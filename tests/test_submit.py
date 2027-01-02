"""Handing in links on Content Rewards: only when asked for, only in time, never pressed twice."""
import json
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from studio import posting, submit
from studio.app import create_app
from tests.test_posting import Base

CID = "dd617572-f0f7-4754-8df5-4c0deb81763a"
PAGE = f"https://contentrewards.com/c/campaigns/{CID}"
ADDON = Path(submit.__file__).parent / "chrome_extension"


class SubmitTests(Base):
    def setUp(self):
        super().setUp()
        self.opened = []
        self.s = self.p.submitter
        self.s.opener = self.opened.append

    def live(self, ago=60, url="https://www.instagram.com/reel/abc/", **camp):
        self.camp(**{"url": "https://reachclipping.com/Sisters", "submit_url": PAGE + "?x=1", "auto_submit": True, **camp})
        self.clip()
        self.p.plan()
        pid = self.p.rows()[-1]["id"]
        self.p.update(pid, status="posted", posted_at=time.time() - ago, url=url)
        return pid

    def token(self):
        return self.opened[-1].split("#loosecut=")[1]

    def test_page(self):
        self.assertEqual(submit.page_of({"url": PAGE}), (PAGE, CID))
        for bad in ("https://evil.com/c/campaigns/" + CID, "https://contentrewards.com.evil.com/c/campaigns/" + CID, "https://contentrewards.com/c/home", "", None):
            self.assertIsNone(submit.page_of({"url": bad}))
        self.assertEqual(posting.submit_minutes({"url": "https://reachclipping.com/x", "submit_url": PAGE}), 30)

    def test_clipster_page_limit_and_clean_link(self):
        c = {"url": f"https://www.clipster.com/discover?type=clipping&openedCampaignId={CID}"}
        self.assertEqual((submit.page_of(c), submit.site_of(c), posting.submit_minutes(c)), ((c["url"], CID), "Clipster", 1440))
        for bad in ("https://clipster.com.evil.com/discover?openedCampaignId=" + CID, "https://www.clipster.com/discover"):
            self.assertIsNone(submit.page_of({"url": bad}))
        self.live(ago=3600 * 5, url="https://www.instagram.com/reel/abc/?igsh=x&utm_source=y", submit_url=c["url"])
        self.s.tick()
        self.assertEqual(self.s.fetch(self.token())["url"], "https://www.instagram.com/reel/abc/")
        self.assertEqual(submit.bare("https://www.youtube.com/watch?v=abc&si=z"), "https://www.youtube.com/watch?v=abc")

    def test_vyro_page_and_a_separate_one_for_youtube(self):
        v = "https://app.vyro.com/campaigns?c=%s&src=list"
        c = {"url": v % "monkey-3IG", "submit_pages": {"youtube": v % "monkey-YT"}}
        self.assertEqual((submit.page_of(c), submit.page_of(c, "tiktok")[1], submit.page_of(c, "youtube")[1], submit.site_of(c)),
                         ((c["url"], "monkey-3IG"), "monkey-3IG", "monkey-YT", "Vyro"))
        for bad in ("https://app.vyro.com.evil.com/campaigns?c=x", "https://app.vyro.com/campaigns", "https://app.vyro.com/campaigns?src=list"):
            self.assertIsNone(submit.page_of({"url": bad}))
        self.live(submit_url="", url="https://www.instagram.com/reel/abc/")
        self.camp(slug="lauren", url=c["url"], submit_url="", submit_pages={"instagram": v % "own"})
        self.s.tick()
        self.assertTrue(self.opened[0].startswith((v % "own") + "#loosecut="))

    def test_the_whole_way(self):
        pid = self.live()
        self.s.tick()
        self.assertTrue(self.opened[0].startswith(PAGE + "#loosecut="))
        self.assertIsNone(self.s.fetch("x" * 32))
        t = self.token()
        self.assertEqual(self.s.fetch(t), {"url": "https://www.instagram.com/reel/abc/", "campaign": CID, "test": False})
        self.assertIsNone(self.s.fetch(t))                      # single use
        self.assertFalse(self.s.report(t, "done", ""))          # not without pressing first
        self.assertTrue(self.s.report(t, "pressing", ""))
        self.assertTrue(self.s.report(t, "done", "Submitted"))
        r = self.p.row(pid)
        self.assertEqual((r["submit_state"], bool(r["submitted_at"])), ("done", True))
        self.s.tick()
        self.assertEqual(len(self.opened), 1)

    def test_off_unless_asked_too_late_or_no_link(self):
        self.live(auto_submit=False)
        self.s.tick()
        self.assertEqual(self.opened, [])
        self.camp(slug="lauren", auto_submit=True)
        self.p.update(1, url=None)
        self.s.tick()
        self.assertEqual((self.opened, self.p.row(1)["submit_state"]), ([], None))
        self.p.update(1, url="https://x", posted_at=time.time() - 1790)
        self.s.tick()
        self.assertEqual((self.opened, self.p.row(1)["submit_state"]), ([], "failed"))
        self.assertTrue(any("not handed in" in t for _, t, _ in self.p.problems()))

    def test_no_answer_is_tried_once_more_but_never_after_pressing(self):
        self.live()
        now = time.time()
        for i in range(4):
            self.s.tick(now + i * 200)
        self.assertEqual((len(self.opened), self.p.row(1)["submit_state"]), (2, "failed"))
        self.p.update(1, submit_state=None, submit_tries=0, posted_at=now)
        self.s.tick(now)
        self.s.fetch(self.token())
        self.s.report(self.token(), "pressing", "")
        self.s.tick(now + 300)
        self.assertEqual((len(self.opened), self.p.row(1)["submit_state"], self.p.row(1)["submitted_at"]), (3, "unsure", None))
        self.s.tick(now + 600)
        self.assertEqual(len(self.opened), 3)

    def test_a_slow_page_is_tried_once_more(self):
        self.live()
        for i, (state, note) in enumerate(((None, "The Submit clip button isn't on the campaign's page"), (None, "The submit window didn't open"))):
            self.s.tick()
            self.s.fetch(self.token())
            self.assertTrue(self.s.report(self.token(), "failed", note))
            self.assertEqual((len(self.opened), self.p.row(1)["submit_state"]), (i + 1, state))
        self.s.tick()
        self.assertEqual((len(self.opened), self.p.row(1)["submit_state"]), (2, "failed"))

    def test_a_post_the_site_cannot_read_yet_is_tried_until_the_time_is_up(self):
        self.live()
        now = time.time()
        for i in range(1, 5):
            self.s.tick(now)
            self.s.fetch(self.token())
            self.s.report(self.token(), "pressing", "")
            self.s.report(self.token(), "failed", "No new clips yet | We couldn't read that from the platform. It may be private")
            r = self.p.row(1)
            self.assertEqual((len(self.opened), r["submit_state"], r["submit_tries"]), (i, None, 0))
            self.s.tick(now + 60)
            self.assertEqual(len(self.opened), i)
            self.s.wait.clear()
        self.s.tick(now + 1800)
        r = self.p.row(1)
        self.assertEqual((len(self.opened), r["submit_state"]), (4, "failed"))
        self.assertIn("couldn't read", r["submit_note"])

    def test_a_locked_campaign_is_asked_again_every_hour(self):
        self.live(url="https://www.instagram.com/reel/abc/", submit_url="https://app.vyro.com/campaigns?c=monkey")
        now = time.time()
        for i in range(1, 4):
            self.s.tick(now + (i - 1) * 3700)
            self.s.tick(now + (i - 1) * 3700)
            self.s.fetch(self.token())
            self.assertTrue(self.s.report(self.token(), "locked", "Locked for submissions"))
            self.s.locked["monkey"] = now + i * 3700 - 10
            self.s.tick(now + i * 3700 - 60)
            r = self.p.row(1)
            self.assertEqual((len(self.opened), r["submit_state"], r["submit_tries"]), (i, None, 0))
        self.assertIn("Locked", r["submit_note"])

    def test_no_clips_go_out_for_a_locked_page_until_it_takes_the_link(self):
        v = "https://app.vyro.com/campaigns?c="
        self.live(url="https://www.instagram.com/reel/abc/", submit_url=v + "monkey")
        self.clip()
        self.p.plan()
        w = self.p.rows("status='waiting'")[0]["id"]
        go = lambda: self.p.next_up(time.time(), posting.services(self.store.settings()))
        self.assertEqual(go()[0]["id"], w)
        self.s.tick()
        self.s.fetch(self.token())
        self.s.report(self.token(), "locked", "Locked for submissions")
        self.p.update(w, retry_at=time.time() + 9999)
        self.assertIsNone(go())
        self.assertTrue(any("held" in (x["error"] or "") for x in self.p.overview()["posts"]))
        self.camp(slug="lauren", submit_pages={"instagram": v + "other"})      # another page isn't held
        self.assertEqual(self.p.held(self.p.row(w), self.store.campaign("lauren"), {"monkey"}), False)
        self.camp(slug="lauren", submit_pages={})
        self.s.locked.clear()
        self.s.tick()
        self.s.fetch(self.token())
        self.s.report(self.token(), "pressing", "")
        self.s.report(self.token(), "done", "Post submitted")
        self.assertEqual(go()[0]["id"], w)

    def test_handed_in_by_hand_meanwhile(self):
        self.live()
        self.s.tick()
        self.s.fetch(self.token())
        self.p.update(1, submitted_at=time.time())
        self.assertFalse(self.s.report(self.token(), "pressing", ""))

    def test_api_needs_the_job_number_and_old_databases_get_the_columns(self):
        app = create_app(self.store, self.worker, start_worker=False)
        s, c = self.worker.poster.submitter, TestClient(app)
        s.opener = self.opened.append
        self.camp(submit_url=PAGE)
        self.assertEqual(c.post("/api/submitter/test", json={"slug": "lauren"}).status_code, 401)
        auth = {"Authorization": "Bearer " + app.state.auth.new_token("t")}
        self.assertEqual(c.post("/api/submitter/test", json={"slug": "lauren"}, headers=auth).status_code, 200)
        self.assertEqual(c.get("/api/submit/" + "x" * 32).status_code, 404)
        self.assertTrue(c.get("/api/submit/" + self.token()).json()["test"])
        self.assertEqual(c.post("/api/submit/" + self.token(), json={"state": "tested"}).status_code, 200)
        self.assertEqual(c.get("/api/posting", headers=auth).json()["submit_test"]["state"], "ok")


FORM = """<main><button id=o onclick="document.querySelector('#d').hidden=false">Submit clip</button><div role=dialog>Chat</div>
<div role=dialog id=d hidden><p>Clip link</p><input type=url placeholder=x>%s
<span role=checkbox aria-checked=false id=t style="display:inline-block;width:9px;height:9px"></span>
<label>I've read the submission requirements and accept that my submission may be auto-rejected.</label>
<button onclick="d.hidden=true">Cancel</button><button id=g disabled>Submit clip</button><b id=m></b></div><i id=toast></i></main>
<script>const d=document.querySelector('#d'),g=document.querySelector('#g'),t=document.querySelector('#t'),i=d.querySelector('input');let v='';
i.addEventListener('input',()=>{v=i.value;up()});t.onclick=()=>{t.setAttribute('aria-checked','true');up()};function up(){g.disabled=!(v&&t.getAttribute('aria-checked')==='true')}
g.onclick=()=>{window.sent=(window.sent||[]).concat(v);const a='%s';if(a){document.querySelector('#toast').textContent=a}d.hidden=true}</script>"""
FORM2 = """<main><button onclick="document.querySelector('#d').hidden=false">Submit clip</button><div role=dialog id=d hidden>
<div id=in><label><input type=url aria-label="Clip link"></label><p>Not already submitted to a campaign</p>%s
<label><input type=checkbox id=t style="width:1px;height:1px">I've read the requirements and accept that non-compliant clips may be auto-rejected.</label>
<button id=g>Submit clip</button></div><p id=m></p></div></main>
<script>g.onclick=()=>{if(!t.checked)return;window.sent=(window.sent||[]).concat(d.querySelector('input').value);const a='%s';m.textContent=a;if(!/^Too/.test(a))document.querySelector('#in').remove()}</script>"""
CLIP = f"https://www.clipster.com/discover?type=clipping&openedCampaignId={CID}"
# Clipster: the same button text opens the form and stays on screen; the check comes before the real submit
FORM3 = """<main><div role=dialog id=d><div id=f hidden><button aria-label="Close submission form" onclick="f.hidden=true">x</button>
<button role=radio onclick="b.innerHTML=''">Recent posts</button><button role=radio onclick="b.innerHTML='<textarea name=content_url></textarea>'">Paste links</button>
<div id=b></div>%s<label>I agree to the campaign terms</label><button role=checkbox aria-checked=false id=t>_</button><button id=g disabled>Check posts</button><p id=m></p></div>
<h2>Rules</h2><p>Not already submitted. Too old posts are rejected</p><button id=o onclick="f.hidden=false">Submit Content</button></div></main>
<script>const $=(x)=>document.querySelector(x);t.onclick=()=>{t.setAttribute('aria-checked','true');g.disabled=!$('textarea').value};
g.onclick=()=>{const a='%s',v=$('textarea').value;window.checked=(window.checked||[]).concat(v);if(a.startsWith('!')){m.textContent=a.slice(1);return}
if(a==='?'){m.textContent='Something nobody has seen';return}
m.innerHTML='<button>'+(a==='same'?'Submit Content':'Submit 1 post')+'</button>';m.firstChild.onclick=()=>{window.sent=(window.sent||[]).concat(v);m.textContent=a==='same'?'Post submitted':a}}</script>"""
VYRO = "https://app.vyro.com/campaigns?c=pat-ridge-nZK&src=list"
# Vyro: the link brings up the account, the campaign and the rules box; first an extra field, answer after Continue
FORM4 = """<main><div role=dialog id=d><div><b>Graceland Ranch</b><b>Pat Ridge | Viral Clips 2</b></div><button id=o>JOIN</button></div></main>%s
<script>const d=document.querySelector('#d'),A='%s',P=A==='other'?'Pat Ridge | Viral Clips 1':'Pat Ridge | Viral Clips 2';let n=0;
if(A==='join')o.textContent='Join campaign';else if(A==='locked'){o.textContent='Submit post';o.disabled=true;d.innerHTML+='<p>Locked for submissions</p>'}else o.textContent='Submit post';
o.onclick=()=>{if(++n<2||A==='join')return;history.pushState({},'','/campaigns/add-clips');d.innerHTML='<h2>Submit post</h2><button role=combobox>Select social account</button><button id=u>Use a link instead</button><button disabled>Continue</button>';
d.querySelector('#u').onclick=()=>{d.innerHTML='<h2>Submit post</h2><label>Link your social post</label><input type=url name=videoUrl><div id=r></div><button id=g disabled>Continue</button><p id=m></p>';
const i=d.querySelector('input'),g=d.querySelector('#g'),m=d.querySelector('#m');
i.oninput=()=>{d.querySelector('#r').innerHTML='<button role=combobox><b>loose.cut</b><b>Instagram</b></button><button role=combobox id=c>Choose a campaign...</button><p>This account can submit 5 posts today.</p>'+(A==='extra'?'<input type=text>':'')+'<label>My post follows campaign rules</label><button role=checkbox aria-checked=false id=t>_</button>';
setTimeout(()=>{d.querySelector('#c').innerHTML='<b>Graceland Ranch</b><b>'+P+'</b>'},900);
d.querySelector('#t').onclick=(e)=>{e.target.setAttribute('aria-checked','true');g.disabled=A==='full'}};
g.onclick=()=>{window.checked=(window.checked||[]).concat(i.value);const S=()=>{window.sent=(window.sent||[]).concat(i.value);d.innerHTML='<p>Post submitted</p>'};
if(A==='last'){d.innerHTML='<h2>Check your post</h2><button id=s>Submit post</button>';d.querySelector('#s').onclick=S}else if(A==='ok')S();else m.textContent=A}}}</script>"""
STUB = "window.log=[];window.chrome={runtime:{sendMessage:async m=>{log.push(m);return m.type==='job'?%s:{ok:true}}}};"


class AddonTests(unittest.TestCase):
    """The add-on's real script, in a real browser, on a copy of Content Rewards' form."""
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
            cls.pw = sync_playwright().start()
        except Exception as e:
            raise unittest.SkipTest(f"playwright: {e}")
        for ch in ("msedge", "chrome"):
            try:
                cls.browser = cls.pw.chromium.launch(channel=ch)
                return
            except Exception:
                pass
        cls.pw.stop()
        raise unittest.SkipTest("no browser")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def run_addon(self, extra="", answer="Clip submitted", test=False, form=FORM, frag="#loosecut=" + "a" * 32, at=PAGE, js="submit.js", campaign=CID):
        page = self.browser.new_page()
        self.addCleanup(page.close)
        page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=form % (extra, answer)))
        page.goto(at + frag)
        page.evaluate(STUB % json.dumps({"url": "https://www.instagram.com/reel/abc/", "campaign": campaign, "test": test}))
        page.add_script_tag(content=(ADDON / js).read_text(encoding="utf-8").replace("60000", "2000"))       # don't wait a minute for nothing
        page.wait_for_timeout(600)
        if frag:
            page.wait_for_function("log.some(m=>m.type==='report'&&m.state!=='pressing')", timeout=20000)
        return page.evaluate("({log:log.filter(m=>m.type==='report').map(m=>[m.state,m.note||'']),sent:window.sent||[],closed:log.some(m=>m.type==='close'),hash:location.hash})")

    def test_submits_once_and_reports(self):
        r = self.run_addon()
        self.assertEqual((r["log"], r["sent"], r["closed"], r["hash"]),
                         ([["pressing", ""], ["done", "Clip submitted"]], ["https://www.instagram.com/reel/abc/"], True, ""))

    def test_the_form_on_the_campaigns_own_page(self):
        r = self.run_addon(form=FORM2)
        self.assertEqual((r["log"][-1], r["sent"]), (["done", "Clip submitted"], ["https://www.instagram.com/reel/abc/"]))
        r = self.run_addon(form=FORM2, test=True)
        self.assertEqual((r["log"], r["sent"]), ([["tested", ""]], []))
        r = self.run_addon(form=FORM2, answer="This was already submitted")
        self.assertEqual(r["log"][-1][0], "unsure")

    def test_a_button_that_ignores_the_first_clicks(self):
        slow = FORM.replace("onclick=\"document.querySelector('#d').hidden=false\"", "onclick=\"window.n=(window.n||0)+1;if(n>2)document.querySelector('#d').hidden=false\"")
        self.assertNotEqual(slow, FORM)
        r = self.run_addon(form=slow)
        self.assertEqual((r["log"][-1], r["sent"]), (["done", "Clip submitted"], ["https://www.instagram.com/reel/abc/"]))

    def test_refusal_is_not_called_done(self):
        self.assertEqual(self.run_addon(answer="This clip was already submitted")["log"][-1][0], "unsure")

    def test_a_post_it_cannot_read_yet_closes_the_tab(self):
        stays = FORM.replace("</script>", ";g.onclick=()=>{m.textContent='We couldn\\u2019t read that from the platform.'}</script>").replace("const d=", "const m=document.querySelector('#m'),d=", 1)
        r = self.run_addon(form=stays)
        self.assertEqual(r["log"][-1], ["failed", "We couldn't read that from the platform"])
        self.assertTrue(submit.UNREAD.search(r["log"][-1][1]) and r["closed"])

    def test_test_mode_and_changed_form_submit_nothing(self):
        r = self.run_addon(test=True)
        self.assertEqual((r["log"], r["sent"]), ([["tested", ""]], []))
        r = self.run_addon(extra="<input type=text placeholder='Your phone'>")
        self.assertEqual((r["log"][0][0], r["sent"], r["closed"]), ("failed", [], False))

    def clipster(self, answer="Post submitted", **kw):
        return self.run_addon(answer=answer, form=FORM3, at=CLIP, js="clipster.js", **kw)

    def test_clipster_checks_then_submits_once(self):
        for a in ("Post submitted", "same"):
            r = self.clipster(a)
            self.assertEqual(([x[0] for x in r["log"]], r["sent"], r["closed"], r["hash"]), (["pressing", "done"], ["https://www.instagram.com/reel/abc/"], True, ""), a)

    def test_clipster_refusing_submits_nothing_and_says_why(self):
        r = self.clipster("!Submission is too old for campaign")
        self.assertEqual((r["log"][-1][0], r["sent"], r["closed"]), ("failed", [], False))
        self.assertIn("too old", r["log"][-1][1])

    def test_clipster_unknown_answer_is_unsure_and_the_tab_stays(self):
        r = self.clipster("?")
        self.assertEqual((r["log"][-1][0], r["sent"], r["closed"]), ("unsure", [], False))

    def test_clipster_test_mode_and_changed_form(self):
        r = self.clipster(test=True)
        self.assertEqual((r["log"], r["sent"], r["closed"]), ([["tested", ""]], [], True))
        r = self.clipster(extra="<input type=text placeholder='Your phone'>")
        self.assertEqual((r["log"][0][0], r["sent"]), ("failed", []))
        r = self.clipster(frag="")
        self.assertEqual((r["log"], r["sent"]), ([], []))

    def vyro(self, answer="ok", **kw):
        return self.run_addon(answer=answer, form=FORM4, at=VYRO, js="vyro.js", campaign="pat-ridge-nZK", **kw)

    def test_vyro_submits_once_with_or_without_a_last_step(self):
        for a in ("ok", "last"):
            r = self.vyro(a)
            self.assertEqual(([x[0] for x in r["log"]], r["sent"], r["closed"], r["hash"]), (["pressing", "done"], ["https://www.instagram.com/reel/abc/"], True, ""), a)

    def test_vyro_leaves_alone_what_it_does_not_know(self):
        for a, why in (("join", "joined"), ("other", "another campaign"), ("extra", "has changed"), ("full", "5 posts today")):
            r = self.vyro(a)
            self.assertEqual((r["log"][0][0], r["sent"], r["closed"]), ("failed", [], False), a)
            self.assertIn(why, r["log"][0][1])
        self.assertEqual(self.vyro("Something nobody has seen")["log"][-1][0], "unsure")
        self.assertEqual(self.vyro("This post is too old")["log"][-1][0], "failed")

    def test_vyro_says_when_a_campaign_is_locked(self):
        r = self.vyro("locked")
        self.assertEqual((r["log"], r["sent"], r["closed"]), ([["locked", "Locked for submissions"]], [], True))

    def test_vyro_test_mode_and_normal_visit(self):
        r = self.vyro(test=True)
        self.assertEqual((r["log"], r["sent"], r["closed"]), ([["tested", ""]], [], True))
        self.assertEqual(self.vyro(frag="")["log"], [])

    def test_does_nothing_on_a_normal_visit(self):
        r = self.run_addon(frag="")
        self.assertEqual((r["log"], r["sent"]), ([], []))
