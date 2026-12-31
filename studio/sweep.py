"""Clip from finished streams: no 24/7 computer needed.

Each sweep looks at every streamer in the active campaigns, finds streams that ended since
last time (Twitch VODs, YouTube past streams, Kick VODs), picks the best moments, and
downloads only those moments. They then go through the normal director + render pipeline.

How moments are picked, per platform:
  Twitch   chat replay (what chat spammed, how hard) + clips viewers made (exact offsets)
  YouTube  chat replay of past live streams (yt-dlp live_chat); audio if there's none
  Kick     no public chat replay: audio loudness of a low-quality copy
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from shared.hype_tokens import is_noise
from studio import footage, fullcam, gemini_director, vod
from watcher import audio
from watcher.scorer import phrase

log = logging.getLogger("sweep")

GQL = "https://gql.twitch.tv/gql"
AVOID = 45.0               # a moment this close to an existing clip of the same stream is the same moment
PRE, POST = 35, 25          # seconds kept around each moment (the director trims later)
VIEWER_CLIP_MIN_VIEWS = 20  # a viewer clip this popular gets judged even if the scout passed over it
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36"}


# ----------------------------------------------------------------------------- helpers
def _gql(query: str) -> dict:
    req = urllib.request.Request(GQL, data=json.dumps({"query": query}).encode(),
                                 headers={"Client-Id": vod.TWITCH_GQL_CLIENT, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _ts(iso: str | None) -> float:
    if not iso:
        return 0.0
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def hls_section(m3u8_url: str, start: float, end: float, out: Path) -> float:
    """Download only the HLS segments covering [start, end] and join them into `out` (mp4).

    Returns the clip's real start time in the stream (the first segment's start), so callers
    can place the moment inside the clip. Works through proxies (plain HTTP), no ffmpeg networking.
    """
    def get(url: str) -> bytes:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
            return r.read()

    text = get(m3u8_url).decode("utf-8", "replace")
    if "#EXT-X-STREAM-INF" in text:          # master playlist: take the first (best-listed) variant
        variant = next(l for l in text.splitlines() if l and not l.startswith("#"))
        m3u8_url = urllib.parse.urljoin(m3u8_url, variant)
        text = get(m3u8_url).decode("utf-8", "replace")
    t, dur, init, picked = 0.0, None, None, []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            dur = float(line[8:].split(",")[0])
        elif line.startswith("#EXT-X-MAP:"):     # newer streams: .mp4 pieces that only play behind this header
            init = urllib.parse.urljoin(m3u8_url, line.split('URI="', 1)[1].split('"', 1)[0])
        elif line and not line.startswith("#") and dur is not None:
            if t + dur > start and t < end:
                picked.append((t, urllib.parse.urljoin(m3u8_url, line), init))
            t += dur
            dur = None
            if t >= end:
                break
    if not picked:
        raise ValueError(f"no segments between {start:.0f}s and {end:.0f}s")
    out.parent.mkdir(parents=True, exist_ok=True)

    def join(args: list[str], dest: Path, extra: list[str]) -> None:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, "-c", "copy", *extra, str(dest)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"joining segments failed: {r.stderr[-300:]}")

    with tempfile.TemporaryDirectory() as tmp:
        with ThreadPoolExecutor(4) as ex:
            data = ex.map(get, [url for _, url, _ in picked])
            files, last = [], None
            for i, ((_, _, header), piece) in enumerate(zip(picked, data)):
                if header is None:
                    files.append(Path(tmp) / f"{i:05d}.ts")
                    files[-1].write_bytes(piece)
                    continue
                if header != last:               # pieces with the same header are one file, simply put after each other
                    files.append(Path(tmp) / f"{i:05d}.mp4")
                    files[-1].write_bytes(get(header))
                    last = header
                with files[-1].open("ab") as f:
                    f.write(piece)
        if len(files) == 1:
            join(["-i", str(files[0])], out, ["-movflags", "+faststart"])
        else:
            for k, f in enumerate(files):
                if f.suffix == ".mp4":           # each its own clock, starting at 0, before they are joined
                    files[k] = f.with_name(f"c{f.name}")
                    join(["-i", str(f)], files[k], [])
            lst = Path(tmp) / "list.txt"
            lst.write_text("".join(f"file '{f.as_posix()}'\n" for f in files))
            join(["-f", "concat", "-safe", "0", "-i", str(lst)], out, ["-bsf:a", "aac_adtstoasc", "-movflags", "+faststart"])
    if not has_video(out):       # an audio-only download would look fine until the edit fails
        out.unlink(missing_ok=True)
        raise RuntimeError("the download has sound but no picture; it will be tried again")
    return picked[0][0]


def has_video(path: Path) -> bool:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=index", "-of", "csv=p=0",
                        str(path)], capture_output=True, text=True)
    return bool(r.stdout.strip())


def media_url(page_url: str, fmt: str = "best[height<=1080][vcodec!=none]/best[vcodec!=none]") -> str:
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "format": fmt}) as y:
        try:
            info = y.extract_info(page_url, download=False)
        except yt_dlp.utils.DownloadError as e:
            if "Requested format is not available" in str(e):
                raise NoPicture(f"{page_url} only has sound") from None
            raise
    if info.get("vcodec") == "none":
        raise NoPicture(f"{page_url} only has sound")
    return info["url"]


class NoPicture(RuntimeError):
    """Twitch sometimes offers only the sound of a stream to people who aren't signed in."""


