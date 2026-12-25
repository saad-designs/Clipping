"""Find the streamer's webcam in a clip, so it can go on top of the vertical video.

Samples frames, runs OpenCV's face detector, and keeps the face position that shows up
in the same place in most frames (game characters move around; a webcam overlay doesn't).

Result kinds:
  webcam      small face in a fixed spot -> "facecam on top, game below" layout
  center_face big face near the middle (just chatting / IRL) -> vertical crop on the face
  none        no steady face -> game-only layouts
"""
from __future__ import annotations

import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

SAMPLE_W, SAMPLE_H = 960, 540


@dataclass
class FacecamResult:
    kind: str                                   # webcam | center_face | none
    cam: list[float] | None = None              # [x, y, w, h] as fractions of the frame
    face: list[float] | None = None
    confidence: float = 0.0                     # share of sampled frames with the face there
    frames: int = 0
    notes: list[str] = field(default_factory=list)
    overlay: bool = False                       # True: cam is the overlay's real border, not an estimate

    def to_dict(self) -> dict:
        return asdict(self)


def sample_frames(path, count: int = 12, duration: float | None = None) -> list[np.ndarray]:
    """`count` evenly spaced frames as BGR arrays (960x540)."""
    if duration is None:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True)
        duration = float(out.stdout.strip() or 0) or 10.0
    fps = count / max(duration, 1.0)
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vf",
                          f"fps={fps:.4f},scale={SAMPLE_W}:{SAMPLE_H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                         capture_output=True).stdout
    size = SAMPLE_W * SAMPLE_H * 3
    return [np.frombuffer(raw[i:i + size], np.uint8).reshape(SAMPLE_H, SAMPLE_W, 3)
            for i in range(0, len(raw) - size + 1, size)][:count]


def _skin_ratio(frame: np.ndarray, box: tuple[int, int, int, int]) -> float:
    """Share of skin-coloured pixels in a box: rejects HUD icons and logos that look face-like."""
    import cv2
    x, y, w, h = box
    patch = frame[max(y, 0):y + h, max(x, 0):x + w]
    if patch.size == 0:
        return 0.0
    ycc = cv2.cvtColor(patch, cv2.COLOR_BGR2YCrCb)
    cr, cb = ycc[..., 1], ycc[..., 2]
    skin = (cr > 133) & (cr < 180) & (cb > 75) & (cb < 135)
    return float(skin.mean())


def _detect(frames: list[np.ndarray], up: int = 2) -> list[list[tuple[int, int, int, int]]]:
    """Faces per frame, in 960x540 sample coordinates.

    Webcam faces are small, so frames are upscaled 2x and contrast-boosted (CLAHE) before
    detection. Profile faces are searched both ways, since streamers often look at a
    second monitor. `up`=1: no upscaling, about 5x faster, only finds faces from 4% of the width.
    """
    import cv2
    front = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    profile = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")
    clahe = cv2.createCLAHE(2.0, (8, 8))
    W2, H2 = SAMPLE_W * up, SAMPLE_H * up
    out = []
    for f in frames:
        g = clahe.apply(cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (W2, H2)))
        boxes = list(front.detectMultiScale(g, 1.08, 5, minSize=(40, 40)))
        boxes += list(profile.detectMultiScale(g, 1.08, 5, minSize=(40, 40)))
        boxes += [(W2 - x - w, y, w, h) for (x, y, w, h) in profile.detectMultiScale(cv2.flip(g, 1), 1.08, 5, minSize=(40, 40))]
        found = []
        for (x, y, w, h) in boxes:
            b = (int(x / up), int(y / up), int(w / up), int(h / up))
            if _skin_ratio(f, b) >= 0.2:
                found.append(b)
        out.append(found)
    return out


FACE_MODEL = Path(__file__).resolve().parent.parent / "assets" / "models" / "face_detection_yunet_2023mar.onnx"


def faces(frames: list[np.ndarray]) -> list[list[tuple[float, float]]]:
    """[(centre x, width), ...] per frame, as shares of the picture. YuNet (MIT, OpenCV's model zoo) also sees people
    in caps and from the side; without its file, the old finder."""
    import cv2
    if not FACE_MODEL.exists() or not hasattr(cv2, "FaceDetectorYN"):
        return [[((x + w / 2) / SAMPLE_W, w / SAMPLE_W) for x, _, w, _ in boxes] for boxes in _detect(frames, up=1)]
    W, H = 640, 360
    # read as bytes: OpenCV on Windows can't open paths with letters outside the system's code page
    model = np.frombuffer(FACE_MODEL.read_bytes(), np.uint8)
    finder = cv2.FaceDetectorYN.create("onnx", model, np.empty(0, np.uint8), (W, H), 0.7, 0.3, 50)
    out = []
    for f in frames:
        hits = finder.detect(cv2.resize(f, (W, H), interpolation=cv2.INTER_AREA))[1]
        out.append([(float(h[0] + h[2] / 2) / W, float(h[2]) / W) for h in (hits if hits is not None else [])])
    return out


