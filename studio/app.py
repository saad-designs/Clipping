"""PC dashboard: http://localhost:8790

    python -m studio app            (Windows: double-click "Start Studio.bat")

Campaigns (brief, rules, logo/intro/outro/font, channels) live here and get sent to the
Oracle server. Captured moments come back, get edited by the director + renderer, and wait
for you in Review. Approve -> Ready to upload (with the caption text).
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from studio.auth import Auth
from studio.client import Client, ServerError
from studio.editor.facecam import sample_frames
from studio.store import Store
from studio.worker import Worker

log = logging.getLogger("studio.app")
WEB = Path(__file__).parent / "web" / "index.html"


class ReEdit(BaseModel):
    notes: str
    tags: list[str] = []


class Feedback(BaseModel):
    tags: list[str] = []
    reason: str = ""


class Login(BaseModel):
    password: str


class Ids(BaseModel):
    ids: list[int]


class Bulk(BaseModel):
    ids: list[int]
    action: str
    tags: list[str] = []
    reason: str = ""
    notes: str = ""


class Draft(BaseModel):
    url: str = ""
    text: str = ""


class Extend(BaseModel):
    before: float = 0
    after: float = 0
    notes: str = ""


class More(BaseModel):
    want: int = 3
    days: float = 14


class PostRow(BaseModel):
    id: int
    action: str


class Report(BaseModel):
    state: str
    note: str = ""


class Slug(BaseModel):
    slug: str


class NewPassword(BaseModel):
    password: str
    sign_out_others: bool = False


class PlanEdit(BaseModel):
    hook_text: str | None = None
    caption_style: str | None = None
    layout: str | None = None
    post_title: str | None = None
    post_caption: str | None = None
    hashtags: list[str] | None = None
    rerender: bool = True


def mask(key: str) -> str:
    return (key[:7] + "…" + key[-4:]) if key and len(key) > 12 else ("set" if key else "")


WATCHER_KEYS = ("find_mode", "local_watcher", "twitch_client_id", "twitch_client_secret", "max_recording", "quality")


def create_app(store: Store, worker: Worker | None = None, start_worker: bool = True, local=None) -> FastAPI:
    """`local`: a LocalWatcher to run the stream watcher on this PC (one-PC mode), or None."""
    from studio.post_services import PostError
    from studio.posting import Poster
    worker = worker or Worker(store)
    poster = worker.poster = Poster(store, worker)

    @asynccontextmanager
    async def lifespan(_app):
        if local is not None and store.settings().get("local_watcher"):
            local.start()
        if start_worker:
            worker.start()
            poster.start()
        yield
        worker.stop()
        poster.stop()
        if local is not None:
            local.stop()

    def local_on() -> bool:
        return local is not None and bool(store.settings().get("local_watcher"))

    def channels_changed(before: list) -> None:
        from studio.local_watcher import campaign_payload
        if local_on() and campaign_payload(store.campaigns()) != before:
            local.restart()

    app = FastAPI(title="Loose Cut", docs_url=None, redoc_url=None, lifespan=lifespan)
    auth = Auth(store)
    app.state.store, app.state.worker, app.state.auth, app.state.poster = store, worker, auth, poster

    cors = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS", "Access-Control-Max-Age": "600"}

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        """Every /api call needs a login (or a signed media link). CORS is open: the login is a
        bearer token, never a cookie, so other sites can't act as you."""
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=cors)
        if not auth.allowed(request.url.path, dict(request.query_params), {k.lower(): v for k, v in request.headers.items()}):
            return JSONResponse({"detail": "login needed"}, status_code=401, headers=cors)
        resp = await call_next(request)
        resp.headers.update(cors)
        return resp

    def get_clip(cid: int) -> dict:
        c = store.clip(cid)
        if not c:
            raise HTTPException(404, "no such clip")
        return c

    def take_back(cid: int) -> None:
        """Before a clip changes or leaves Ready: cancel its scheduled posts."""
        try:
            poster.take_back(cid)
        except PostError as e:
            raise HTTPException(409, str(e))

    @app.get("/", response_class=HTMLResponse)
    def index():
        # served by Studio itself: the page talks to this same address. The page carries its own
        # version; if /api/state later reports a newer one (Loose Cut was updated), it reloads itself.
        html = WEB.read_text(encoding="utf-8")
        inject = f"<head><script>window.STUDIO_SAME_ORIGIN = true; window.UI_VERSION = '{ui_version()}'</script>"
        return HTMLResponse(html.replace("<head>", inject, 1), headers={"Cache-Control": "no-store"})

    # ---- login ------------------------------------------------------------------
    @app.get("/api/ping")
    def ping():
        return {"app": "clipping-studio", "ok": True, "password_set": auth.password_set()}

    @app.post("/api/login")
    def login(body: Login):
        try:
            return {"token": auth.login(body.password)}
        except PermissionError as e:
            raise HTTPException(429 if "too many" in str(e) else 401, str(e))

    @app.post("/api/logout")
    def logout(request: Request):
        auth.revoke(request.headers.get("authorization", "")[7:].strip())
        return {"ok": True}

    @app.get("/api/auth")
    def auth_state():
        return {"password_set": auth.password_set()}

    @app.post("/api/password")
    def set_password(body: NewPassword, request: Request):
        try:
            auth.set_password(body.password)
        except ValueError as e:
            raise HTTPException(400, str(e))
        if body.sign_out_others:
            auth.revoke_all()
            return {"ok": True, "token": auth.new_token("login")}     # keep this browser signed in
        return {"ok": True}

    @app.get("/api/campaigns/{slug}/feedback")
    def campaign_feedback(slug: str):
        c = store.campaign(slug)
        if not c:
            raise HTTPException(404, "no such campaign")
        return store.feedback(c["name"], 60)

    @app.delete("/api/feedback/{fid}")
    def forget_feedback(fid: int):
        store.delete_feedback(fid)
        return {"ok": True}

    @app.get("/api/frame-url")
    def frame_url(slug: str, channel: str):
        return {"url": auth.sign(f"/api/campaigns/{slug}/frame", channel)}

    # ---- status / settings ------------------------------------------------------
    @app.get("/api/state")
    def state():
        from studio import health
        return {"counts": store.counts(), "worker": worker.status, "problems": health.count(store, worker), "current": worker.current, "posting": {"on": bool(store.settings().get("posting_on")), "to_submit": poster.to_submit()}, "ui_version": ui_version(),
                "last_sync": worker.last_sync, "last_sweep": worker.last_sweep, "jobs": len(worker.jobs),
                "find_mode": store.settings().get("find_mode", "vods"),
                "ai": bool(store.settings().get("anthropic_api_key")) and store.settings().get("director") == "ai",
                "director": store.settings().get("director", "free"),
                "output_dir": str(store.output_dir())}

    @app.get("/api/settings")
    def get_settings():
        s = store.settings()
        return {**s, "anthropic_api_key": mask(s.get("anthropic_api_key", "")), "token": mask(s.get("token", "")),
                "gemini_api_key": mask(s.get("gemini_api_key", "")), "openrouter_api_key": mask(s.get("openrouter_api_key", "")), "buffer_api_key": mask(s.get("buffer_api_key", "")),
                **{f"{n}_api_key": mask(s.get(f"{n}_api_key", "")) for n in ("zernio", "buffer2", "zernio2")},
                "twitch_client_secret": mask(s.get("twitch_client_secret", "")), "local_token": "",
                "local_available": local is not None}

    @app.put("/api/settings")
    def put_settings(values: dict):
        for secret in ("anthropic_api_key", "gemini_api_key", "openrouter_api_key", "token", "twitch_client_secret", "buffer_api_key", "zernio_api_key", "buffer2_api_key", "zernio2_api_key"):   # masked values coming back aren't saved
            if secret in values and ("…" in str(values[secret]) or values[secret] == "set"):
                values.pop(secret)
        for own in ("local_token", "posting_on", "posting_accounts", "posting_accounts_at"):      # these have their own actions
            values.pop(own, None)
        for k, lo, hi in (("post_every_minutes", 5, 1440), ("post_per_account_day", 1, 100)):
            if k in values:
                values[k] = max(lo, min(hi, int(values[k] or lo)))
        before = {k: store.settings().get(k) for k in WATCHER_KEYS}
        store.save_settings(values)
        after = {k: store.settings().get(k) for k in WATCHER_KEYS}
        if local is not None and before != after:
            if after["local_watcher"]:
                local.start()
                local.restart()
            else:
                local.stop()
        worker.wake()
        return get_settings()

    @app.get("/api/local-watcher")
    def local_status():
        if not local_on():
            return {"enabled": False}
        return {"enabled": True, **local.status()}

    @app.get("/api/sweep")
    def sweep_status():
        chans = []
        for c in store.campaigns():
            for ch in c["channels"]:
                key = f"{ch['platform']}:{ch['login']}"
                chans.append({"channel": key, "campaign": c["name"], "active": c["active"],
                              "last_checked": store.last_sweep(key) or None})
        return {"last": worker.last_sweep, "worker": worker.status, "channels": chans,
                "every_hours": store.settings().get("sweep_hours", 2)}

    @app.post("/api/sweep")
    def sweep_now():
        """Check every streamer for finished streams now (instead of waiting for the schedule)."""
        worker.request_sweep()
        return {"ok": True}

    @app.post("/api/sync")
    def sync_now():
        if not store.settings().get("server_url"):
            raise HTTPException(400, "Set the server address in Settings first.")
        return worker.sync_once()

    @app.get("/api/server/health")
    def server_health():
        s = store.settings()
        if not s.get("server_url"):
            return {"connected": False, "error": "No server address set (Settings)."}
        try:
            return {"connected": True, **Client(s["server_url"], s["token"], timeout=10).get("/api/health")}
        except ServerError as e:
            return {"connected": False, "error": str(e)}

    # ---- campaigns --------------------------------------------------------------
    @app.get("/api/campaigns")
    def campaigns():
        out = store.campaigns()
        for c in out:
            if c.get("logo_path"):
                c["logo_url"] = auth.sign(f"/api/campaigns/{c['slug']}/asset/logo")
        return out

    @app.post("/api/campaigns")
    def save_campaign(data: dict):
        from studio.local_watcher import campaign_payload
        before = campaign_payload(store.campaigns())
        old = store.campaign(data.get("slug") or "") or {}
        if data.get("games") and data["games"] != old.get("games"):    # "GTA 6" -> "Grand Theft Auto VI"
            from studio.campaign_draft import fix_games
            data["games"] = fix_games(data["games"])
        try:
            saved = store.save_campaign(data)
        except ValueError as e:
            raise HTTPException(400, str(e))
        channels_changed(before)        # one-PC mode: the watcher picks up new streamers right away
        return saved

    @app.post("/api/campaigns/draft")
    def draft_campaign(body: Draft):
        """Read a campaign link and/or pasted brief and fill in the form (not saved yet)."""
        from studio import campaign_draft
        try:
            return campaign_draft.draft(body.url, body.text, store.settings().get("gemini_api_key") or "")
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/campaigns/{slug}/more")
    def find_more(slug: str, body: More):
        """More clips for this campaign: next-best moments of checked streams, then older streams."""
        c = store.campaign(slug)
        if not c:
            raise HTTPException(404, "no such campaign")
        if not c["channels"] and not c["footage"]:
            raise HTTPException(400, "This campaign has no streamers or footage links yet.")
        try:
            worker.find_more(c["name"], max(1, min(body.want, 20)), max(1, min(body.days, 60)))
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"ok": True}

    @app.delete("/api/campaigns/{slug}")
    def delete_campaign(slug: str):
        from studio.local_watcher import campaign_payload
        before = campaign_payload(store.campaigns())
        store.delete_campaign(slug)
        channels_changed(before)
        return {"ok": True}

    @app.post("/api/campaigns/{slug}/asset")
    async def upload_asset(slug: str, kind: str = Form(...), file: UploadFile = File(...)):
        if kind not in ("logo", "intro", "outro", "music", "font"):
            raise HTTPException(400, "kind must be logo, intro, outro, music or font")
        try:
            return store.save_asset(slug, kind, file.filename or kind, await file.read())
        except KeyError:
            raise HTTPException(404, "no such campaign")

    @app.delete("/api/campaigns/{slug}/asset/{kind}")
    def remove_asset(slug: str, kind: str):
        c = store.campaign(slug) or {}
        if c.get(f"{kind}_path"):
            Path(c[f"{kind}_path"]).unlink(missing_ok=True)
        c[f"{kind}_path"] = None
        return store.save_campaign(c)

    @app.get("/api/campaigns/{slug}/asset/{kind}")
    def get_asset(slug: str, kind: str):
        c = store.campaign(slug) or {}
        p = c.get(f"{kind}_path")
        if not p or not Path(p).exists():
            raise HTTPException(404, "no file")
        return FileResponse(p)

    @app.post("/api/campaigns/push")
    def push_campaigns():
        """Send every campaign's channels and rules to the Oracle server (it restarts itself)."""
        if local_on():
            local.restart()
            return {"ok": True, "server": "this PC"}
        s = store.settings()
        if not s.get("server_url"):
            raise HTTPException(400, "Set the server address in Settings first.")
        payload = [{"name": c["name"], "active": c["active"], "min_seconds": c["min_seconds"],
                    "max_seconds": c["max_seconds"], "required_text": c["required_text"],
                    "extra_hype_tokens": c.get("extra_hype_tokens") or [],
                    "channels": [{"platform": ch["platform"], "login": ch["login"]} for ch in c["channels"]]}
                   for c in store.campaigns()]
        try:
            client = Client(s["server_url"], s["token"])
            with client._req("PUT", "/api/campaigns", {"campaigns": payload}) as r:
                return {"ok": True, "server": r.read().decode()[:300]}
        except ServerError as e:
            raise HTTPException(502, str(e))

    @app.get("/api/campaigns/{slug}/frame")
    def channel_frame(slug: str, channel: str):
        """A frame from the latest clip of this channel, to draw the webcam box on."""
        c = store.campaign(slug)
        clips = [x for x in store.clips() if x["channel"] == channel and (not c or x["campaign"] == c["name"])]
        clips = clips or [x for x in store.clips() if x["channel"] == channel]
        if not clips or not Path(clips[0]["src_path"]).exists():
            raise HTTPException(404, "No clip from this channel yet. Once one is captured, you can draw the webcam box.")
        import cv2
        frames = sample_frames(clips[0]["src_path"], 3)
        ok, jpg = cv2.imencode(".jpg", frames[len(frames) // 2], [cv2.IMWRITE_JPEG_QUALITY, 85])
        return Response(jpg.tobytes(), media_type="image/jpeg")

    # ---- clips ------------------------------------------------------------------
    @app.get("/api/clips")
    def clips(status: str | None = None):
        from studio.postcopy import captions
        camps = {c["name"]: c for c in store.campaigns()}
        out = []
        for c in store.clips(status):
            c.pop("words", None)
            c["captions"] = captions(c.get("plan"), camps.get(c["campaign"]))
            c["has_video"] = bool(c.get("out_path")) and Path(c["out_path"]).exists()
            if c["has_video"]:
                c["video_url"] = auth.sign(f"/api/clips/{c['id']}/video")
                c["thumb_url"] = auth.sign(f"/api/clips/{c['id']}/thumb") + f"&v={int(c['updated'])}"
            out.append(c)
        return out

    @app.get("/api/clips/{cid}/thumb")
    def clip_thumb(cid: int):
        """A still from the finished clip (after the hook appears), so lists don't load every video."""
        c = get_clip(cid)
        src = Path(c.get("out_path") or "")
        if not src.exists():
            raise HTTPException(404, "not rendered yet")
        th = store.root / "thumbs" / f"{cid}_{int(src.stat().st_mtime)}.jpg"
        if not th.exists():
            th.parent.mkdir(exist_ok=True)
            for old in th.parent.glob(f"{cid}_*.jpg"):
                old.unlink(missing_ok=True)
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", "1.2", "-i", str(src), "-frames:v", "1",
                            "-vf", "scale=360:-2", "-q:v", "5", str(th)], capture_output=True, timeout=60)
            if not th.exists():
                raise HTTPException(404, "no thumbnail")
        return FileResponse(th, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/api/clips/bulk")
    def bulk(body: Bulk):
        """One action on many clips: approve, reject, restore, posted, unpost."""
        done, errors = [], []
        for cid in body.ids:
            try:
                c = get_clip(cid)
                if body.action == "approve":
                    if c["status"] != "review":
                        raise ValueError("not in review")
                    worker.approve(cid)
                elif body.action == "reject":
                    take_back(cid)
                    if body.tags or body.reason.strip():
                        store.add_feedback(c, "reject", body.tags, body.reason)
                    store.update_clip(cid, status="rejected")
                elif body.action == "restore":
                    take_back(cid)
                    has = c.get("out_path") and Path(c["out_path"]).exists()
                    store.update_clip(cid, status="review" if has else "queued")
                elif body.action == "posted":
                    if c["status"] != "approved":
                        raise ValueError("not approved yet")
                    take_back(cid)
                    worker.posted(cid)
                elif body.action == "reedit":
                    if c["status"] not in ("review", "rejected", "failed"):
                        raise ValueError("only clips in review (or turned down) can be re-edited")
                    if not body.notes.strip():
                        raise ValueError("write what to change")
                    store.add_feedback(c, "reedit", body.tags, body.notes)
                    store.update_clip(cid, status="queued", notes=body.notes.strip(), lock_plan=0, error=None)
                elif body.action == "unpost":
                    if c["status"] != "posted":
                        raise ValueError("not posted")
                    worker.unpost(cid)
                else:
                    raise ValueError(f"unknown action {body.action}")
                done.append(cid)
            except (HTTPException, ValueError, OSError) as e:
                errors.append({"id": cid, "error": getattr(e, "detail", None) or str(e)})
        worker.wake()
        return {"done": done, "errors": errors}

    @app.post("/api/clips/export")
    def export(body: Ids):
        """Download several clips at once: one zip, each video with its caption .txt, by campaign."""
        import re
        import time as _time
        import zipfile
        from studio.postcopy import caption_file
        from studio.sync import safe
        items = [c for c in (store.clip(i) for i in body.ids) if c and c.get("out_path") and Path(c["out_path"]).exists()]
        if not items:
            raise HTTPException(400, "none of these clips has a finished video")
        exp = store.root / "exports"
        exp.mkdir(exist_ok=True)
        for old in exp.glob("clips-*.zip"):                 # exports are temporary
            if _time.time() - old.stat().st_mtime > 86400:
                old.unlink(missing_ok=True)
        name = f"clips-{_time.strftime('%Y%m%d-%H%M%S')}-{len(items)}.zip"
        with zipfile.ZipFile(exp / name, "w", zipfile.ZIP_STORED) as z:   # videos are already compressed
            for c in items:
                p = Path(c["out_path"])
                arc = f"{safe(c['campaign'])}/{p.name}"
                z.write(p, arc)
                text = caption_file(c["plan"], store.campaign(c["campaign"]))
                if text.strip():
                    z.writestr(re.sub(r"\.mp4$", ".caption.txt", arc), text)
        return {"url": auth.sign(f"/api/exports/{name}"), "count": len(items), "bytes": (exp / name).stat().st_size}

    @app.get("/api/exports/{name}")
    def get_export(name: str):
        import re
        p = store.root / "exports" / name
        if not re.fullmatch(r"clips-[\w-]+\.zip", name) or not p.exists():
            raise HTTPException(404, "export expired: make it again")
        return FileResponse(p, media_type="application/zip", filename=name)

    @app.get("/api/overview")
    def overview():
        """Everything the home page needs in one call."""
        import time as _time
        from studio import gemini_director as gd
        now = _time.time()
        week = now - 7 * 86400
        all_clips = store.clips(limit=2000)
        per_campaign: dict = {}
        for c in all_clips:
            d = per_campaign.setdefault(c["campaign"], {"review": 0, "approved": 0, "posted": 0, "rejected": 0, "total": 0})
            d["total"] += 1
            if c["status"] in d:
                d[c["status"]] += 1
        recent = []
        for c in all_clips[:8]:
            p = c.get("plan") or {}
            has = bool(c.get("out_path")) and Path(c["out_path"]).exists()
            recent.append({"id": c["id"], "status": c["status"], "campaign": c["campaign"], "channel": c["channel"],
                           "hook": (p.get("hook") or {}).get("text") or "", "quality": p.get("quality"),
                           "updated": c["updated"], "error": c.get("error"),
                           "thumb_url": (auth.sign(f"/api/clips/{c['id']}/thumb") + f"&v={int(c['updated'])}") if has else None})
        s = store.settings()
        models = []
        for m in gd.MODELS:
            until = gd._available_at(m)
            state = "ok" if until <= now else ("out" if gd._exhausted.get(m, 0) + 3600 > now else "busy")
            models.append({"model": m, "state": state, "until": until if until > now else None})
        chans = []
        for camp in store.campaigns():
            for ch in camp["channels"]:
                key = f"{ch['platform']}:{ch['login']}"
                chans.append({"channel": key, "campaign": camp["name"], "active": camp["active"],
                              "last_checked": store.last_sweep(key) or None})
        return {
            "counts": store.counts(),
            "week": {"made": sum(1 for c in all_clips if c["created"] >= week)}, "posts": poster.numbers(),
            "campaigns": per_campaign, "recent": recent, "channels": chans,
            "worker": {"status": worker.status, "current": worker.current, "wait_until": worker.director_wait_until or None,
                       "next_check": worker.next_sweep_at or None, "jobs": len(worker.jobs), "last_sweep": worker.last_sweep},
            "director": {"mode": s.get("director", "free"), "models": models if s.get("director") == "gemini" else []},
            "find_mode": s.get("find_mode", "vods"),
        }

    @app.get("/api/clips/{cid}/video")
    def clip_video(cid: int, dl: int = 0):
        c = get_clip(cid)
        if not c.get("out_path") or not Path(c["out_path"]).exists():
            raise HTTPException(404, "not rendered yet")
        if dl:      # "Download": save it with its own name instead of playing it
            return FileResponse(c["out_path"], media_type="video/mp4", filename=Path(c["out_path"]).name)
        return FileResponse(c["out_path"], media_type="video/mp4")

    @app.get("/api/clips/{cid}/source")
    def clip_source(cid: int):
        c = get_clip(cid)
        return FileResponse(c["src_path"], media_type="video/mp4")

    @app.post("/api/clips/{cid}/approve")
    def approve(cid: int):
        if get_clip(cid)["status"] != "review":
            raise HTTPException(409, "only clips in review can be approved")
        done = worker.approve(cid)
        poster.wake()
        return done

    @app.post("/api/clips/{cid}/reject")
    def reject(cid: int, body: Feedback | None = None):
        c = get_clip(cid)
        take_back(cid)
        if body and (body.tags or body.reason.strip()):     # why: the scout and director learn from it
            store.add_feedback(c, "reject", body.tags, body.reason)
        store.update_clip(cid, status="rejected")
        return store.clip(cid)

    @app.post("/api/clips/{cid}/restore")
    def restore(cid: int):
        c = get_clip(cid)
        take_back(cid)
        store.update_clip(cid, status="review" if c.get("out_path") and Path(c["out_path"]).exists() else "queued")
        worker.wake()
        return store.clip(cid)

    @app.post("/api/clips/{cid}/reedit")
    def reedit(cid: int, body: ReEdit):
        c = get_clip(cid)
        take_back(cid)
        if body.notes.strip() or body.tags:
            store.add_feedback(c, "reedit", body.tags, body.notes)
        store.update_clip(cid, status="queued", notes=body.notes.strip(), lock_plan=0)
        worker.wake()
        return store.clip(cid)

    @app.post("/api/clips/{cid}/extend")
    def extend(cid: int, body: Extend):
        """More footage before and/or after the clip, from the stream; then the director edits it again."""
        c = get_clip(cid)
        if not (c.get("meta") or {}).get("vod"):
            raise HTTPException(400, "Only clips from finished streams can get more footage.")
        if c["status"] in ("approved", "posted"):
            raise HTTPException(409, "Move it back to Review first.")
        before, after = max(0.0, min(body.before, 180)), max(0.0, min(body.after, 180))
        if not before and not after:
            raise HTTPException(400, "Pick how much to add.")
        if body.notes.strip():
            store.add_feedback(c, "reedit", [], body.notes)
        store.update_clip(cid, status="queued", error="Getting more footage from the stream…")
        worker.add_job({"kind": "extend", "id": cid, "before": before, "after": after, "notes": body.notes.strip(),
                        "label": f"more footage for #{cid}", "campaign": c["campaign"]})
        return store.clip(cid)

    @app.get("/api/clips/{cid}/versions")
    def versions(cid: int):
        get_clip(cid)
        return [{**v, "url": auth.sign(f"/api/clips/{cid}/versions/{v['n']}/video")} for v in worker.versions(cid)]

    @app.get("/api/clips/{cid}/versions/{n}/video")
    def version_video(cid: int, n: int):
        p = store.root / "versions" / str(cid) / f"{n}.mp4"
        if not p.exists():
            raise HTTPException(404, "that version is gone")
        return FileResponse(p, media_type="video/mp4")

    @app.post("/api/clips/{cid}/versions/{n}/use")
    def use_version(cid: int, n: int):
        get_clip(cid)
        try:
            return worker.use_version(cid, n)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))

    @app.post("/api/clips/{cid}/retry")
    def retry(cid: int):
        get_clip(cid)
        store.update_clip(cid, status="queued", error=None)
        worker.wake()
        return store.clip(cid)

    @app.post("/api/clips/{cid}/edit")
    def edit_plan(cid: int, body: PlanEdit):
        """Change the hook / style / layout / post text yourself. Re-renders without the director."""
        c = get_clip(cid)
        plan = dict(c["plan"] or {})
        if not plan:
            raise HTTPException(409, "clip hasn't been planned yet")
        take_back(cid)              # a scheduled post still has the old text or video: it's planned again
        if body.hook_text is not None:
            plan["hook"] = {**(plan.get("hook") or {"seconds": 2.5}), "text": body.hook_text.strip()} if body.hook_text.strip() else None
        if body.caption_style:
            plan["caption_style"] = body.caption_style
        if body.layout and body.layout != plan.get("layout"):     # one layout for the whole clip, instead of the director's shots
            plan.update(layout=body.layout, shots=[])
        post = dict(plan.get("post") or {})
        if body.post_title is not None:
            post["title"] = body.post_title
        if body.post_caption is not None:
            post["caption"] = body.post_caption
        if body.hashtags is not None:
            post["hashtags"] = body.hashtags
        plan["post"] = post
        visual_change = body.hook_text is not None or body.caption_style or body.layout
        if body.rerender and visual_change:
            store.update_clip(cid, plan=plan, lock_plan=1, status="queued")
            worker.wake()
        else:
            store.update_clip(cid, plan=plan)
            if c["status"] == "approved" and c.get("out_path"):    # keep the caption file in sync
                worker_caption(store, cid)
        return store.clip(cid)

    @app.post("/api/clips/{cid}/posted")
    def posted(cid: int):
        get_clip(cid)
        take_back(cid)
        return worker.posted(cid)

    @app.post("/api/clips/{cid}/show")
    def show_in_folder(cid: int):
        p = Path(get_clip(cid).get("out_path") or "")
        if not p.exists():
            raise HTTPException(404, "file not found")
        try:
            if sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", str(p)])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(p.parent)])
        except OSError as e:
            raise HTTPException(500, str(e))
        return {"ok": True, "path": str(p)}

    # ---- automatic posting ------------------------------------------------------
    @app.get("/api/posting")
    def posting():
        return poster.overview()

    @app.post("/api/posting/accounts")
    def posting_accounts():
        return poster.refresh_accounts()

    @app.post("/api/posting/on")
    def posting_on():
        accounts = {a["id"] for a in poster.accounts()}
        if not any(a in accounts for c in store.campaigns() if c["active"] for a in (c.get("accounts") or {}).values()):
            raise HTTPException(400, "Pick a posting account in at least one campaign first.")
        store.save_settings({"posting_on": True})
        poster.wake()
        return {"ok": True}

    @app.post("/api/posting/notify_test")
    def notify_test():
        from studio import notify
        problem = notify.send("Loose Cut can reach you", "You get one of these when a clip is live and its link needs you")
        if problem:
            raise HTTPException(502, f"The notification didn't show: {problem}")
        return {"ok": True}

    @app.post("/api/posting/off")
    def posting_off():
        """Stop, and take back everything already scheduled on Buffer and Zernio."""
        return poster.cancel_all()

    @app.post("/api/posting/row")
    def posting_row(body: PostRow):
        try:
            if body.action == "retry":
                poster.retry(body.id)
            elif body.action in ("submitted", "unsubmitted"):
                poster.update(body.id, submitted_at=_now() if body.action == "submitted" else None)
            elif body.action == "submit_again":
                poster.update(body.id, submit_state=None, submit_note=None, submit_tries=0)
                poster.wake()
            else:
                raise PostError(f"unknown action {body.action}")
        except PostError as e:
            raise HTTPException(409, str(e))
        return {"ok": True}

    @app.post("/api/submitter/test")
    def submit_test(body: Slug):
        camp = store.campaign(body.slug)
        if not camp:
            raise HTTPException(404, "no such campaign")
        try:
            poster.submitter.start_test(camp)
        except ValueError as e:
            raise HTTPException(409, str(e))
        return {"ok": True}

    # The Chrome add-on: no login, but a one-time job number that only this PC's Chrome was given.
    @app.get("/api/submit/{token}")
    def submit_job(token: str):
        job = poster.submitter.fetch(token)
        if not job:
            raise HTTPException(404, "no such job")
        return job

    @app.post("/api/submit/{token}")
    def submit_report(token: str, body: Report):
        if not poster.submitter.report(token, body.state, body.note):
            raise HTTPException(409, "no such job")
        return {"ok": True}

    # ---- updates + health -------------------------------------------------------
    def restart_soon() -> None:
        threading.Timer(1.5, lambda: os._exit(3)).start()       # the supervisor starts it again

    @app.get("/api/update")
    def update_check():
        from studio import updater
        try:
            return {**updater.check(), "can_restart": bool(os.environ.get("LOOSECUT_CHILD"))}
        except (updater.UpdateError, OSError, subprocess.SubprocessError) as e:
            raise HTTPException(502, str(e))

    @app.post("/api/update")
    def update_apply():
        from studio import updater
        try:
            r = updater.apply()
        except (updater.UpdateError, OSError, subprocess.SubprocessError) as e:
            raise HTTPException(502, str(e))
        if r["updated"] and os.environ.get("LOOSECUT_CHILD"):
            restart_soon()
            r["restarting"] = True
        return r

    @app.post("/api/restart")
    def restart():
        if not os.environ.get("LOOSECUT_CHILD"):
            raise HTTPException(409, "Close the black Loose Cut window and start it again.")
        restart_soon()
        return {"ok": True}

    @app.get("/api/problems")
    def problems():
        from studio import health
        return health.problems(store, worker)

    # ---- adding videos by hand -------------------------------------------------
    @app.post("/api/ingest")
    async def ingest(campaign: str = Form(...), url: str = Form(""), top: int = Form(5),
                     whole: bool = Form(False), file: UploadFile | None = File(None)):
        """A VOD/video link or an uploaded file. Long videos: the best `top` moments are picked.
        `whole=true`: use the uploaded clip as-is (already a short clip)."""
        if not store.campaign(campaign):
            raise HTTPException(400, "pick a campaign")
        source, label = url.strip(), url.strip()
        if file is not None and file.filename:
            dest = store.root / "uploads" / Path(file.filename).name
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(await file.read())
            source, label = str(dest), file.filename
            if whole:
                camp = store.campaign(campaign)
                cid = store.add_clip(camp["name"], str(dest), "upload", "upload", None, {})
                worker.wake()
                return {"queued": "clip", "id": cid}
        if not source:
            raise HTTPException(400, "paste a link or choose a file")
        worker.add_job({"campaign": campaign, "source": source, "label": label, "top": max(1, min(top, 15))})
        return {"queued": "job"}

    return app