def top_chat(chat: list, at: float) -> list:
    c = Counter()
    for t, user, text in chat:
        if at - 2 <= t <= at + 15 and not is_noise(user, text):
            p = phrase(text)
            if p:
                c[p] += 1
    return [[p, n] for p, n in c.most_common(5) if n >= 2]


# ----------------------------------------------------------------------------- finding streams
def _chapters(node: dict) -> list[tuple[float, float, str]]:
    """[(start, end, game)] for a Twitch VOD. Streamers switch games mid-stream, and the VOD's own
    category is only the one it started with, so the chapter markers are the truth."""
    duration = float(node.get("lengthSeconds") or 0)
    marks = []
    for e in ((node.get("moments") or {}).get("edges") or []):
        m = e.get("node") or {}
        game = (((m.get("details") or {}).get("game")) or {}).get("name") or ""
        marks.append((float(m.get("positionMilliseconds") or 0) / 1000, game))
    if not marks:
        return [(0.0, duration, ((node.get("game") or {}).get("name")) or "")]
    marks.sort()
    return [(start, marks[i + 1][0] if i + 1 < len(marks) else duration, game) for i, (start, game) in enumerate(marks)]


def allowed_ranges(v: dict, games: list[str]) -> list[tuple[float, float]] | None:
    """Parts of a VOD that show one of the campaign's games. None = no filter (clip anything).

    A part counts when its game name contains one of `games` (case-insensitive). When Twitch has
    no game for a part (or the platform gives none), the stream title decides instead.
    """
    terms = [g.strip().lower() for g in games or [] if g and g.strip()]
    if not terms:
        return None
    hit = lambda s: any(t in (s or "").lower() for t in terms)
    parts = v.get("chapters") or [(0.0, v.get("duration") or 0.0, "")]
    return [(s, e) for s, e, game in parts if hit(game) or (not game and hit(v.get("title")))]


def ended(created: float, seconds: float) -> float:
    """When a stream was over. What counts as new since the last check is its end, not its start: a
    stream that was still live at that check started before it, and would be skipped for good."""
    return created + (seconds or 0)


def twitch_vods(login: str, since: float) -> tuple[list[dict], list[dict]]:
    """Finished VODs newer than `since`, and the channel's popular clips this week (with offsets)."""
    q = ('query { user(login:"%s") { videos(first: 10, type: ARCHIVE) { edges { node { id title lengthSeconds createdAt status '
         'game { name } moments(momentRequestType: VIDEO_CHAPTER_MARKERS) { edges { node { positionMilliseconds '
         'details { ... on GameChangeMomentDetails { game { name } } } } } } } } } '
         'clips(first: 50, criteria:{period: LAST_WEEK, sort: VIEWS_DESC}) { edges { node { viewCount durationSeconds '
         'videoOffsetSeconds video { id } } } } } }' % login)
    user = (_gql(q).get("data") or {}).get("user") or {}
    vods = []
    for e in ((user.get("videos") or {}).get("edges") or []):
        n = e["node"]
        if n.get("status") == "RECORDED" and ended(_ts(n["createdAt"]), float(n.get("lengthSeconds") or 0)) > since:
            vods.append({"id": n["id"], "title": n.get("title", ""), "duration": float(n.get("lengthSeconds") or 0),
                         "created": _ts(n["createdAt"]), "url": f"https://www.twitch.tv/videos/{n['id']}",
                         "chapters": _chapters(n)})
    clips = [e["node"] for e in ((user.get("clips") or {}).get("edges") or []) if e["node"].get("video")]
    return vods, clips


