"""The director: decides how each clip is edited.

It reads the campaign brief and rules, the word-timed transcript, how chat reacted, where
the streamer's webcam is, and looks at frames from the clip. It returns an edit plan:
what to keep, layout, hook title, caption style, words to emphasise, zoom punch-ins,
sound hits, logo, and the post title/caption/hashtags.

By default the free built-in director (studio/free_director.py) decides: no AI, no cost.
Switch Settings -> Director to "Claude (paid)" with an Anthropic API key to have Claude plan
each edit instead; if that call fails, the free director takes over so editing never stops.
`validate()` runs on every plan either way and enforces the campaign's hard rules.
"""
from __future__ import annotations

import base64
import json
import logging
import random
import re
import subprocess

from studio import footage, postcopy
from studio.editor import shots as shots_mod
from studio.editor.captions import HOOK_LOOKS, PRESETS
from studio.editor.render import SFX
from studio.editor.transcribe import Word

log = logging.getLogger("director")

LAYOUTS = ["facecam_split", "face_crop", "blur_fit", "game_only", "follow", "cam_only", "fill", "pip", "detail"]
CORNERS = ["top_left", "top_right", "bottom_left", "bottom_right", "none"]
STYLES = list(PRESETS)
SOUNDS = sorted(SFX) or ["boom", "whoosh", "pop", "riser", "ding", "bass_drop"]
DEFAULT_MODEL = "claude-opus-5-5"

PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["keep_start", "keep_end", "layout", "game_x", "webcam_box", "hook_text", "hook_seconds",
                 "caption_style", "emphasis_words", "zooms", "sfx", "logo_corner", "post_title", "post_caption",
                 "hashtags", "why", "quality", "skip", "skip_reason"],
    "properties": {
        "keep_start": {"type": "number", "description": "seconds into the source clip where the edit starts"},
        "keep_end": {"type": "number", "description": "seconds into the source clip where the edit ends"},
        "layout": {"type": "string", "enum": LAYOUTS},
        "game_x": {"type": "number", "description": "0..1 horizontal focus of the gameplay crop (0.5 = centre)"},
        "webcam_box": {
            "type": "object", "additionalProperties": False, "required": ["present", "x", "y", "w", "h"],
            "properties": {"present": {"type": "boolean"}, "x": {"type": "number"}, "y": {"type": "number"},
                           "w": {"type": "number"}, "h": {"type": "number"}},
            "description": "the streamer's webcam overlay as fractions of the frame (0..1), if one is visible",
        },
        "hook_text": {"type": "string", "description": "title shown at the top for the first seconds; 2-7 words; '' for none"},
        "hook_seconds": {"type": "number"},
        "caption_style": {"type": "string", "enum": STYLES},
        "emphasis_words": {"type": "array", "items": {"type": "string"}},
        "zooms": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["at", "strength"],
            "properties": {"at": {"type": "number"}, "strength": {"type": "number"}}}},
        "sfx": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["at", "sound"],
            "properties": {"at": {"type": "number"}, "sound": {"type": "string", "enum": SOUNDS}}}},
        "logo_corner": {"type": "string", "enum": CORNERS},
        "post_title": {"type": "string"},
        "post_caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "why": {"type": "string", "description": "one sentence: why these editing choices fit this clip"},
        "quality": {"type": "integer", "description": "1-10: how likely this clip is to do well"},
        "skip": {"type": "boolean"},
        "skip_reason": {"type": "string"},
    },
}

