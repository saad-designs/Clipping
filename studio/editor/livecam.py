"""Is the streamer's camera really live? A frozen picture under a moving voice isn't worth posting."""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

W, H, FPS = 240, 136, 15
STILL = 0.12        # average change (0-255) between frames; a person sitting quietly is 0.5 and up
MIN_RUN = 1.0       # seconds without any change before it counts as frozen (dropped frames are shorter)
MAX_SHARE = 0.25    # more of the clip frozen than this = not a live camera


def frozen_seconds(change, fps: float = FPS) -> float:
    total = run = 0
    for still in [*(c < STILL for c in change), False]:
        if still:
            run += 1
            continue
        if run / fps >= MIN_RUN:
            total += run
        run = 0
    return total / fps


def frozen_share(src: Path, segments: list, cam: list) -> float:
    """Share of the kept parts where the camera box stands still (0-1)."""
    x, y, w, h = cam
    m = 0.06                        # leave out the border, which can sit over moving game picture
    x, y, w, h = x + w * m, y + h * m, w * (1 - 2 * m), h * (1 - 2 * m)
    frozen = total = 0.0
    for a, b in segments:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}",
                            "-i", str(src), "-vf", f"fps={FPS},crop=iw*{w:.4f}:ih*{h:.4f}:iw*{x:.4f}:ih*{y:.4f},"
                            f"scale={W}:{H},format=gray", "-f", "rawvideo", "-"], capture_output=True)
        n = len(r.stdout) // (W * H)
        if n < 2:
            continue
        f = np.frombuffer(r.stdout[:n * W * H], np.uint8).reshape(n, H, W).astype(np.int16)
        frozen += frozen_seconds([float(np.abs(f[i + 1] - f[i]).mean()) for i in range(n - 1)])
        total += n / FPS
    return frozen / total if total else 0.0


def is_frozen(src: Path, segments: list, facecam: dict | None) -> bool:
    fc = facecam or {}
    cam = fc.get("cam") or ([0, 0, 1, 1] if fc.get("kind") == "camera" else None)
    return bool(cam) and frozen_share(src, segments, cam) > MAX_SHARE
