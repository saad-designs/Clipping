"""Supplied highlight reels (studio/footage.py) and editing them: links, one clip source per game,
the wait when enough clips are lined up, the call to action, the campaign's language."""
import base64
import subprocess
from pathlib import Path

import pytest

from studio import director, footage, gemini_director, scan, sweep
from studio.editor import captions, render
from studio.editor.transcribe import Word, join_pieces
from studio.store import Store


def jid(n: int) -> str:
    return base64.b64encode(base64.b64encode(f"{n:032d}".encode())).decode()


def link(n: int) -> str:
    return "https://clipro.tv/player?publishJobID=" + jid(n)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "studio_data")


@pytest.fixture
def reel(tmp_path):
    f = tmp_path / "reel.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=304x540:r=30:d=40", "-f", "lavfi", "-i", "sine=d=40",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(f)], check=True)
    return f


@pytest.fixture
def clipro(monkeypatch):
    """Links 1+2: one game in both shapes, 3: another game, 4+5: a pair whose lengths differ a little."""
    info = {1: ("Celtics vs. Spurs - Game Highlights", 1920, 1080, 600.0), 2: ("Celtics vs. Spurs - Game Highlights", 608, 1080, 600.0),
            3: ("Hawks vs. 76ers - Game Highlights", 608, 1080, 597.0),
            4: ("Knicks vs. Heat - Game Highlights", 608, 1080, 606.0), 5: ("Knicks vs. Heat - Game Highlights", 1920, 1080, 599.0)}
    by_id = {jid(n): v for n, v in info.items()}
    monkeypatch.setattr(footage, "lookup", lambda j: {"title": by_id[j][0], "media": "media:" + j})
    monkeypatch.setattr(footage, "rosters", lambda st, title: {})
    monkeypatch.setattr(footage, "_probe", lambda m: dict(zip(("width", "height", "duration"), by_id[m[6:]][1:])))


def camp(**kw):
    return {"name": "NBA", "brief": "", "min_seconds": 5, "max_seconds": 40, "footage": [link(n) for n in (1, 2, 3, 4, 5)], "language": "fr", **kw}


def test_links_from_pasted_text():
    text = f"Game 1: [watch]({link(1)}) and {link(2)}{link(3)}\n{link(1)} https://clipro.tv/player?publishJobID=hello"
    assert footage.job_ids(text) == [jid(1), jid(2), jid(3)]            # glued links split, repeats and junk dropped
    assert footage.job_ids(" ".join(footage.links(text))) == [jid(1), jid(2), jid(3)]


def test_campaign_keeps_clean_links_and_refuses_junk(store):
    c = store.save_campaign({"name": "NBA", "footage": f"{link(1)}\n{link(2)}", "language": "FR"})
    assert len(c["footage"]) == 2 and c["language"] == "fr"
    with pytest.raises(ValueError):
        store.save_campaign({"name": "NBA2", "footage": "https://example.com/video"})


def test_one_reel_per_game_vertical_preferred(store, clipro):
    found, errors = footage.reels(store, camp())
    assert not errors and [v["title"].split(" - ")[0] for v in found] == ["Celtics vs. Spurs", "Hawks vs. 76ers", "Knicks vs. Heat"]
    assert found[0]["media"] == "media:" + jid(2) and found[2]["media"] == "media:" + jid(4)
    assert found[0]["channel"] == {"platform": "footage", "login": "celtics-vs-spurs"}


def test_next_reel_waits_while_clips_wait(store, clipro):
    c = camp()
    first = footage.next_reels(store, c, set())[0]
    assert [v["title"][:7] for v in first] == ["Celtics"]
    seen = {footage.key(first[0]["ids"][0], c)}                          # known by either of its links
    assert footage.next_reels(store, c, seen)[0][0]["title"].startswith("Hawks")
    for i in range(footage.BACKLOG):
        store.add_clip("NBA", f"x{i}.mp4")
    assert footage.next_reels(store, c, seen) == ([], [])


def test_sweep_cuts_the_scouts_moments_from_the_reel(store, clipro, reel, monkeypatch):
    store.save_campaign(camp(footage=[link(3)]))
    store.save_settings({"director": "gemini", "gemini_api_key": "k"})

    def fake_download(st, v, on_status=None):
        dest = footage.local(st, v)
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(reel.read_bytes())
        return dest
    monkeypatch.setattr(footage, "download", fake_download)
    asked = {}

    def ask(key, video, prompt, models=None, schema=None, system=None):
        asked.update(prompt=prompt, system=system, size=len(video))
        return {"summary": "", "moments": [{"start": "00:25", "peak": "00:28", "end": "00:32", "what": "dunk", "why": "w", "score": 8}]}, "m"
    monkeypatch.setattr(scan.gd, "ask", ask)
    r = sweep.sweep(store)
    assert r == {"new_clips": 1, "vods": 1, "errors": []}
    assert asked["system"] is scan.REEL_SYSTEM and "Hawks vs. 76ers" in asked["prompt"] and asked["size"] > 1000
    c = store.clips()[0]
    assert c["channel"] == "footage:hawks-vs-76ers" and Path(c["src_path"]).exists()
    assert footage.names_in("Victor Wembanyama (#1, Spurs) dunks | Dylan Harper finds Victor Wembanyama") == ["Victor Wembanyama", "Dylan Harper"]
    assert c["meta"]["vod_title"].startswith("Hawks") and c["meta"]["scout"]["what"] == "dunk"
    assert not list((store.root / "footage").glob("*.mp4"))              # the big copy is gone
    assert sweep.sweep(store)["vods"] == 0                               # and the game isn't done twice