class YouTubeBlocked(RuntimeError):
    """YouTube wants a sign-in before it hands out videos. Goes away by itself, usually within a day.
    `found`: the videos it did answer for before refusing."""
    found: list = []


def _youtube_v(full: dict) -> dict:
    return {"id": full["id"], "title": full.get("title") or "", "duration": float(full.get("duration") or 0),
            "created": float(full.get("timestamp") or 0), "url": f"https://www.youtube.com/watch?v={full['id']}",
            "heatmap": [[float(h["start_time"]), float(h["end_time"]), float(h["value"])] for h in full.get("heatmap") or []]}


def youtube_video(url: str) -> tuple[dict, dict]:
    """One video by its link: (channel, video) as clip_vod() takes them."""
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as y:
        full = y.extract_info(url, download=False)
    login = (full.get("uploader_id") or full.get("channel_id") or "youtube").lstrip("@")
    return {"platform": "youtube", "login": login}, _youtube_v(full)


def of_show(show: str, full: dict) -> bool:
    """Is this video an episode of the show? Its name is in the title or opens the description (further
    down, channels link to their other shows)."""
    return not show or show.lower() in f"{full.get('title') or ''}\n{(full.get('description') or '')[:300]}".lower()


_yt_ended: dict[str, float] = {}      # video -> when it ended. Asking for every old video at every check gets this PC blocked
_yt_known: dict[str, dict] = {}       # video -> its details, so a check that was refused halfway goes on where it stopped


def youtube_vods(handle: str, since: float, seen: set | None = None, campaign: str = "", show: str = "") -> list[dict]:
    """Finished videos on a YouTube channel newer than `since`: uploads (/videos) AND past live
    streams (/streams). Flat listings have no dates, so each new candidate is looked up once
    for its real upload time and its "most replayed" heatmap (a viewer signal for the scout)."""
    import yt_dlp
    base = f"https://www.youtube.com/channel/{handle}" if handle.startswith("UC") else f"https://www.youtube.com/@{handle.lstrip('@')}"
    entries, ids, listed, problem = [], set(), 0, ""
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True,
                           "playlistend": 40 if show and since < time.time() - 10 * 86400 else 10}) as y:
        for tab in ("/videos", "/streams"):
            try:
                info = y.extract_info(base + tab, download=False)
            except Exception as e:          # a channel without a streams (or videos) tab
                log.info("youtube %s%s: %s", handle, tab, str(e)[:120])
                problem = str(e)[:150]
                continue
            listed += 1
            for e in info.get("entries") or []:
                if e.get("id") and e["id"] not in ids and e.get("live_status") not in ("is_live", "is_upcoming"):
                    ids.add(e["id"])
                    entries.append(e)
    if not listed:          # no internet, or YouTube didn't answer: that isn't "nothing new"
        raise RuntimeError(f"couldn't read the channel's videos on YouTube ({problem})")
    out, answered, failed = [], 0, ""
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as y:
        for e in entries:
            if seen and f"youtube:{e['id']}:{campaign}" in seen or 0 < _yt_ended.get(e["id"], 0) <= since:
                continue
            full = _yt_known.get(e["id"])
            try:
                full = full or y.extract_info(f"https://www.youtube.com/watch?v={e['id']}", download=False)
            except Exception as err:
                if "not a bot" in str(err):       # every other video would be refused too: stop, and don't count this as checked
                    blocked = YouTubeBlocked("YouTube is refusing this PC's downloads for now (its \"not a bot\" check). "
                                             "Loose Cut tries again at the next check")
                    blocked.found = out
                    raise blocked from err
                log.info("youtube %s: %s", e["id"], str(err)[:120])
                failed = str(err)[:150]
                continue
            answered += 1
            _yt_known[e["id"]] = {k: full.get(k) for k in ("id", "title", "description", "duration", "timestamp", "heatmap")}
            created = float(full.get("timestamp") or 0)
            if created:
                _yt_ended[e["id"]] = ended(created, float(full.get("duration") or 0))
            if (created and _yt_ended[e["id"]] <= since) or not of_show(show, full):
                continue
            v = _youtube_v({**full, "id": e["id"]})
            out.append({**v, "title": v["title"] or e.get("title", ""), "duration": v["duration"] or float(e.get("duration") or 0)})
    if failed and not answered:
        raise RuntimeError(f"YouTube answered for none of the channel's videos ({failed})")
    return out


