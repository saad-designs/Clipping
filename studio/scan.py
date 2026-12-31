"""The director watches the whole stream to pick the moments (instead of trusting chat spikes).

Small streamers have small chats: a "spike" of 6 messages is noise, and viewer clips are rare.
So for each finished stream we download a tiny 160p copy of the parts that show the campaign's
game, cut it into ~12-minute pieces, and have Gemini watch and listen to each piece and list
every moment worth a Short, with a reason and an honest score. Chat activity and viewer clips
are passed along as hints, not as the decision.

Results are cached per stream (studio_data/scans/), piece by piece, so a dropped connection or a
closed laptop resumes where it stopped instead of starting over.
"""
from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

from studio import footage
from studio import gemini_director as gd

log = logging.getLogger("scan")

CHUNK = 1200.0       # seconds of stream per request (~8 MB at the tiny size: under the 20 MB inline limit)
MAX_BYTES = 10_000_000   # a slow connection can't get more than this up before the request times out
MIN_SCORE = 6        # the scout's score a moment needs before we download it in full quality
OVERLAP = 45.0       # pieces overlap so a moment on the boundary isn't cut in half
LOW_FORMAT = "160p/worst[height>=140][vcodec!=none]/worst[vcodec!=none]"

SCAN_SCHEMA = {
    "type": "object",
    "required": ["summary", "moments"],
    "properties": {
        "summary": {"type": "string", "description": "one or two sentences: what happens in this part of the stream"},
        "moments": {"type": "array", "description": "every moment in this video that could be a great Short; empty if none",
                    "items": {"type": "object", "required": ["start", "peak", "end", "what", "why", "score"],
                              "properties": {
                                  "start": {"type": "string", "description": "MM:SS from the start of THIS video where the setup begins (the first sentence or action you need to get the moment), e.g. \"07:42\""},
                                  "peak": {"type": "string", "description": "MM:SS of the payoff / biggest reaction"},
                                  "end": {"type": "string", "description": "MM:SS when the reaction has fully landed, before the next part of the video starts (be generous rather than early)"},
                                  "what": {"type": "string", "description": "what happens, concretely"},
                                  "why": {"type": "string", "description": "why a stranger scrolling would stop and watch to the end"},
                                  "score": {"type": "integer", "description": "1-10, strict: 5 = fine, 7 = good Short, 9+ = could go viral"},
                              }}},
    },
}

SCAN_SYSTEM = """You are the clip scout for a short-form clipping channel. You watch and listen to a piece of a finished livestream or an uploaded YouTube video (low resolution, that's expected) and find the moments that would make great vertical Shorts/Reels for strangers who have never heard of this creator. For an already-edited YouTube video, look for moments that stand on their own in under a minute: a payoff, a reaction, a great line. Skip intros, sponsor reads, "subscribe" asks and outros.

What makes a moment worth clipping (from strongest):
- a genuine big reaction: screaming, crying laughing, rage, shock, panic, that the viewer can see and hear
- something funny the streamer says or does: a great line, a roast, a bit, comedic timing, irony (e.g. bragging right before failing)
- a surprising or chaotic game event WITH the streamer reacting to it
- a short self-contained story: setup -> payoff -> reaction, understandable without context
NOT worth clipping: ordinary gameplay, driving around, menus, loading, cutscenes the streamer watches quietly, mumbling, reading chat with no punchline, moments that need context to be funny.

The best moments start strong: within the first two sentences a stranger already hears something odd, bold, tense or funny, and the payoff follows within about 20 seconds. A moment with a slow start scores at most 6, however good the ending.

Be strict. Most minutes of a stream have nothing. It's fine to return no moments. Only list a moment you'd stake your channel on; score honestly (5 = okay, 7 = good, 9+ = rare). Times are seconds from the start of the video you're given. A good Short moment is usually 15-60 seconds from setup to landed reaction. Write every time as MM:SS from the start of this video (e.g. "07:42"), never as minutes with a decimal point. Follow the campaign brief (it says what content counts). Leave out moments where the streamer's camera is frozen, off, or clearly out of sync with their voice."""


REEL_SYSTEM = """You are the clip scout for a sports short-form channel. You get a highlight reel of ONE game (about ten minutes, plays already cut back to back, with commentary) and pick the parts that make the best vertical Shorts, 12-40 seconds each, for fans scrolling on their phone.

Every play in the reel is already a highlight, so "a nice basket" is not enough. Look for (strongest first):
- a play people replay: a poster dunk, a huge block, an ankle breaker, a buzzer beater, a shot from very far, a no-look assist
- the decisive minutes of a close game: lead changes, the tying shot, the winner, the last seconds
- one player taking over: two to four of their plays close together in the reel that belong together
- a play where the commentators or the crowd explode
A moment can be one play (with its replay and the reaction) or a run of plays that follow each other in the reel and tell one story. The start must be the beginning of the strong play itself: no walking the ball up, no free throws, no dead time before it.
Leave out injuries, fights and arguments as the subject, betting, and plays you can't see clearly.

Get the facts right: read the score graphic and jersey numbers, listen to the names the commentators say, and write in `what` who does what, for which team, at which score and period. If you can't tell who it is, say "unknown player" instead of guessing.
Score honestly: 5 = ordinary basket, 7 = good Short, 9+ = the play everyone talks about the next day. Return 4-10 moments that don't overlap. Follow the campaign brief. Write every time as MM:SS from the start of this video."""


