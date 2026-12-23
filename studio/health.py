"""The Problems page: what's wrong right now, in plain words, and what to do about it.

Each problem: {"level": "error" | "warn" | "info", "title", "detail", "link"}. "error" stops
clips from being made; "warn" makes them worse or slower; "info" is worth knowing.
"""
from __future__ import annotations

import shutil
import time

_cache: dict = {"at": 0.0, "items": []}


def problems(store, worker) -> list[dict]:
    now = time.time()
    s = store.settings()
    out: list[dict] = []
    add = lambda level, title, detail, link="": out.append({"level": level, "title": title, "detail": detail, "link": link})

    # tools
    if not shutil.which("ffmpeg"):
        add("error", "ffmpeg is missing", "Nothing can be cut or edited without it. Run windows\\setup.bat again.")

    # disk
    try:
        free = shutil.disk_usage(store.root).free / 1e9
        if free < 3:
            add("error", f"Disk almost full ({free:.1f} GB free)",
                "Downloads and edits will fail. Delete old clips you've posted (Campaigns\\<campaign>\\posted) "
                "or old source videos in studio_data\\clips.")
        elif free < 15:
            add("warn", f"Disk getting full ({free:.0f} GB free)", "Each clip needs about 100 MB while it's being made.")
    except OSError:
        pass

    # director
    director = s.get("director", "free")
    if director == "gemini" and not s.get("gemini_api_key"):
        add("error", "Gemini is picked but has no key", "Clips can't be edited. Add the key in Settings → Director.", "#prefs")
    if director == "ai" and not s.get("anthropic_api_key"):
        add("error", "Claude is picked but has no key", "Add the key in Settings, or switch the director back to Gemini.", "#prefs")
    if director == "gemini" and worker.director_wait_until > now:
        queued = store.counts().get("queued", 0)
        add("warn", "Gemini is busy or out of today's free requests",
            f"{queued} clip{'s' if queued != 1 else ''} wait{'s' if queued == 1 else ''} in the queue. Editing goes on by itself at about "
            f"{time.strftime('%H:%M', time.localtime(worker.director_wait_until))}. Nothing to do.", "#queue")

    # clips
    failed = [c for c in store.clips("failed", limit=500)]
    if failed:
        reasons = {}
        for c in failed:
            r = reason(c.get("error") or "")
            reasons[r] = reasons.get(r, 0) + 1
        top = ", ".join(f"{n}× {r}" for r, n in sorted(reasons.items(), key=lambda x: -x[1])[:3])
        add("warn", f"{len(failed)} clip{'s' if len(failed) > 1 else ''} failed",
            f"{top}. Open Queue → Failed to see why and press Try again.", "#queue")
    old_queue = [c for c in store.clips("queued", limit=500) if now - c["updated"] > 12 * 3600]
    if old_queue and not (director == "gemini" and worker.director_wait_until > now):
        add("warn", f"{len(old_queue)} clip{'s have' if len(old_queue) > 1 else ' has'} waited over 12 hours",
            "Something is holding the queue up. Restart Loose Cut (Settings → Updates → Restart).", "#queue")

    # finding moments
    last = worker.last_sweep or {}
    for e in (last.get("errors") or [])[:5]:
        add("warn", "A streamer couldn't be checked" if "skipped" not in e else "A stream was skipped", e, "#server")
    if (worker.last_sync or {}).get("job_error"):
        add("warn", "Add a video failed", worker.last_sync["job_error"][:300], "#queue")
    poster = getattr(worker, "poster", None)
    for level, title, detail in poster.problems() if poster else []:
        add(level, title, detail, "#posting")
    camps = store.campaigns()
    if not camps:
        add("info", "No campaigns yet", "Create one in Campaigns: paste the link and press Fill in the form.", "#campaigns")
    for c in camps:
        if c["active"] and not c["channels"] and not c["footage"]:
            add("warn", f"{c['name']} has no streamers", "Nothing gets clipped for it. Add streamers in Campaigns.", "#campaigns")
    if s.get("find_mode", "vods") == "vods":
        every = float(s.get("sweep_hours") or 2) * 3600
        started = getattr(worker, "started_at", now)
        for c in camps:
            if not c["active"]:
                continue
            for ch in c["channels"]:
                key = f"{ch['platform']}:{ch['login']}"
                seen = store.last_sweep(key)
                if now - started > every + 1800 and (not seen or now - seen > max(3 * every, 12 * 3600)):
                    add("warn", f"{ch['login']} hasn't been checked {'yet' if not seen else 'for ' + _ago(now - seen)}",
                        "Check the name is right in Campaigns, and press Check finished streams now.", "#server")
    _cache.update(at=now, items=out)
    return out


def count(store, worker) -> dict:
    """For the menu badge; recomputed at most every 30 seconds."""
    items = _cache["items"] if time.time() - _cache["at"] < 30 else problems(store, worker)
    return {"errors": sum(1 for p in items if p["level"] == "error"), "warnings": sum(1 for p in items if p["level"] == "warn")}


def reason(err: str) -> str:
    """A failed clip's error, in a few plain words."""
    e = err.lower()
    for keys, say in ((("more footage",), "getting more footage failed"),
                      (("ffmpeg", "scale=", "overlay=", "crop=", "filter"), "the video edit failed"),
                      (("no such file", "filenotfound", "cannot find"), "a source video is missing"),
                      (("gemini", "http ", "api key", "director"), "the director gave an error"),
                      (("download", "m3u8", "403", "404", "timed out", "connection"), "a download failed"),
                      (("transcri", "whisper"), "captions failed")):
        if any(k in e for k in keys):
            return say
    return (err.split(":")[0] or "unknown error")[:50]


def _ago(sec: float) -> str:
    return f"{sec / 3600:.0f} hours" if sec < 172800 else f"{sec / 86400:.0f} days"