def test_busy_gemini_is_not_an_error(store, clipro, monkeypatch):
    store.save_campaign(camp(footage=[link(3)]))

    def busy(*a, **k):
        raise gemini_director.DirectorWait("busy", 0)
    monkeypatch.setattr(sweep, "clip_vod", busy)
    assert sweep.sweep(store) == {"new_clips": 0, "vods": 0, "errors": []}
    assert store.seen_vods() == []                                       # tried again at the next check


def test_cut_is_exact(reel, tmp_path):
    out = tmp_path / "cut.mp4"
    assert footage.cut(reel, 7.3, 15.3, out) == 7.3
    assert render._duration(out) == pytest.approx(8.0, abs=0.12)


def ctx(**c):
    clip = {"channel": "footage:celtics-vs-spurs", "vod_title": "Celtics vs. Spurs", "moment_offset": 10}
    return director.build_context(clip, {**camp(), "cta": "Retrouvez la NBA sur Prime Video. | Vivez la NBA sur Prime Video.",
                                         "cta_on_clip": True, "required_text": ["#NBA", "#ad"], **c}, [], {"kind": "none"}, 30.0)


def raw(**kw):
    d = {"keep": [{"from": 2, "to": 22, "why": ""}], "hook": {"text": "Wemby contre tout le monde"}, "caption_style": "pop_yellow",
         "verdict": {"post": True, "score": 8, "reason": ""}, "post_caption": "Quel contre !", "post_title": "Le contre", **kw}
    return gemini_director.to_raw(d, "m", ctx())


def test_plan_is_full_screen_with_a_call_to_action():
    p = director.validate(raw(), ctx())
    assert p["layout"] == "game_only" and p["shots"] == []
    assert p["cta"]["text"] in p["post"]["caption"] and p["post"]["caption"].startswith("Quel contre !")
    assert p["post"]["title"] == "Le contre" and p["post"]["hashtags"] == ["#NBA", "#ad"]
    already = director.validate(raw(post_caption="Quel contre ! Vivez la NBA sur Prime Video !"), ctx())
    assert already["post"]["caption"].count("Prime Video") == 1
    assert director.validate(raw(), ctx(cta_on_clip=False))["cta"] is None


def test_prompt_for_reels_is_about_sport_and_language():
    text = gemini_director.build_prompt(ctx())
    assert "French" in text and "webcam" not in text and "Celtics vs. Spurs" in text
    assert "streamer" not in str(gemini_director.REEL_SCHEMA).lower()


ROSTER = {"San Antonio Spurs": {"2": "Dylan Harper", "5": "Stephon Castle", "1": "Victor Wembanyama"},
          "Boston Celtics": {"8": "Ron Harper Jr.", "13": "Paul George"}}


def test_a_name_that_was_said_cannot_be_swapped():
    c = {**ctx(), "roster": ROSTER}
    fixes = [{"at": 5, "heard": "Dylan Harper", "correct": "Stephon Castle"}, {"at": 6, "heard": "Victor Ryan Bagnamas", "correct": "Victor Wembanyama"}]
    assert [f["correct"] for f in director.validate(raw(caption_fixes=fixes), c)["caption_fixes"]] == ["Victor Wembanyama"]
    assert footage.named("Harper marque, De Wembanyama à George", ROSTER) == ["Victor Wembanyama", "Paul George"]     # two Harpers: not sure which


def test_names_nobody_says_are_flagged():
    words = [Word(5, 5.4, "Dylan"), Word(5.4, 5.8, "Harper"), Word(5.9, 6, "!")]
    plan = lambda hook: director.check_names(director.validate(raw(hook={"text": hook}), ctx()), words, ROSTER)
    assert plan("Dylan Harper au dunk")["names_unsure"] == []
    bad = plan("Stephon Castle au dunk")
    assert bad["names_unsure"] == ["Stephon Castle"]


def test_cta_closes_the_clip():
    ass = captions.build_ass([], 0, 20, {}, hook_y=288, cta={"text": "Vivez la NBA.", "seconds": 2.5, "box_color": "#0B6FB8"},
                             notes=[{"text": "FINALE", "start": 16, "end": 19, "spot": "top"}])
    line = next(x for x in ass.splitlines() if "Vivez la NBA." in x)
    assert "0:00:17.50,0:00:20.00" in line and "&H00B86F0B&" in line and "FINALE" not in ass


def test_vertical_reel_renders_full_height(reel, tmp_path):
    p = director.validate(raw(zooms=[{"at": 10, "strength": 0.1, "why": "dunk"}]), ctx())
    out = render.render(reel, p, tmp_path / "out.mp4", {}, [Word(3, 3.5, "Énorme")], {"kind": "none"}, encoder="libx264")
    info = footage._probe(str(out))
    assert (info["width"], info["height"]) == (1080, 1920) and info["duration"] == pytest.approx(20, abs=0.3)


def test_french_pieces_become_words():
    got = join_pieces([(0, .1, " l"), (.1, .5, "'Espagnol"), (.6, .8, " vingt"), (.8, 1, "-deux"), (1.1, 1.2, " c'"), (1.2, 1.3, "est"), (1.4, 1.5, " C"), (1.5, 1.6, " 'est"), (3, 3.2, "-non")])
    assert [w.text for w in got] == ["l'Espagnol", "vingt-deux", "c'est", "C'est", "-non"]