FULL_CAMERA = ("\n\nHARD RULE: only moments where one camera picture of the streamer fills the whole frame from start to end. "
               "Leave out anything where a game, web page, post or video is on screen, even with the streamer in a corner. "
               "The moment must be about the streamer: they talk, react or do something, and it makes sense without seeing a screen.")


def low_url(page_url: str) -> str:
    from studio.sweep import media_url
    return media_url(page_url, LOW_FORMAT)


def tiny(src: Path, start: float | None = None, length: float | None = None, width: int = 256, fps: int = 2,
         crf: int = 34) -> bytes:
    """Smallest copy the model can still read: 256 px, 2 fps, mono 32 kbps audio. ~1 MB/min.
    `start`/`length`: take just that part of `src` (YouTube: pieces of one local low-res file)."""
    cut = ([] if start is None else ["-ss", f"{start:.2f}"]) + ([] if length is None else ["-t", f"{length:.2f}"])
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "t.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *cut, "-i", str(src), "-vf", f"scale={width}:-2,fps={fps}",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-c:a", "aac", "-b:a", "32k", "-ac", "1",
                        "-movflags", "+faststart", str(out)], check=True, capture_output=True, timeout=600)
        data = out.read_bytes()
    return data if len(data) <= MAX_BYTES or crf >= 42 else tiny(src, start, length, width, fps, crf + 3)     # sport compresses badly


YT_LOW = "160+139/269+233/bv*[height<=240]+ba/worst"      # 144p video + 48 kbps audio: ~1 MB a minute


def youtube_low(url: str, dest: Path) -> Path:
    """The whole YouTube video, tiny, for the scout (YouTube can't be fetched piece by piece like Twitch)."""
    import sys
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    tmpl = str(dest.with_suffix("")) + ".part-dl.%(ext)s"
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-f", YT_LOW, "--merge-output-format", "mp4",
                        "-o", tmpl, url], capture_output=True, text=True, timeout=3600)
    got = list(dest.parent.glob(dest.with_suffix("").name + ".part-dl.*"))
    got = [g for g in got if g.suffix == ".mp4"] or got
    if r.returncode != 0 or not got:
        raise RuntimeError(f"YouTube download failed: {(r.stderr or r.stdout)[-300:]}")
    got[0].replace(dest)
    return dest


