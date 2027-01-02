"""Hands in the links of clips that went live to their campaign on Content Rewards, Clipster or Vyro.

They have no way in for programs, so this uses the user's own Chrome, where they're
signed in: Loose Cut opens the campaign's page with a one-time job number, the add-on in
studio/chrome_extension fills in the link, submits and reports back, and the tab closes.
Only for campaigns where the user turned it on (`auto_submit`), and only while the link still counts.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

log = logging.getLogger("submit")

PAGE = re.compile(r"^https://(?:www\.)?contentrewards\.com/c/campaigns/([0-9a-f-]{36})(?=$|[/?#])", re.I)
CLIPSTER = re.compile(r"^https://(?:www\.)?clipster\.com/discover/?\?(?:[^#]*&)?openedCampaignId=([0-9a-f-]{36})(?=$|[&#])", re.I)
VYRO = re.compile(r"^https://app\.vyro\.com/campaigns/?\?(?:[^#]*&)?c=([\w-]+)(?=$|[&#])", re.I)
# minutes after posting that a link still counts. Vyro names no limit, only that earlier views don't count
LIMITS = {"Content Rewards": 30, "Clipster": 24 * 60, "Vyro": 7 * 24 * 60}
TRACKING = re.compile(r"^(utm_\w+|igsh|igshid|stkn|_r|_t|si|feature)$", re.I)
ANSWER = 180            # the add-on has this long to report back
MAX_TRIES = 2
NO_LINKS = "takes no links for this campaign right now"
LOCKED = 3600           # a campaign that takes no links right now is asked again after this
UNREAD = re.compile(r"couldn.t read that from the platform", re.I)     # TikTok reviews a new post for a while; until then other sites can't read it
REREAD = 180            # so the link is tried again after this, for as long as it counts
SAFETY = 60             # don't start this close to the end of the time limit


def page_of(camp: dict, platform: str = "") -> tuple[str, str] | None:
    """(address, id) of the campaign's own page on one of the three sites. A platform can have its own page
    (`submit_pages`): Vyro lists some campaigns twice, once for YouTube only."""
    for u in ((camp.get("submit_pages") or {}).get(platform), camp.get("submit_url"), camp.get("url")):
        m = PAGE.match((u or "").strip())
        if m:
            return f"https://contentrewards.com/c/campaigns/{m[1].lower()}", m[1].lower()
        m = CLIPSTER.match((u or "").strip())
        if m:
            return f"https://www.clipster.com/discover?type=clipping&openedCampaignId={m[1].lower()}", m[1].lower()
        m = VYRO.match((u or "").strip())
        if m:
            return f"https://app.vyro.com/campaigns?c={m[1]}&src=list", m[1]
    return None


def site_of(camp: dict) -> str:
    address = (page_of(camp) or [""])[0]
    return "Clipster" if "clipster.com" in address else "Vyro" if "vyro.com" in address else "Content Rewards"


def bare(url: str) -> str:
    """The post's link without tracking extras, which Clipster refuses."""
    p = urllib.parse.urlsplit(url)
    keep = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if not TRACKING.match(k)]
    return urllib.parse.urlunsplit(p._replace(query=urllib.parse.urlencode(keep), fragment=""))


def addon_version() -> str:
    return json.loads((Path(__file__).parent / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))["version"]


def chrome_path() -> str | None:
    for base in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        p = os.path.join(os.environ.get(base) or "", "Google", "Chrome", "Application", "chrome.exe")
        if os.environ.get(base) and os.path.isfile(p):
            return p
    if sys.platform == "darwin":
        p = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        return p if os.path.isfile(p) else None
    return shutil.which("google-chrome") or shutil.which("chrome")


