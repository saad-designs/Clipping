"""The two services that put clips on TikTok, Instagram and YouTube: Buffer and Zernio.

A home-made app can only post privately on TikTok and YouTube until it passes an audit, so
Loose Cut posts through services that already passed it. Both have a free plan without a card:
Buffer 3 accounts (10 posts waiting per account), Zernio 2 accounts. You sign in to your social
accounts on their website; Loose Cut only holds their API key.

Both services give the same methods: accounts, upload, create, recover, status, delete.
"""
from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PLATFORMS = ("instagram", "youtube", "tiktok")
UA = "LooseCut/1.0"


class PostError(Exception):
    """The service refused: trying again won't help until something changes."""


class Busy(Exception):
    """Temporary (no internet, rate limit, server trouble). `after`: seconds to wait.
    `unsure`: the request may have gone through, so it must not simply be sent again."""

    def __init__(self, msg: str, after: float = 300, unsure: bool = False, offline: bool = False):
        super().__init__(msg)
        self.after, self.unsure, self.offline = after, unsure, offline


def iso(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def from_iso(text: str | None) -> float | None:
    try:
        return datetime.fromisoformat((text or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def http(method: str, url: str, headers: dict, body=None, timeout: float = 60) -> dict:
    """JSON in, JSON out. `body`: dict, or an open file (sent as it is)."""
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    headers = {"User-Agent": UA, **({"Content-Type": "application/json"} if isinstance(body, dict) else {}), **headers}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method, headers=headers), timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            wait = float(e.headers.get("Retry-After") or 0)
        except ValueError:
            wait = 0
        msg = _message(raw) or f"HTTP {e.code}"
        if e.code == 429:
            raise Busy(f"too many requests: {msg}", wait or 900)
        if e.code >= 500:
            raise Busy(f"server trouble: {msg}", wait or 300, unsure=True)
        if e.code == 409 and wait:                   # Zernio: the same request is still being handled
            raise Busy(msg, wait, unsure=True)
        if e.code == 401:
            raise PostError(f"the API key or the account's sign-in isn't accepted ({msg})")
        raise PostError(msg)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Busy(f"no connection ({getattr(e, 'reason', None) or e})", 180, unsure=True, offline=True)
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def _message(raw: bytes) -> str:
    try:
        d = json.loads(raw)
    except ValueError:
        return ""
    e = d.get("error") or (d.get("errors") or [None])[0] or d.get("message") or ""
    return str(e.get("message") if isinstance(e, dict) else e)[:300]


class Buffer:
    name, label = "buffer", "Buffer"
    max_waiting = 10                # free plan: posts waiting per account
    per_day = {"youtube": 2}         # free plan: posts per channel in 24 h (their help page, Dec 2026)
    API, UP = "https://api.buffer.com", "https://uploads.buffer.com/uploads"

    def __init__(self, key: str, second: bool = False):
        self.h = {"Authorization": f"Bearer {key}"}
        if second:
            self.name, self.label = "buffer2", "Buffer (second login)"

    def _gql(self, query: str, variables: dict | None = None) -> dict:
        r = http("POST", self.API, self.h, {"query": query, "variables": variables or {}})
        if r.get("errors"):
            e = r["errors"][0]
            code = (e.get("extensions") or {}).get("code")
            if code == "RATE_LIMIT_EXCEEDED":
                raise Busy("too many requests", 900)
            if code == "UNEXPECTED":
                raise Busy(e.get("message") or "server trouble", 300, unsure=True)
            raise PostError(e.get("message") or "Buffer refused the request")
        return r.get("data") or {}

    def accounts(self) -> list[dict]:
        out = []
        for org in self._gql("query { account { organizations { id } } }")["account"]["organizations"]:
            q = ("query($o: OrganizationId!) { channels(input: {organizationId: $o}) "
                 "{ id name displayName service type isDisconnected isLocked isQueuePaused } }")
            for c in self._gql(q, {"o": org["id"]})["channels"]:
                if c["service"] not in PLATFORMS:
                    continue
                problem = ("Sign in again on Buffer" if c["isDisconnected"] else "Locked by Buffer's plan" if c["isLocked"]
                           else "Its queue is paused on Buffer" if c["isQueuePaused"]
                           else "Switch it to a Creator or Business account in Instagram: personal accounts can't be posted to"
                           if c["service"] == "instagram" and c["type"] == "profile" else "")
                out.append({"id": f"{self.name}:{c['id']}", "platform": c["service"], "name": c["name"] or c.get("displayName") or "",
                            "service": self.name, "org": org["id"], "problem": problem})
        return out

    def upload(self, account: dict, path: Path) -> str:
        size = path.stat().st_size
        if size > 100 * 1024 * 1024:
            raise PostError("the video is over 100 MB, the most Buffer takes in one go")
        b64 = lambda s: base64.b64encode(s.encode()).decode()
        with open(path, "rb") as f:
            r = http("POST", self.UP, {**self.h, "Tus-Resumable": "1.0.0", "Content-Type": "application/offset+octet-stream",
                                       "Upload-Length": str(size), "Content-Length": str(size),
                                       "Upload-Metadata": f"filename {b64('clip.mp4')},organizationId {b64(account['org'])}"}, f, 900)
        if not r.get("id"):
            raise Busy("the upload didn't finish")
        return r["id"]

    def request(self, account: dict, media: str, text: str, title: str, due: float, opts: dict) -> dict:
        meta = {"instagram": {"type": "reel", "shouldShareToFeed": True},
                "youtube": {"title": title, "type": "short", "privacy": "public", "madeForKids": False,
                            "categoryId": "20" if opts.get("gaming") else "24"},
                "tiktok": {"isBrandedContent": bool(opts.get("paid_label"))}}[account["platform"]]
        return {"channelId": account["id"].split(":", 1)[1], "text": text, "schedulingType": "automatic", "mode": "customScheduled",
                "dueAt": iso(due), "assets": [{"video": {"id": media}}], "metadata": {account["platform"]: meta}}

    def create(self, request: dict, key: str) -> str:
        q = ("mutation($input: CreatePostInput!) { createPost(input: $input) { ... on PostActionSuccess { post { id } } "
             "... on MutationError { message } } }")
        r = self._gql(q, {"input": request}).get("createPost") or {}
        if not r.get("post"):
            raise PostError(r.get("message") or "Buffer refused the post")
        return r["post"]["id"]

    def recover(self, account: dict, request: dict, key: str) -> str | None:
        """After an unclear answer: the post's id if Buffer has it, None if it never arrived."""
        due = from_iso(request["dueAt"])
        for p in self._posts(account["org"], [request["channelId"]], due - 120, due + 120):
            if p["text"].strip() == request["text"].strip() and abs((from_iso(p["dueAt"]) or 0) - due) < 90:
                return p["id"]
        return None

    def _posts(self, org: str, channels: list[str], start: float, end: float) -> list[dict]:
        q = ("query($i: PostsInput!, $after: String) { posts(first: 50, after: $after, input: $i) { edges { node "
             "{ id text dueAt status externalLink sentAt error { message } } } pageInfo { hasNextPage endCursor } } }")
        i = {"organizationId": org, "filter": {"channelIds": channels, "startDate": iso(start), "endDate": iso(end)}}
        out, after = [], None
        for _ in range(6):
            r = self._gql(q, {"i": i, "after": after})["posts"]
            out += [e["node"] for e in r["edges"]]
            after = r["pageInfo"]["endCursor"]
            if not r["pageInfo"]["hasNextPage"]:
                break
        return out

    def status(self, rows: list[dict], accounts: dict) -> dict:
        """{service id: {"state": waiting | posted | failed | gone, "url", "error", "at"}}: one request per
        organization for all rows, because the free plan allows few requests."""
        out, orgs = {}, {}
        for r in rows:
            a = accounts.get(r["account"])
            if a:
                orgs.setdefault(a["org"], []).append(r)
        for org, rs in orgs.items():
            found = {p["id"]: p for p in self._posts(org, sorted({r["account"].split(":", 1)[1] for r in rs}),
                                                     min(r["due"] for r in rs) - 300, max(r["due"] for r in rs) + 300)}
            for r in rs:
                p = found.get(r["service_id"])
                out[r["service_id"]] = {"state": "gone"} if not p else {
                    "state": {"sent": "posted", "error": "failed"}.get(p["status"], "waiting"), "url": p.get("externalLink"),
                    "error": (p.get("error") or {}).get("message"), "at": from_iso(p.get("sentAt"))}
        return out

    def delete(self, service_id: str) -> None:
        q = "mutation($i: DeletePostInput!) { deletePost(input: $i) { __typename ... on MutationError { message } } }"
        r = self._gql(q, {"i": {"id": service_id}}).get("deletePost") or {}
        if r.get("message"):
            raise PostError(r["message"])


class Zernio:
    name, label = "zernio", "Zernio"
    max_waiting = 1000
    API = "https://api.zernio.com/v2"
    POLL = 2

    def __init__(self, key: str, second: bool = False):
        self.h = {"Authorization": f"Bearer {key}"}
        if second:
            self.name, self.label = "zernio2", "Zernio (second login)"

    def accounts(self) -> list[dict]:
        out, cursor = [], ""
        while True:
            r = http("GET", f"{self.API}/accounts?limit=100" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else ""), self.h)
            for a in r.get("data") or []:
                if a["platform"] in PLATFORMS:
                    problem = ("Sign in again on Zernio" if a.get("needsReconnection") or a["status"] == "disconnected"
                               else "Parked on Zernio" if a["status"] == "parked"
                               else "The platform has restricted this account" if a.get("platformStatus") == "restricted" else "")
                    out.append({"id": f"{self.name}:{a['id']}", "platform": a["platform"], "name": a.get("username") or a.get("displayName") or "",
                                "service": self.name, "problem": problem})
            cursor = (r.get("pagination") or {}).get("nextCursor") or ""
            if not cursor:
                return out

    def upload(self, account: dict, path: Path) -> str:
        size = path.stat().st_size
        up = http("POST", f"{self.API}/media/uploads", {**self.h, "Idempotency-Key": f"up-{account['id']}-{path.stem}-{int(time.time())}"},
                  {"filename": "clip.mp4", "contentType": "video/mp4", "size": size})
        with open(path, "rb") as f:                   # the address is pre-signed: the key isn't sent there
            http("PUT", up["uploadUrl"], {"Content-Type": "video/mp4", "Content-Length": str(size)}, f, 900)
        return http("POST", f"{self.API}/media/uploads/{up['id']}/complete", self.h, {}).get("url") or up["url"]

    def request(self, account: dict, media: str, text: str, title: str, due: float, opts: dict) -> dict:
        # TikTok wants the two confirmations on every post: you give them by approving the clip after
        # watching it, and by turning automatic posting on (the dialog says so)
        options = {"instagram": {"shareToFeed": True},
                   "youtube": {"title": title[:100], "visibility": "public", "madeForKids": False,
                               "categoryId": "20" if opts.get("gaming") else "24"},
                   "tiktok": {"privacyLevel": "PUBLIC_TO_EVERYONE", "allowComment": True, "allowDuet": True, "allowStitch": True,
                              "contentPreviewConfirmed": True, "expressConsentGiven": True,
                              "commercialContentType": "brand_content" if opts.get("paid_label") else "none"}}[account["platform"]]
        return {"content": text, "mediaItems": [{"type": "video", "url": media}], "scheduledFor": iso(due),
                "platforms": [{"platform": account["platform"], "accountId": account["id"].split(":", 1)[1], "platformOptions": options}]}

    def create(self, request: dict, key: str) -> str:
        r = http("POST", f"{self.API}/posts", {**self.h, "Idempotency-Key": key}, request)
        if not r.get("id"):
            raise Busy("no answer about the post", unsure=True)
        return r["id"]

    def recover(self, account: dict, request: dict, key: str) -> str | None:
        """The same request with the same key gives back the first post, or makes it now: never two (for 24 h)."""
        return self.create(request, key)

    def status(self, rows: list[dict], accounts: dict) -> dict:
        out = {}
        for r in rows:
            try:
                p = http("GET", f"{self.API}/posts/{r['service_id']}", self.h)
            except PostError as e:
                if "not found" in str(e).lower():
                    out[r["service_id"]] = {"state": "gone"}
                    continue
                raise
            leg = (p.get("platforms") or [{}])[0]
            err = leg.get("error")
            out[r["service_id"]] = {
                "state": {"published": "posted", "failed": "failed", "cancelled": "gone"}.get(leg.get("status"), "waiting"),
                "url": leg.get("platformPostUrl"), "error": err.get("message") if isinstance(err, dict) else err,
                # YouTube videos are uploaded up to 15 minutes early (private until their time) and already
                # count as published then: they're live from their time on
                "at": max(from_iso(leg.get("publishedAt")) or 0, r["due"] if r.get("platform") == "youtube" else 0) or None}
            if (leg.get("hold") or {}).get("reason"):
                out[r["service_id"]]["error"] = "Zernio is holding it: sign the account in again there"
        return out

    def delete(self, service_id: str) -> None:
        """Cancel a scheduled post. A YouTube video that was already uploaded (still private) is removed there."""
        leg = (http("GET", f"{self.API}/posts/{service_id}", self.h).get("platforms") or [{}])[0]
        if leg.get("status") in ("processing", "uploading"):
            raise Busy("it's being uploaded right now, try again in a few minutes")
        if leg.get("status") != "published":
            http("DELETE", f"{self.API}/posts/{service_id}", self.h)
            return
        if leg.get("platform") != "youtube":
            raise PostError("it's already live")
        job = http("POST", f"{self.API}/posts/{service_id}/platform-deletions",
                   {**self.h, "Idempotency-Key": f"del-{service_id}-{int(time.time())}"}, {"platform": "youtube"})
        for _ in range(20):                      # done in the background there
            if job.get("status") == "succeeded":
                return
            if job.get("status") == "failed":
                raise PostError(_message(json.dumps(job).encode()) or "YouTube didn't delete the video")
            time.sleep(self.POLL)
            job = http("GET", f"{self.API}/jobs/{job['id']}", self.h)
        raise Busy("the video is still being removed from YouTube, try again in a minute")


NAMES = ("buffer", "zernio", "buffer2", "zernio2")


def services(settings: dict) -> dict:
    """Every login with a key. Each service can have a second one (`buffer2`, `zernio2`), used at the same time."""
    out = {}
    for name in NAMES:
        key, first = settings.get(f"{name}_api_key"), settings.get(f"{name.rstrip('2')}_api_key")
        if key and (name[-1] != "2" or key != first):          # the same key twice is one login
            out[name] = (Buffer if name.startswith("buffer") else Zernio)(key, name[-1] == "2")
    return out
