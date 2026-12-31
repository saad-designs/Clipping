"""Shots: the view can change inside a clip (screen for the setup, face for the reaction...).

A shot is {"from", "to", "view", "x", "box", "captions", "why"} in source-clip seconds. `clean` makes
them cover the kept parts exactly; `track` moves the followed person's position onto real faces,
because the model's own guesses of where people stand are rough.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import numpy as np

from studio.editor import facecam as fcm

log = logging.getLogger("shots")

VIEWS = ["wide", "person", "person_full", "screen", "split", "screen_pip", "cam_only", "detail"]
TO_LAYOUT = {"wide": "blur_fit", "person": "follow", "person_full": "fill", "screen": "game_only", "split": "facecam_split",
             "screen_pip": "pip", "cam_only": "cam_only", "detail": "detail"}
NEEDS_CAM = {"facecam_split", "pip", "cam_only"}
FOLLOWS = {"follow", "fill", "cam_only"}
TRACK_FPS = 5.0         # once a second was too slow for someone who moves: half a face at the start of a clip
SPOTS = {"top": 0.20, "middle": 0.50, "low": 0.74}
MIN_SHOT = 1.2          # shorter looks like a glitch


def _f(v, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def clean(raw, segments: list, facecam: dict | None, fallback: str) -> list[dict]:
    """Valid shots covering every kept second, in order. Never empty."""
    fc = facecam or {}
    asked = []
    for s in raw or []:
        if not isinstance(s, dict) or _f(s.get("to"), 0) <= _f(s.get("from"), 0):
            continue
        layout = TO_LAYOUT.get(s.get("view"), s.get("layout"))
        box = s.get("box")
        if isinstance(box, dict):
            box = [box.get(k) for k in "xywh"]
        box = [min(max(_f(v, 0), 0), 1) for v in box] if isinstance(box, list) and len(box) == 4 else None
        if box:
            box = [box[0], box[1], min(box[2], 1 - box[0]), min(box[3], 1 - box[1])]
        if layout not in TO_LAYOUT.values():
            layout = fallback
        if layout in NEEDS_CAM and not fc.get("cam"):
            layout = "follow" if fc.get("kind") == "camera" else "blur_fit"
        if layout in ("follow", "fill") and fc.get("overlay"):      # the person is inside a webcam box
            layout = "cam_only"
        if layout == "detail" and (not box or box[2] < 0.12 or box[3] < 0.08):
            layout, box = "blur_fit", None
        asked.append({"from": _f(s["from"], 0), "to": _f(s["to"], 0), "layout": layout,
                      "x": min(max(_f(s.get("x"), 0.5), 0), 1), "box": box if layout == "detail" else None,
                      "captions": s.get("captions") if s.get("captions") in SPOTS else None, "why": str(s.get("why") or "")[:200]})
    asked.sort(key=lambda s: s["from"])
    default = {"layout": fallback, "x": 0.5, "box": None, "captions": None, "why": ""}

    def shot_at(t: float) -> dict:
        hit = [s for s in asked if s["from"] <= t < s["to"]]
        if hit:
            return hit[-1]
        return min(asked, key=lambda s: min(abs(s["from"] - t), abs(s["to"] - t))) if asked else default

    look = ("layout", "x", "box", "captions")
    out: list[dict] = []
    for a, b in segments:
        cuts = [a] + sorted({round(t, 2) for s in asked for t in (s["from"], s["to"]) if a + MIN_SHOT <= t <= b - MIN_SHOT}) + [b]
        kept = [cuts[0]]
        for t in cuts[1:-1]:
            if t - kept[-1] >= MIN_SHOT:
                kept.append(t)
        kept.append(b)
        first = len(out)
        for p, q in zip(kept, kept[1:]):
            s = {**shot_at((p + q) / 2), "from": round(p, 2), "to": round(q, 2)}
            if len(out) > first and all(out[-1][k] == s[k] for k in look):
                out[-1]["to"] = s["to"]
            else:
                out.append(s)
    return out


def main_layout(shots: list[dict]) -> str:
    total: dict[str, float] = {}
    for s in shots:
        total[s["layout"]] = total.get(s["layout"], 0) + s["to"] - s["from"]
    return max(total, key=total.get)


def expected_x(focus: list, t: float, default: float) -> float:
    pts = sorted(((p["t"], p["x"]) for p in focus or []), key=lambda p: p[0])
    if not pts:
        return default
    return float(np.interp(t, [p[0] for p in pts], [p[1] for p in pts]))


def faces_at(src: Path, start: float, dur: float, fps: float = 1.0) -> list[tuple[float, list[float]]]:
    """[(time, [face centre x 0..1, ...])]"""
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src), "-vf",
                          f"fps={fps}:start_time=0:round=down,scale={fcm.SAMPLE_W}:{fcm.SAMPLE_H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                         capture_output=True).stdout
    size = fcm.SAMPLE_W * fcm.SAMPLE_H * 3
    frames = [np.frombuffer(raw[i:i + size], np.uint8).reshape(fcm.SAMPLE_H, fcm.SAMPLE_W, 3)
              for i in range(0, len(raw) - size + 1, size)]
    return [(start + i / fps, [x for x, _ in faces]) for i, faces in enumerate(fcm.faces(frames))]


def snap(found: list[tuple[float, list[float]]], guess, reach: float = 0.2) -> list[dict]:
    """Focus points on the face nearest to where the director said the person is. [] = too few faces to trust."""
    pts = []
    for t, xs in found:
        near = [x for x in xs if abs(x - guess(t)) <= reach]
        if near:
            pts.append([t, min(near, key=lambda x: abs(x - guess(t)))])
    if not found or len(pts) < max(1, 0.4 * len(found)):
        return []
    xs = [p[1] for p in pts]
    return [{"t": round(t, 2), "x": round(float(np.median(xs[max(0, i - 1):i + 2])), 3)} for i, (t, _) in enumerate(pts)]


def track(src: Path, plan: dict) -> list[dict]:
    """New focus list for the shots that follow a person, on real faces where they're found."""
    focus, out = plan.get("focus") or [], []
    for s in plan.get("shots") or []:
        if s["layout"] not in FOLLOWS:
            continue
        guess = lambda t, s=s: expected_x(focus, t, s["x"])
        pts = []
        if s["layout"] != "cam_only":
            try:
                pts = glide(snap(faces_at(src, s["from"], s["to"] - s["from"], TRACK_FPS), guess))
            except Exception as e:          # no face detector: keep the director's own positions
                log.warning("face tracking failed: %s", e)
        if not pts:
            pts = [{"t": round(t, 2), "x": round(guess(t), 3)}
                   for t in [s["from"], *[p["t"] for p in focus if s["from"] < p["t"] < s["to"]], s["to"]]]
        out += pts
    return sorted(out, key=lambda p: p["t"])


