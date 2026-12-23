"""Footage the campaign supplies itself (highlight reels), instead of a streamer's channel.

NBA France hands out clipro.tv player links: one ~10 minute reel per game, usually twice, once in
16:9 and once already cropped to vertical by a system that follows the ball. The vertical one is
used. The links go in the campaign's `footage` list; every finished-streams check takes the next
reel that hasn't been clipped yet (top of the list first), but only while few clips are waiting for
the user, so 14 games don't become 60 clips in one night.

Reels are ~680 MB, so a reel is downloaded once in pieces (a dropped connection only repeats a
piece), scouted and cut from the local copy, and the copy is deleted afterwards. More footage for
one clip later on is cut straight from the link.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("footage")

PLATFORM = "footage"
PLAYER = "https://clipro.tv/player?publishJobID="
LOOKUP = "https://prod-eus2.clipro.tv/api/download/public/player/?publishjobid="
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36"}
PIECE = 16_000_000       # bytes per download request
BACKLOG = 8              # don't start the next reel while this many clips wait for an edit or a review


def is_footage(channel: str | None) -> bool:
    return str(channel or "").startswith(PLATFORM + ":")


# ----------------------------------------------------------------------------- links
def _job_id(s: str) -> str | None:
    """A clipro job id is base64 of a base64 text. Checked, so ordinary words aren't taken for one."""
    try:
        inner = base64.b64decode(s, validate=True)
        base64.b64decode(inner, validate=True)
        return s if len(inner) >= 24 else None
    except (binascii.Error, ValueError):
        return None


def job_ids(text: str) -> list[str]:
    """Every clipro job id in some text, in order, once. Pasted links are often glued together."""
    out = []
    for raw in re.findall(r"publishjobid=([^&\s\"'<>)]+)", re.sub(r"(?=https?://)", " ", text), re.I):
        jid = _job_id(urllib.parse.unquote(raw))
        if jid and jid not in out:
            out.append(jid)
    return out


def links(value) -> list[str]:
    """Clean player links from pasted text (or a list of links)."""
    text = " ".join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value or "")
    return [PLAYER + urllib.parse.quote(j, safe="") for j in job_ids(text)]


def lookup(jid: str) -> dict:
    """{"title", "media"} from clipro's public player."""
    req = urllib.request.Request(LOOKUP + urllib.parse.quote(jid, safe=""), headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)
    if not d.get("contentUrl"):
        raise RuntimeError("clipro has no video for this link")
    return {"title": d.get("contentTitle") or "Highlights", "media": d["contentUrl"]}


def media_url(page_url: str) -> str:
    ids = job_ids(page_url)
    if not ids:
        raise ValueError("not a clipro link")
    return lookup(ids[0])["media"]


def _probe(media: str) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
                        "-of", "json", media], capture_output=True, text=True, timeout=90)
    d = json.loads(r.stdout or "{}")
    if not d.get("streams"):
        raise RuntimeError(f"can't read the video: {r.stderr[-200:]}")
    return {"width": d["streams"][0]["width"], "height": d["streams"][0]["height"], "duration": float(d["format"]["duration"])}


def _short(jid: str) -> str:
    return hashlib.sha1(jid.encode()).hexdigest()[:12]