def _cluster(per_frame: list[list[tuple]], tol: float = 0.06) -> tuple[list[tuple], int]:
    """Group detections whose centres are within `tol` of the frame; return the biggest group."""
    groups: list[list[tuple]] = []
    for boxes in per_frame:
        for (x, y, w, h) in boxes:
            cx, cy = (x + w / 2) / SAMPLE_W, (y + h / 2) / SAMPLE_H
            for g in groups:
                gx, gy = g[0][4], g[0][5]
                if abs(cx - gx) < tol and abs(cy - gy) < tol:
                    g.append((x, y, w, h, cx, cy))
                    break
            else:
                groups.append([(x, y, w, h, cx, cy)])
    if not groups:
        return [], 0
    best = max(groups, key=len)
    return best, len(best)


def _groups(per_frame: list[list[tuple]], tol: float = 0.06) -> list[list[tuple]]:
    """Every group of detections in a steady spot, most frames first."""
    groups: list[list[tuple]] = []
    for boxes in per_frame:
        for (x, y, w, h) in boxes:
            cx, cy = (x + w / 2) / SAMPLE_W, (y + h / 2) / SAMPLE_H
            for g in groups:
                if abs(cx - g[0][4]) < tol and abs(cy - g[0][5]) < tol:
                    g.append((x, y, w, h, cx, cy))
                    break
            else:
                groups.append([(x, y, w, h, cx, cy)])
    return sorted(groups, key=len, reverse=True)


def _share(per_frame, g, tol: float = 0.06) -> float:
    # count frames, not boxes: frontal + profile can both fire on the same face in one frame
    hits = sum(1 for boxes in per_frame if any(
        abs((x + w / 2) / SAMPLE_W - g[0][4]) < tol and abs((y + h / 2) / SAMPLE_H - g[0][5]) < tol for (x, y, w, h) in boxes))
    return hits / max(1, len(per_frame))


MIN_GUESS_W = 0.13   # a guessed (no border found) webcam narrower than this is too small to trust


def expand_to_cam(face: tuple[float, float, float, float]) -> list[float]:
    """Face box (pixels in the 960x540 sample) -> likely webcam overlay rectangle (fractions).

    Webcam overlays are roughly 16:9 to 4:3 with the face filling ~35-40% of the width,
    a little above centre. Clamped to the frame.
    """
    x, y, w, h = face
    cam_w = min(w * 2.8, SAMPLE_W * 0.42)
    cam_h = min(cam_w * 0.75, SAMPLE_H * 0.55)
    cx, cy = x + w / 2, y + h / 2 + h * 0.25
    left = min(max(cx - cam_w / 2, 0), SAMPLE_W - cam_w)
    top = min(max(cy - cam_h / 2, 0), SAMPLE_H - cam_h)
    return [round(left / SAMPLE_W, 4), round(top / SAMPLE_H, 4), round(cam_w / SAMPLE_W, 4), round(cam_h / SAMPLE_H, 4)]


def persistent_edges(frames: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    """Edge strength that stays put across frames: (vertical-line map, horizontal-line map).

    A webcam overlay's border is in the same place in every frame; game edges move. The median
    over frames keeps the first and washes out the second.
    """
    import cv2
    vs, hs = [], []
    for f in frames:
        g = cv2.GaussianBlur(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32), (3, 3), 0)
        vs.append(np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)))
        hs.append(np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)))
    return np.median(np.stack(vs), axis=0), np.median(np.stack(hs), axis=0)


LINE_ON = 0.5    # share of a candidate line's length that must be a clear edge to count as a border
STRIP = 12       # px each side of a candidate line when checking "game moves outside, room still inside"


def _continuity(edge_band: np.ndarray, thr: float) -> np.ndarray:
    """For each candidate line (axis 1), the share of its length (axis 0) that's a clear edge.
    A 3-px tolerance across the line absorbs scaling blur."""
    on = edge_band >= thr
    on = on | np.roll(on, 1, axis=1) | np.roll(on, -1, axis=1)
    return on.mean(axis=0)