def _now() -> float:
    import time
    return time.time()


def ui_version() -> str:
    """A fingerprint of the dashboard page: changes whenever the page is updated."""
    import hashlib
    return hashlib.sha1(WEB.read_bytes()).hexdigest()[:12]


def worker_caption(store: Store, cid: int) -> None:
    from studio.postcopy import caption_file
    c = store.clip(cid)
    Path(c["out_path"]).with_suffix(".caption.txt").write_text(caption_file(c["plan"], store.campaign(c["campaign"])), encoding="utf-8")


def main(root: str = "studio_data", port: int = 8790, open_browser: bool = True) -> None:
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    from studio.local_watcher import LocalWatcher, keep_awake
    store = Store(Path(root).resolve())
    _import_yaml_settings(store)
    local = LocalWatcher(store)
    if keep_awake(True):
        print("  This PC won't go to sleep while Studio is open (the screen can still turn off).")
    url = f"http://localhost:{port}"
    app = create_app(store, local=local)
    from studio import notify
    app.state.poster.notifier = notify.send
    # this PC's browser signs in through a one-time link (the token sits after '#', so it never
    # reaches a server log); everyone else needs the dashboard password
    link = f"{url}/#login={app.state.auth.new_token('this PC')}"
    print(f"\n  Loose Cut is running: {url}\n  Keep this window open. Close it to stop.\n"
          f"  Signed-in link for this PC's browser:\n  {link}\n")
    if not app.state.auth.password_set():
        print("  To use the dashboard from your phone or the web, set a password in Settings.\n")
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(link)).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def _import_yaml_settings(store: Store) -> None:
    """First run: take server/token/key from an existing studio.yaml, if there is one."""
    s = store.settings()
    if s.get("local_watcher") or s.get("server_url"):
        return
    try:
        from studio import config
        y = config.load("studio.yaml")
        if y.get("server_url") and "127.0.0.1" not in y["server_url"]:
            store.save_settings({"server_url": y["server_url"], "token": y.get("token", ""),
                                 "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY", "")})
    except Exception:
        pass