SYSTEM = """You are the lead editor of a short-form clipping channel. Streams are monitored automatically; when chat and audio spike, a ~1 minute clip is captured. Your job: turn each captured clip into a vertical (9:16) Short / TikTok / Reel that people watch to the end, for a paid clipping campaign.

Priorities, in order:
1. The campaign brief's requirements are hard rules (required text, hashtags, tags, logo, tone, banned content, length). Never break them.
2. Start strong: begin at most ~1 second before the first interesting line or action. Cut dead air at the start. End right after the reaction lands; don't trail off.
3. Make it feel edited, not just cropped, but don't overdo it. Pick what THIS clip needs:
   - layout: "facecam_split" (webcam on top, gameplay below) when a webcam overlay is visible and the streamer's reaction matters; "face_crop" for just-chatting/IRL where the person fills the frame; "game_only" when the action is in the middle of the screen and the webcam doesn't matter; "blur_fit" when the whole wide frame must stay visible.
   - hook_text: a short, punchy title (2-7 words) that creates curiosity about what's coming, written like a viral Short. True to the clip: no lies, no fake drama. Use the language the campaign asks for; otherwise the language spoken in the clip. No emoji (they're added to the post caption instead). Leave empty if a hook would hurt.
   - caption_style: vary between clips. Avoid repeating the styles listed as recently used, unless the brief asks for one look.
   - emphasis_words: 1-4 words from the transcript that carry the punchline or emotion.
   - zooms: 0-3 punch-ins exactly when the reaction or key moment hits (strength 0.08-0.22).
   - sfx: 0-3 sounds that support a beat (e.g. "boom"/"bass_drop" on the payoff, "whoosh" on a cut-in, "pop" on a reveal, "riser" before a payoff, "ding" on a correct/clean moment). Silence is fine when the audio already hits.
4. Post text: post_title (short), post_caption (one or two lines in the creator-friendly voice of the campaign, may include emoji), hashtags (include every hashtag the brief requires).
5. Be honest in quality (1-10). Set skip=true with a reason if the clip is unusable (nothing happens, breaks the brief, offensive, mostly ads/menus).

All times are seconds in the SOURCE clip's timeline. The detected moment (when chat exploded, already shifted back for chat delay) is given; the payoff is usually close to it. The webcam_box is your read of where the streamer's webcam overlay is in the frames (fractions 0..1 of the full frame); set present=false if there is none."""


# --------------------------------------------------------------------------- context
def frame_jpegs(path, times: list[float], width: int = 512) -> list[bytes]:
    out = []
    for t in times:
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(t, 0):.2f}", "-i", str(path),
                            "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "4", "-f", "image2", "-c:v", "mjpeg", "-"],
                           capture_output=True)
        if r.stdout:
            out.append(r.stdout)
    return out


def transcript_text(words: list[Word]) -> str:
    """Compact word-timed transcript: '[3.2] no way [3.9] he actually ...' every few words."""
    parts, last = [], -10.0
    for w in words:
        if w.start - last >= 1.5:
            parts.append(f"[{w.start:.1f}]")
            last = w.start
        parts.append(w.text)
    return " ".join(parts)


def build_context(clip: dict, campaign: dict, words: list[Word], facecam: dict | None, duration: float,
                  recent_styles: list[str] | None = None, notes: str = "", previous_plan: dict | None = None,
                  loudness: list | None = None, language: str | None = None, recent_hooks: list[str] | None = None) -> dict:
    m = clip.get("moment_offset")
    moment = float(m) if m is not None else duration / 2
    return {
        "duration": round(duration, 2), "moment": round(moment, 2), "channel": clip.get("channel", ""),
        "signals": clip.get("signals") or {}, "words": words, "facecam": facecam or {"kind": "none"},
        "recent_styles": recent_styles or [], "notes": notes, "previous_plan": previous_plan,
        "campaign": campaign, "loudness": loudness or [], "language": language, "recent_hooks": recent_hooks or [],
        "viewer_clips": clip.get("viewer_clips", 0), "scout": clip.get("scout"), "title": clip.get("vod_title") or "",
    }