def kick_vods(slug: str, since: float) -> list[dict]:
    from curl_cffi import requests
    r = requests.get(f"https://kick.com/api/v2/channels/{slug}/videos", impersonate="chrome", timeout=20)
    r.raise_for_status()
    out = []
    for v in r.json() or []:
        video = v.get("video") or {}
        created = _ts((v.get("created_at") or "").replace(" ", "T")) if v.get("created_at") else 0
        if v.get("is_live") or not video.get("uuid") or ended(created, float(v.get("duration") or 0) / 1000) <= since:
            continue
        out.append({"id": video["uuid"], "title": v.get("session_title", ""), "duration": float(v.get("duration") or 0) / 1000,
                    "created": created, "url": f"https://kick.com/video/{video['uuid']}", "m3u8": v.get("source")})
    return out


# ----------------------------------------------------------------------------- picking moments
def pick_moments(platform: str, v: dict, clips: list[dict], top: int, workdir: Path,
                 allowed: list[tuple[float, float]] | None = None, avoid: tuple = ()) -> tuple[list[dict], list]:
    """[{"at", "score", "viewer_clips"}], plus the chat replay (for top_chat).

    `allowed`: only pick moments inside these (start, end) ranges, e.g. the campaign's game.
    """
    chat: list = []
    if platform == "twitch":
        chat = vod.twitch_chat(v["id"])
    elif platform == "youtube":
        chat = _youtube_chat(v["url"], workdir)
    duration = v["duration"] or (max((t for t, _, _ in chat), default=0) + 30)

    scored: list[tuple[float, float]] = []
    if len(chat) > 200:
        scored = vod.score_with_chat(chat, [], duration)
    # clips viewers made of this VOD: strong evidence; boost around their offsets
    vc = [c for c in clips if (c.get("video") or {}).get("id") == v["id"] and c.get("videoOffsetSeconds") is not None]
    for c in vc:
        at = float(c["videoOffsetSeconds"]) + float(c.get("durationSeconds") or 30) * 0.6
        scored.append((at, 8.0 + min(c.get("viewCount", 0), 5000) / 500))
    if len(scored) < top and platform != "twitch":       # no chat replay: fall back to the audio
        scored += _audio_scores(platform, v, workdir)
    if allowed is not None:
        scored = [(at, s) for at, s in scored if any(a <= at <= b for a, b in allowed)]
        vc = [c for c in vc if any(a <= float(c["videoOffsetSeconds"]) <= b for a, b in allowed)]
    scored = [(at, sc) for at, sc in scored if all(abs(at - x) > AVOID for x in avoid)]
    picks = vod.pick(scored, top, 90, duration)
    moments = []
    for at, score in picks:
        n = sum(1 for c in vc if abs(float(c["videoOffsetSeconds"]) - at) < 60)
        moments.append({"at": at, "score": round(score, 2), "viewer_clips": n})
    return moments, chat


def _youtube_chat(url: str, workdir: Path) -> list:
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "writesubtitles": True,
            "subtitleslangs": ["live_chat"], "outtmpl": str(workdir / "%(id)s.%(ext)s")}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(url, download=True)
    f = ((info.get("requested_subtitles") or {}).get("live_chat") or {}).get("filepath")
    return vod.parse_youtube_replay(Path(f)) if f and Path(f).exists() else []


