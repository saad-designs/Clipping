"""Edited shows on a YouTube channel (one show only, no webcam) and background music."""
import subprocess
import time
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

from studio import gemini_director as gd
from studio import scan, sweep
from studio.editor import render as R
from studio.store import Store
from studio.worker import Worker

NOW = time.time()
VIDEOS = {"ep": {"id": "ep", "title": "Greg wins", "description": "Miles That Matter, presented by x", "timestamp": NOW - 86400, "duration": 1400},
          "other": {"id": "other", "title": "Baseball", "description": "A talk. " * 60 + "Watch Miles That Matter", "timestamp": NOW - 86400, "duration": 900},
          "old": {"id": "old", "title": "Miles That Matter 1", "description": "", "timestamp": NOW - 40 * 86400, "duration": 900}}


class YDL:
    opts: list = []

    def __init__(self, o):
        self.o = o
        YDL.opts.append(o)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def extract_info(self, url, download=False):
        if self.o.get("extract_flat"):
            return {"entries": [{"id": i} for i in VIDEOS]} if url.endswith("/videos") else {"entries": []}
        return {**VIDEOS[url.split("=")[-1]], "uploader_id": "@whistlesports"}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "studio_data")
    yield s
    s.db.close()


def test_only_episodes_of_the_show():
    with mock.patch("yt_dlp.YoutubeDL", YDL):
        got = lambda since, show: [v["id"] for v in sweep.youtube_vods("whistlesports", since, show=show)]
        assert got(NOW - 3 * 86400, "Miles That Matter") == ["ep"]
        assert got(NOW - 3 * 86400, "") == ["ep", "other"]
        YDL.opts.clear()
        assert got(NOW - 60 * 86400, "miles that matter") == ["ep", "old"]
        assert YDL.opts[0]["playlistend"] == 40          # looking back: past the first page
        ch, v = sweep.youtube_video("https://www.youtube.com/watch?v=ep")
        assert (ch, v["title"], v["duration"]) == ({"platform": "youtube", "login": "whistlesports"}, "Greg wins", 1400.0)


def test_a_stream_that_was_live_at_the_last_check_is_found():
    from datetime import datetime, timezone
    iso = lambda ago: datetime.fromtimestamp(NOW - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    node = lambda i, ago, hours: {"node": {"id": i, "title": i, "status": "RECORDED", "createdAt": iso(ago), "lengthSeconds": int(hours * 3600)}}
    vods = {"edges": [node("live-then", 10 * 3600, 8), node("older", 30 * 3600, 5)]}
    with mock.patch.object(sweep, "_gql", return_value={"data": {"user": {"videos": vods, "clips": {"edges": []}}}}):
        assert [v["id"] for v in sweep.twitch_vods("a", NOW - 4 * 3600)[0]] == ["live-then"]      # started 10 h ago, ended 2 h ago
        assert sweep.twitch_vods("a", NOW - 3600)[0] == []


def test_a_pasted_youtube_link_is_scouted(store):
    store.save_settings({"director": "gemini", "gemini_api_key": "k"})
    store.save_campaign({"name": "DAZN", "show": " Miles That Matter ", "games": []})
    w, calls = Worker(store), []
    with mock.patch("yt_dlp.YoutubeDL", YDL), mock.patch.object(sweep, "clip_vod", lambda *a, **k: calls.append((a, k)) or 2):
        w._run_job({"campaign": "DAZN", "source": "https://www.youtube.com/watch?v=ep", "top": 3})
    a, k = calls[0]
    assert (a[1]["show"], a[2]["login"], a[3]["id"], a[5], k["avoid"]) == ("Miles That Matter", "whistlesports", "ep", 3, ())
    assert "youtube:ep:DAZN" in store.seen_vods()
    assert w._facecam(Path("x.mp4"), store.campaign("DAZN"), "youtube:whistlesports") == {"kind": "none", "source": "campaign"}


def test_director_and_scout_know_its_a_show():
    c = {"name": "D", "show": "Miles That Matter", "min_seconds": 15, "max_seconds": 60}
    ctx = {"campaign": c, "channel": "youtube:w", "duration": 50.0, "moment": 20.0, "facecam": {"kind": "none"}, "words": []}
    assert "EDITED SHOW (Miles That Matter)" in gd.build_prompt(ctx)
    assert "EDITED SHOW" not in gd.build_prompt({**ctx, "campaign": {**c, "show": ""}})
    with mock.patch.object(gd, "ask", side_effect=lambda key, video, prompt, **k: ({"p": prompt}, "m")):
        assert "EDITED SHOW" in scan.scan_piece("k", b"", c, "w", "")["p"]


def _level(path, a, b, freq):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(a), "-t", str(b - a), "-i", str(path), "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.float32)
    f = np.abs(np.fft.rfft(x * np.hanning(len(x)))) / len(x)
    k = int(freq * len(x) / 16000)
    return 20 * np.log10(f[k - 3:k + 4].max() + 1e-9)


def test_music_sits_under_the_voice_and_fades_out(tmp_path):
    src, music = tmp_path / "s.mp4", tmp_path / "m.wav"
    # "voice" (400 Hz) in the first half only; the 2 s music file (1000 Hz) has to loop
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=640x360:r=30:d=8", "-f", "lavfi", "-i",
                    "sine=f=400:d=8,volume=enable='gt(t,4)':volume=0", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=1000:d=2", str(music)], check=True)
    plan = {"keep": [0, 8], "segments": [[0, 8]], "layout": "blur_fit", "zooms": [], "sfx": []}
    out = R.render(src, plan, tmp_path / "o.mp4", {"music_path": str(music)}, [], None, encoder="libx264")
    voice, under = _level(out, 1, 3, 400), _level(out, 1, 3, 1000)
    assert voice - under > 12                                  # never over the voice
    assert 1 < _level(out, 4.8, 6.4, 1000) - under < 15        # comes up a little when nobody talks (and looped this far)
    assert _level(out, 7.7, 8, 1000) < under                   # faded at the end
    plain = R.render(src, plan, tmp_path / "p.mp4", {}, [], None, encoder="libx264")
    assert _level(plain, 1, 3, 1000) < under - 20