def _border(cont: np.ndarray, motion: np.ndarray, lo: int, hi: int, frame_edge: int, level: float,
            fallback: float) -> float:
    """One overlay border between the face and a frame edge.

    Candidates are long unbroken straight lines in [lo, hi), strongest first. A candidate counts
    only if the picture moves more on its outside (game) than its inside (the streamer's room):
    that rules out a headboard or shelf inside the webcam. No candidate passes: if it's still
    all the way to the frame edge the overlay runs there, otherwise keep `fallback`.
    """
    n = len(cont)
    lo, hi = max(lo, STRIP), min(hi, n - STRIP)
    outside_first = frame_edge == 0                  # left/top: the game is at lower indices
    if hi > lo:
        seg = cont[lo:hi]
        peaks = [i for i in range(len(seg)) if seg[i] >= LINE_ON and seg[i] == seg[max(i - 3, 0):i + 4].max()]
        for i in sorted(peaks, key=lambda i: -seg[i]):
            p = lo + i
            before, after = motion[p - STRIP:p - 2].mean(), motion[p + 2:p + STRIP].mean()
            if (before - after if outside_first else after - before) >= level:
                return float(p)
    edge_side = motion[:max(lo, 1)] if outside_first else motion[min(hi, n - 1):]
    inside = motion[lo:hi] if hi > lo else motion
    if edge_side.size and edge_side.mean() <= inside.mean() + level / 2:   # still to the edge: overlay reaches it
        return float(frame_edge)
    return fallback


def motion_map(frames: list[np.ndarray]) -> np.ndarray:
    """How much each pixel changes across the sampled frames (temporal std, lightly blurred)."""
    import cv2
    stack = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32) for f in frames])
    return cv2.GaussianBlur(stack.std(axis=0), (9, 9), 0)


def find_overlay(frames: list[np.ndarray], face: tuple[float, float, float, float]) -> list[float] | None:
    """The real webcam overlay rectangle around a face (sample pixels in, fractions out).

    An overlay's border is a long straight edge that's in the same place in every frame; the
    webcam room has persistent edges too, but they're short and broken. So: for each side, the
    most unbroken line between the face and the frame edge, measured along the middle of the
    other axis; a side with no such line runs to the frame edge. None when the result doesn't
    look like a webcam overlay (the caller falls back to the estimate around the face).
    """
    if len(frames) < 6:
        return None
    vmap, hmap = persistent_edges(frames)
    motion = motion_map(frames)
    H, W = vmap.shape
    fx, fy, fw, fh = face
    thr = max(12.0, float(np.percentile(np.maximum(vmap, hmap), 92)))
    level = max(3.0, 0.2 * float(np.median(motion)))
    est = expand_to_cam(face)
    left, top = est[0] * W, est[1] * H
    right, bottom = left + est[2] * W, top + est[3] * H
    # measure lines over the face's neighbourhood only (inside the overlay whatever its size)
    r0, r1 = int(max(fy - 0.3 * fh, 0)), int(min(fy + 1.6 * fh, H))
    c0, c1 = int(max(fx - 0.6 * fw, 0)), int(min(fx + 1.6 * fw, W))
    for _ in range(2):
        vcont, vmot = _continuity(vmap[r0:r1], thr), motion[r0:r1].mean(axis=0)              # per column
        hcont, hmot = _continuity(hmap[:, c0:c1].T, thr), motion[:, c0:c1].mean(axis=1)       # per row
        left = _border(vcont, vmot, int(fx - 5 * fw), int(fx - 0.1 * fw), 0, level, left)
        right = _border(vcont, vmot, int(fx + 0.9 * fw), int(fx + 6 * fw), W, level, right)
        top = _border(hcont, hmot, int(fy - 4 * fh), int(fy - 0.1 * fh), 0, level, top)
        bottom = _border(hcont, hmot, int(fy + 1.2 * fh), int(fy + 6 * fh), H, level, bottom)
        # second pass: measure along the middle 60% of the box just found (longer = surer)
        r0, r1 = int(top + 0.2 * (bottom - top)), int(bottom - 0.2 * (bottom - top))
        c0, c1 = int(left + 0.2 * (right - left)), int(right - 0.2 * (right - left))
    w, h = right - left, bottom - top
    if not (fw * 1.5 <= w <= W * 0.6 and fh * 1.5 <= h <= H * 0.75 and 0.8 <= w / max(h, 1) <= 2.6):
        return None
    return [round(left / W, 4), round(top / H, 4), round(w / W, 4), round(h / H, 4)]


