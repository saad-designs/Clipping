"""Turn an edit plan into the finished vertical video.

One ffmpeg pass: trim -> layout (facecam on top / face crop / blur fit / game only) ->
zoom punch-ins -> logo -> captions + hook (ASS) -> sound hits mixed in -> loudness levelled.
An optional campaign intro/outro is joined in a second pass.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from studio.editor import captions, encode
from studio.editor.shots import SPOTS

log = logging.getLogger("render")

W, H = 1080, 1920
SFX_DIR = Path(__file__).resolve().parent.parent / "assets" / "sfx"
SFX = {p.stem for p in SFX_DIR.glob("*.wav")}
CAM_SHARE = 0.38          # facecam_split: top part of the frame for the webcam
MUSIC_UNDER = 15           # dB: background music this far under the voice, and lower still while someone talks
SFX_LEVEL = 0.6           # sounds sit under the voice (the files peak near full scale)
TARGET_LUFS = -14.0


class Timeline:
    """Maps source-clip time to the edited video's time when parts are cut out (jump cuts)."""

    def __init__(self, segments):
        self.segments = [(float(a), float(b)) for a, b in segments]
        self.total = sum(b - a for a, b in self.segments)

    def out(self, t: float) -> float | None:
        acc = 0.0
        for a, b in self.segments:
            if a <= t <= b:
                return acc + (t - a)
            acc += b - a
        return None

    def source(self, t: float) -> float:
        """Edited-video time back to source-clip time."""
        for a, b in self.segments:
            if t <= b - a:
                return a + max(t, 0.0)
            t -= b - a
        return self.segments[-1][1]

    def words(self, words):
        """Words in output time; words that fall in a cut are dropped."""
        from studio.editor.transcribe import Word
        out = []
        for w in words:
            s = self.out(w.start)
            if s is None:            # starts just before a kept part, but is mostly heard in it: keep the caption
                part = next((a for a, b in self.segments if a - 0.4 <= w.start < a <= (w.start + w.end) / 2 <= b), None)
                s = self.out(part) if part is not None else None
            if s is None:
                continue
            e = self.out(w.end)
            if e is None or e < s:
                e = s + min(w.end - w.start, 0.6)
            out.append(Word(s, e, w.text, w.who))
        return out


def stream_gain(src: Path, start: float, dur: float) -> float:
    """dB to bring this part of the stream to -14 LUFS. Capped so near-silent clips aren't blown up into hiss."""
    import json
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src),
                        "-vn", "-af", "loudnorm=print_format=json", "-f", "null", "-"], capture_output=True, text=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr)
    try:
        measured = float(json.loads(m.group(0))["input_i"]) if m else None
    except (ValueError, KeyError):
        measured = None
    if measured is None or measured < -70:     # silence / no audio: leave it alone
        return 0.0
    return max(-20.0, min(24.0, TARGET_LUFS - measured))


def focus_expr(focus, timeline: Timeline) -> str:
    """Where the followed person is (0..1 of the width) over output time, as an ffmpeg expression.
    Glides between the points; jumps only at jump cuts. Small moves are ignored so the crop doesn't wobble."""
    pts = []
    for p in sorted(focus or [], key=lambda p: p["t"]):
        x = min(max(float(p["x"]), 0.0), 1.0)
        pts.append((float(p["t"]), pts[-1][1] if pts and abs(x - pts[-1][1]) < 0.04 else x))
    if not pts:
        return "0.5"

    def at(t):
        if t <= pts[0][0]:
            return pts[0][1]
        for (t0, x0), (t1, x1) in zip(pts, pts[1:]):
            if t <= t1:
                return x0 + (x1 - x0) * (t - t0) / max(t1 - t0, 1e-6)
        return pts[-1][1]

    terms, acc = [], 0.0
    for a, b in timeline.segments:
        knots = [a] + [t for t, _ in pts if a < t < b] + [b]
        for t0, t1 in zip(knots, knots[1:]):
            if t1 - t0 < 0.01:
                continue
            o0, o1, x0, x1 = acc + t0 - a, acc + t1 - a, at(t0), at(t1)
            terms.append(f"gte(t,{o0:.3f})*lt(t,{o1:.3f})*({x0:.4f}+({x1 - x0:.4f})*(t-{o0:.3f})/{o1 - o0:.3f})")
        acc += b - a
    terms.append(f"gte(t,{acc:.3f})*{at(timeline.segments[-1][1]):.4f}")
    return "+".join(terms)


