"""Which speech model is used, which words get a colour, and where the hook goes."""
import sys
from types import SimpleNamespace
from unittest import mock

from studio.editor import captions, render, transcribe
from studio.editor.transcribe import Word


def test_the_big_speech_model_is_used_for_english_when_its_on_the_pc():
    hub = lambda found: mock.patch.dict(sys.modules, {"huggingface_hub": SimpleNamespace(try_to_load_from_cache=lambda *a: found)})
    with hub("C:/cache/model.bin"):
        assert [transcribe.best_model("small", x) for x in ("en", None, "fr")] == [transcribe.TURBO] * 3
        assert transcribe.best_model("medium", "en") == "medium"          # picked by hand
    with hub(None):
        assert transcribe.best_model("small", "en") == "small"            # not downloaded: never downloads by itself


def test_filler_words_in_a_highlighted_phrase_keep_the_normal_colour():
    words = [Word(0, .3, "poop"), Word(.3, .5, "in"), Word(.5, .7, "woods")]
    yellow = captions._ass_color(captions.PRESETS["pop_yellow"]["emph"])
    first = [x for x in captions.build_ass(words, 0, 2, {}, preset="pop_yellow", emphasis=["poop in the woods"]).splitlines() if ",Cap," in x][0]
    assert f"{{\\c{yellow}&}}WOODS" in first and f"{{\\c{yellow}&}}IN" not in first
    alone = [x for x in captions.build_ass(words, 0, 2, {}, preset="pop_yellow", emphasis=["in"]).splitlines() if ",Cap," in x][0]
    assert f"{{\\c{yellow}&}}IN" in alone                                 # asked for by itself


def test_a_plan_can_move_the_hook_off_a_face(tmp_path):
    seen = {}

    def stop(*a, **kw):
        seen.update(kw)
        raise RuntimeError("enough")
    plan = {"segments": [[0, 5]], "layout": "fill", "caption_style": "pop_yellow", "hook": {"text": "HI"}, "hook_at": 0.5}
    for p, y in ((plan, render.H // 2), ({**plan, "hook_at": None}, int(render.H * 0.15))):
        with mock.patch.object(captions, "build_ass", stop), mock.patch.object(render.encode, "pick", lambda e: "libx264"):
            try:
                render.render(tmp_path / "x.mp4", p, tmp_path / "o.mp4", {}, [], None)
            except RuntimeError as e:
                assert str(e) == "enough"
        assert seen["hook_y"] == y
