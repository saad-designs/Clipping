"""The notification that a clip is live and its link has to be handed in."""
import time
import xml.dom.minidom

from studio import notify
from tests.test_posting import Base

FLIP = "https://www.clipflip.io/publisher/dashboard"
CR = "https://contentrewards.com/c/campaigns/dd617572-f0f7-4754-8df5-4c0deb81763a"


class NotifyTests(Base):
    def setUp(self):
        super().setUp()
        self.told = []
        self.p.notifier = lambda title, body: self.told.append((title, body))

    def sent(self, **camp):
        self.camp(**camp)
        self.clip()
        self.p.tick()
        r = self.p.rows()[0]
        self.assertEqual(r["status"], "sent")
        return r

    def test_told_once_when_the_link_is_there(self):
        r = self.sent(url=FLIP)
        self.assertEqual(round(r["retry_at"] - r["due"]), 100)
        self.buffer.answers["buffer-1"] = {"state": "posted", "url": None}
        self.p.tick(r["retry_at"] + 1)
        self.assertEqual(self.told, [])                       # live, but no link to hand in yet
        self.buffer.answers["buffer-1"] = {"state": "posted", "url": "https://instagram.com/reel/1"}
        for i in range(1, 6):
            self.p.tick(r["retry_at"] + 300 * i)
        self.assertEqual(len(self.told), 1)
        self.assertEqual(self.told[0][0], "Live on Instagram: hand in the link")
        self.assertIn("Lauren: She lost it", self.told[0][1])

    def test_quiet_when_the_add_on_does_it_until_it_fails(self):
        r = self.sent(url=CR, auto_submit=True)
        self.assertEqual(round(r["retry_at"] - r["due"]), 180)
        self.buffer.answers["buffer-1"] = {"state": "posted", "url": "https://instagram.com/reel/1", "at": time.time()}
        self.p.tick(r["retry_at"] + 1)
        self.assertEqual(self.told, [])
        s = self.p.submitter
        opened = []
        s.opener = opened.append
        s.tick()
        t = opened[0].split("#loosecut=")[1]
        s.fetch(t)
        s.report(t, "failed", "You're signed out")
        self.assertEqual(len(self.told), 1)
        self.assertRegex(self.told[0][1], r"couldn't hand it in\. (29|30) min left")

    def test_text_cant_break_the_notification(self):
        x = xml.dom.minidom.parseString(notify.toast_xml('A <b> & "q"', "it's </text> $env:X `n"))
        self.assertEqual([t.firstChild.data for t in x.getElementsByTagName("text")], ['A <b> & "q"', "it's </text> $env:X `n"])