def _audio_scores(platform: str, v: dict, workdir: Path) -> list:
    """Audio loudness of a small copy (audio-only or the lowest quality)."""
    if v.get("file"):
        loud = audio.analyze(Path(v["file"]), 0, timeout=1800)
        return vod.score_without_chat(loud, [], v["duration"])
    src = workdir / f"audio_{v['id']}.m4a"
    fmt = "bestaudio[abr<=160]/worstaudio/worst"
    subprocess.run(["yt-dlp", "-q", "--no-warnings", "-f", fmt, "-x", "--audio-format", "m4a", "-o", str(src), v["url"]],
                   check=True, capture_output=True, timeout=3600)
    loud = audio.analyze(src, 0, timeout=1800)
    src.unlink(missing_ok=True)
    return vod.score_without_chat(loud, [], v["duration"] or (loud[-1][0] if loud else 0))


YT_PIECES = 6            # 20-minute pieces watched of a long YouTube stream: six hours would eat a day of free quota


def youtube_pieces(parts: list, v: dict, most: int) -> list:
    """The most replayed pieces; without that signal, pieces spread evenly over the stream."""
    if len(parts) <= most:
        return parts
    heat = [((a + b) / 2, value) for a, b, value in v.get("heatmap") or []]
    if heat:
        return fullcam.best_pieces(parts, heat, [], most)
    return [parts[int((i + 0.5) * len(parts) / most)] for i in range(most)]


def scout_moments(store, key: str, ch: dict, camp: dict, v: dict, clips: list, top: int,
                  allowed, on_status, avoid: tuple = (), min_score: int | None = None) -> tuple[list[dict], list]:
    """The director watches the (game) parts of the stream and picks the moments itself."""
    from studio import scan
    solo = bool(camp.get("full_camera")) and ch["platform"] == "twitch"
    chat = vod.twitch_chat(v["id"]) if ch["platform"] == "twitch" and not solo else []
    ranges = allowed if allowed is not None else [(0.0, v["duration"])]
    mine = [c for c in clips if (c.get("video") or {}).get("id") == v["id"] and c.get("videoOffsetSeconds") is not None]
    if solo:
        on_status(f"looking for the full-camera parts of {ch['login']}'s stream")
        ranges = fullcam.intersect(allowed, fullcam.ranges(store, key, v))
        parts = scan.chunks(ranges)
        pieces = fullcam.best_pieces(parts, fullcam.chat_speed(v["id"], parts), mine, fullcam.MAX_PIECES * (2 if avoid else 1))     # "find more" looks further
        found = scan.scan_vod(store, key, v, ranges, camp, ch["login"], chat, clips, on_status, pieces)
    else:
        pieces = youtube_pieces(scan.chunks(ranges), v, YT_PIECES * (2 if avoid else 1)) if ch["platform"] == "youtube" else None
        found = scan.scan_vod(store, key, v, ranges, camp, ch["login"], chat, clips, on_status, pieces)
    far = lambda at: all(abs(at - x) > AVOID for x in avoid)       # not a moment that's already a clip
    floor = scan.MIN_SCORE if min_score is None else min_score
    good = sorted((m for m in found if m["score"] >= floor and far(m["at"])), key=lambda m: -m["score"])[:top]
    log.info("scout found %d moments in %s (%d good enough)", len(found), v["id"], len(good))
    # Safety net: the clips viewers made most are real evidence. If the scout passed over one,
    # still hand it to the editing director, which watches it properly and can turn it down.
    vc = sorted((c for c in mine if int(c.get("viewCount") or 0) >= VIEWER_CLIP_MIN_VIEWS), key=lambda c: -int(c.get("viewCount") or 0))
    for c in vc[:2]:
        at = float(c["videoOffsetSeconds"]) + float(c.get("durationSeconds") or 30) * 0.6
        inside = ranges is None or any(a <= at <= b for a, b in ranges)
        if inside and far(at) and all(abs(at - m["at"]) > 45 for m in good):
            good.append({"start": float(c["videoOffsetSeconds"]), "at": at,
                         "end": float(c["videoOffsetSeconds"]) + float(c.get("durationSeconds") or 30),
                         "score": scan.MIN_SCORE, "what": f"viewers clipped this ({c.get('viewCount')} views); the scout didn't pick it",
                         "why": "viewer clip"})
    # YouTube's "most replayed" peaks are the same kind of evidence for uploaded videos
    for a, b, value in heatmap_peaks(v.get("heatmap") or [], 2):
        at = (a + b) / 2
        inside = any(x <= at <= y for x, y in ranges)
        if inside and far(at) and all(abs(at - m["at"]) > 45 for m in good):
            good.append({"start": max(0.0, a - 15), "at": at, "end": b + 10, "score": scan.MIN_SCORE,
                         "what": f"one of the most replayed parts of the video (replay level {value:.2f}); the scout didn't pick it",
                         "why": "most replayed"})
    out = []
    for m in sorted(good, key=lambda m: m["at"]):
        n = sum(1 for c in clips if (c.get("video") or {}).get("id") == v["id"]
                and abs(float(c.get("videoOffsetSeconds") or -999) - m["at"]) < 60)
        out.append({**m, "viewer_clips": n, "scout": {"what": m["what"], "why": m["why"], "score": m["score"]}})
    return out, chat


