"""Campaigns where the streamer must fill the frame (no split screen)."""
from unittest import mock

import numpy as np

from studio import director, fullcam, scan, sweep
from studio import gemini_director as gd


def ctx(**camp):
    return {"campaign": {"name": "Solo", "min_seconds": 15, "max_seconds": 60, "full_camera": True, "required_text": ["#YourRAGE"], **camp},
            "duration": 40.0, "facecam": {"kind": "webcam", "cam": [0, 0, 0.2, 0.3], "overlay": True}, "channel": "twitch:x", "moment": 20.0}


RAW = {"keep_start": 0, "keep_end": 30, "_segments": [{"from": 0, "to": 30}], "hook_text": "HI", "post_caption": "c",
       "_shots": [{"from": 0, "to": 10, "view": "split", "x": 0.4}, {"from": 10, "to": 20, "view": "wide", "x": 0.5},
                  {"from": 20, "to": 30, "view": "detail", "x": 0.5, "box": {"x": 0, "y": 0, "w": 0.5, "h": 0.5}}]}


def test_every_shot_fills_the_frame_whatever_the_director_asks():
    p = director.validate(dict(RAW), ctx())
    assert p["layout"] == "fill" and {s["layout"] for s in p["shots"]} == {"fill"} and not p["facecam"].get("cam")
    assert "#YourRAGE" in p["post"]["hashtags"]
    assert director.validate({k: v for k, v in RAW.items() if k != "_shots"} | {"layout": "facecam_split"}, ctx(layout="blur_fit"))["layout"] == "fill"
    other = director.validate(dict(RAW), ctx(full_camera=False))
    assert "facecam_split" in {s["layout"] for s in other["shots"]}


def test_ranges_need_two_pictures_in_a_row_and_doubt_loses():
    runs = [{"first": 0, "last": 3, "kind": "camera"}, {"first": 3, "last": 6, "kind": "shared"},
            {"first": 7, "last": 7, "kind": "camera"}, {"first": 8, "last": 99, "kind": "camera"}]
    assert fullcam.to_ranges(runs, 10, 60.0, 600.0) == [(0.0, 150.0), (390.0, 570.0)]
    assert fullcam.to_ranges([{"first": 4, "last": 4, "kind": "camera"}], 10, 60.0, 600.0) == []


def test_busiest_pieces_win():
    parts = [(i * 1200.0, (i + 1) * 1200.0) for i in range(6)]
    clips = [{"videoOffsetSeconds": 3700, "viewCount": 900}, {"videoOffsetSeconds": 0, "viewCount": 5}]
    chat = [(6100.0, 5.0), (100.0, 0.5)]
    got = fullcam.best_pieces(parts, chat, clips, 3)
    assert got == [parts[0], parts[3], parts[5]]
    assert fullcam.best_pieces(parts[:2], [], [], 3) == parts[:2]


def test_scout_only_gets_the_full_camera_parts():
    v = {"id": "9", "url": "https://www.twitch.tv/videos/9", "duration": 5000.0, "title": "t"}
    with mock.patch.object(fullcam, "ranges", return_value=[(100.0, 900.0), (3000.0, 3400.0)]), mock.patch.object(fullcam, "chat_speed", return_value=[]), \
            mock.patch.object(scan, "scan_vod", return_value=[]) as sv:
        out, _ = sweep.scout_moments(None, "k", {"platform": "twitch", "login": "x"}, ctx()["campaign"], v,
                                     [{"video": {"id": "9"}, "videoOffsetSeconds": 2000, "viewCount": 9000, "durationSeconds": 30},
                                      {"video": {"id": "9"}, "videoOffsetSeconds": 3100, "viewCount": 50, "durationSeconds": 30}], 5, None, lambda s: None)
    assert sv.call_args.args[-1] == [(100.0, 900.0), (3000.0, 3400.0)]
    assert [m["start"] for m in out] == [3100.0]          # the popular clip over a game isn't used


def test_prompts_carry_the_rule():
    assert "HARD RULE" in gd.build_prompt(ctx()) and "HARD RULE" not in gd.build_prompt(ctx(full_camera=False))
    with mock.patch.object(gd, "ask", return_value=({"moments": []}, "m")) as a:
        scan.scan_piece("k", b"", ctx()["campaign"], "x", "h")
        assert "HARD RULE" in a.call_args.args[2]


def test_slideshow_has_one_second_per_picture(tmp_path):
    import subprocess
    f = tmp_path / "a.mp4"
    f.write_bytes(fullcam.slideshow([np.full((124, 220, 3), i * 20, np.uint8) for i in range(6)]))
    d = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)], capture_output=True, text=True).stdout
    assert abs(float(d) - 6) < 0.1


def test_hls_section_joins_mp4_pieces_behind_their_header(tmp_path):
    """Newer Twitch streams: .mp4 pieces that only play behind the header the playlist names."""
    import subprocess
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x90:r=10:d=12", "-f", "lavfi", "-i", "sine=d=12",
                    "-c:v", "libx264", "-g", "20", "-bf", "0", "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", "-hls_segment_type", "fmp4",
                    "-hls_fmp4_init_filename", "init.mp4", str(tmp_path / "i.m3u8")], check=True, cwd=tmp_path)
    from studio import sweep
    out = tmp_path / "o" / "x.mp4"
    assert abs(sweep.hls_section((tmp_path / "i.m3u8").as_uri(), 5, 9, out) - 4) < 0.1
    got = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=start_time,duration", "-of", "csv=p=0", str(out)],
                         capture_output=True, text=True).stdout.split()
    assert len(got) == 2
    for line in got:
        start, dur = map(float, line.split(",")[:2])
        assert start < 0.15 and 5.8 < dur < 6.3