def reels(store, camp: dict) -> tuple[list[dict], list[str]]:
    """The campaign's reels in list order, one per game (vertical preferred), and links that failed.
    What a link holds is remembered in studio_data/footage/links.json."""
    folder = store.root / "footage"
    folder.mkdir(exist_ok=True)
    memo_file = folder / "links.json"
    memo = json.loads(memo_file.read_text(encoding="utf-8")) if memo_file.exists() else {}
    ids = job_ids(" ".join(camp.get("footage") or []))
    errors: list[str] = []

    def ask(jid: str):
        try:
            found = lookup(jid)
            return jid, {**found, **_probe(found["media"])}, None
        except Exception as e:
            return jid, None, f"a footage link couldn't be read ({type(e).__name__}: {str(e)[:120]})"

    new = [j for j in ids if j not in memo]
    if new:
        with ThreadPoolExecutor(4) as pool:
            for jid, info, err in pool.map(ask, new):
                if info:
                    memo[jid] = info
                else:
                    errors.append(err)
        memo_file.write_text(json.dumps(memo, indent=1, ensure_ascii=False), encoding="utf-8")
    games: list[list[tuple[str, dict]]] = []
    for jid in ids:
        info = memo.get(jid)
        if not info:
            continue
        same = next((g for g in games if _same_game(g[0][1], info)), None)
        if same:
            same.append((jid, info))
        else:
            games.append([(jid, info)])
    out = []
    for g in games:
        jid, info = next((x for x in g if x[1]["height"] > x[1]["width"]), g[0])
        # one id per game whichever of its links is listed, so adding the second link later doesn't clip it twice
        out.append({"id": _short(jid), "ids": [_short(j) for j, _ in g], "title": info["title"], "duration": info["duration"],
                    "created": 0.0, "url": PLAYER + urllib.parse.quote(jid, safe=""), "media": info["media"],
                    "channel": {"platform": PLATFORM, "login": game_slug(info["title"])}})
    return out, errors


def names_in(text: str) -> list[str]:
    """Player and team names in the scout's notes: whisper spells names right when it's told to expect them."""
    return list(dict.fromkeys(re.findall(r"[A-ZÀ-Ý][\w'’-]+(?: [A-ZÀ-Ý][\w'’-]+)+", text)))[:25]


def _same_game(a: dict, b: dict) -> bool:
    """Same teams and about the same length. The wide and the vertical version can differ by some seconds;
    two reels of the same shape have to match closely (the teams may simply have met twice)."""
    shapes_differ = (a["height"] > a["width"]) != (b["height"] > b["width"])
    return a["title"] == b["title"] and abs(a["duration"] - b["duration"]) < (15 if shapes_differ else 1.5)


def game_slug(title: str) -> str:
    """'Boston Celtics vs. San Antonio Spurs - Game Highlights' -> 'boston-celtics-vs-san-antonio-spurs'"""
    return re.sub(r"[^a-z0-9]+", "-", title.lower().split(" - ")[0]).strip("-") or "highlights"


def next_reels(store, camp: dict, seen: set) -> tuple[list[dict], list[str]]:
    """The one reel to clip now, or none: all done, or enough clips are waiting already (approved ones still in line to be posted count)."""
    if not camp.get("footage"):
        return [], []
    waiting = sum(1 for c in store.clips("queued,editing,review,approved", limit=5000) if c["campaign"] == camp["name"])
    if waiting >= BACKLOG:
        return [], []
    found, errors = reels(store, camp)
    todo = [v for v in found if not any(key(i, camp) in seen for i in v["ids"])]
    return todo[:1], errors


def key(vid: str, camp: dict) -> str:
    return f"{PLATFORM}:{vid}:{camp['name']}"


# ----------------------------------------------------------------------------- who plays
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams"


def _json(url: str) -> dict:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        return json.load(r)


def rosters(store, title: str) -> dict[str, dict[str, str]]:
    """{team: {jersey number: player}} for the NBA teams in a reel's title. The director mixes up players
    without it (it once turned a correct Dylan Harper into Stephon Castle). {} if it can't be found."""
    memo_file = store.root / "footage" / "rosters.json"
    try:
        memo = json.loads(memo_file.read_text(encoding="utf-8")) if memo_file.exists() else {}
        out, changed = {}, False
        teams = memo.get("teams") or {}
        if not teams:
            teams = {t["team"]["displayName"]: t["team"]["id"] for t in _json(ESPN)["sports"][0]["leagues"][0]["teams"]}
            memo["teams"], changed = teams, True
        for name, tid in teams.items():
            if name.lower() not in title.lower():
                continue
            have = memo.get(name) or {}
            if time.time() - have.get("at", 0) > 3 * 86400:
                try:
                    have = {"at": time.time(), "players": {a.get("jersey") or "?": a["displayName"] for a in _json(f"{ESPN}/{tid}/roster")["athletes"]}}
                    memo[name], changed = have, True
                except Exception as e:
                    log.warning("no fresh roster for %s: %s", name, e)
            if have.get("players"):
                out[name] = have["players"]
        if changed:
            memo_file.parent.mkdir(exist_ok=True)
            memo_file.write_text(json.dumps(memo, indent=1, ensure_ascii=False), encoding="utf-8")
        return out
    except Exception as e:
        log.warning("no rosters for %s: %s", title, e)
        return {}


