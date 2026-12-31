"""Automatic posting: approved clips go out one at a time, every 30 minutes, rotating over the accounts.

Each clip gets one row per platform its campaign posts on (table `posts`):

    waiting -> sending -> sent (the service has it, with a time) -> posted (live, with its link)
                                                                 -> failed

Clips are handed to Buffer/Zernio up to 12 hours ahead, so posts still go out while this PC is
off. When a campaign in line wants its links soon after posting, clips are only handed over
minutes ahead: with the PC off nobody could hand the link in and the views wouldn't pay. A clip + platform has only one row and an unclear answer is looked up before anything is
sent again, so nothing is posted twice. Which account a campaign uses is only ever picked by the
user: a clip never goes to an account that wasn't chosen for its campaign.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

from studio import postcopy, submit
from studio.post_services import NAMES, PLATFORMS, Busy, PostError, services

log = logging.getLogger("posting")

AHEAD = 12 * 3600               # hand clips to the service this long before they go out
SOON = 15 * 60                  # ... but only this long when links have a hand-in limit
DAY = 86400 + 600               # a post counts for 24 h from when it was really live; a bit more, so the next isn't refused
LEAD = 10 * 60                  # at least this long from now, so the upload is done in time
MAX_TRIES = 6
BLOCKED = re.compile(r"wait 24 hours|large number of posts", re.I)      # TikTok: "detected a large number of posts published through the API for this channel. Wait 24 hours"
HICCUP = re.compile(r"delays while processing|please retry the post", re.I)      # never post again by itself. Buffer: "The media for this post hit some delays while processing. Please retry the post"
# words that keep a clip off TikTok when its campaign asks for that (`tiktok_mild`). Words only: it can't see the picture
RISKY = re.compile(r"\b(n[i1]gg\w*|fag\w*|retard\w*|whore\w*|slut\w*|puss(?:y|ies)|dicks?|cocks?|cum\w*|penis\w*|vagina\w*|boobs?|tits?|titt\w*|"
                   r"balls out|freak[- ]ass|nudes?|naked|porn\w*|sex\w*|horny|orgasm\w*|masturbat\w*|jerk\w* off|blow ?jobs?|spank\w*|come faster|lick\w*|"
                   r"rap(?:e|ed|ist)|kill (?:your|my)self|suicid\w*)\b", re.I)
DAILY = re.compile(r"daily[\w ]* (limit|cap)|posting limit|upload ?limit|exceeded the number of videos", re.I)      # "this post would go over this channel's daily posting limit"
HAND_CHECK = 100                # ... the first time, when the user is waiting for the link
CHECKS = (180, 300, 600, 1800, 3600)      # after the due time: when to ask "is it live?"


def platforms_of(camp: dict) -> list[str]:
    """Where this campaign's clips go: what's set on the campaign, else what its brief says."""
    if camp.get("platforms") is not None:
        return [p for p in PLATFORMS if p in camp["platforms"]]
    return guess_platforms(camp)


def guess_platforms(camp: dict) -> list[str]:
    tags = [p for p in PLATFORMS if (camp.get("platform_tags") or {}).get(p)]
    if tags:
        return tags
    names = {"instagram": r"instagram|\breels\b", "youtube": r"youtube shorts|\byt shorts|\bshorts\b", "tiktok": r"tik ?tok"}
    lines = (camp.get("brief") or "").splitlines()
    only = [ln for ln in lines if re.search(r"\bonly\b", ln, re.I) and any(re.search(p, ln, re.I) for p in names.values())]
    post = [ln for ln in lines if re.search(r"\bpost|upload|platform", ln, re.I)]
    for group in (only, post):
        found = [p for p in PLATFORMS if any(re.search(names[p], ln, re.I) for ln in group)]
        if found:
            return found
    return []


def submit_minutes(camp: dict) -> int:
    """How soon after posting the link must be handed in; 0 = no limit. See submit.LIMITS."""
    page = submit.page_of(camp)
    on_cr = page or re.search(r"(^|[/.])contentrewards\.com", camp.get("url") or "")
    return int(camp.get("submit_minutes") or 0) or (submit.LIMITS[submit.site_of(camp)] if on_cr else 0)


def by_hand(camp: dict) -> bool:
    """The user hands this campaign's links in: tell them the moment there is one."""
    return bool(camp.get("url") or camp.get("submit_url")) and not (camp.get("auto_submit") and submit.page_of(camp))


