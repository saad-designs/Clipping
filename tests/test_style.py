"""What keeps clips from looking alike: hook looks, a colour per speaker, slow push-ins, reframing at jump cuts."""
import json
import subprocess

import pytest

from studio import director
from studio.editor import captions, render
from studio.editor.transcribe import Word


def ass(look, **kw):
    return captions.build_ass([], 0, 10, {}, hook={"text": "is that gold", "look": look, "box_color": "#0000FF"}, **kw)


def style(text, name):
    return next(x for x in text.splitlines() if x.startswith(f"Style: {name},")).split(",")


def test_hook_looks_differ_and_old_plans_keep_their_box():
    assert style(ass("white_box"), "Hook")[5] == "&H00FFFFFF" and style(ass("outline"), "Hook")[15] == "1"
    assert style(ass(None), "Hook")[5] == style(ass("brand_box"), "Hook")[5] == "&H00FF0000"


def test_text_is_never_cut_inside_a_word():
    plan = lambda h: director.validate({"hook_text": h, "keep_start": 0, "keep_end": 20}, {"campaign": {}, "duration": 20, "facecam": {}})
    p = plan("HIS FRIEND EXPOSED WHAT THE CAMERAMAN KEEPS DOING")
    assert p["hook"]["text"].endswith("KEEPS DOING") and p["post"]["title"].endswith("Keeps Doing")
    long = "HIS FRIEND FINALLY EXPOSED WHAT THE CAMERAMAN ALWAYS KEEPS DOING TO HIM"
    h = plan(long)["hook"]["text"]
    assert len(h) <= director.HOOK_MAX and long.startswith(h + " ")
    assert director.whole("abc", 3) == "abc" and director.whole("abcdef", 3) == "abc" and director.whole("ab, cd", 4) == "ab"


def test_hook_is_full_size_on_the_first_frame():
    line = next(x for x in ass("white_box").splitlines() if ",Hook," in x and x.startswith("Dialogue"))
    assert "fscx60" not in line and "fad(0," in line


def test_call_to_action_keeps_its_box_whatever_the_hook_looks_like():
    a = ass("outline", cta={"text": "Watch it", "seconds": 2})
    assert style(a, "Cta")[15] == "3" and ",Cta,,0" in a


def test_looks_take_turns_but_a_campaign_colour_stays():
    looks = {director.hook_look(t, {"brand_color": "#E8202A"}) for t in ("A", "B", "C", "D")}
    assert looks == set(captions.HOOK_LOOKS)
    assert director.hook_look("B", {"brand_color": "#0B6FB8"}) == "brand_box"


def test_a_second_person_gets_their_own_colour_and_line():
    words = [Word(0, .3, "who"), Word(.3, .6, "are"), Word(.6, .9, "me"), Word(1, 1.2, "game")]
    got = director.streamer_words(words, {"speech": [{"from": .55, "to": .95, "who": "guest"}, {"from": .95, "to": 2, "who": "game"}]})
    assert [w.who for w in got] == ["", "", "guest"]
    got = render.Timeline([[0, 5]]).words(got)
    assert [len(g) for g in captions.chunk(got, 3)] == [2, 1]
    lines = [x for x in captions.build_ass(got, 0, 5, {}).splitlines() if ",Cap,," in x]
    assert "&H00FFE07F&" in lines[-1] and "&H00FFE07F&" not in lines[0]


def value(expr, frame):
    return eval(expr.replace("on", str(frame)), {"gte": lambda a, b: a >= b, "lt": lambda a, b: a < b})


def shot(layout, a, b):
    return {"layout": layout, "out": (a, b)}


def test_push_in_and_a_closer_picture_after_a_jump_cut():
    segs = [[0, 4], [6, 10], [12, 14]]
    e = render.motion_expr([shot("fill", 0, 4), shot("fill", 4, 8), shot("fill", 8, 10)], segs, 30)
    assert value(e, 0) == 0 and 0.02 < value(e, 119) < 0.03
    assert value(e, 120) == pytest.approx(render.TIGHTER) and value(e, 240) == 0


def test_no_motion_where_a_screen_or_text_is_shown():
    assert render.motion_expr([shot("detail", 0, 4), shot("facecam_split", 4, 8)], [[0, 8]], 30) is None
    e = render.motion_expr([shot("detail", 0, 4), shot("fill", 4, 8)], [[0, 4], [5, 9]], 30)
    assert value(e, 60) == 0 and value(e, 120) == 0


def test_a_moving_polished_clip_keeps_its_length(tmp_path):
    src = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=6", "-f", "lavfi", "-i",
                    "sine=d=6", "-c:v", "libx264", "-preset", "ultrafast", "-shortest", str(src)], check=True)
    plan = {"segments": [[0, 2], [3, 5]], "keep": [0, 5], "layout": "fill", "motion": True, "polish": True, "zooms": [{"at": 1, "strength": .1}],
            "shots": [{"from": 0, "to": 2, "layout": "fill", "x": .5}, {"from": 3, "to": 5, "layout": "fill", "x": .5}],
            "hook": {"text": "HI", "look": "outline"}, "caption_style": "pop_yellow"}
    out = render.render(src, plan, tmp_path / "o.mp4", encoder="libx264")
    d = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=duration,width", "-of", "json", str(out)],
                                  capture_output=True, text=True).stdout)["streams"]
    assert d[0]["width"] == 1080 and abs(float(d[0]["duration"]) - 4) < 0.1 and abs(float(d[1]["duration"]) - 4) < 0.1