def chunks(ranges: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out = []
    for a, b in ranges:
        t = a
        while t < b - 20:
            out.append((round(t, 1), round(min(b, t + CHUNK), 1)))
            t += CHUNK - OVERLAP
    return out


def hints(a: float, b: float, chat: list, viewer_clips: list, heatmap: list | None = None) -> str:
    """Chat activity per minute, viewer clips and YouTube's "most replayed" spots inside [a, b],
    in the piece's own time."""
    per_min = Counter(int((t - a) // 60) for t, _, _ in chat if a <= t < b)
    lines = []
    if per_min:
        avg = sum(per_min.values()) / max(1, (b - a) / 60)
        busy = [f"{m * 60:.0f}s: {n} msgs" for m, n in sorted(per_min.items()) if n >= max(3, 1.8 * avg)]
        lines.append(f"Chat: ~{avg:.0f} messages/minute on average. Busier minutes: {', '.join(busy) or 'none'}.")
    vc = [c for c in viewer_clips if a <= float(c.get("videoOffsetSeconds") or -1) < b]
    if vc:
        lines.append("Viewers made clips starting at: " + ", ".join(
            f"{float(c['videoOffsetSeconds']) - a:.0f}s ({c.get('viewCount', 0)} views)" for c in vc))
    hm = [(s, e, val) for s, e, val in heatmap or [] if a <= s < b and s >= 20]
    if hm:
        top = sorted(hm, key=lambda h: -h[2])[:4]
        lines.append("YouTube viewers rewatched these parts most (1.00 = the video's most replayed): " + ", ".join(
            f"{int(s - a) // 60:02d}:{int(s - a) % 60:02d} ({val:.2f})" for s, e, val in sorted(top)))
    return "\n".join(lines) or "No chat replay for this part."


def scan_piece(key: str, video: bytes, campaign: dict, streamer: str, hint: str, lessons: str = "",
               reel: str = "", roster: str = "") -> dict:
    prompt = (f"CAMPAIGN: {campaign.get('name')}\nBRIEF:\n{campaign.get('brief', '')}\n\n"
              f"STREAMER: {streamer} (pronoun: {campaign.get('pronoun') or 'they'})\n\n"
              f"HINTS (chat and viewer clips are weak signals for small streams; trust what you see and hear):\n{hint}")
    if reel:
        prompt = f"CAMPAIGN: {campaign.get('name')}\nBRIEF:\n{campaign.get('brief', '')}\n\nTHIS REEL: {reel}"
        if roster:
            prompt += f"\n\nROSTERS (jersey numbers; a number you read or a name you hear decides who it is)\n{roster}"
    if campaign.get("full_camera") and not reel:
        prompt += FULL_CAMERA
    if campaign.get("show") and not reel:
        prompt += gd.SHOW.format(show=campaign["show"])
    if lessons:
        prompt += "\n\nMOMENTS THE USER TURNED DOWN BEFORE (don't pick moments like these):\n" + lessons
    decision, model = gd.ask(key, video, prompt, schema=SCAN_SCHEMA, system=REEL_SYSTEM if reel else SCAN_SYSTEM)
    decision["_model"] = model
    return decision


def scan_vod(store, key: str, v: dict, ranges: list[tuple[float, float]], campaign: dict, streamer: str,
             chat: list, viewer_clips: list, on_status=lambda s: None, pieces: list | None = None) -> list[dict]:
    """All moments the scout found in the given parts of a VOD, in VOD time. Cached per piece."""
    cache_dir = store.root / "scans"
    cache_dir.mkdir(exist_ok=True)
    cache_file = cache_dir / f"{v['id']}.json"
    cache = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    url = None
    from studio import learn
    taught = learn.lessons(store, campaign.get("name", ""), area="moment") if campaign.get("name") else ""
    youtube = "youtube.com" in v.get("url", "")
    reel = v.get("channel") if footage.is_footage(f"{(v.get('channel') or {}).get('platform')}:") else None
    low = cache_dir / f"{v['id']}.low.mp4"
    pieces = chunks(ranges) if pieces is None else pieces
    found: list[dict] = []
    for i, (a, b) in enumerate(pieces, 1):
        k = f"{a:.0f}-{b:.0f}"
        if k not in cache:
            on_status(f"director is watching {streamer}'s {'video' if youtube else 'stream'}: part {i}/{len(pieces)}")
            if reel:
                src = footage.download(store, v, on_status)
                on_status(f"director is watching {v['title'][:50]}")
                real_a, video = a, tiny(src, a, b - a, width=320, fps=1)      # big enough to read the score
            elif youtube:
                youtube_low(v["url"], low)
                real_a, video = a, tiny(low, a, b - a)
            else:
                url = url or low_url(v["url"])
                with tempfile.TemporaryDirectory() as tmp:
                    from studio.sweep import hls_section
                    raw = Path(tmp) / "piece.mp4"
                    real_a = hls_section(url, a, b, raw)
                    video = tiny(raw)
            res = scan_piece(key, video, campaign, streamer, hints(real_a, b, chat, viewer_clips, v.get("heatmap")), taught,
                             **({"reel": v["title"], "roster": footage.roster_text(footage.rosters(store, v["title"]))} if reel else {}))
            cache[k] = {"offset": real_a, "summary": res.get("summary", ""), "moments": res.get("moments") or [],
                        "model": res.get("_model"), "at": time.time()}
            cache_file.write_text(json.dumps(cache, indent=1, ensure_ascii=False), encoding="utf-8")
            log.info("scanned %s %s: %d moments (%s)", v["id"], k, len(cache[k]["moments"]), cache[k]["model"])
        piece = cache[k]
        for m in piece["moments"]:
            try:
                off, length = float(piece["offset"]), b - a
                s, p, e = (mmss(m[k]) for k in ("start", "peak", "end"))
                if not (0 <= s <= p <= e <= length + 5) or e - s < 3:     # e.g. "19.4" meaning 19 min 40
                    log.info("dropping a moment with impossible times: %s", {k: m.get(k) for k in ("start", "peak", "end")})
                    continue
                found.append({"start": off + s, "at": off + p, "end": off + e,
                              "score": int(m["score"]), "what": m.get("what", ""), "why": m.get("why", "")})
            except (KeyError, TypeError, ValueError):
                continue
    low.unlink(missing_ok=True)          # every piece is cached now: the tiny copy isn't needed
    return dedupe(found)


def mmss(v) -> float:
    """'07:42' / '1:02:03' -> seconds. Numbers are taken as seconds."""
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(x) for x in str(v).strip().split(":")]
    sec = 0.0
    for x in parts:
        sec = sec * 60 + x
    return sec


def dedupe(moments: list[dict]) -> list[dict]:
    """Pieces overlap, so the same moment can be found twice: keep the higher-scored one."""
    out: list[dict] = []
    for m in sorted(moments, key=lambda m: -m["score"]):
        if all(abs(m["at"] - o["at"]) > 20 for o in out):
            out.append(m)
    return sorted(out, key=lambda m: m["at"])