def _even(n: float) -> int:
    return int(n) // 2 * 2


def _rect(r) -> str:
    x, y, w, h = r
    return f"crop=iw*{w:.4f}:ih*{h:.4f}:iw*{x:.4f}:ih*{y:.4f}"


def avoid_cam(gx: float, cam, window: float, margin: float = 0.06) -> float:
    """Slide the game window (share `window` of the source width, placed at gx) off the webcam box,
    so the webcam isn't shown twice (once on top, once as a sliver in the game). Source-width units."""
    x, _, w, _ = cam
    left = gx * (1 - window)
    if left + window <= x - margin or left >= x + w + margin or window >= 1:
        return gx
    if x + w / 2 >= 0.5:       # webcam on the right: put the window's right edge left of it
        left = max(0.0, x - margin - window)
    else:
        left = min(1 - window, x + w + margin)
    return left / (1 - window)


def _zoomed(label_in: str, label_out: str, w: int, h: int, zx: str | None) -> str:
    if not zx:
        return f"[{label_in}]null[{label_out}]"
    return f"[{label_in}]scale=w='trunc({w}*({zx})/2)*2':h='trunc({h}*({zx})/2)*2':eval=frame,crop={w}:{h}[{label_out}]"


def layout_graph(layout: str, facecam: dict | None, game_x: float = 0.5, blur_zoom: float = 1.25,
                 cam_zoom: str | None = None, game_zoom: str | None = None,
                 focus: str = "0.5", box: list | None = None) -> tuple[str, dict]:
    """Filter graph from [0:v] to [lay] (1080x1920). Also returns where text fits best.
    cam_zoom / game_zoom: punch-ins on just the webcam panel or just the gameplay panel (split layout)."""
    gx = min(max(game_x, 0.0), 1.0)
    if layout == "facecam_split" and facecam and facecam.get("cam"):
        cam_h = _even(H * CAM_SHARE)
        game_h = H - cam_h
        gx = avoid_cam(gx, facecam["cam"], W / (game_h * 16 / 9))   # streams are 16:9
        g = (f"[0:v]split=2[a][b];"
             f"[a]{_rect(facecam['cam'])},scale={W}:{cam_h}:force_original_aspect_ratio=increase,crop={W}:{cam_h}[cam0];"
             # game: full height, a 1080:game_h window, slid horizontally by game_x
             f"[b]scale=-2:{game_h},crop={W}:{game_h}:(iw-{W})*{gx:.3f}:0[game0];"
             + _zoomed("cam0", "cam", W, cam_h, cam_zoom) + ";" + _zoomed("game0", "game", W, game_h, game_zoom) + ";"
             f"[cam][game]vstack[lay]")
        return g, {"hook_y": cam_h, "caption_y": cam_h + int(game_h * 0.62)}
    if layout == "cam_only" and facecam and facecam.get("cam"):
        # just the webcam box, following the person. Webcams are small, so a wide window (2/3 of the box)
        # keeps the enlargement down; blurred bars fill the rest. focus is in whole-frame units.
        fh = _even(W * 8 / 9)
        top = (H - fh) // 2
        cx, _, cw, _ = facecam["cam"]
        g = (f"[0:v]{_rect(facecam['cam'])},split=2[bg][fg];"
             f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:3,eq=brightness=-0.12[bgb];"
             f"[fg]scale={W}:{fh}:force_original_aspect_ratio=increase:flags=lanczos,"
             f"crop={W}:{fh}:'min(max(iw*(({focus})-{cx:.4f})/{cw:.4f}-{W // 2},0),iw-{W})':(ih-{fh})/2[fgs];"
             f"[bgb][fgs]overlay=0:{top}[lay]")
        return g, {"hook_y": top - 110, "caption_y": top + fh + 110}
    if layout == "follow":      # full-screen camera: a 4:5 window that follows the person, blurred bars above and below
        fh = _even(W * 5 / 4)
        top = (H - fh) // 2
        g = (f"[0:v]split=2[bg][fg];"
             f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:3,eq=brightness=-0.12[bgb];"
             f"[fg]scale=-2:{fh},crop={W}:{fh}:'min(max(iw*({focus})-{W // 2},0),iw-{W})':0[fgs];"
             f"[bgb][fgs]overlay=0:{top}[lay]")
        return g, {"hook_y": top - 70, "caption_y": top + int(fh * 0.86)}
    if layout == "fill":        # full-screen portrait crop that follows the person
        g = f"[0:v]scale=-2:{H},crop={W}:{H}:'min(max(iw*({focus})-{W // 2},0),iw-{W})':0[lay]"
        return g, {"hook_y": int(H * 0.15), "caption_y": int(H * 0.72)}
    if layout == "pip" and facecam and facecam.get("cam"):      # the screen fills the frame, small webcam near the top
        _, _, cw, ch = facecam["cam"]
        pw = _even(W * 0.44)
        ph = min(_even(pw * (ch * 9) / (cw * 16)), 420)
        gx = avoid_cam(gx, facecam["cam"], W / (H * 16 / 9))
        g = (f"[0:v]split=2[a][b];[a]{_rect(facecam['cam'])},scale={pw}:{ph}:force_original_aspect_ratio=increase,crop={pw}:{ph}[cam];"
             f"[b]scale=-2:{H},crop={W}:{H}:(iw-{W})*{gx:.3f}:0[game];[game][cam]overlay=48:150[lay]")
        return g, {"hook_y": 150 + ph + 90, "caption_y": int(H * 0.72)}
    if layout == "detail" and box:      # one part of the screen, as big as it fits, over a blurred copy
        bw, bh = W, 1300
        g = (f"[0:v]split=2[bg][fg];"
             f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:3,eq=brightness=-0.12[bgb];"
             f"[fg]{_rect(box)},scale={bw}:{bh}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos[fgs];"
             f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2[lay]")
        shown = min(bh, bw * (box[3] * 9) / (box[2] * 16))
        return g, {"hook_y": int(H * 0.12), "caption_y": int(min(H * 0.80, (H + shown) / 2 + 130))}
    if layout == "face_crop":
        fx = gx
        if facecam and facecam.get("face"):
            f = facecam["face"]
            fx = f[0] + f[2] / 2
        g = f"[0:v]scale=-2:{H},crop={W}:{H}:min(max(iw*{fx:.3f}-{W // 2}\\,0)\\,iw-{W}):0[lay]"
        return g, {"hook_y": int(H * 0.15), "caption_y": int(H * 0.70)}
    if layout == "game_only":
        g = f"[0:v]scale=-2:{H},crop={W}:{H}:(iw-{W})*{gx:.3f}:0[lay]"
        return g, {"hook_y": int(H * 0.15), "caption_y": int(H * 0.70)}
    # blur_fit (default): real frame in the middle, blurred zoomed copy behind it
    fg_h = _even(W * 9 / 16 * blur_zoom)
    g = (f"[0:v]split=2[bg][fg];"
         f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:3,eq=brightness=-0.12[bgb];"
         f"[fg]scale=-2:{fg_h},crop='min(iw,{W})':{fg_h}[fgs];"
         f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2[lay]")
    top = (H - fg_h) // 2
    return g, {"hook_y": top // 2 + 40, "caption_y": top + fg_h + (H - top - fg_h) // 3}


def zoom_expr(zooms: list[dict]) -> str | None:
    """Scale factor over time: quick punch in (0.12s), hold (0.7s), ease out (0.4s)."""
    terms = []
    for z in zooms:
        a, s = float(z["at"]), float(z.get("strength", 0.15))
        terms.append(f"{s:.3f}*(between(t,{a:.2f},{a + 0.12:.2f})*(t-{a:.2f})/0.12"
                     f"+between(t,{a + 0.12:.2f},{a + 0.82:.2f})"
                     f"+between(t,{a + 0.82:.2f},{a + 1.22:.2f})*(1-(t-{a + 0.82:.2f})/0.4))")
    return "1+" + "+".join(terms) if terms else None


PUSH, PUSH_MAX = 0.006, 0.05      # slow push-in: share of the picture per second, and at most
TIGHTER = 0.07                  # every second piece after a jump cut is this much closer, so the cut looks meant


def motion_expr(shots: list[dict], segments: list, fps: int) -> str | None:
    """How much of the picture is cropped away over time (0 = nothing), for shots of a person. A still picture of
    someone talking loses people; views with a game, page or text in them are left alone."""
    cuts, acc = [], 0.0
    for a, b in segments:
        cuts.append(acc)
        acc += b - a
    terms, closer, before = [], False, None
    for s in shots:
        o0, o1 = s["out"]
        edges = [o0] + [c for c in cuts if o0 + 0.05 < c < o1 - 0.05] + [o1]
        for p, q in zip(edges, edges[1:]):
            jump = p > 0 and any(abs(p - c) < 0.05 for c in cuts)
            closer = s["layout"] == before and (not closer if jump else closer)
            before = s["layout"]
            if s["layout"] not in ("fill", "follow"):
                continue
            base, push = TIGHTER * closer, min(PUSH_MAX, PUSH * (q - p))
            f0, f1 = round(p * fps), round(q * fps)
            terms.append(f"gte(on,{f0})*lt(on,{f1})*({base:.3f}+{push:.4f}*(on-{f0})/{max(f1 - f0, 1)})")
    return "+".join(terms) or None


def motion_filter(crop: str) -> str:
    """perspective, not scale+crop: it moves by parts of a pixel, so a slow push doesn't shake."""
    l, r, t, b = f"W*0.5*({crop})", f"W-W*0.5*({crop})", f"H*0.45*({crop})", f"H-H*0.55*({crop})"
    return (f"perspective=x0='{l}':y0='{t}':x1='{r}':y1='{t}':x2='{l}':y2='{b}':x3='{r}':y3='{b}'"
            ":interpolation=cubic:sense=source:eval=frame")


def output_shots(plan: dict, segments: list) -> list[dict]:
    """The plan's shots (or one per plan for plans without shots), with their start/end in the edited video."""
    t = Timeline(segments)
    shots = plan.get("shots")
    if not shots:
        return [{"layout": plan["layout"], "x": plan.get("game_x", 0.5), "out": (0.0, t.total), "src": segments[0][0], "whole": True}]
    out, acc = [], 0.0
    for s in shots:
        n = s["to"] - s["from"]
        out.append({**s, "out": (acc, acc + n), "src": s["from"]})
        acc += n
    out[-1]["out"] = (out[-1]["out"][0], t.total)
    return out


def shots_graph(shots: list[dict], plan: dict, facecam: dict | None, timeline: Timeline, zooms: list[dict],
                fps: int) -> tuple[str, list[dict], list[dict]]:
    """[src] -> [lay]. Each shot gets its own layout and they're joined frame-exactly.
    Returns (graph, text spots per shot, zooms for the whole picture)."""
    parts, spots, full = [], [], []
    many = len(shots) > 1
    if many:
        parts.append(f"[src]split={len(shots)}" + "".join(f"[in{i}]" for i in range(len(shots))))
    for i, s in enumerate(shots):
        o0, o1 = s["out"]
        split = s["layout"] == "facecam_split" and facecam and facecam.get("cam")
        cam_z, game_z = [], []
        for z in zooms:
            if o0 <= z["at"] < o1 or (i == len(shots) - 1 and z["at"] >= o1):
                at = {"at": z["at"] - o0, "strength": z["strength"]}
                if split and z.get("target") == "face":
                    cam_z.append(at)
                elif split and z.get("target") == "game":
                    game_z.append(at)
                else:
                    full.append(z)
        focus = focus_expr(plan.get("focus"), timeline if s.get("whole") else Timeline([[s["from"], s["to"]]]))
        g, spot = layout_graph(s["layout"], facecam, s.get("x", 0.5), cam_zoom=zoom_expr(cam_z), game_zoom=zoom_expr(game_z),
                               focus=focus, box=s.get("box"))
        g = g.replace("[0:v]", f"[in{i}]" if many else "[src]", 1)
        if many:
            f0, f1 = round(o0 * fps), round(o1 * fps)
            cut = f"trim=start_frame={f0}" + (f":end_frame={f1}" if i < len(shots) - 1 else "")
            g = g.replace(f"[in{i}]", f"[in{i}]{cut},setpts=PTS-STARTPTS,", 1)
            # the same label names in every shot: number them
            g = re.sub(r"\[([a-z]\w*)\]", lambda m: m.group(0) if m.group(1) == f"in{i}" else f"[{m.group(1)}_{i}]", g)
            g += f";[lay_{i}]setsar=1,format=yuv420p[s{i}]"
        parts.append(g)
        if s.get("captions"):
            spot = {**spot, "caption_y": int(H * SPOTS[s["captions"]])}
        spots.append(spot)
    if many:
        parts.append("".join(f"[s{i}]" for i in range(len(shots))) + f"concat=n={len(shots)}:v=1:a=0[lay]")
    return ";".join(parts), spots, full


def render(src: Path, plan: dict, out: Path, campaign: dict | None = None, words=None, facecam: dict | None = None,
           caption_style: dict | None = None, encoder: str = "auto", fps: int = 30) -> Path:
    """Render `src` according to a validated plan (see studio.director.validate)."""
    campaign = campaign or {}
    segments = [list(s) for s in plan.get("segments") or [plan["keep"]]]
    start, end = segments[0][0], segments[-1][1]
    timeline = Timeline(segments)
    dur = timeline.total
    shots = output_shots(plan, segments)
    zooms = [{**z, "at": timeline.out(z["at"])} for z in plan.get("zooms", []) if timeline.out(z["at"]) is not None]
    zooms = [{"at": z["at"], "strength": z.get("strength", 0.15), "target": z.get("target")} for z in zooms]
    graph, spots, full_zooms = shots_graph(shots, plan, facecam, timeline, zooms, fps)
    if len(segments) > 1 or len(shots) > 1:
        # jump cuts: keep only the chosen parts of the trimmed input.
        # fps first: streams drop frames (a "60 fps" Twitch stream can really be 52), and numbering those
        # frames as if they were evenly spaced plays the picture faster than the sound
        sel = "+".join(f"between(t,{a - start:.3f},{b - start:.3f})" for a, b in segments)
        graph = f"[0:v]fps={fps}:start_time=0,select='{sel}',setpts=N/{fps}/TB[src];" + graph
    else:
        graph = graph.replace("[src]", "[0:v]", 1)
    chain = "[lay]"
    move = motion_expr(shots, segments, fps) if plan.get("motion") else None
    if move or plan.get("polish"):       # streams look flat and soft next to what else is in a feed
        steps = [f"fps={fps}", *([motion_filter(move)] if move else []),
                 *(["eq=contrast=1.04:saturation=1.12", "unsharp=5:5:0.45:5:5:0"] if plan.get("polish") else [])]
        graph += f";{chain}{','.join(steps)}[pol]"
        chain = "[pol]"
    zx = zoom_expr(full_zooms)
    if zx:
        graph += (f";{chain}scale=w='trunc({W}*({zx})/2)*2':h='trunc({H}*({zx})/2)*2':eval=frame,"
                  f"crop={W}:{H}[zm]")
        chain = "[zm]"

    inputs = ["-ss", f"{start:.2f}", "-t", f"{end - start:.2f}", "-i", str(Path(src).resolve())]
    n_in = 1
    logo = campaign.get("logo_path")
    if logo and Path(logo).exists() and plan.get("logo"):
        lw = _even(W * float(plan["logo"].get("scale", 0.18)))
        corner = plan["logo"].get("corner", "top_right")
        m = 48
        x = m if "left" in corner else f"W-w-{m}"
        y = 90 if "top" in corner else f"H-h-{int(H * 0.2)}"   # bottom logo sits above the app's buttons
        opacity = float(campaign.get("logo_opacity", 0.92))
        inputs += ["-loop", "1", "-i", str(Path(logo).resolve())]
        graph += (f";[{n_in}:v]scale={lw}:-2,format=rgba,colorchannelmixer=aa={opacity:.2f}[lg];"
                  f"{chain}[lg]overlay={x}:{y}:shortest=1[lgo]")
        chain = "[lgo]"
        n_in += 1

    sfx_inputs = []
    for s in plan.get("sfx", []):
        at = timeline.out(float(s["at"]))
        if s.get("sound") in SFX and at is not None:
            sfx_inputs.append((n_in, at, float(s.get("volume", 0.8)), s["sound"]))
            inputs += ["-i", str(SFX_DIR / f"{s['sound']}.wav")]
            n_in += 1

    music, music_in = campaign.get("music_path"), None
    if music and Path(music).exists():
        inputs += ["-stream_loop", "-1", "-i", str(Path(music).resolve())]
        music_in = n_in
        n_in += 1

    enc = encode.pick(encoder)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        style = dict(caption_style or {})
        def caption_y(t: float) -> int:
            # a plan can move the captions (share of the height), e.g. off text being read
            if plan.get("caption_at"):
                return int(H * float(plan["caption_at"]))
            k = next((i for i, sh in enumerate(shots) if t < sh["out"][1]), len(shots) - 1)
            return spots[k]["caption_y"]

        notes = []
        for n in plan.get("on_screen_text") or []:
            at = timeline.out(float(n["from"]))
            if at is not None:
                notes.append({**n, "start": at, "end": min(dur, at + float(n["to"]) - float(n["from"]))})
        cta = plan.get("cta") if dur >= 8 else None        # the call to action closes the clip
        ass = captions.build_ass(timeline.words(words or []), 0.0, dur, style, preset=plan.get("caption_style"),
                                 emphasis=plan.get("emphasis_words", []), hook=plan.get("hook"),
                                 caption_y=caption_y,
                                 hook_y=int(H * float(plan["hook_at"])) if plan.get("hook_at") else spots[0]["hook_y"],
                                 font=campaign.get("font_name"), notes=notes, cta=cta)
        (tmp / "captions.ass").write_text(ass, encoding="utf-8")
        fonts = tmp / "fonts"
        shutil.copytree(captions.FONTS_DIR, fonts)
        if campaign.get("font_path") and Path(campaign["font_path"]).exists():
            shutil.copy(campaign["font_path"], fonts)
        # bare relative names: ffmpeg runs inside tmp, which avoids Windows drive-letter escaping
        graph += f";{chain}ass=captions.ass:fontsdir=fonts,fps={fps},setsar=1,format=yuv420p[v]"

        has_audio = _has_audio(src)
        if has_audio:
            # One steady gain to -14 LUFS (measured first), not loudnorm's dynamic mode: on a quiet
            # stream that pumped the background hiss up in every pause. Sounds go in *after* the
            # stream is levelled, under the voice, then a limiter catches peaks.
            gain = stream_gain(src, start, end - start)
            asel = ""
            if len(segments) > 1:
                asel = "aselect='" + "+".join(f"between(t,{a - start:.3f},{b - start:.3f})" for a, b in segments) + "',asetpts=N/SR/TB,"
            mix = [f"[0:a]{asel}aresample=48000,highpass=f=60,volume={gain:.2f}dB[a0]"]
            labels = ["[a0]"]
            for idx, at, vol, _ in sfx_inputs:
                ms = int(at * 1000)
                mix.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,volume={min(vol, 0.5) * SFX_LEVEL:.3f},"
                           f"adelay={ms}|{ms}[s{idx}]")
                labels.append(f"[s{idx}]")
            if music_in is not None:
                level = stream_gain(Path(music), 0, 60) - MUSIC_UNDER
                mix[0] = mix[0].replace("[a0]", ",aformat=channel_layouts=stereo,asplit=2[a0][key]")
                mix.append(f"[{music_in}:a]aresample=48000,aformat=channel_layouts=stereo,volume={level:.2f}dB,atrim=0:{dur:.2f},"
                           f"afade=t=in:d=0.4,afade=t=out:st={max(0.0, dur - 1.2):.2f}:d=1.2[bed]")
                mix.append("[bed][key]sidechaincompress=threshold=0.05:ratio=3:attack=30:release=500[music]")
                labels.append("[music]")
            if len(labels) > 1:
                mix.append(f"{''.join(labels)}amix=inputs={len(labels)}:duration=first:normalize=0[am]")
                src_a = "[am]"
            else:
                src_a = "[a0]"
            mix.append(f"{src_a}alimiter=limit=0.84:level=disabled,aresample=48000[a]")
            graph += ";" + ";".join(mix)

        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", graph,
               "-map", "[v]", "-t", f"{dur:.2f}"]
        if has_audio:
            cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
        cmd += [*encode.video_args(enc), "-movflags", "+faststart", "out.mp4"]
        r = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True)
        if r.returncode != 0 and enc != "libx264":
            log.warning("%s failed, retrying with libx264: %s", enc, r.stderr[-300:])
            i = cmd.index("-c:v")
            cmd[i:i + len(encode.video_args(enc))] = encode.video_args("libx264")
            r = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {r.stderr[-1200:]}")
        out.parent.mkdir(parents=True, exist_ok=True)
        final = tmp / "out.mp4"
        intro, outro = campaign.get("intro_path"), campaign.get("outro_path")
        if (intro and Path(intro).exists()) or (outro and Path(outro).exists()):
            final = _join(tmp, [intro, str(final), outro], enc, fps)
        shutil.move(str(final), out)
    return out


