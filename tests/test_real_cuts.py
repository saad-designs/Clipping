"""An edited show has its own cuts: view changes go on them, and nobody is cropped out."""
import subprocess
from unittest import mock

import numpy as np
import pytest

from studio.editor import facecam, shots
from studio.editor.render import Timeline
from studio.editor.transcribe import Word

SHOT = {"x": 0.4, "box": None, "captions": "low", "why": ""}


def shot(a, b, layout, **kw):
    return {**SHOT, "from": a, "to": b, "layout": layout, **kw}


def test_a_cut_is_found_and_a_shaking_camera_is_not():
    calm = np.array([1.0] * 30 + [40] + [1.0] * 30)
    assert shots.spikes(calm, 30) == [pytest.approx(31 / 30)]
    assert shots.spikes(np.array([14.0, 13, 17, 20, 18, 21, 15, 13] * 6), 30) == []


def test_real_cuts_in_a_video(tmp_path):
    f = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=red:s=320x180:d=2:r=24", "-f", "lavfi", "-i",
                    "color=blue:s=320x180:d=3:r=24", "-filter_complex", "[0][1]concat=n=2:v=1", str(f)], check=True)
    assert shots.real_cuts(f, 0.5, 4.5) == [pytest.approx(2.0, abs=0.07)]


def test_changes_move_onto_the_cut_and_cover_everything():
    plan = [shot(20, 27, "fill"), shot(27, 34, "blur_fit"), shot(34, 42, "fill")]
    out = shots.move_to_cuts(plan, [[20, 42]], [26.6, 38.0])
    assert [(s["from"], s["to"]) for s in out] == [(20, 26.6), (26.6, 34), (34, 42)]       # 34: no cut near, stays
    out = shots.move_to_cuts([shot(5, 10, "fill"), shot(20, 25, "blur_fit")], [[5, 10], [20, 25]], [10.5, 19.5])
    assert [(s["from"], s["to"]) for s in out] == [(5, 10), (20, 25)]                       # jump cuts keep their parts


def test_a_scrap_of_another_picture_is_dropped_but_never_speech_or_length():
    words = [Word(20.7, 21.2, "All")]
    assert shots.trim_scraps([[20, 40]], [20.5, 39.6], words) == [[20.5, 39.6]]
    assert shots.trim_scraps([[20, 40]], [20.5], [Word(20.1, 20.4, "Go")]) == [[20, 40]]
    assert shots.trim_scraps([[20, 40]], [20.5], words, shortest=20) == [[20, 40]]


def test_only_a_face_seen_steadily_where_the_director_said_is_followed():
    found = [(t / 3, [(0.6 + t * 0.01, 0.1)] + ([(0.1, 0.1)] if t == 4 else [])) for t in range(9)]
    assert [p["x"] for p in shots.one_face(found, lambda t: 0.55)][:2] == pytest.approx([0.6, 0.61], abs=0.011)
    assert shots.one_face(found, lambda t: 0.2) == []              # a bystander: the speaker is somewhere else
    two = [(t / 3, [(0.35, 0.09), (0.65, 0.09)]) for t in range(9)]
    assert shots.one_face(two, lambda t: 0.5) == [] and shots.one_face(two, lambda t: 0.36)[0]["x"] == 0.35
    assert shots.one_face([(t / 3, [(0.5, 0.1)] if t < 12 or t > 18 else []) for t in range(30)], lambda t: 0.5) == []   # lost for 2 s
    assert shots.one_face([(t / 3, [(0.5, 0.1)] if t == 2 else []) for t in range(9)], lambda t: 0.5) == []


def test_the_view_glides_instead_of_twitching():
    still = [{"t": i / 10, "x": 0.5 + (0.01 if i % 2 else -0.01)} for i in range(60)]
    assert len(shots.glide(still)) == 2
    pan = [{"t": i / 10, "x": 0.3 if i < 20 else min(0.3 + (i - 20) * 0.05, 0.7)} for i in range(60)]
    path = shots.glide(pan)
    assert 4 <= len(path) <= 8
    assert all(abs(np.interp(p["t"], [k["t"] for k in path], [k["x"] for k in path]) - p["x"]) < 0.08 for p in pan)


def test_the_face_model_is_there_and_finds_nothing_in_an_empty_picture():
    assert facecam.FACE_MODEL.exists()
    assert facecam.faces([np.zeros((540, 960, 3), np.uint8)]) == [[]]


def test_close_views_stay_only_where_a_face_can_be_followed():
    plan = {"segments": [[0, 12]], "keep": [0, 12], "shots": [shot(0, 7, "fill"), shot(7, 12, "blur_fit")], "focus": []}

    plan["shots"][0]["x"] = 0.65

    def faces(src, start, dur):
        return [(start + i / 3, [(0.7, 0.2)] if start < 4 else []) for i in range(int(dur * 3))]
    with mock.patch.object(shots, "real_cuts", lambda *a: [4.0, 8.0]), mock.patch.object(shots, "faces_wide_at", faces):
        new = shots.follow_cuts("x", plan)
    assert [(s["from"], s["to"], s["layout"]) for s in new["shots"]] == [(0, 4.0, "fill"), (4.0, 12, "blur_fit")]
    assert {f["x"] for f in new["focus"]} == {0.7} and new["hook_at"] and new["layout"] == "blur_fit"


def test_a_word_cut_by_the_start_keeps_its_caption():
    t = Timeline([[23.53, 30]])
    assert [(w.text, round(w.start, 2)) for w in t.words([Word(22, 23.6, "gaps."), Word(23.3, 23.82, "If")])] == [("If", 0.0)]