# ---- edited shows: follow the video's own cuts ------------------------------------

REACH = 2.0             # a planned change this close to a real cut belongs on it
STEP = 0.1              # handheld cameras swing: look for the face ten times a second


def spikes(diffs, fps: float) -> list[float]:
    """Times where the picture changes at once. A shaky camera has large differences all the time,
    so a cut has to stand out from the frames around it."""
    out, reach = [], max(int(fps * 0.4), 2)
    for i, d in enumerate(diffs):
        around = np.concatenate([diffs[max(0, i - reach):i], diffs[i + 1:i + 1 + reach]])
        if d >= 9 and len(around) and d >= 2.4 * np.median(around) and d >= 1.3 * around.max() and (not out or (i + 1) / fps - out[-1] > 0.3):
            out.append((i + 1) / fps)
    return out


def real_cuts(src: Path, start: float, end: float, fps: int = 30) -> list[float]:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{end - start:.2f}", "-i", str(src), "-an", "-vf",
                          f"fps={fps}:start_time=0,scale=64:36", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
    a = np.frombuffer(raw[:len(raw) // 6912 * 6912], np.uint8).reshape(-1, 6912).astype(np.int16)
    if len(a) < 3:
        return []
    return [round(start + t, 2) for t in spikes(np.abs(np.diff(a, axis=0)).mean(1), fps)]


def trim_scraps(segments: list, cuts: list[float], words, shortest: float = 0.0, scrap: float = 0.7) -> list:
    """Drop a moment of another picture before the first cut or after the last one, unless someone talks over it."""
    segs = [list(s) for s in segments]
    total = lambda: sum(b - a for a, b in segs)
    a, b = segs[0][0], segs[-1][1]
    first = next((c for c in cuts if a + 0.05 < c <= a + scrap), None)
    if first and first < segs[0][1] - MIN_SHOT and total() - (first - a) >= shortest and not any(a <= (w.start + w.end) / 2 < first for w in words):
        segs[0][0] = first
    last = next((c for c in reversed(cuts) if b - scrap <= c < b - 0.05), None)
    if last and last > segs[-1][0] + MIN_SHOT and total() - (b - last) >= shortest and not any(last < (w.start + w.end) / 2 < b for w in words):
        segs[-1][1] = last
    return segs


def move_to_cuts(shots: list[dict], segments: list, cuts: list[float]) -> list[dict]:
    """Every planned change goes to the nearest real cut; one with no cut nearby stays (a change inside a long shot)."""
    out = []
    for a, b in segments:
        inside = [dict(s) for s in shots if s["to"] > a + 0.05 and s["from"] < b - 0.05]
        borders, taken = [a], set()
        for s in inside[1:]:
            near = [c for c in cuts if abs(c - s["from"]) <= REACH and c not in taken and borders[-1] + 0.5 <= c <= b - 0.5]
            t = min(near, key=lambda c: abs(c - s["from"])) if near else s["from"]
            taken.add(t)
            borders.append(max(t, borders[-1]))
        for s, p, q in zip(inside, borders, borders[1:] + [b]):
            if q - p >= 0.4 or len(inside) == 1:
                out.append({**s, "from": round(p, 2), "to": round(q, 2)})
            elif out and out[-1]["to"] > a:
                out[-1]["to"] = round(q, 2)
        # a dropped first piece must not leave a hole
        mine = [s for s in out if s["from"] >= a - 0.01 and s["to"] <= b + 0.01]
        mine[0]["from"] = round(a, 2)
    return out


def one_face(found: list[tuple[float, list[tuple[float, float]]]], guess) -> list[dict]:
    """The face to follow in one uncut piece, or [] when it isn't certain: it has to be seen most of the time,
    without long gaps, near where the director said the person is, and stand out from the other faces."""
    chains: list[list[tuple[float, float, float]]] = []
    for t, faces in found:
        for x, w in faces:
            near = [c for c in chains if c[-1][0] < t and abs(c[-1][1] - x) <= 0.08 + 0.05 * (t - c[-1][0])]
            if near:
                min(near, key=lambda c: abs(c[-1][1] - x)).append((t, x, w))
            else:
                chains.append([(t, x, w)])

    def score(c) -> float:
        times = [found[0][0], *[p[0] for p in c], found[-1][0]]
        away = float(np.median([abs(x - guess(t)) for t, x, _ in c]))
        if len(c) < 0.6 * len(found) or max(q - p for p, q in zip(times, times[1:])) > 1.4 or away > 0.2:
            return 0.0
        return len(c) * float(np.median([w for _, _, w in c])) * (1 - away) ** 3
    ranked = sorted(((score(c), i) for i, c in enumerate(chains)), reverse=True)
    if not ranked or ranked[0][0] <= 0:
        return []
    best = chains[ranked[0][1]]
    middle = lambda c: float(np.median([x for _, x, _ in c]))
    if any(sc > 0.7 * ranked[0][0] and abs(middle(chains[i]) - middle(best)) > 0.12 for sc, i in ranked[1:]):
        return []             # two people who could both be meant, too far apart for one close view
    xs = [x for _, x, _ in best]
    return [{"t": round(t, 2), "x": round(float(np.median(xs[max(0, i - 1):i + 2])), 3)} for i, (t, _, _) in enumerate(best)]


def glide(pts: list[dict], slack: float = 0.03) -> list[dict]:
    """Few points instead of ten a second: the view moves in steady glides and still keeps up with a fast pan."""
    if len(pts) < 3:
        return pts
    ts = np.array([p["t"] for p in pts])
    xs = np.convolve(np.pad([p["x"] for p in pts], 2, mode="edge"), np.ones(5) / 5, "valid")      # half a second

    def keep(i: int, j: int) -> list[int]:
        off = np.abs(xs[i:j + 1] - np.interp(ts[i:j + 1], [ts[i], ts[j]], [xs[i], xs[j]]))
        k = i + int(off.argmax())
        return keep(i, k)[:-1] + keep(k, j) if off.max() > slack and i < k < j else [i, j]
    return [{"t": float(ts[i]), "x": round(float(xs[i]), 3)} for i in keep(0, len(pts) - 1)]


def faces_wide_at(src: Path, start: float, dur: float) -> list[tuple[float, list[tuple[float, float]]]]:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src), "-an", "-vf",
                          f"fps=30:start_time=0,select='not(mod(n,3))',scale={fcm.SAMPLE_W}:{fcm.SAMPLE_H}", "-fps_mode", "passthrough",
                          "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], capture_output=True).stdout
    size = fcm.SAMPLE_W * fcm.SAMPLE_H * 3
    frames = [np.frombuffer(raw[i:i + size], np.uint8).reshape(fcm.SAMPLE_H, fcm.SAMPLE_W, 3) for i in range(0, len(raw) - size + 1, size)]
    return [(start + i * STEP, faces) for i, faces in enumerate(fcm.faces(frames))]


def follow_cuts(src: Path, plan: dict, words=(), shortest: float = 0.0) -> dict:
    """For videos that are already edited: view changes sit on the video's own cuts, and a close view is only
    kept where a face can be followed. Everywhere else the whole picture is shown, so nobody is out of frame."""
    if not plan.get("shots"):
        return plan
    segs = plan["segments"]
    cuts = [c for a, b in segs for c in real_cuts(src, max(0, a - REACH), b + REACH)]
    segs = trim_scraps(segs, cuts, words, shortest)
    out, focus = [], []
    for s in move_to_cuts(plan["shots"], segs, cuts):
        edges = [s["from"]] + [c for c in cuts if s["from"] + 0.2 < c < s["to"] - 0.2] + [s["to"]]
        for p, q in zip(edges, edges[1:]):
            piece = {**s, "from": p, "to": q}
            if s["layout"] in ("fill", "follow"):
                pts = glide(one_face(faces_wide_at(src, p, q - p), lambda t: expected_x(plan.get("focus"), t, s["x"])))
                if pts:      # held to both ends of the piece, so the view never glides across a cut
                    focus += [{"t": p, "x": pts[0]["x"]}, *[f for f in pts if p < f["t"] < q - 0.05], {"t": round(q - 0.03, 2), "x": pts[-1]["x"]}]
                else:
                    piece["layout"] = "blur_fit"
            if piece["layout"] == "blur_fit":
                piece["x"] = 0.5             # the whole picture: the position means nothing
            if out and out[-1]["to"] == p and all(out[-1][k] == piece[k] for k in ("layout", "x", "box", "captions")):
                out[-1]["to"] = q
            else:
                out.append(piece)
    new = {**plan, "segments": segs, "shots": out, "focus": focus, "layout": main_layout(out), "cuts": cuts}
    if isinstance(plan.get("keep"), (list, tuple)):
        new["keep"] = [segs[0][0], segs[-1][1]]
    if out[0]["layout"] in ("fill", "follow") and out[0].get("captions") != "middle" and out[0]["to"] - out[0]["from"] >= 1:
        new["hook_at"] = 0.53       # the face is at the top of the picture: the hook goes on the chest
    return new