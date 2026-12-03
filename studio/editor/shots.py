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
    return [(start + i / fps, [(x + w / 2) / fcm.SAMPLE_W for x, _, w, _ in boxes]) for i, boxes in enumerate(fcm._detect(frames))]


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
                pts = snap(faces_at(src, s["from"], s["to"] - s["from"]), guess)
            except Exception as e:          # no face detector: keep the director's own positions
                log.warning("face tracking failed: %s", e)
        if not pts:
            pts = [{"t": round(t, 2), "x": round(guess(t), 3)}
                   for t in [s["from"], *[p["t"] for p in focus if s["from"] < p["t"] < s["to"]], s["to"]]]
        out += pts
    return sorted(out, key=lambda p: p["t"])