# --------------------------------------------------------------------------- AI director
def _user_content(ctx: dict, frames: list[bytes], frame_times: list[float]) -> list[dict]:
    c = ctx["campaign"]
    brief = {
        "campaign": c.get("name"), "brief": c.get("brief", ""), "min_seconds": c.get("min_seconds"),
        "max_seconds": c.get("max_seconds"), "required_text": c.get("required_text", []),
        "cta": c.get("cta", ""), "banned": c.get("banned", ""), "has_logo": bool(c.get("logo_path")),
        "preferred_layout": c.get("layout") or "director decides",
        "preferred_caption_style": c.get("caption_style") or "director decides (vary)",
        "hook_enabled": c.get("hook", True),
        "streamer_pronoun": c.get("pronoun") or "they",
    }
    fc = ctx["facecam"]
    info = {
        "clip_seconds": ctx["duration"], "detected_moment_at": ctx["moment"], "channel": ctx["channel"],
        "chat_signals": ctx["signals"], "auto_webcam_detection": {"kind": fc.get("kind"), "cam": fc.get("cam")},
        "recently_used_caption_styles": ctx["recent_styles"][-4:],
        "available_sounds": SOUNDS, "available_caption_styles": STYLES,
    }
    content: list[dict] = [{"type": "text", "text": "CAMPAIGN\n" + json.dumps(brief, ensure_ascii=False, indent=1)}]
    for jpg, t in zip(frames, frame_times):
        content.append({"type": "text", "text": f"Frame at {t:.1f}s:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.standard_b64encode(jpg).decode()}})
    content.append({"type": "text", "text": "CLIP\n" + json.dumps(info, ensure_ascii=False, indent=1)
                    + "\n\nTRANSCRIPT (word timings in brackets)\n" + (transcript_text(ctx["words"]) or "(no speech)")})
    if ctx.get("notes"):
        content.append({"type": "text", "text": "The human editor reviewed your previous edit and asks for changes. "
                        "Apply these notes:\n" + ctx["notes"] + "\n\nPrevious plan:\n" + json.dumps(ctx.get("previous_plan") or {})})
    content.append({"type": "text", "text": "Return the edit plan."})
    return content


def ai_plan(ctx: dict, clip_path, api_key: str, model: str = DEFAULT_MODEL, effort: str = "medium") -> dict:
    """Ask Claude for the plan. Raises on any failure (the caller falls back to rules)."""
    import anthropic
    times = sorted({round(max(0.5, min(ctx["duration"] - 0.5, t)), 1)
                    for t in (ctx["moment"] - 4, ctx["moment"], ctx["moment"] + 2.5, ctx["moment"] + 6)})
    frames = frame_jpegs(clip_path, times)
    client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=180)
    resp = client.beta.messages.create(
        model=model, max_tokens=8000, system=SYSTEM,
        betas=["server-side-fallback-2026-07-01"], fallbacks="default",   # re-run on another model if one declines
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": PLAN_SCHEMA}},
        messages=[{"role": "user", "content": _user_content(ctx, frames, times)}],
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("the model declined this clip")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("plan was cut off (max_tokens)")
    text = next(b.text for b in resp.content if b.type == "text")
    raw = json.loads(text)
    raw["_source"] = f"ai:{resp.model}"
    raw["_usage"] = {"input": resp.usage.input_tokens, "output": resp.usage.output_tokens}
    return raw


# --------------------------------------------------------------------------- rule-based director
GENERIC_HOOKS = ["WAIT FOR IT", "CHAT LOST IT", "NOBODY SAW THIS COMING", "THIS WENT WRONG FAST",
                 "NOBODY EXPECTED THIS", "WATCH TILL THE END", "THE REACTION THOUGH"]


def apply_notes(plan: dict, notes: str, ctx: dict) -> dict:
    """Rule-based handling of common re-edit requests (the AI director understands anything)."""
    n = notes.lower()
    if not n:
        return plan
    p = dict(plan)
    if re.search(r"no (sound|sfx|effects?)|without sound|remove sound", n):
        p["sfx"] = []
    if re.search(r"no zoom|without zoom|remove zoom", n):
        p["zooms"] = []
    if re.search(r"no hook|without (a )?hook|remove (the )?hook", n):
        p["hook_text"] = ""
    for word, layout in (("crop", "face_crop"), ("facecam", "facecam_split"), ("blur", "blur_fit"), ("game only", "game_only")):
        if word in n:
            p["layout"] = layout
    for name in PRESETS:
        if name.split("_")[0] in n or name.replace("_", " ") in n:
            p["caption_style"] = name
    m = re.search(r"start (\d+(?:\.\d+)?)\s*s(?:ec\w*)? later", n)
    if m:
        p["keep_start"] = p["keep_start"] + float(m.group(1))
    m = re.search(r"(?:end|stop) (\d+(?:\.\d+)?)\s*s(?:ec\w*)? (?:earlier|sooner)", n)
    if m:
        p["keep_end"] = p["keep_end"] - float(m.group(1))
    if "shorter" in n:
        p["keep_end"] = p["keep_start"] + (p["keep_end"] - p["keep_start"]) * 0.75
    if "longer" in n:
        p["keep_start"], p["keep_end"] = max(0.0, p["keep_start"] - 4), min(ctx["duration"], p["keep_end"] + 4)
    m = re.search(r"hook[^\"“]*[\"“]([^\"”]+)[\"”]", notes)
    if m:
        p["hook_text"] = m.group(1)
    elif "hook" in n and not re.search(r"no hook|remove", n):
        p["hook_text"] = random.choice([h for h in GENERIC_HOOKS if h != plan.get("hook_text")])
    p["why"] = f"Re-edited with your notes: {notes.strip()}"
    return p


def rule_plan(ctx: dict, seed: int | None = None) -> dict:
    """The free built-in director (studio/free_director.py)."""
    from studio import free_director
    return free_director.rule_plan(ctx, seed)


# --------------------------------------------------------------------------- validation
def _num(v, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def whole(text: str, limit: int) -> str:
    """At most `limit` characters, never ending inside a word ("...KEEPS DOIN")."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit + 1].rsplit(None, 1)
    return (cut[0] if len(cut) > 1 else text[:limit]).rstrip(" ,;:-\u2013\u2014")


HOOK_MAX = 60       # four lines on screen


def validate(raw: dict, ctx: dict) -> dict:
    """Clamp everything into range, enforce campaign rules, convert to the render plan format."""
    c, dur = ctx["campaign"], ctx["duration"]
    lo, hi = float(c.get("min_seconds") or 0), float(c.get("max_seconds") or dur)
    start = min(max(_num(raw.get("keep_start"), 0), 0), max(dur - 1, 0))
    end = min(max(_num(raw.get("keep_end"), dur), start + 1), dur)
    if end - start > hi:
        end = start + hi
    if end - start < lo:   # grow toward the end first, then the start
        end = min(dur, start + lo)
        start = max(0.0, end - lo)
    story = raw.get("_story") or {}
    payoff = _num(story.get("payoff_at"), None) if story.get("payoff_at") is not None else None
    segments = clean_segments(raw.get("_segments"), dur, lo, hi, payoff) if raw.get("_segments") else [[round(start, 2), round(end, 2)]]
    # cut on the speech, not on whatever second was named: whole sentences, no run-on
    words = ctx.get("words") or []
    if words:
        snapped = snap_segments(segments, words, dur, story)
        segments = clean_segments([{"from": a, "to": b} for a, b in snapped], dur, lo, hi, payoff)
    start, end = segments[0][0], segments[-1][1]

    fc = dict(ctx["facecam"] or {})
    box = raw.get("webcam_box") or {}
    if box.get("present") and not fc.get("cam") and 0.03 < _num(box.get("w"), 0) < 0.6 and 0.03 < _num(box.get("h"), 0) < 0.7:
        x, y, w, h = (min(max(_num(box.get(k), 0), 0), 1) for k in "xywh")
        fc = {"kind": "webcam", "cam": [x, y, min(w, 1 - x), min(h, 1 - y)], "source": "ai"}
    layout = c.get("layout") or raw.get("layout") or ("blur_fit" if not raw.get("_shots") else None)
    if layout not in LAYOUTS or layout == "detail":
        layout = "blur_fit"
    if layout == "facecam_split" and not fc.get("cam"):
        layout = "face_crop" if fc.get("kind") == "center_face" else "blur_fit"

    if footage.is_footage(ctx.get("channel")) and not c.get("layout"):
        layout = "game_only"        # full height; the supplied vertical reels already follow the ball
    if layout in ("cam_only", "pip") and not fc.get("cam"):
        layout = "blur_fit"
    solo = bool(c.get("full_camera")) and not footage.is_footage(ctx.get("channel"))
    if solo:                        # the campaign turns down every view where the streamer shares the frame
        layout, fc = "fill", {"kind": "camera", "source": "campaign"}
    if layout == "follow" and fc.get("overlay"):    # there is a real webcam box: the camera isn't full screen
        layout = "facecam_split"
    asked = raw.get("_shots")
    if solo and asked:
        asked = [{**s, "view": "person_full"} for s in asked if isinstance(s, dict)]
    shots = shots_mod.clean(asked, segments, fc, layout) if asked and (solo or not c.get("layout")) else []
    if shots:
        layout = shots_mod.main_layout(shots)
    focus = [{"t": round(_num(p.get("t"), 0), 2), "x": round(min(max(_num(p.get("x"), 0.5), 0), 1), 3)}
             for p in raw.get("_focus") or [] if isinstance(p, dict)] if any(
                 l in shots_mod.FOLLOWS for l in [layout, *[s["layout"] for s in shots]]) else []

    def inside(t: float) -> bool:
        return any(a + 0.2 <= t <= b - 0.3 for a, b in segments)

    zooms = []
    for z in raw.get("zooms") or []:
        at = _num(z.get("at"), -1)
        if inside(at) and all(abs(at - o["at"]) >= 3 for o in zooms):     # punch-ins need room to breathe
            item = {"at": round(at, 2), "strength": round(min(max(_num(z.get("strength"), 0.14), 0.06), 0.25), 3)}
            if z.get("target") in ("face", "game"):
                item["target"] = z["target"]
            if z.get("why"):
                item["why"] = str(z["why"])[:200]
            zooms.append(item)
    # a punch-in on a wide or detail view only crops off what the view is there to show
    zooms = [z for z in zooms if not any(s["from"] <= z["at"] <= s["to"] and s["layout"] in ("blur_fit", "detail") for s in shots)][:5]
    fixes = [{"at": _num(f.get("at"), -1), "heard": str(f.get("heard") or ""), "correct": str(f.get("correct") or "").strip()}
             for f in raw.get("_caption_fixes") or [] if isinstance(f, dict) and f.get("heard") and str(f.get("correct") or "").strip()
             and str(f["correct"]).strip().lower() != str(f["heard"]).strip().lower()][:40]
    if ctx.get("roster"):       # a player's name that was heard stays: the director may only repair spelling
        fixes = [f for f in fixes if not footage.named(f["heard"], ctx["roster"])
                 or footage.named(f["heard"], ctx["roster"]) == footage.named(f["correct"], ctx["roster"])]
    labels = [{"from": round(_num(n.get("from"), -1), 2), "to": round(_num(n.get("to"), -1), 2), "text": whole(str(n.get("text")), 40),
               "spot": n.get("spot") if n.get("spot") in shots_mod.SPOTS else "top"}
              for n in raw.get("_on_screen_text") or [] if isinstance(n, dict) and str(n.get("text") or "").strip()
              and inside(_num(n.get("from"), -1)) and 0.8 <= _num(n.get("to"), 0) - _num(n.get("from"), 0) <= 8][:2]
    sfx = [{"at": round(_num(s.get("at"), -1), 2), "sound": s.get("sound")}
           for s in raw.get("sfx") or [] if s.get("sound") in SFX and start <= _num(s.get("at"), -1) <= end - 0.2][:4]

    hook_text = whole(postcopy.no_times(re.sub(r"\s+", " ", str(raw.get("hook_text") or ""))), HOOK_MAX) if c.get("hook", True) else ""
    style = c.get("caption_style") or raw.get("caption_style")
    if style not in PRESETS:
        style = STYLES[0]
    corner = raw.get("logo_corner")
    logo = None
    if c.get("logo_path"):
        corner = c.get("logo_corner") or (corner if corner in CORNERS and corner != "none" else "top_right")
        logo = {"corner": corner, "scale": float(c.get("logo_scale") or 0.16)}

    tags = [t if t.startswith(("#", "@")) else f"#{t}" for t in (raw.get("hashtags") or []) if t.strip()]
    caption = str(raw.get("post_caption") or "").strip()
    for req in c.get("required_text") or []:     # campaign requirements always make it in
        if req.startswith(("#", "@")):
            if req not in tags and req not in caption:
                tags.append(req)
        # a plain word (a name) goes in the caption text itself; "#gabbygolfgirl" doesn't count as saying "Gabby"
        elif not re.search(rf"\b{re.escape(req)}\b", re.sub(r"[#@]\w+", " ", caption), re.I):
            caption = f"{req}: {caption}" if caption else req
    ctas = cta_options(c.get("cta"))
    if ctas and not any(_flat(x) in _flat(caption) for x in ctas):     # a different one per clip, if there are several
        caption = f"{caption}\n\n{ctas[sum(map(ord, hook_text or caption)) % len(ctas)]}".strip()
    used = next((x for x in ctas if _flat(x) in _flat(caption)), "")
    q = int(min(max(_num(raw.get("quality"), 5), 1), 10))
    return {
        "keep": [round(start, 2), round(end, 2)], "layout": layout, "game_x": min(max(_num(raw.get("game_x"), 0.5), 0), 1),
        "facecam": fc, "hook": {"text": hook_text, "seconds": min(max(_num(raw.get("hook_seconds"), 2.5), 1.0), 4.0),
                                "box_color": c.get("brand_color") or "#E8202A",
                                "look": hook_look(hook_text, c)} if hook_text else None,
        # slow push-in and reframing at jump cuts: not on sports reels or shows, which have their own camera work
        "motion": not footage.is_footage(ctx.get("channel")) and not c.get("show"), "polish": True,
        "caption_style": style, "emphasis_words": [str(w) for w in raw.get("emphasis_words") or []][:4],
        "zooms": zooms, "sfx": sfx, "logo": logo,
        "cta": {"text": used, "seconds": 2.5, "box_color": c.get("brand_color")} if used and c.get("cta_on_clip") else None,
        "post": {"title": whole(str(raw.get("post_title") or " ".join(w[:1].upper() + w[1:].lower() for w in hook_text.split())), 100),
                 "caption": caption, "hashtags": tags},
        "why": str(raw.get("why") or ""), "quality": q,
        "skip": bool(raw.get("skip")), "skip_reason": str(raw.get("skip_reason") or ""),
        "source": raw.get("_source", "ai"), "usage": raw.get("_usage"), "kind": raw.get("_kind"),
        "segments": segments, "focus": focus, "shots": shots,
        "edit_type": raw.get("_edit_type"), "edit_plan": str(raw.get("_edit_plan") or "")[:900],
        "caption_why": str(raw.get("_caption_why") or "")[:300], "caption_fixes": fixes, "on_screen_text": labels,
        # where the captions were moved to survives a re-edit in the same layout
        "caption_at": (ctx.get("previous_plan") or {}).get("caption_at")
        if (ctx.get("previous_plan") or {}).get("layout") == layout else None, "speech": [s for s in raw.get("_speech") or [] if isinstance(s, dict)],
        "watched": raw.get("_watched") or None, "story": raw.get("_story") or None,
        "hook_why": raw.get("_hook_why") or "", "layout_why": raw.get("_layout_why") or "",
    }


def hook_look(text: str, camp: dict) -> str:
    """Clips take turns with the looks. A campaign that set its own colour keeps it."""
    if (camp.get("brand_color") or "#E8202A").upper() != "#E8202A":
        return "brand_box"
    return list(HOOK_LOOKS)[sum(map(ord, text)) % len(HOOK_LOOKS)]


def cta_options(cta: str | None) -> list[str]:
    """A campaign can give several calls to action, separated by |."""
    return [x.strip() for x in str(cta or "").split("|") if x.strip()]


def _flat(s: str) -> str:
    return re.sub(r"[^\w]+", " ", s.lower()).strip()


PAUSE = 0.45              # a gap between words this long is a natural cut point
MAX_STRETCH = 6.0         # how far a cut may move to land on a sentence boundary
RUN_ON_TAIL = 8.0         # a "next part of the video" sentence this close to the end is a run-on
_SENT_END = re.compile(r"[.!?…]['\")\]]*$")
# a new sentence starting with these, after the reaction, is the next segment of the video
_NEW_TOPIC = re.compile(   # a real "next part" phrase; a bare "Okay" is usually still the reaction
    r"^((all ?right|alright) (so|let'?s|now)|(okay|ok) (so )?(now|next|let'?s)|next|now let'?s|moving on|anyway|anyways)\b", re.I)
_OUTRO = re.compile(r"\b(next video|subscribe|see you (guys )?(in|next|tomorrow)|that'?s (it|all) for)\b", re.I)


def pauses(words: list[Word], gap: float = PAUSE) -> list[float]:
    """Moments between words where a cut sounds natural (after a sentence or a pause)."""
    out = []
    for a, b in zip(words, words[1:]):
        if b.start - a.end >= gap or _SENT_END.search(a.text.strip()):
            out.append(round((a.end + b.start) / 2, 2))
    return out


def _sentence_starts(words: list[Word]) -> list[int]:
    return [0] + [i + 1 for i, (a, b) in enumerate(zip(words, words[1:]))
                  if b.start - a.end >= PAUSE or _SENT_END.search(a.text.strip())]


def snap_segments(segs: list[list[float]], words: list[Word], dur: float, story: dict | None = None) -> list[list[float]]:
    """Move the cut points onto the speech so a clip never starts or ends mid-sentence, and
    doesn't run into the next part of the video.

    - start: back to the start of the sentence it lands in (at most 6 s; else forward to the next one)
    - end: on to the end of the sentence it lands in (at most 6 s), plus a short tail
    - after the reaction, a new sentence like "All right, now let's…" is the next segment: end before it
    - jump cuts inside the clip never cut through a word
    """
    if not words or not segs:
        return segs
    words = sorted(words, key=lambda w: w.start)
    starts = _sentence_starts(words)
    sent_start_times = [words[i].start for i in starts]
    sent_end_times = [words[j - 1].end for j in starts[1:]] + [words[-1].end]
    out = [list(s) for s in segs]

    def inside_sentence(t: float) -> tuple[int, int] | None:
        """(first word, last word) of the sentence being spoken at time t (strictly inside), or None in a pause."""
        for k, i in enumerate(starts):
            j = (starts[k + 1] - 1) if k + 1 < len(starts) else len(words) - 1
            if words[i].start + 0.05 < t < words[j].end - 0.05:
                return i, j
        return None

    def lead_in(i: int) -> float:
        """A moment before word i starts, without reaching back into the word before it."""
        floor = words[i - 1].end + 0.02 if i > 0 else 0.0
        return max(floor, words[i].start - 0.25, 0.0)

    def tail(j: int) -> float:
        """A moment after word j ends, without reaching into the word after it."""
        ceil = words[j + 1].start - 0.03 if j + 1 < len(words) else dur
        return min(ceil, words[j].end + 0.4, dur)

    def nearest_gap(t: float) -> float:
        """The closest point between two words (no cut through a word)."""
        for w in words:
            if w.start < t < w.end:
                return w.end + 0.02 if (w.end - t) < (t - w.start) else w.start - 0.02
        return t

    # start of the clip: back to the start of its sentence
    a = out[0][0]
    hit = inside_sentence(a)
    if hit:
        back = lead_in(hit[0])
        if a - back <= MAX_STRETCH:
            out[0][0] = back
        else:
            nxt = [k for k in starts if words[k].start > a]
            if nxt and words[nxt[0]].start - a <= MAX_STRETCH and words[nxt[0]].start < out[0][1] - 1:
                out[0][0] = lead_in(nxt[0])
            else:
                out[0][0] = nearest_gap(a)
    # end of the clip: on to the end of its sentence (a long run-on sentence: just don't cut a word)
    b = out[-1][1]
    hit = inside_sentence(b)
    if hit:
        fwd = tail(hit[1])
        added = " ".join(w.text for w in words if b <= w.start < fwd)
        if fwd - b <= MAX_STRETCH and not _OUTRO.search(added):    # never stretch into "next video / subscribe"
            out[-1][1] = fwd
        else:
            prev = [t for t in sent_end_times if b - 3.0 <= t < b and t > out[-1][0] + 1]
            out[-1][1] = min(dur, prev[-1] + 0.3) if prev else nearest_gap(b)
    # don't run into the next segment of the video
    reaction = (story or {}).get("reaction_at")
    if reaction is not None:
        try:
            reaction = float(reaction)
        except (TypeError, ValueError):
            reaction = None
    if reaction is not None:
        # only the tail: a "next part" sentence in the last few seconds is a run-on; earlier ones
        # are part of the bit the director chose to keep
        tail_from = out[-1][1] - RUN_ON_TAIL
        for i in starts:
            t = words[i].start
            phrase = " ".join(w.text.strip(" ,.!?") for w in words[i:i + 3])
            if max(reaction + 1.5, tail_from) < t < out[-1][1] and t - 0.15 > out[-1][0] + 1 and _NEW_TOPIC.match(phrase):
                out[-1][1] = t - 0.15
                break
    # jump cuts: never through a word
    for k in range(len(out) - 1):
        end_k, start_n = out[k][1], out[k + 1][0]
        for w in words:
            if w.start < end_k < w.end:
                out[k][1] = min(w.end + 0.05, start_n)
            if w.start < start_n < w.end:
                out[k + 1][0] = max(w.start - 0.05, out[k][1])
    return [[round(x, 2), round(y, 2)] for x, y in out if y - x > 0.6]


def clean_segments(segs, dur: float, lo: float, hi: float, payoff: float | None = None) -> list[list[float]]:
    """Kept parts: inside the clip, in order, no overlaps, no slivers, total within the campaign's length.
    Too long: trim the setup (the start) first, never closer than 3 s before the payoff; only then
    the end. The ending is the payoff and the reaction: cutting it is what ruins a clip."""
    out: list[list[float]] = []
    for s in sorted(((min(max(_num(x.get("from"), 0), 0), dur), min(max(_num(x.get("to"), 0), 0), dur))
                     for x in segs if isinstance(x, dict)), key=lambda p: p[0]):
        a, b = s
        if b - a < 0.6:
            continue
        if out and a - out[-1][1] < 0.4:          # a gap this small isn't worth a cut
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    if not out:
        return [[0.0, min(dur, hi or dur)]]
    total = sum(b - a for a, b in out)
    if hi and total > hi and payoff is not None:   # too long: shorten the setup first
        limit = payoff - 3
        while total > hi and out and out[0][0] < limit:
            a, b = out[0]
            cut = min(total - hi, limit - a, b - a)
            if cut >= b - a - 0.6 and len(out) > 1:
                out.pop(0)
            else:
                out[0][0] = a + cut
            total = sum(b - a for a, b in out)
    while hi and total > hi:                       # still too long: shorten from the end
        a, b = out[-1]
        cut = min(total - hi, b - a)
        if cut >= b - a - 0.6 and len(out) > 1:
            out.pop()
        else:
            out[-1][1] = b - cut
        total = sum(b - a for a, b in out)
    if lo and total < lo:                          # too short: let the last part run on
        out[-1][1] = min(dur, out[-1][1] + (lo - total))
    return [[round(a, 2), round(b, 2)] for a, b in out]


def fix_words(words: list[Word], fixes: list[dict]) -> list[Word]:
    """Misheard words the director corrected. Only where exactly those words are, near that time."""
    norm = lambda s: re.sub(r"[^\w']", "", s.lower())
    words = list(words)
    for f in fixes or []:
        want = [norm(x) for x in f["heard"].split() if norm(x)]
        n = len(want)
        hits = [i for i in range(len(words) - n + 1) if n and [norm(w.text) for w in words[i:i + n]] == want
                and abs(words[i].start - f["at"]) <= 3]
        if not hits:
            continue
        i = min(hits, key=lambda k: abs(words[k].start - f["at"]))
        a, b, new = words[i].start, words[i + n - 1].end, f["correct"].split()
        step = (b - a) / len(new)
        words[i:i + n] = [Word(a + k * step, a + (k + 1) * step, t) for k, t in enumerate(new)]
    return words


def streamer_words(words: list[Word], plan: dict) -> list[Word]:
    """Captions show what the people say, not game characters (the director marks who talks when)."""
    words = fix_words(words, plan.get("caption_fixes"))
    other = [(float(s["from"]), float(s["to"])) for s in plan.get("speech") or []
             if s.get("who") in ("game", "other") and "from" in s and "to" in s]
    guest = [(float(s["from"]), float(s["to"])) for s in plan.get("speech") or [] if s.get("who") == "guest" and "from" in s and "to" in s]
    hit = lambda w, parts: any(a <= (w.start + w.end) / 2 <= b for a, b in parts)
    return [Word(w.start, w.end, w.text, "guest" if hit(w, guest) else "") for w in words if not hit(w, other)]


def check_names(plan: dict, words: list[Word], roster: dict) -> dict:
    """Every player the hook, labels or post text name should be named by the commentators in the clip.
    If not, it may still be right (a jersey number), so it's put in front of the user, not removed."""
    a, b = plan["segments"][0][0] - 3, plan["segments"][-1][1] + 3
    said = footage.named(" ".join(w.text for w in fix_words(words, plan.get("caption_fixes")) if a <= w.start <= b), roster)
    text = " | ".join([(plan.get("hook") or {}).get("text") or "", plan["post"]["title"], plan["post"]["caption"],
                       *[n["text"] for n in plan.get("on_screen_text") or []]])
    unsure = [p for p in footage.named(text, roster) if p not in said]
    return {**plan, "names_unsure": unsure}


def plan(ctx: dict, clip_path, settings: dict) -> dict:
    """AI plan when a key is set, rules otherwise or on failure. Always validated."""
    settings = settings or {}
    key = settings.get("anthropic_api_key") or ""
    raw, note = None, ""
    if settings.get("director") == "gemini":
        if not settings.get("gemini_api_key"):
            note = "Gemini director picked but no key in Settings; used the free director."
        else:
            from studio import gemini_director
            try:
                raw = gemini_director.plan_raw(ctx, clip_path, settings["gemini_api_key"])
            except gemini_director.DirectorWait:
                raise          # temporary: the worker re-queues the clip instead of using the rules director
            except Exception as e:
                note = f"Gemini director unavailable ({type(e).__name__}: {str(e)[:200]}); used the free director."
                log.warning(note)
    elif key and settings.get("director", "free") == "ai":
        try:
            raw = ai_plan(ctx, clip_path, key, settings.get("model") or DEFAULT_MODEL, settings.get("effort") or "medium")
        except Exception as e:
            note = f"AI director unavailable ({type(e).__name__}: {str(e)[:160]}); used the free director."
            log.warning(note)
    if raw is None:
        prev = ctx.get("previous_plan")
        if ctx.get("notes") and prev:      # re-edit: start from the last plan, apply the notes
            base = {"keep_start": prev["keep"][0], "keep_end": prev["keep"][1], "layout": prev["layout"], "_focus": prev.get("focus"),
                    "game_x": prev.get("game_x", 0.5), "hook_text": (prev.get("hook") or {}).get("text", ""),
                    "hook_seconds": (prev.get("hook") or {}).get("seconds", 2.5), "caption_style": prev["caption_style"],
                    "emphasis_words": prev.get("emphasis_words", []), "zooms": prev.get("zooms", []), "sfx": prev.get("sfx", []),
                    "logo_corner": (prev.get("logo") or {}).get("corner", "none"), "post_title": prev["post"].get("title"),
                    "post_caption": prev["post"].get("caption"), "hashtags": prev["post"].get("hashtags", []),
                    "quality": prev.get("quality", 5), "skip": False, "skip_reason": "", "_source": "free",
                    "webcam_box": {"present": False, "x": 0, "y": 0, "w": 0, "h": 0}}
            raw = apply_notes(base, ctx["notes"], ctx)
        else:
            raw = rule_plan(ctx)
    p = validate(raw, ctx)
    if note:
        p["why"] = (note + " " + p["why"]).strip()
    return p