def _has_audio(path) -> bool:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return bool(r.stdout.strip())


def _duration(path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    return float(r.stdout.strip() or 0)


def _join(tmp: Path, parts: list[str | None], enc: str, fps: int) -> Path:
    """Campaign intro/outro + main clip, all normalised to 1080x1920, fps, stereo 48k."""
    files = [p for p in parts if p and Path(p).exists()]
    inputs, chains = [], []
    for i, f in enumerate(files):
        inputs += ["-i", str(Path(f).resolve())]
        silent = not _has_audio(f)
        if silent:   # give silent clips a silent track of the same length, so concat lines up
            inputs += ["-f", "lavfi", "-t", f"{_duration(f):.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        chains.append((i, silent))
    filt, labels, idx = [], [], 0
    for i, silent in chains:
        filt.append(f"[{idx}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,"
                    f"fps={fps},setsar=1,format=yuv420p[v{i}]")
        a_idx = idx + 1 if silent else idx
        filt.append(f"[{a_idx}:a]aresample=48000,aformat=channel_layouts=stereo[a{i}]")
        labels.append(f"[v{i}][a{i}]")
        idx += 2 if silent else 1
    filt.append(f"{''.join(labels)}concat=n={len(chains)}:v=1:a=1[v][a]")
    out = tmp / "joined.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", ";".join(filt),
                    "-map", "[v]", "-map", "[a]", *encode.video_args(enc), "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart", str(out)], check=True, capture_output=True)
    return out