def find_corner_cam(frames: list[np.ndarray]) -> list[float] | None:
    """A webcam box tucked into a corner of the frame, over a page that hardly moves (so the
    motion check in find_overlay can't confirm it). Both inner borders must be unbroken AND stop
    at the box's corner: doors and shelves inside a full-screen camera don't do that."""
    if len(frames) < 6:
        return None
    vmap, hmap = persistent_edges(frames)
    H, W = vmap.shape
    best, best_score = None, 0.0
    for right in (False, True):
        for bottom in (False, True):
            v, h = (vmap[:, ::-1] if right else vmap), (hmap[:, ::-1] if right else hmap)
            v, h = (v[::-1] if bottom else v), (h[::-1] if bottom else h)
            von, hon = v >= 12, h >= 12
            von = von | np.roll(von, 1, 1) | np.roll(von, -1, 1)
            hon = hon | np.roll(hon, 1, 0) | np.roll(hon, -1, 0)
            for w in range(int(W * 0.15), int(W * 0.45)):
                for bh in range(int(w / 1.95), int(w / 1.25)):
                    if bh >= H * 0.6:
                        continue
                    a, b = von[:bh - 3, w].mean(), hon[bh, :w - 3].mean()
                    if a < 0.95 or b < 0.95:
                        continue
                    past = max(von[bh + 6:bh + 6 + bh // 2, w].mean(), hon[bh, w + 6:w + 6 + w // 2].mean())
                    score = a + b - past
                    if past < 0.6 and score > best_score:
                        best_score = score
                        best = [(W - w if right else 0) / W, (H - bh if bottom else 0) / H, w / W, bh / H]
    return [round(n, 4) for n in best] if best else None


def corner_result(frames: list[np.ndarray], per_frame: list) -> FacecamResult | None:
    cam = find_corner_cam(frames)
    if not cam:
        return None
    x, y, w, h = cam
    # someone's face must show up in there: an on-screen goals list or a window has borders too
    seen = sum(1 for boxes in per_frame if any(x <= (bx + bw / 2) / SAMPLE_W <= x + w and y <= (by + bh / 2) / SAMPLE_H <= y + h
                                               for bx, by, bw, bh in boxes))
    if seen < 2:
        return None
    # the line is found give or take a few pixels: pull the inner borders in so no page shows at the edge
    w, h, pad = w - 0.006, h - 0.01, (0.006 if x > 0 else 0, 0.01 if y > 0 else 0)
    x, y = x + pad[0], y + pad[1]
    cam = [round(n, 4) for n in (x, y, w, h)]
    return FacecamResult("webcam", cam=cam, face=[round(x + w * .35, 4), round(y + h * .2, 4), round(w * .3, 4), round(h * .4, 4)],
                         confidence=1.0, frames=len(frames), notes=["corner webcam found"], overlay=True)


def detect(path, frames: list[np.ndarray] | None = None) -> FacecamResult:
    frames = frames if frames is not None else sample_frames(path, 16)
    if not frames:
        return FacecamResult("none", notes=["no frames"])
    try:
        per_frame = _detect(frames)
    except Exception as e:   # e.g. an OpenCV build without the face detector files
        return FacecamResult("none", frames=len(frames), notes=[f"face detection unavailable: {e}"])
    # Game characters and HUD bits can look like faces too, so don't just trust the most frequent
    # "face": try every steady one and keep the one with a real webcam border around it.
    candidates = [(g, _share(per_frame, g)) for g in _groups(per_frame)[:6]]
    candidates = [(g, s) for g, s in candidates if s >= 0.3]
    if not candidates or candidates[0][1] < 0.4 and all(s < 0.4 for _, s in candidates):
        corner = corner_result(frames, per_frame)
        if corner:
            return corner
        best = max((s for _, s in candidates), default=0.0)
        return FacecamResult("none", confidence=round(best, 2), frames=len(frames), notes=["no face in a steady position"])

    def median_box(g):
        return tuple(float(np.median([b[i] for b in g])) for i in range(4))

    first_box, first_share = median_box(candidates[0][0]), candidates[0][1]
    fx, fy, fw, fh = first_box
    face = [round(fx / SAMPLE_W, 4), round(fy / SAMPLE_H, 4), round(fw / SAMPLE_W, 4), round(fh / SAMPLE_H, 4)]
    if first_share >= 0.4 and fw / SAMPLE_W > 0.16 and 0.25 < (fx + fw / 2) / SAMPLE_W < 0.75:
        return FacecamResult("center_face", face=face, confidence=round(first_share, 2), frames=len(frames))
    for g, s in candidates:
        box = median_box(g)
        try:
            overlay = find_overlay(frames, box)
        except Exception:      # never let the refinement break detection
            overlay = None
        if overlay:
            bx, by, bw, bh = box
            return FacecamResult("webcam", cam=overlay, face=[round(bx / SAMPLE_W, 4), round(by / SAMPLE_H, 4), round(bw / SAMPLE_W, 4), round(bh / SAMPLE_H, 4)],
                                 confidence=round(s, 2), frames=len(frames), notes=["overlay border found"], overlay=True)
    corner = corner_result(frames, per_frame)
    if corner:
        return corner
    guess = expand_to_cam(first_box)
    if first_share < 0.4 or guess[2] < MIN_GUESS_W:
        # a tiny guessed box blown up to half the screen is blurry game footage, not a facecam
        return FacecamResult("none", face=face, confidence=round(first_share, 2), frames=len(frames),
                             notes=["no webcam border found and the face guess is too small to trust"])
    return FacecamResult("webcam", cam=guess, face=face, confidence=round(first_share, 2), frames=len(frames),
                         notes=["overlay border not found: estimated from the face"], overlay=False)