def test_streams_youtube_refuses_are_tried_again(tmp_path, monkeypatch):
    import yt_dlp

    from studio import sweep
    from studio.store import Store

    class Y:
        asked = []

        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def extract_info(self, url, download=False):
            if "/watch" not in url:
                return {"entries": [{"id": "a"}, {"id": "b"}]}
            Y.asked.append(url)
            raise RuntimeError("Sign in to confirm you're not a bot")
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Y)
    st = Store(tmp_path)
    st.save_campaign({"name": "H", "channels": [{"platform": "youtube", "login": "h"}]})
    r = sweep.sweep(st)
    assert len(Y.asked) == 1 and "refusing" in r["errors"][0] and not st.last_sweep("youtube:h")


def test_youtube_check_reaches_back_to_the_last_one_that_worked(tmp_path, monkeypatch):
    import time

    from studio import sweep
    from studio.store import Store
    st, days = Store(tmp_path), []
    st.save_campaign({"name": "H", "channels": [{"platform": "youtube", "login": "h"}]})
    monkeypatch.setattr(sweep, "list_vods", lambda ch, since, *a: days.append(round((time.time() - since) / 86400, 1)) or ([], []))
    sweep.sweep(st)                                             # never worked yet: streams from before the block still count
    sweep.sweep(st)                                             # worked a moment ago: the normal 3 days
    for ago in (6, 40):
        st.set_last_sweep("youtube:h", time.time() - ago * 86400)
        sweep.sweep(st)
    assert days == [10, 3, 6, 10]


def test_long_youtube_streams_are_watched_in_part():
    from studio import sweep
    parts = [(i * 1200.0, (i + 1) * 1200.0) for i in range(17)]
    spread = sweep.youtube_pieces(parts, {}, 6)
    assert len(set(spread)) == 6 and spread[0][0] < 3000 and spread[-1][0] > 15000
    hot = sweep.youtube_pieces(parts, {"heatmap": [[t, t + 100, 1.0 if 6000 <= t < 7200 else 0.1] for t in range(0, 20400, 100)]}, 6)
    assert (6000.0, 7200.0) in hot and len(hot) == 6
    assert sweep.youtube_pieces(parts[:3], {}, 6) == parts[:3]


def test_old_youtube_videos_are_looked_up_once(monkeypatch):
    import yt_dlp

    from studio import sweep
    asked = []

    class Y:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def extract_info(self, url, download=False):
            if "/watch" not in url:
                return {"entries": [{"id": "old1"}, {"id": "new1"}]}
            asked.append(url[-4:])
            return {"id": url[-4:], "title": "t", "duration": 100, "timestamp": 1000 if "old1" in url else 9000}
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Y)
    monkeypatch.setattr(sweep, "_yt_ended", {})
    monkeypatch.setattr(sweep, "_yt_known", {})
    assert [[v["id"] for v in sweep.youtube_vods("h", 5000)] for _ in range(2)] == [["new1"]] * 2
    assert asked == ["old1", "new1"]


def test_a_youtube_check_that_got_no_answer_is_not_nothing_new(tmp_path, monkeypatch):
    import time

    import yt_dlp

    from studio import sweep
    from studio.store import Store
    mode, asked = {"m": "offline"}, []

    class Y:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def extract_info(self, url, download=False):
            if "/watch" not in url:
                if mode["m"] == "offline":
                    raise RuntimeError("no connection")
                return {"entries": [{"id": "vid1"}, {"id": "vid2"}]}
            asked.append(url[-4:])
            if mode["m"] == "errors":
                raise RuntimeError("timed out")
            if mode["m"] == "halfway" and "vid2" in url:
                raise RuntimeError("Sign in to confirm you\u2019re not a bot")
            return {"id": url[-4:], "title": "t", "duration": 100, "timestamp": time.time() - 86400}
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Y)
    monkeypatch.setattr(sweep, "_yt_ended", {})
    monkeypatch.setattr(sweep, "_yt_known", {})
    cut = []
    monkeypatch.setattr(sweep, "clip_vod", lambda store, camp, ch, v, *a, **k: cut.append(v["id"]) or 1)
    st = Store(tmp_path)
    st.save_campaign({"name": "H", "channels": [{"platform": "youtube", "login": "h"}]})
    for m in ("offline", "errors"):
        mode["m"] = m
        assert sweep.sweep(st)["errors"] and not st.last_sweep("youtube:h") and not cut
    asked.clear()
    mode["m"] = "halfway"                                       # what it did answer for gets clipped, and the check still isn't done
    r = sweep.sweep(st)
    assert (cut, r["new_clips"], bool(r["errors"]), st.last_sweep("youtube:h")) == (["vid1"], 1, True, 0)
    mode["m"] = "fine"
    assert not sweep.sweep(st)["errors"] and cut == ["vid1", "vid2"] and st.last_sweep("youtube:h")
    assert asked == ["vid1", "vid2", "vid2"]