def heatmap_peaks(heatmap: list, n: int, min_value: float = 0.5, skip_edges: float = 20.0) -> list:
    """The n strongest "most replayed" spots, at least a minute apart. The very start of a video
    always peaks (everyone watches the intro), so the first `skip_edges` seconds don't count."""
    peaks = []
    for a, b, value in sorted(heatmap, key=lambda h: -h[2]):
        if value < min_value or a < skip_edges:
            continue
        if all(abs((a + b) / 2 - (x + y) / 2) > 60 for x, y, _ in peaks):
            peaks.append((a, b, value))
        if len(peaks) >= n:
            break
    return peaks


def window(m: dict) -> tuple[float, float]:
    """Which part of the stream to download for a moment: the scout's setup..reaction with room
    for the director to trim (30-100 s), or the fixed window around a chat spike."""
    at = m["at"]
    if "start" not in m:
        return max(0.0, at - PRE), at + POST
    # generous room both sides: the scout's times are from a tiny low-fps copy and can be off by
    # several seconds, and the director needs the whole setup and the whole reaction to cut well
    start, stop = min(m["start"], at - 5) - 20, max(m["end"], at + 5) + 25
    if stop - start > 150:
        start, stop = max(start, at - 80), min(stop, max(start, at - 80) + 150)
    if stop - start < 50:
        pad = (50 - (stop - start)) / 2
        start, stop = start - pad, stop + pad
    return max(0.0, start), stop


# ----------------------------------------------------------------------------- main
def list_vods(ch: dict, since: float, seen: set, campaign: str) -> tuple[list[dict], list]:
    if ch["platform"] == "twitch":
        return twitch_vods(ch["login"], since)
    if ch["platform"] == "youtube":
        return youtube_vods(ch["login"], since, seen, campaign, ch.get("show") or ""), []
    if ch["platform"] == "kick":
        return kick_vods(ch["login"], since), []
    return [], []


def clipped_at(store, campaign: str, platform: str, vod_id: str) -> list[float]:
    """Where in this stream the campaign already has clips (from the clip file names)."""
    out = []
    for c in store.clips(limit=5000):
        name = Path(c["src_path"]).stem.replace("_long", "")
        if c["campaign"] == campaign and name.startswith(f"{platform}_{vod_id}_"):
            try:
                out.append(float(name.rpartition("_")[2]))
            except ValueError:
                pass
    return out