def hours_ok(camp: dict, ts: float) -> bool:
    """Inside the campaign's posting hours (this PC's clock)? [22, 4] runs past midnight."""
    h = camp.get("post_hours")
    if not h or h[0] == h[1]:
        return True
    now = time.localtime(ts).tm_hour
    return h[0] <= now < h[1] if h[0] < h[1] else now >= h[0] or now < h[1]


class Poster:
    def __init__(self, store, worker):
        self.store, self.worker = store, worker
        self.lock = threading.RLock()          # one change to the posts table's plans at a time
        self.submitter = submit.Submitter(store, self)
        self.notifier = None                   # notify.send while the app runs; tests stay quiet
        self.status = ""
        self.pause: dict[str, tuple[float, str]] = {}       # service -> (until, why)
        self._stop, self._wake = threading.Event(), threading.Event()

    # ---- control ----------------------------------------------------------------
    def start(self) -> None:
        threading.Thread(target=self._loop, name="studio-posting", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("posting")
            try:
                self.submitter.tick()
            except Exception:
                log.exception("handing in links")
            self.status = ""
            self._wake.wait(timeout=60)
            self._wake.clear()

    def tell(self, r: dict, problem: str = "") -> None:
        """A notification on this PC: this clip's link needs the user."""
        if not self.notifier:
            return
        camp, clip = self.store.campaign(r["campaign"]) or {}, self.store.clip(r["clip_id"]) or {}
        hook = ((clip.get("plan") or {}).get("hook") or {}).get("text") or f"Clip #{r['clip_id']}"
        mins = submit_minutes(camp)
        left = int((r["posted_at"] + mins * 60 - time.time()) / 60) if mins and r["posted_at"] else None
        if left is not None and left < 1:       # too late to do anything about it
            return
        where = {"youtube": "YouTube"}.get(r["platform"], postcopy.PLATFORMS[r["platform"]])
        body = f"{r['campaign']}: {hook}\n" + (problem or "Copy its link and hand it in") + (f". {left} min left" if left else "")
        self.notifier(f"Hand in a link: {where}" if problem else f"Live on {where}: hand in the link", body)

    # ---- rows -------------------------------------------------------------------
    def rows(self, where: str = "1", args: tuple = ()) -> list[dict]:
        with self.store.lock:
            return [dict(r) for r in self.store.db.execute(f"SELECT * FROM posts WHERE {where}", args)]

    def row(self, pid: int) -> dict | None:
        return next(iter(self.rows("id=?", (pid,))), None)

    def update(self, pid: int, **f) -> None:
        f["updated"] = time.time()
        with self.store.lock:
            self.store.db.execute(f"UPDATE posts SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), pid))
            self.store.db.commit()

    # ---- accounts ----------------------------------------------------------------
    def accounts(self) -> list[dict]:
        return self.store.settings().get("posting_accounts") or []

    def refresh_accounts(self) -> dict:
        """Ask both services which accounts are connected. Kept in the database: Buffer's free plan
        allows few requests. A service that can't be reached keeps its last known accounts."""
        s = self.store.settings()
        old, out, errors = s.get("posting_accounts") or [], [], []
        for name, svc in services(s).items():
            try:
                out += svc.accounts()
            except (Busy, PostError) as e:
                errors.append(f"{svc.label}: {e}")
                out += [a for a in old if a["service"] == name]
        ids = [a["id"].split(":", 1)[1] for a in out]            # one login under two keys: its accounts count once
        out = [a for i, a in enumerate(out) if ids[i] not in ids[:i]]
        self.store.save_settings({"posting_accounts": out, "posting_accounts_at": time.time()})
        return {"accounts": out, "errors": errors}

    # ---- the plan -----------------------------------------------------------------
    def plan(self) -> None:
        """A waiting row for every approved clip and platform with an account; rows whose clip or
        account changed follow along (as long as they haven't been handed over)."""
        camps = {c["name"]: c for c in self.store.campaigns()}
        have = {(r["clip_id"], r["platform"]): r for r in self.rows()}
        approved = self.store.clips("approved", limit=5000)
        now = time.time()
        with self.store.lock:
            for clip in approved:
                camp = camps.get(clip["campaign"])
                if not camp:
                    continue
                wanted = platforms_of(camp)
                for p in PLATFORMS:
                    acc, r = (camp.get("accounts") or {}).get(p) if p in wanted else None, have.get((clip["id"], p))
                    if acc and not r:
                        self.store.db.execute("INSERT OR IGNORE INTO posts (clip_id, campaign, platform, account, status, created, updated) "
                                              "VALUES (?,?,?,?,'waiting',?,?)", (clip["id"], camp["name"], p, acc, clip["updated"], now))
                    elif r and r["status"] == "waiting" and acc and r["account"] != acc:
                        self.store.db.execute("UPDATE posts SET account=? WHERE id=?", (acc, r["id"]))
                    elif r and r["status"] in ("waiting", "failed") and not acc:
                        self.store.db.execute("DELETE FROM posts WHERE id=?", (r["id"],))
            ids = {c["id"] for c in approved}
            for r in have.values():
                if r["status"] in ("waiting", "failed") and r["clip_id"] not in ids:
                    self.store.db.execute("DELETE FROM posts WHERE id=?", (r["id"],))
            self.store.db.commit()

    def off_tiktok(self, r: dict, camp: dict) -> str:
        """The word that keeps this clip off TikTok, or ""."""
        if r["platform"] != "tiktok" or not camp.get("tiktok_mild"):
            return ""
        clip = self.store.clip(r["clip_id"]) or {}
        plan = clip.get("plan") or {}
        post = plan.get("post") or {}
        m = RISKY.search(" ".join([(plan.get("hook") or {}).get("text") or "", post.get("title") or "", post.get("caption") or ""]
                                  + [w[2] for w in clip.get("words") or []]))
        return m[0] if m else ""

    def locked(self) -> set[str]:
        """Campaign pages that take no links right now. A posted link is waiting there and is tried every hour;
        until it's in, no more clips go out for that page: they'd earn nothing."""
        camps = {c["name"]: c for c in self.store.campaigns()}
        return {(submit.page_of(camps.get(r["campaign"]) or {}, r["platform"]) or ("", ""))[1]
                for r in self.rows("status='posted' AND submitted_at IS NULL AND submit_state IS NULL AND submit_note LIKE ?", (f"%{submit.NO_LINKS}%",))} - {""}

    def held(self, r: dict, camp: dict, locked: set[str]) -> bool:
        return bool(locked) and (submit.page_of(camp, r["platform"]) or ("", ""))[1] in locked

    def score(self, cid: int) -> int:
        """1-10: what the director gave the finished edit, or the plan if it wasn't checked."""
        plan = (self.store.clip(cid) or {}).get("plan") or {}
        return int((plan.get("check") or {}).get("score") or plan.get("quality") or 5)

    def next_up(self, now: float, svcs: dict) -> tuple[dict, float] | None:
        """The next clip to hand over and the time it goes out, or None if nothing fits in the next 12 h."""
        s = self.store.settings()
        every = max(5, float(s.get("post_every_minutes") or 30)) * 60
        cap = int(s.get("post_per_account_day") or 15)
        camps = {c["name"]: c for c in self.store.campaigns()}
        accounts = {a["id"]: a for a in self.accounts()}
        resting = s.get("account_pause") or {}
        given = self.rows("status IN ('sending','sent','posted') AND due IS NOT NULL")
        rows, locked = [], self.locked()
        for r in self.rows("status='waiting' AND (retry_at IS NULL OR retry_at<=?) ORDER BY created, clip_id, id", (now,)):
            c, a = camps.get(r["campaign"]), accounts.get(r["account"])
            if (c and c["active"] and not self.held(r, c, locked) and not self.off_tiktok(r, c) and a and not a["problem"] and a["platform"] == r["platform"] and a["service"] in svcs
                    and self.pause.get(a["service"], (0, ""))[0] <= now and resting.get(a["id"], 0) <= now):
                rows.append(r)
        if not rows:
            return None
        used, waiting = {}, {}

        def most(r: dict) -> int:           # the service may allow fewer a day than the user's setting
            return min(cap, getattr(svcs[accounts[r["account"]]["service"]], "per_day", {}).get(r["platform"], cap))
        for g in given:
            used.setdefault(g["account"], []).append(max(g["due"], g["posted_at"] or 0))
            if g["status"] != "posted":
                waiting[g["account"]] = waiting.get(g["account"], 0) + 1
        best = {r["clip_id"]: self.score(r["clip_id"]) for r in rows}
        ahead = SOON if any(submit_minutes(camps[r["campaign"]]) for r in rows) else AHEAD
        slot = now + LEAD
        while slot <= now + ahead:
            near = [g["due"] for g in given if abs(slot - g["due"]) < every - 1]
            if near:
                slot = max(near) + every
                continue
            fits = [r for r in rows if hours_ok(camps[r["campaign"]], slot)
                    and waiting.get(r["account"], 0) < svcs[accounts[r["account"]]["service"]].max_waiting
                    and sum(1 for d in used.get(r["account"], []) if abs(slot - d) < DAY) < most(r)]
            if fits:            # the account that has waited longest goes next; a campaign that ends soon first, then its best clip: an account's first posts of the day get the views
                return min(fits, key=lambda r: (max(used.get(r["account"], [0])), not camps[r["campaign"]].get("post_first"),
                                                -best[r["clip_id"]], r["created"], r["clip_id"], r["id"])), slot
            slot += 300
        return None

    # ---- handing over ----------------------------------------------------------------
    def text_for(self, clip: dict, camp: dict, platform: str) -> tuple[str, str]:
        if camp.get("needs_music") and not (clip["plan"] or {}).get("music"):
            raise PostError("this clip has no background music, which the campaign requires. Upload a track under the campaign's Files, then re-edit the clip")
        title, text = postcopy.for_platform(clip["plan"], camp, platform)
        everything = f"{title}\n{text}".lower()
        missing = [t for t in camp.get("required_text") or [] if t.lower() not in everything]
        if missing:
            raise PostError(f"the caption is missing {', '.join(missing)}, which the campaign requires. Add it under Post text")
        return title, text

    def hand_over(self, r: dict, due: float, svc) -> None:
        clip, camp = self.store.clip(r["clip_id"]), self.store.campaign(r["campaign"])
        account = next(a for a in self.accounts() if a["id"] == r["account"])
        self.status = f"sending clip #{r['clip_id']} to {account['name']} ({postcopy.PLATFORMS[r['platform']]})"
        try:
            title, text = self.text_for(clip, camp, r["platform"])
            path = Path(clip["out_path"] or "")
            if not path.is_file():
                raise PostError("the finished video is missing")
            media = svc.upload(account, path)
        except Busy as e:
            return self._again(r, svc, e)
        except PostError as e:
            return self.update(r["id"], status="failed", error=str(e))
        except OSError as e:
            return self._again(r, svc, Busy(f"couldn't read the video ({e})", 120))
        with self.lock:                        # the clip may have been taken back or changed during the upload
            fresh = self.row(r["id"])
            clip = self.store.clip(r["clip_id"])
            if not fresh or fresh["status"] != "waiting" or fresh["account"] != r["account"] or not clip or clip["status"] != "approved":
                return
            try:
                title, text = self.text_for(clip, camp, r["platform"])
            except PostError as e:
                return self.update(r["id"], status="failed", error=str(e))
            due = max(due, time.time() + 120)       # a slow upload: the slot may be over
            opts = {"paid_label": camp.get("paid_label", True), "gaming": bool(camp.get("games"))}
            req = svc.request(account, media, text, title, due, opts)
            key = f"loosecut-{r['id']}-{int(time.time())}"
            self.update(r["id"], status="sending", due=due, request=json.dumps(req), key=key, error=None)
            self._create({**r, "due": due, "request": json.dumps(req), "key": key}, svc)

    def _create(self, r: dict, svc, recovering: bool = False) -> None:
        req = json.loads(r["request"])
        try:
            if recovering:
                account = next((a for a in self.accounts() if a["id"] == r["account"]), None)
                if account is None:
                    return
                sid = svc.recover(account, req, r["key"])
                if sid is None:                     # it never arrived: back in line
                    return self.update(r["id"], status="waiting", due=None, request=None)
            else:
                sid = svc.create(req, r["key"])
        except Busy as e:
            self._paused(svc, e)
            if e.unsure or recovering:              # stays "sending": looked up before anything is sent again
                return self.update(r["id"], error=str(e), retry_at=time.time() + e.after)
            return self.update(r["id"], status="waiting", due=None, error=str(e), retry_at=time.time() + e.after)
        except PostError as e:
            if DAILY.search(str(e)) or BLOCKED.search(str(e)):
                return self._daily_limit(r, str(e), time.time())
            return self.update(r["id"], status="failed", error=str(e))
        self.update(r["id"], status="sent", service_id=sid, checks=0, error=None,      # tries stay: a hiccup is retried twice, not forever
                   
                    retry_at=r["due"] + (HAND_CHECK if by_hand(self.store.campaign(r["campaign"]) or {}) else CHECKS[0]))

    def _paused(self, svc, e: Busy) -> None:
        self.pause[svc.name] = (time.time() + e.after, str(e))

    def _again(self, r: dict, svc, e: Busy) -> None:
        self._paused(svc, e)
        tries = r["tries"] + (0 if e.offline else 1)       # no internet isn't the clip's fault: keep trying
        self.update(r["id"], tries=tries, error=str(e), retry_at=time.time() + e.after, status="failed" if tries >= MAX_TRIES else "waiting")

    def _daily_limit(self, r: dict, why: str, now: float) -> None:
        """The account is full for today: the clip goes back in line and the account rests, so its
        clips don't use up everybody's slots only to be refused."""
        live = [p["posted_at"] for p in self.rows("account=? AND status='posted' AND posted_at>?", (r["account"], now - 86400))]
        until = max(min(live) + DAY, now + 1800) if live else now + 3 * 3600       # the oldest one makes room first
        if BLOCKED.search(why):
            until = now + DAY               # TikTok itself asks for a whole day
        self.store.save_settings({"account_pause": {**(self.store.settings().get("account_pause") or {}), r["account"]: until}})
        self.update(r["id"], status="waiting", due=None, service_id=None, request=None, tries=0, checks=0, retry_at=None, error=why)
        log.info("%s is at its daily limit until %s", r["account"], time.strftime("%d %H:%M", time.localtime(until)))

    # ---- is it live? ------------------------------------------------------------------
    def check(self, now: float, svcs: dict) -> None:
        accounts = {a["id"]: a for a in self.accounts()}
        hand = {c["name"] for c in self.store.campaigns() if by_hand(c)}
        limited = hand | {c["name"] for c in self.store.campaigns() if submit_minutes(c)}
        for name, svc in svcs.items():
            if self.pause.get(name, (0, ""))[0] > now:
                continue
            mine = f"account LIKE '{name}:%' AND "
            for r in self.rows(mine + "status='sending' AND (retry_at IS NULL OR retry_at<=?)", (now,)):
                with self.lock:
                    r = self.row(r["id"])
                    if not r or r["status"] != "sending":
                        continue
                    if name.startswith("zernio") and now - r["updated"] > 86000:       # its safe-to-repeat key is over
                        self.update(r["id"], status="failed", error="Zernio never answered. Look on zernio.com whether it was posted before trying again")
                    else:
                        self._create(r, svc, recovering=True)
            due = self.rows(mine + "retry_at<=? AND (status='sent' OR (status='posted' AND url IS NULL AND posted_at>?))", (now, now - 86400))
            due = [r for r in due if r["service_id"]]
            if not due:
                continue
            self.status = "checking which clips are live"
            try:
                got = svc.status(due, accounts)
            except Busy as e:
                self._paused(svc, e)
                continue
            except PostError as e:
                self._paused(svc, Busy(str(e), 1800))
                continue
            for r in due:
                g = got.get(r["service_id"])
                wait = CHECKS[min(r["checks"] + 1, len(CHECKS) - 1)]
                if r["campaign"] in limited and now - r["due"] < 1800:
                    wait = min(wait, 240)       # the link is needed while it still counts
                if g is None or g["state"] == "waiting":
                    self.update(r["id"], checks=r["checks"] + 1, retry_at=now + wait, error=(g or {}).get("error"))
                elif g["state"] == "posted":
                    self.update(r["id"], status="posted", url=g.get("url") or None, error=None, checks=r["checks"] + 1,
                                posted_at=r["posted_at"] or g.get("at") or now, retry_at=now + wait)
                    if g.get("url") and not r["url"] and not r["submitted_at"] and r["campaign"] in hand:
                        self.tell(self.row(r["id"]))
                elif r["status"] == "sent" and g["state"] == "failed" and (DAILY.search(g.get("error") or "") or BLOCKED.search(g.get("error") or "")):
                    self._daily_limit(r, g["error"], now)
                elif r["status"] == "sent" and g["state"] == "failed" and HICCUP.search(g.get("error") or ""):
                    # NOT "it never went out": TikTok had taken #177 down for a violation, and posting it again cost a second strike
                    self.update(r["id"], status="failed", error="It may have been posted and taken down. Look in the app for a violation first, "
                                "and don't try again if there is one. " + g["error"])
                elif r["status"] == "sent":
                    self.update(r["id"], status="failed", error=g.get("error") or (
                        f"It's no longer on {svc.label} (deleted there?)" if g["state"] == "gone" else "The platform refused it"))
        self._finish()

    def _finish(self) -> None:
        """A clip that's live everywhere its campaign wants it moves to Posted."""
        for clip in self.store.clips("approved", limit=5000):
            camp = self.store.campaign(clip["campaign"])
            want = [p for p in (platforms_of(camp) if camp else []) if not self.off_tiktok({"platform": p, "clip_id": clip["id"]}, camp)]
            live = {r["platform"] for r in self.rows("clip_id=? AND status='posted'", (clip["id"],))}
            if want and live >= set(want):
                try:
                    self.worker.posted(clip["id"])
                except OSError as e:
                    log.warning("clip %s: %s", clip["id"], e)

    # ---- one round ----------------------------------------------------------------------
    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        s = self.store.settings()
        svcs = services(s)
        self.plan()
        if not svcs:
            return
        self.check(now, svcs)
        if not s.get("posting_on"):
            return
        if now - (s.get("posting_accounts_at") or 0) > 86400:
            self.refresh_accounts()
        for _ in range(60):
            if self._stop.is_set() or not self.store.settings().get("posting_on"):
                return
            now = max(now, time.time())
            nxt = self.next_up(now, svcs)
            if not nxt:
                return
            r, due = nxt
            self.hand_over(r, due, svcs[r["account"].split(":")[0]])

    # ---- what the user does ----------------------------------------------------------------
    def take_back(self, cid: int) -> None:
        """The clip was changed, turned down or marked posted by hand: cancel what hasn't gone out.
        Raises PostError if the service still has it and can't be told, so the user knows."""
        with self.lock:
            svcs = services(self.store.settings())
            for r in self.rows("clip_id=? AND status IN ('waiting','sending','sent','failed')", (cid,)):
                if r["status"] == "sending":
                    raise PostError("This clip is being handed over right now. Try again in a few minutes.")
                if r["status"] == "sent":
                    svc = svcs.get(r["account"].split(":")[0])
                    if r["due"] <= time.time() + 60:
                        raise PostError("This clip is going out right now. Wait a few minutes, then look at Posting.")
                    if not svc:
                        raise PostError("It's scheduled, but that service's key was removed. Cancel it on their website.")
                    try:
                        svc.delete(r["service_id"])
                    except (Busy, PostError) as e:
                        raise PostError(f"Couldn't cancel the scheduled post on {svc.label}: {e}")
                with self.store.lock:
                    self.store.db.execute("DELETE FROM posts WHERE id=?", (r["id"],))
                    self.store.db.commit()

    def cancel_all(self) -> dict:
        """Take every scheduled post back from the services (posting is turned off first)."""
        self.store.save_settings({"posting_on": False})
        errors, done = [], 0
        for cid in sorted({r["clip_id"] for r in self.rows("status IN ('sent','sending')")}):
            try:
                self.take_back(cid)
                done += 1
            except PostError as e:
                errors.append(f"#{cid}: {e}")
        self.plan()
        return {"cancelled": done, "errors": errors}

    def retry(self, pid: int) -> None:
        with self.lock:
            r = self.row(pid)
            if not r or r["status"] != "failed":
                raise PostError("only failed posts can be tried again")
            if bad := self.off_tiktok(r, self.store.campaign(r["campaign"]) or {}):
                raise PostError(f'This clip stays off TikTok: it says "{bad}"')
            self.update(pid, status="waiting", due=None, service_id=None, request=None, tries=0, checks=0, retry_at=None, error=None)
            self.pause.pop(r["account"].split(":")[0], None)
        self.wake()

    def overview(self) -> dict:
        """Everything the Posting page shows."""
        s = self.store.settings()
        self.plan()
        camps = {c["name"]: c for c in self.store.campaigns()}
        accounts = {a["id"]: a for a in self.accounts()}
        now, out, locked = time.time(), [], self.locked()
        for r in self.rows("status!='posted' OR posted_at>? ORDER BY COALESCE(due, 9e12), created, id", (now - 14 * 86400,)):
            clip, camp = self.store.clip(r["clip_id"]) or {}, camps.get(r["campaign"]) or {}
            mins = submit_minutes(camp)
            out.append({k: r[k] for k in ("id", "clip_id", "campaign", "platform", "status", "due", "url", "error", "posted_at", "submitted_at", "submit_state", "submit_note")}
                       | {"account": (accounts.get(r["account"]) or {}).get("name") or "account not connected",
                          "hook": ((clip.get("plan") or {}).get("hook") or {}).get("text") or "",
                          "submit_url": (submit.page_of(camp, r["platform"]) or [camp.get("url") or ""])[0], "auto_submit": bool(camp.get("auto_submit") and submit.page_of(camp)), "submit_by": r["posted_at"] + mins * 60 if mins and r["posted_at"] else None,
                          "missed": self.missed(r, camp, now)}
                       | ({"error": f"held: {submit.site_of(camp)} {submit.NO_LINKS}"} if r["status"] == "waiting" and self.held(r, camp, locked) else {})
                       | ({"error": f'kept off TikTok: it says "{bad}"'} if r["status"] == "waiting" and (bad := self.off_tiktok(r, camp)) else {}))
        setup = []
        for c in camps.values():
            if c["active"]:
                want = platforms_of(c)
                setup.append({"name": c["name"], "slug": c["slug"], "platforms": want, "submit_page": bool(submit.page_of(c)), "auto_submit": bool(c.get("auto_submit")),
                              "missing": [p for p in want if not (c.get("accounts") or {}).get(p)],
                              "accounts": {p: (accounts.get(a) or {}).get("name") or "not connected" for p, a in (c.get("accounts") or {}).items() if p in want}})
        return {"on": bool(s.get("posting_on")), "every": s.get("post_every_minutes"), "per_day": s.get("post_per_account_day"),
                "keys": {n: bool(s.get(f"{n}_api_key")) for n in NAMES}, "accounts": list(accounts.values()),
                "accounts_at": s.get("posting_accounts_at"), "posts": out, "campaigns": setup, "status": self.status,
                "submit_test": self.submitter.test, "addon_dir": str(Path(submit.__file__).parent / "chrome_extension"), "addon_version": submit.addon_version(),
                "resting": [{"name": accounts[k]["name"], "platform": accounts[k]["platform"], "until": t}
                            for k, t in (s.get("account_pause") or {}).items() if t > now and k in accounts],
                "paused": [{"service": k, "until": t, "why": w} for k, (t, w) in self.pause.items() if t > now]}

    def missed(self, r: dict, camp: dict, now: float) -> bool:
        """Live, but its link wasn't handed in while it counted: nothing left to do. "unsure" isn't
        missed: Submit was pressed, so it needs a look."""
        mins = submit_minutes(camp)
        return bool(r["status"] == "posted" and not r["submitted_at"] and r["submit_state"] != "unsure"
                    and mins and r["posted_at"] and now > r["posted_at"] + mins * 60)

    def to_submit(self) -> int:
        camps, now = {c["name"]: c for c in self.store.campaigns()}, time.time()
        return sum(1 for r in self.rows("status='posted' AND submitted_at IS NULL") if not self.missed(r, camps.get(r["campaign"]) or {}, now))

    def numbers(self) -> dict:
        """What the overview counts: posts (one clip on three platforms is three), and the approved
        clips that are out on some platforms but not all."""
        week, out = time.time() - 7 * 86400, {"live": 0, "week": 0, "line": 0, "partly": 0, "campaigns": {}}
        approved = {c["id"] for c in self.store.clips("approved", limit=5000)}
        partly = set()
        for r in self.rows():
            c = out["campaigns"].setdefault(r["campaign"], {"live": 0, "line": 0, "partly": 0})
            if r["status"] == "posted":
                out["live"] += 1
                c["live"] += 1
                out["week"] += (r["posted_at"] or 0) >= week
                if r["clip_id"] in approved and r["clip_id"] not in partly:
                    partly.add(r["clip_id"])
                    c["partly"] += 1
            elif r["status"] != "failed":
                out["line"] += 1
                c["line"] += 1
        # clips marked posted by hand have no post of their own here: they count once
        hand = [c for c in self.store.clips("posted", limit=5000) if not self.rows("clip_id=? AND status='posted'", (c["id"],))]
        for h in hand:
            out["campaigns"].setdefault(h["campaign"], {"live": 0, "line": 0, "partly": 0})["live"] += 1
        return {**out, "partly": len(partly), "live": out["live"] + len(hand), "week": out["week"] + sum(1 for h in hand if h["updated"] >= week), "by_hand": len(hand)}

    def problems(self) -> list[tuple[str, str, str]]:
        out, accounts = [], {a["id"]: a for a in self.accounts()}
        users: dict[str, list[str]] = {}
        for c in self.store.campaigns():
            for p in platforms_of(c) if c["active"] else []:
                acc = (c.get("accounts") or {}).get(p)
                if acc:
                    users.setdefault(acc, []).append(c["name"])
        for acc, names in users.items():
            a = accounts.get(acc)
            if a is None or a["problem"]:
                out.append(("warn", f"{a['name'] if a else 'A posting account'} can't be posted to",
                            f"Used by {', '.join(names)}. {a['problem'] if a else 'It is no longer connected on Buffer or Zernio'}. Then press Refresh accounts."))
        camps, now = {c["name"]: c for c in self.store.campaigns()}, time.time()        # missed ones are only news for a day
        late = [r for r in self.rows("status='posted' AND submitted_at IS NULL AND submit_state IS NOT NULL")
                if now - (r["posted_at"] or now) < 86400 or not self.missed(r, camps.get(r["campaign"]) or {}, now)]
        if late:
            out.append(("warn", f"{len(late)} link{'s' if len(late) > 1 else ''} not handed in by the add-on", (late[0]["submit_note"] or "")[:200]))
        failed = self.rows("status='failed'")
        if failed:
            out.append(("warn", f"{len(failed)} post{'s' if len(failed) > 1 else ''} didn't go out", (failed[0]["error"] or "")[:200]))
        return out
