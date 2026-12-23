"""Which parts of a Twitch stream show the streamer full screen (no game, page or video with a small webcam).

Some campaigns turn down anything where the streamer shares the picture ("no split screen, must fill
the full frame"). Twitch keeps 200 small preview pictures of every stream; the director looks at all of
them in one request, so only the full-camera parts get scouted. Cached per stream in studio_data/scans/.
"""
from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

import cv2
import numpy as np

from studio import gemini_director as gd

log = logging.getLogger("fullcam")

MAX_PIECES = 4          # 20-minute pieces the scout watches per stream: a whole 10-hour stream eats a day of free quota
MIN_PART = 60.0
MIN_RUN = 2              # one lone picture is usually a cutscene or a film taken for the camera

SCHEMA = {"type": "object", "required": ["pictures"], "properties": {"pictures": {
    "type": "array", "description": "every run of pictures of the same kind, in order, covering all of them",
    "items": {"type": "object", "required": ["first", "last", "kind"], "properties": {
        "first": {"type": "integer"}, "last": {"type": "integer"},
        "kind": {"type": "string", "enum": ["camera", "shared", "other"]}}}}}}
SYSTEM = """You get preview pictures of a livestream, one per second of video, each with its number in the yellow box top left. Sort them:
- camera: one real camera picture fills the WHOLE frame (the streamer in their room, kitchen, a shop, outside). Chat text or a counter on top is fine.
- shared: a game, web page, post, video or any other screen content fills the frame, with or without the streamer in a small webcam box.
- other: black, a waiting screen, or you can't tell.
A film or video the streamer is watching is "shared", even if it shows people full screen: look for the small webcam box in a corner. Go picture by picture and give runs by number."""


def _get(url: str) -> bytes:
    from studio.sweep import UA
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
        return r.read()


def previews(vod_id: str) -> tuple[list[np.ndarray], float]:
    """(pictures, seconds between them)"""
    from studio.sweep import _gql
    url = (((_gql('query { video(id:"%s") { seekPreviewsURL } }' % vod_id).get("data") or {}).get("video")) or {}).get("seekPreviewsURL")
    if not url:
        raise ValueError("this stream has no preview pictures")
    info = max(json.loads(_get(url)), key=lambda q: q["width"])
    out: list[np.ndarray] = []
    for name in info["images"]:
        sheet = cv2.imdecode(np.frombuffer(_get(urllib.parse.urljoin(url, name)), np.uint8), cv2.IMREAD_COLOR)
        w, h = info["width"], info["height"]
        for r in range(info["rows"]):
            for c in range(info["cols"]):
                tile = sheet[r * h:(r + 1) * h, c * w:(c + 1) * w]
                if tile.shape[:2] == (h, w) and len(out) < info["count"]:
                    out.append(tile)
    return out, float(info["interval"])


def slideshow(pics: list[np.ndarray]) -> bytes:
    """One numbered picture per second."""
    frames = []
    for i, p in enumerate(pics):
        im = cv2.resize(p, (440, 248), interpolation=cv2.INTER_CUBIC)
        cv2.rectangle(im, (0, 0), (62, 28), (0, 255, 255), -1)
        cv2.putText(im, str(i), (4, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0, 0, 0), 2)
        frames.append(im.tobytes())
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "s.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "440x248", "-r", "1", "-i", "-",
                        "-c:v", "libx264", "-crf", "26", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)],
                       input=b"".join(frames), check=True, capture_output=True, timeout=120)
        return out.read_bytes()