def clip_vod(store, camp: dict, ch: dict, v: dict, clips: list, top: int, on_status=lambda s: None,
             avoid: tuple = (), min_score: int | None = None) -> int:
    """Pick the best moments of one finished stream and download them as new clips. Returns how many."""
    key = f"{ch['platform']}:{ch['login']}"
    allowed = allowed_ranges(v, camp.get("games") or [])
    if allowed is not None and not allowed:
        log.info("skipping %s %s: not one of %s", key, v["title"][:50], camp["games"])
        return 0
    on_status(f"finding the best moments in {key}: {v['title'][:50]}")
    s = store.settings()
    if ch["platform"] == "twitch":       # before spending Gemini requests on it
        media_url(v["url"])               # raises NoPicture
    supplied = ch["platform"] == footage.PLATFORM
    if s.get("director") == "gemini" and s.get("gemini_api_key") and ch["platform"] in ("twitch", "kick", "youtube", footage.PLATFORM):
        moments, chat = scout_moments(store, s["gemini_api_key"], ch, camp, v, clips, top, allowed, on_status, avoid, min_score)
    else:
        if supplied:
            footage.download(store, v, on_status)
        with tempfile.TemporaryDirectory() as tmp:
            moments, chat = pick_moments(ch["platform"], v if not supplied else {**v, "file": str(footage.local(store, v))}, clips, top, Path(tmp), allowed, avoid)
    m3u8 = (v.get("m3u8") or media_url(v["url"])) if moments and ch["platform"] != "youtube" and not supplied else None
    reel = footage.local(store, v) if supplied else None
    have = {Path(c["src_path"]).name for c in store.clips(limit=5000) if c["campaign"] == camp["name"]}
    clips_dir = store.root / "clips"
    n = 0
    for i, m in enumerate(moments, 1):
        out = clips_dir / f"{ch['platform']}_{v['id']}_{int(m['at'])}.mp4"
        if out.name in have:      # an interrupted run already got this one
            continue
        on_status(f"downloading moment {i}/{len(moments)} from {key}")
        start, stop = window(m)
        if ch["platform"] == "youtube":   # DASH, not HLS: let yt-dlp cut it
            real_start = _ytdlp_section(v["url"], start, stop, out)
        elif supplied:
            real_start = footage.cut(reel if reel.exists() else footage.media_url(v["url"]), start, min(stop, v["duration"]), out)
        else:
            real_start = hls_section(m3u8, start, stop, out)
        sig = {"z_hype": min(m["score"], 30), "top_chat": top_chat(chat, m["at"]) if chat else []}
        meta = {"moment_offset": round(m["at"] - real_start, 2), "signals": sig, "score": m["score"],
                "viewer_clips": m["viewer_clips"], "vod": v["url"], "vod_time": round(m["at"], 1),
                "vod_title": v["title"], "clip_start": round(real_start, 2)}
        if supplied:
            meta["names"] = footage.names_in(" | ".join(str(x.get("what") or "") for x in moments))
        if m.get("scout"):     # what the scout saw, in this clip's own time
            meta["scout"] = {**m["scout"], "start": round(m["start"] - real_start, 1),
                             "peak": round(m["at"] - real_start, 1), "end": round(m["end"] - real_start, 1)}
        n += 1 if store.add_clip(camp["name"], str(out), key, "vod", None, meta) else 0
    if supplied:
        reel.unlink(missing_ok=True)      # 680 MB; anything needed later is cut from the link
    return n


YT_FIRST_DAYS = 10


def sweep(store, max_age_days: float = 3.0, on_status=lambda s: None) -> dict:
    """Check every streamer in active campaigns once. Returns {"new_clips", "vods", "errors"}."""
    result = {"new_clips": 0, "vods": 0, "errors": []}
    seen = set(store.seen_vods())
    for camp in store.campaigns():
        if not camp["active"]:
            continue
        top = int(camp.get("clips_per_stream") or 5)
        try:
            supplied, problems = footage.next_reels(store, camp, seen)
            result["errors"] += [f"{camp['name']}: {p}" for p in problems]
            for v in supplied:
                result["new_clips"] += clip_vod(store, camp, v["channel"], v, [], top, on_status)
                store.mark_vod(footage.key(v["id"], camp))
                result["vods"] += 1
        except gemini_director.DirectorWait as e:       # the reel stays on disk and is scouted at the next check
            log.info("%s: next game waits for Gemini: %s", camp["name"], str(e)[:160])
        except Exception as e:
            log.exception("supplied footage failed for %s", camp["name"])
            result["errors"].append(f"{camp['name']}: {type(e).__name__}: {str(e)[:200]}")
        for ch in camp["channels"]:
            key = f"{ch['platform']}:{ch['login']}"
            since = time.time() - max_age_days * 86400
            last = store.last_sweep(key)
            if ch["platform"] != "youtube":
                since = max(last, since)
            else:       # YouTube sometimes refuses for days: back to the last check that worked, or YT_FIRST_DAYS if none did. Finished ones are in `seen`
                since = max(min(since, last or 0), min(since, time.time() - YT_FIRST_DAYS * 86400))
            try:
                on_status(f"checking {key} for finished streams")
                blocked = None
                try:
                    vods, clips = list_vods({**ch, "show": camp.get("show")}, since, seen, camp["name"])
                except YouTubeBlocked as e:
                    vods, clips, blocked = e.found, [], e
                for v in vods:
                    vkey = f"{ch['platform']}:{v['id']}:{camp['name']}"
                    if vkey in seen:
                        continue
                    try:
                        result["new_clips"] += clip_vod(store, camp, ch, v, clips, top, on_status)
                    except NoPicture as e:
                        log.warning("skipping a stream: %s", e)
                        result["errors"].append(f"{key}: skipped '{v['title'][:40]}', it only has sound")
                        continue
                    store.mark_vod(vkey)
                    result["vods"] += 1
                if blocked:
                    raise blocked
                store.set_last_sweep(key, time.time())
            except Exception as e:
                log.exception("sweep failed for %s", key)
                result["errors"].append(f"{key}: {type(e).__name__}: {str(e)[:200]}")
    return result