def open_chrome(url: str) -> None:
    exe = chrome_path()
    if not exe:
        raise OSError("Google Chrome isn't installed on this PC")
    subprocess.Popen([exe, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Submitter:
    def __init__(self, store, poster, opener=open_chrome):
        self.store, self.poster, self.opener = store, poster, opener
        self.lock = threading.RLock()
        self.job: dict | None = None            # one at a time
        self.locked: dict[str, float] = {}      # campaign id -> when to ask again
        self.wait: dict[int, float] = {}        # post -> when to try its link again
        self.test: dict = {}                    # result of the last test, for the Posting page

    # ---- what's due ---------------------------------------------------------------
    def tick(self, now: float | None = None) -> None:
        from studio.posting import submit_minutes
        now = now or time.time()
        with self.lock:
            self._expire(now)
            if self.job:
                return
            camps = {c["name"]: c for c in self.store.campaigns()}
            for r in self.poster.rows("status='posted' AND submitted_at IS NULL AND submit_state IS NULL ORDER BY posted_at"):
                camp = camps.get(r["campaign"]) or {}
                page = page_of(camp, r["platform"])
                if not camp.get("auto_submit") or not page or not r["posted_at"]:
                    continue
                if now > r["posted_at"] + submit_minutes(camp) * 60 - SAFETY:
                    self.poster.update(r["id"], submit_state="failed", submit_note="Not handed in within the time limit"
                                       + (": the site couldn't read the post in time" if UNREAD.search(r["submit_note"] or "") else "")
                                       + ("" if r["url"] else ": the platform's link came too late"))
                    continue
                if not r["url"] or self.locked.get(page[1], 0) > now or self.wait.get(r["id"], 0) > now:
                    continue
                if r["submit_tries"] >= MAX_TRIES:
                    self.poster.update(r["id"], submit_state="failed")
                    self.poster.tell(r, "The add-on couldn't hand it in")
                    continue
                self.poster.update(r["id"], submit_tries=r["submit_tries"] + 1)
                self._open({"pid": r["id"], "url": bare(r["url"]), "page": page, "site": site_of(camp), "test": False}, now)
                return

    def start_test(self, camp: dict) -> None:
        """The whole route without submitting: open the page, fill in a made-up link, cancel."""
        page = page_of(camp)
        if not page:
            raise ValueError("Add the campaign's page on Content Rewards, Clipster or Vyro first.")
        with self.lock:
            self._expire(time.time())
            if self.job:
                raise ValueError("A link is being handed in right now. Try again in a minute.")
            self.test = {"state": "running", "campaign": camp["name"], "note": "", "at": time.time()}
            self._open({"pid": None, "url": "https://www.instagram.com/reel/loosecut-test/", "page": page, "site": site_of(camp), "test": True}, time.time())

    def _open(self, job: dict, now: float) -> None:
        self.job = {**job, "token": secrets.token_urlsafe(24), "until": now + ANSWER, "stage": "opened"}
        try:
            self.opener(f"{job['page'][0]}#loosecut={self.job['token']}")
        except OSError as e:
            self._end("failed", str(e))

    def _expire(self, now: float) -> None:
        j = self.job
        if j and now > j["until"]:
            if j["stage"] == "pressing":
                self._end("unsure", "No answer after pressing Submit")
            elif j["stage"] == "opened":
                self._end("retry", f"The add-on didn't answer. Is it installed and up to date in Chrome, and are you signed in to {j['site']}?")
            else:
                self._end("retry", "The add-on stopped halfway")

    # ---- the add-on --------------------------------------------------------------------
    def _mine(self, token: str) -> bool:
        return bool(self.job) and secrets.compare_digest(self.job["token"].encode(), token.encode())

    def fetch(self, token: str) -> dict | None:
        with self.lock:
            if not self._mine(token) or self.job["stage"] != "opened":
                return None
            if self.job["pid"]:         # handed in by hand meanwhile?
                r = self.poster.row(self.job["pid"])
                if not r or r["submitted_at"]:
                    self.job = None
                    return None
            self.job["stage"] = "filling"
            return {"url": self.job["url"], "campaign": self.job["page"][1], "test": self.job["test"]}

    def report(self, token: str, state: str, note: str) -> bool:
        with self.lock:
            if not self._mine(token):
                return False
            if state == "pressing":
                r = self.poster.row(self.job["pid"]) if self.job["pid"] else None
                if not r or r["submitted_at"]:
                    self.job = None
                    return False
                self.job["stage"] = "pressing"
                return True
            if state not in ("done", "tested", "unsure", "failed", "locked") or (state == "done" and self.job["stage"] != "pressing"):
                return False
            if state == "failed" and self.job["stage"] == "filling" and re.search("button isn't on|window didn't open", note) and not self.job["test"]:
                state = "retry"         # a page that loads slowly: nothing was pressed, so try once more
            if state == "failed" and UNREAD.search(note) and not self.job["test"]:
                state = "unread"        # the site said no itself, so nothing arrived and pressing again is safe
            self._end(state, note.strip()[:300])
            return True

    def _end(self, state: str, note: str) -> None:
        j, self.job = self.job, None
        log.info("link hand-in: %s %s", state, note)
        if j["pid"] and state in ("done", "unsure", "failed"):
            r = self.poster.row(j["pid"]) or {}
            if NO_LINKS in (r.get("submit_note") or ""):        # it was locked and took this one: let its clips go out again
                for w in self.poster.rows("status='waiting' AND campaign=? AND platform IN ('instagram','tiktok','youtube') AND retry_at>?", (r["campaign"], time.time())):
                    if page_of(self.store.campaign(r["campaign"]) or {}, w["platform"]) == j["page"]:
                        self.poster.update(w["id"], retry_at=None)
        if j["test"]:
            self.test = {**self.test, "state": "ok" if state == "tested" else "failed", "note": note, "at": time.time()}
        elif state == "done":
            self.poster.update(j["pid"], submitted_at=time.time(), submit_state="done", submit_note=note or None)
        elif state == "locked":         # not this link's fault: it waits, and the try doesn't count
            self.locked[j["page"][1]] = time.time() + LOCKED
            r = self.poster.row(j["pid"])
            self.poster.update(j["pid"], submit_tries=max(0, r["submit_tries"] - 1),
                               submit_note=f"{j['site']} {NO_LINKS} ({note}). Tried again every hour")
        elif state == "unread":         # not the link's fault either: the try doesn't count
            self.wait[j["pid"]] = time.time() + REREAD
            self.poster.update(j["pid"], submit_tries=max(0, self.poster.row(j["pid"])["submit_tries"] - 1),
                               submit_note=f"{j['site']} couldn't read that from the platform yet (a new post is often still being reviewed). Tried again every few minutes")
        elif state == "retry":          # nothing was pressed: the next round tries once more
            self.poster.update(j["pid"], submit_note=note)
        elif state == "unsure":
            self.poster.update(j["pid"], submit_state="unsure", submit_note=f"Submit was pressed but the answer is unclear. Look under your submissions on {j['site']}. {note}".strip())
            self.poster.tell(self.poster.row(j["pid"]), "Submit was pressed, but check that it arrived")
        else:
            self.poster.update(j["pid"], submit_state="failed", submit_note=note)
            self.poster.tell(self.poster.row(j["pid"]), "The add-on couldn't hand it in")