def to_ranges(runs: list[dict], count: int, interval: float, duration: float) -> list[tuple[float, float]]:
    """Runs of "camera" pictures -> parts of the stream. The change happens somewhere between two pictures, so
    a part reaches halfway to its neighbours."""
    cam = set()
    for r in runs:
        if r.get("kind") == "camera":
            cam |= set(range(max(0, int(r["first"])), min(count - 1, int(r["last"])) + 1))
    for r in runs:                       # overlapping answers: the careful one wins
        if r.get("kind") != "camera":
            cam -= set(range(int(r["first"]), int(r["last"]) + 1))
    out: list[list[float]] = []
    cam = {i for i in cam if any(all(k in cam for k in range(j, j + MIN_RUN)) for j in range(i - MIN_RUN + 1, i + 1))}
    for i in sorted(cam):
        a, b = max(0.0, (i - 0.5) * interval), min(duration, (i + 0.5) * interval)
        if out and a <= out[-1][1] + 1:
            out[-1][1] = b
        else:
            out.append([a, b])
    return [(round(a, 1), round(b, 1)) for a, b in out if b - a >= MIN_PART]


def ranges(store, key: str, v: dict) -> list[tuple[float, float]]:
    cache = store.root / "scans" / f"{v['id']}.camera.json"
    if cache.exists():
        c = json.loads(cache.read_text(encoding="utf-8"))
        return to_ranges(c["pictures"], c["count"], c["interval"], v["duration"])
    pics, interval = previews(v["id"])
    d, model = gd.ask(key, slideshow(pics), f"There are {len(pics)} pictures, numbered 0 to {len(pics) - 1}.",
                      models=[*gd.LIGHT, *reversed(gd.GOOD)], schema=SCHEMA, system=SYSTEM)     # easy work: keep the good models for editing
    out = to_ranges(d.get("pictures") or [], len(pics), interval, v["duration"])
    cache.parent.mkdir(exist_ok=True)
    cache.write_text(json.dumps({"model": model, "interval": interval, "count": len(pics), "pictures": d.get("pictures") or []}), encoding="utf-8")
    log.info("%s: full camera for %.0f of %.0f minutes (%s)", v["id"], sum(b - a for a, b in out) / 60, v["duration"] / 60, model)
    return out


def intersect(a: list[tuple[float, float]] | None, b: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if a is None:
        return b
    return [(max(p, r), min(q, s)) for p, q in a for r, s in b if min(q, s) - max(p, r) >= MIN_PART]


def chat_speed(vod_id: str, parts: list[tuple[float, float]], every: float = 120.0) -> list[tuple[float, float]]:
    """[(second, messages per second)], one sample every two minutes. Reading all of a big chat takes over ten minutes."""
    from concurrent.futures import ThreadPoolExecutor

    from studio import vod

    def one(t: float) -> tuple[float, float]:
        try:
            times = [m[0] for m in vod.parse_twitch_comments(vod._twitch_comments_page(vod_id, int(t)))[0]]
            return t, len(times) / max(1.0, max(times) - min(times)) if times else 0.0
        except Exception:           # only a hint: the scout can do without it
            return t, 0.0
    with ThreadPoolExecutor(4) as ex:
        return list(ex.map(one, [a + every / 2 + i * every for a, b in parts for i in range(max(1, int((b - a) / every)))]))


def best_pieces(parts: list[tuple[float, float]], speed: list[tuple[float, float]], viewer_clips: list,
                most: int = MAX_PIECES) -> list[tuple[float, float]]:
    """The pieces where the most happened: clips viewers made count most, then how fast chat went."""
    if len(parts) <= most:
        return parts
    minutes = lambda a, b: max(1.0, (b - a) / 60)
    busy = {p: float(np.mean([r for t, r in speed if p[0] <= t < p[1]] or [0])) for p in parts}
    top = max(busy.values()) or 1.0
    made = {p: sum(1 + min(int(c.get("viewCount") or 0), 2000) / 200 for c in viewer_clips
                   if p[0] <= float(c.get("videoOffsetSeconds") if c.get("videoOffsetSeconds") is not None else -1) < p[1]) for p in parts}
    # a 90-second leftover isn't worth a request that could watch 20 minutes
    worth = {p: (made[p] + 3 * busy[p] / top) * min(1.0, minutes(*p) / 8) for p in parts}
    return sorted(sorted(parts, key=lambda p: -worth[p])[:most])