def more(store, campaign: str, want: int = 3, days: float = 14.0, on_status=lambda s: None) -> dict:
    """"Find more clips": up to `want` new clips for one campaign, newest streams first.
    Streams already checked give their next-best moments (the scout's notes are cached, so this
    costs no Gemini requests); streams from further back that were never checked get scouted."""
    from studio import scan
    camp = store.campaign(campaign)
    if not camp:
        raise ValueError(f"no campaign {campaign!r}")
    result = {"new_clips": 0, "vods": 0, "errors": []}
    seen = set(store.seen_vods())
    found = []
    if camp.get("footage"):
        supplied, problems = footage.reels(store, camp)
        result["errors"] += problems
        # reels already looked at first: their next-best moments are known and cost nothing
        supplied.sort(key=lambda v: not any(footage.key(i, camp) in seen for i in v["ids"]))
        found += [(v, v["channel"], []) for v in supplied]
    for ch in camp["channels"]:
        key = f"{ch['platform']}:{ch['login']}"
        try:
            on_status(f"looking for more in {key}")
            vods, clips = list_vods({**ch, "show": camp.get("show")}, time.time() - days * 86400, set(), camp["name"])
            found += [(v, ch, clips) for v in vods]
        except Exception as e:
            found += [(v, ch, []) for v in getattr(e, "found", [])]
            result["errors"].append(f"{key}: {type(e).__name__}: {str(e)[:200]}")
    for v, ch, clips in sorted(found, key=lambda x: -(x[0].get("created") or 0)):
        if result["new_clips"] >= want:
            break
        key = f"{ch['platform']}:{ch['login']}"
        vkey = f"{ch['platform']}:{v['id']}:{camp['name']}"
        done = tuple(clipped_at(store, camp["name"], ch["platform"], v["id"]))
        try:
            n = clip_vod(store, camp, ch, v, clips, want - result["new_clips"], on_status, avoid=done,
                         min_score=scan.MIN_SCORE - 1 if vkey in seen else None)    # checked before: the next-best count too
        except NoPicture:
            continue
        except Exception as e:
            log.exception("find more failed for %s", v["id"])
            result["errors"].append(f"{key}: {type(e).__name__}: {str(e)[:200]}")
            continue
        result["new_clips"] += n
        result["vods"] += 1
        store.mark_vod(vkey)
    return result


YT_FULL = "bv*[height<=1080][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b"


def _ytdlp_section(url: str, start: float, end: float, out: Path) -> float:
    """Just [start, end] of a YouTube video at up to 1080p. YouTube serves video and audio
    separately (the only combined format is 360p), so pick both and merge. Cuts are re-encoded
    at the exact times, so the moment lands where the scout said."""
    import sys
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmpl = str(Path(tmp) / "sec.%(ext)s")
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-f", YT_FULL,
                            "--download-sections", f"*{start:.1f}-{end:.1f}", "--force-keyframes-at-cuts",
                            "--merge-output-format", "mp4", "-o", tmpl, url],
                           capture_output=True, text=True, timeout=1200)
        files = list(Path(tmp).glob("sec.*"))
        if r.returncode != 0 or not files:
            raise RuntimeError(f"YouTube download failed: {(r.stderr or r.stdout)[-300:]}")
        shutil.move(str(files[0]), out)
    return start