def roster_text(found: dict) -> str:
    return "\n".join(f"{team}: " + ", ".join(f"#{n} {p}" for n, p in players.items()) for team, players in found.items())


def players(found: dict) -> list[str]:
    return [p for team in (found or {}).values() for p in team.values()]


def plain(s: str) -> str:
    s = "".join(c for c in unicodedata.normalize("NFD", s.lower()) if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.replace("'", "").replace("’", "")).strip()


def named(text: str, found: dict) -> list[str]:
    """Roster players a text names, by full name, or by a last name only one of them has."""
    everyone, t = players(found), f" {plain(text)} "
    last = lambda p: plain(p).removesuffix(" jr").split(" ", 1)[-1]
    count = Counter(last(p) for p in everyone)
    return [p for p in everyone if f" {plain(p)} " in t or (count[last(p)] == 1 and f" {last(p)} " in t)]


# ----------------------------------------------------------------------------- video
def local(store, v: dict) -> Path:
    return store.root / "footage" / f"{v['id']}.mp4"


def download(store, v: dict, on_status=lambda s: None) -> Path:
    """The whole reel, in pieces that are kept, so a dropped connection carries on where it stopped."""
    dest = local(store, v)
    if dest.exists():
        return dest
    media = lookup(job_ids(v["url"])[0])["media"]        # fresh: the stored address can be old
    with urllib.request.urlopen(urllib.request.Request(media, headers={**UA, "Range": "bytes=0-0"}), timeout=30) as r:
        size = int(r.headers["Content-Range"].rpartition("/")[2])
    parts = dest.with_suffix(".parts")
    parts.mkdir(parents=True, exist_ok=True)
    todo = [(i, a, min(a + PIECE, size) - 1) for i, a in enumerate(range(0, size, PIECE))]

    def piece(p):
        i, a, b = p
        f = parts / f"{i:04d}"
        if f.exists() and f.stat().st_size == b - a + 1:
            return
        for wait in (3, 10, 30, 60, None):
            try:
                req = urllib.request.Request(media, headers={**UA, "Range": f"bytes={a}-{b}"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = r.read()
                if len(data) != b - a + 1:
                    raise ConnectionError("the download was cut off")
                f.write_bytes(data)
                return
            except Exception:
                if wait is None:
                    raise
                time.sleep(wait)

    done = 0
    with ThreadPoolExecutor(4) as pool:
        for _ in pool.map(piece, todo):
            done += 1
            on_status(f"downloading {v['title'][:50]}: {100 * done // len(todo)}%")
    tmp = dest.with_suffix(".joining")
    with open(tmp, "wb") as out:
        for i, _, _ in todo:
            with open(parts / f"{i:04d}", "rb") as f:
                shutil.copyfileobj(f, out)
    tmp.replace(dest)
    shutil.rmtree(parts, ignore_errors=True)
    return dest


def cut(src: str | Path, start: float, stop: float, out: Path) -> float:
    """Exactly [start, stop] of a reel (local file or link), near-lossless. Returns the start."""
    out.parent.mkdir(parents=True, exist_ok=True)
    start = max(0.0, start)
    r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{start:.2f}", "-t", f"{stop - start:.2f}",
                        "-i", str(src), "-c:v", "libx264", "-preset", "veryfast", "-crf", "15", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)], capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"cutting the footage failed: {r.stderr[-300:]}")
    return start
