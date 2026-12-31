"""The watching director: Gemini looks at the clip *with its sound* and directs the edit.

Free tier (Google AI Studio key, no card). It gets a small 480p copy of the whole source clip
plus the transcript, what chat did and the campaign brief, and returns:
  - what it saw (a timeline: what happens in the game, what the streamer does)
  - who is talking when (streamer vs game dialogue), so captions show only the streamer
  - a verdict: post it or skip it (cutscene, nothing happens, breaks the brief), and why
  - the story beats (setup, payoff, reaction) and an edit built on them: the parts to keep
    (gaps = jump cuts over dead air), punch-ins with a target (face / game) and a reason each,
    a hook that's true to the clip, captions, post text.

Models are tried in order; when one is out of free quota (429) the next takes over, and if all
fail the rule-based director does the edit so nothing stops.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from studio import footage
from studio.editor.captions import PRESETS
from studio.editor.shots import SPOTS, TO_LAYOUT, VIEWS

log = logging.getLogger("gemini")

API = "https://generativelanguage.googleapis.com/v1beta/interactions"
API_REVISION = "2026-05-20"
# Best first. Free tier: each model has its own daily request limit (20/day for the top ones),
# so the chain is also how a busy day gets more requests in.
# Checked on the user's key on Dec 23: 3.7-flash and 3.5-flash share the quota of 3.8 and 3.6, so they add nothing;
# neon and carbon have no free tier; Gemma takes video only without sound and was always overloaded.
GOOD = ["gemini-4-hydrogen", "gemini-4-helium", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3-flash-preview"]
LIGHT = ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
MODELS = GOOD + LIGHT
CHECK_MODELS = ["gemini-3-flash-preview", "gemini-3.6-flash", "gemini-3.8-flash", *LIGHT]     # keep the top models for planning edits
EDIT_TYPES = ["reaction", "story", "conversation", "punchline", "gameplay", "stunt_or_fail", "reveal", "wholesome", "rant", "other"]
_exhausted: dict[str, float] = {}      # model -> time it ran out of free quota (skip it for a while)
_busy: dict[str, float] = {}           # model -> time it was still overloaded after retries


class QuotaError(RuntimeError):
    pass


class DirectorWait(RuntimeError):
    """Every model is busy or out of today's free quota. Temporary: the clip should wait, not be
    handed to the rules director. `retry_at` is when the first model should be usable again."""

    def __init__(self, msg: str, retry_at: float):
        super().__init__(msg)
        self.retry_at = retry_at


def retry_after(msg: str) -> float:
    """Seconds from Google's 'Please retry in 21h22m40s' (an hour if it doesn't say)."""
    m = re.search(r"retry in\s+((?:\d+h)?(?:\d+m)?(?:[\d.]+s)?)", msg)
    if not m or not m.group(1):
        return 3600.0
    total = 0.0
    for n, unit in re.findall(r"([\d.]+)([hms])", m.group(1)):
        total += float(n) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total or 3600.0


def _is_network(e: Exception) -> bool:
    """Timeouts and dropped connections (flaky internet, the laptop waking from sleep): temporary."""
    import socket
    return isinstance(e, (TimeoutError, socket.timeout, ConnectionError, urllib.error.URLError)) \
        and not isinstance(e, urllib.error.HTTPError)


def _available_at(model: str) -> float:
    return max(_exhausted.get(model, 0) + 3600, _busy.get(model, 0) + BUSY_COOLDOWN)


SCHEMA = {
    "type": "object",
    "required": ["watched", "speech", "verdict", "story", "edit_type", "edit_plan", "opening", "keep", "shots", "zooms", "hook",
                 "caption_style", "caption_why", "caption_fixes", "emphasis_words", "on_screen_text", "post_caption", "focus"],
    "properties": {
        "watched": {
            "type": "object", "required": ["summary", "timeline"],
            "properties": {
                "summary": {"type": "string", "description": "2-3 sentences: what actually happens in this clip"},
                "timeline": {"type": "array", "description": "what you see and hear, roughly every 3 seconds",
                             "items": {"type": "object", "required": ["t", "game", "streamer"],
                                       "properties": {"t": {"type": "number"},
                                                      "game": {"type": "string", "description": "what happens on screen; say if it's a cutscene, menu or loading"},
                                                      "streamer": {"type": "string", "description": "the streamer's face/voice: talking, laughing, shocked, silent..."}}}},
            }},
        "speech": {"type": "array", "description": "who is talking, in time ranges",
                   "items": {"type": "object", "required": ["from", "to", "who"],
                             "properties": {"from": {"type": "number"}, "to": {"type": "number"},
                                            "who": {"type": "string", "enum": ["streamer", "guest", "game", "other"],
                                                    "description": "guest = a real person in the room or call who is part of the moment (gets captions too); game = game/video dialogue; other = background noise"}}}},
        "verdict": {"type": "object", "required": ["post", "score", "reason"],
                    "properties": {"post": {"type": "boolean"},
                                   "score": {"type": "integer", "description": "1-10, honest: would a stranger watch this to the end?"},
                                   "reason": {"type": "string"}}},
        "story": {"type": "object", "required": ["setup_at", "payoff_at", "reaction_at", "beats"],
                  "properties": {"setup_at": {"type": "number"}, "payoff_at": {"type": "number"},
                                 "reaction_at": {"type": "number"},
                                 "beats": {"type": "string", "description": "one line: setup -> payoff -> reaction"}}},
        "opening": {"type": "string", "description": "the first 2 seconds of YOUR edit: the exact words heard and what is seen, and why a stranger who knows nobody here doesn't swipe. No good reason = choose a later or stronger start"},
        "keep": {"type": "array", "description": "the parts of the source to keep, in order; gaps between them become jump cuts",
                 "items": {"type": "object", "required": ["from", "to", "why"],
                           "properties": {"from": {"type": "number"}, "to": {"type": "number"}, "why": {"type": "string"}}}},
        "edit_type": {"type": "string", "enum": EDIT_TYPES},
        "edit_plan": {"type": "string", "description": "your brief to the editor, 2-4 sentences: what makes this clip work, what the viewer must see at each step, and how the edit serves it"},
        "shots": {"type": "array", "description": "what the viewer sees, covering every kept second in order. One shot is fine; change view only when the thing worth looking at changes",
                  "items": {"type": "object", "required": ["from", "to", "view", "x", "why"],
                            "properties": {"from": {"type": "number"}, "to": {"type": "number"},
                                           "view": {"type": "string", "enum": VIEWS},
                                           "x": {"type": "number", "description": "0..1 of the frame width: centre of what must be seen (the person, or the action on screen)"},
                                           "box": {"type": "object", "description": "view detail only: the part of the frame to show, as fractions 0..1",
                                                   "properties": {k: {"type": "number"} for k in "xywh"}},
                                           "captions": {"type": "string", "enum": ["auto", *SPOTS], "description": "move captions off a face, text or the action; auto = the view's normal place"},
                                           "why": {"type": "string"}}}},
        "focus": {"type": "array", "description": "for shots that follow a person (person, person_full, cam_only; [] otherwise): where the face of the person to follow really is, one point every 2 seconds and at every quick move. Measure it; don't repeat one number",
                  "items": {"type": "object", "required": ["t", "x"],
                            "properties": {"t": {"type": "number"},
                                           "x": {"type": "number", "description": "0 = left edge of the frame, 1 = right edge"}}}},
        "zooms": {"type": "array", "description": "0-5 punch-ins, each tied to a word or event that lands",
                  "items": {"type": "object", "required": ["at", "target", "strength", "why"],
                            "properties": {"at": {"type": "number"},
                                           "target": {"type": "string", "enum": ["face", "game"]},
                                           "strength": {"type": "number", "description": "0.08 subtle .. 0.22 strong"},
                                           "why": {"type": "string"}}}},
        "hook": {"type": "object", "required": ["text", "why"],
                 "properties": {"text": {"type": "string", "description": "3-8 words, or '' for none"}, "why": {"type": "string"}}},
        "caption_style": {"type": "string", "enum": list(PRESETS)},
        "caption_why": {"type": "string"},
        "caption_fixes": {"type": "array", "description": "words the transcript got wrong (names, slang, misheard words) that you clearly heard",
                          "items": {"type": "object", "required": ["at", "heard", "correct"],
                                    "properties": {"at": {"type": "number"}, "heard": {"type": "string", "description": "exactly as in the transcript"},
                                                   "correct": {"type": "string"}}}},
        "emphasis_words": {"type": "array", "items": {"type": "string"}},
        "on_screen_text": {"type": "array", "description": "0-2 short labels, only for something a stranger needs and nobody says (who someone is, what they're looking at). Usually []",
                           "items": {"type": "object", "required": ["from", "to", "text", "spot"],
                                     "properties": {"from": {"type": "number"}, "to": {"type": "number"}, "text": {"type": "string"},
                                                    "spot": {"type": "string", "enum": list(SPOTS)}}}},
        "post_caption": {"type": "string"},
    },
}

SYSTEM = """You are the editing manager of a short-form clipping channel. An editor and a machine do exactly what you write down, so you decide everything: what the clip is, what the viewer looks at every second, the cuts, the words on screen. You WATCH and LISTEN to a ~1 minute piece of a stream or video and turn it into a vertical Reel/Short that strangers watch to the end. The campaign brief is a hard rule; the lessons from the user's reviews come right after it.

There is no house template. Two clips may look nothing alike, or the same: only the footage decides. A webcam on screen is NOT a reason to show it. Ask at each moment: "what would a viewer be annoyed not to see?" and show that, as big as possible.

Work in this order.

1. WATCH. The scout note is a guess made from a tiny blurry copy and is often wrong about what happens: never repeat it unless you see or hear it yourself. Write the timeline: what happens on screen, what people do with face, hands and voice, where in the frame it is. Notice who is talking (streamer, a guest in the room, the game). Notice cutscenes, menus, loading.

2. JUDGE. Post only if something happens and a stranger would get it and care. Nothing happens, silent cutscene, menu, needs context that isn't in the clip, promised payoff that isn't in the clip, camera frozen / off / lips clearly not matching the voice = post: false, with the reason. Scores are honest: 5 average, 8+ genuinely good.

3. DIAGNOSE (edit_type + edit_plan). Say what kind of clip this is and what that asks for:
   - reaction: show the cause first, then the face. If they happen at once, show both.
   - story / rant: the face and voice carry it; calm framing, few cuts, readable captions. If they read a post or message aloud, the viewer must see that text (detail or split), then the face for the opinion.
   - conversation: keep whoever is talking or reacting in view. Two people who both matter = a view that holds both.
   - punchline: short setup, nothing after the laugh.
   - gameplay: the play is the star: screen, full height. The webcam only if the reaction adds something, and then only at that moment.
   - stunt_or_fail / reveal: the physical action must be visible in full (hands, object, whole body). Never crop out the thing the clip is about.
   - wholesome: let it breathe; few effects.

4. CUT (keep). ONE complete moment. Most viewers who leave do it in the first 2 seconds, so the clip opens on a line AND a picture that are interesting by themselves: a claim, a question, a conflict, something odd already happening. The very first frame must have something to look at: never an empty room, a ceiling, a back turned for no reason, or a half-loaded page. Our own numbers: 7 of 10 viewers swiped away, and the clip that held people best was 17 seconds, odd from the first frame, and looped. Short beats complete: aim for target_seconds, and 12-22 s is usually right (never under min_seconds); longer only if every sentence is a new reason to stay. Start at the beginning of that sentence or action, as late as a stranger can still follow. Greetings, "so", "wait", half thoughts and small talk before it go. If the payoff comes later than about 8 s, every sentence before it must earn its place: funny, tense, or needed to get it. Never show the payoff early as a teaser; that gives the joke away. The last words must finish their sentence: never end on "and", "so", "this is how it…". End right after the reaction has landed, while it's still strong, with no wind-down. If the last line happens to lead back into the first, end there, so it loops; don't force it. End BEFORE the next part begins ("All right…", "Okay, now…", a new task). Never start or end mid-sentence or mid-action: use the SPEECH PAUSES list. Go through the LONG SILENCES list one by one: keep one only if you see something happen in it (a look, a laugh, the action itself, tension before the payoff), otherwise cut it. Cut dead air (nobody talking, nothing happening, over ~0.8 s), explanations nobody needs and repeats as jump cuts, never through a sentence, never through the build-up to the payoff. Stay within the campaign's min/max seconds: too long = trim the setup or dead air, NEVER the payoff or reaction. If the whole moment can't fit, post: false.

5. SHOOT (shots). Cover every kept second. Views:
   - wide: the whole frame with blurred bars. For two people, big movement, or anything spread across the frame.
   - person: a 4:5 window that follows one person. For a full-screen camera (just chatting, IRL).
   - person_full: full-height portrait crop following one person. Strongest for a face and voice; only with a full-screen camera and one person who matters.
   - screen: the game or page fills the frame, no webcam. x = where the action is.
   - split: webcam on top, screen below. Only while BOTH matter at the same time.
   - screen_pip: the screen fills the frame with the webcam small near the top. The screen matters most, the face a little.
   - cam_only: just the webcam box, big. The face matters, the screen doesn't.
   - detail: one part of the frame blown up (a chat message, a post, a score, an object): give box.
   split, screen_pip and cam_only need a webcam box (see webcam_found). Change view when the thing to look at changes, usually at a sentence end or on the event itself; a shot lasts at least 1.5 s. Don't change view at random, but don't sit on one unchanged picture either: viewers leave most between second 4 and 10, so something new should be seen or heard every 3-5 s there (a jump cut, another view, a punch-in, a new thing said). Slow push-ins and a slightly closer picture after every other jump cut are added by the machine; don't plan them.
   x and focus: look at the actual frame. Give the real position of the person or action at that time. Who to follow is the person the clip is about.

6. PUNCH-INS (zooms, 0-5, at least 3 s apart). On the word or event that lands: the odd claim, the turn, the punchline, the look after it. Most talking clips have 2-4 such beats; name each one. Target "face" or "game".

7. WORDS.
   - hook: it stands on the first frame, and a stranger must know in one second what this is about and want the answer. Name the specific thing and leave the outcome open. Weak, because they fit any clip or explain nothing: "He did not see that coming", "Wait for it", "I got wet lip". Better: "He swears this chicken is fake", "Asking my ex to rate my cooking". Don't give the punchline away, don't just repeat the first caption, no name a stranger wouldn't know unless the brief asks. True to what the clip shows (never promise what isn't in it). Sound like a person talking, not a template. "" if the first second already hooks. Use the pronoun given. No emoji. Never mock the streamer or show them negatively.
   - caption_style: fit the voice. pop_yellow: energetic all-round. punch_red: shock, anger, chaos. outline_white: bright gameplay. karaoke_box: busy backgrounds. clean_white: calm stories, reading, sincere talk. one_word: shouting or very fast punchlines. If two fit, take the one not used recently.
   - captions per shot: move them off faces, off text being read, off the action.
   - caption_fixes: correct names, slang and misheard words you clearly heard. Nonsense captions make the clip look cheap. Don't censor or rewrite what was said.
   - emphasis_words: 1-4 words that carry the joke or the feeling.
   - on_screen_text: almost never.
   - post_caption: one natural line in the campaign's language, may include one emoji. Required hashtags/tags are added automatically.

Reread your plan as a viewer with the sound off, then with it on. If any second shows the wrong thing, fix the plan before answering.
All times are seconds in the SOURCE clip's timeline (0 = first frame of the video you're given)."""

LANGUAGES = {"fr": "French", "en": "English", "de": "German", "es": "Spanish", "it": "Italian", "pt": "Portuguese", "nl": "Dutch",
             "pl": "Polish", "tr": "Turkish"}

# Supplied sports footage (studio/footage.py): plays with commentary, nobody at a webcam, full-height vertical picture.
REEL_SCHEMA = {
    "type": "object",
    "required": [k for k in SCHEMA["required"] if k not in ("speech", "shots", "focus")] + ["post_title"],
    "properties": {
        **{k: v for k, v in SCHEMA["properties"].items() if k not in ("speech", "shots", "focus")},
        "watched": {"type": "object", "required": ["summary", "timeline"], "properties": {
            "summary": {"type": "string", "description": "2-3 sentences: who does what, for which team, at which score"},
            "timeline": {"type": "array", "description": "every play, with its exact start and end", "items": {
                "type": "object", "required": ["t", "game", "seen_or_heard"], "properties": {
                    "t": {"type": "number"}, "game": {"type": "string", "description": "the play: who, what, the score and clock you read"},
                    "seen_or_heard": {"type": "string", "description": "how you know who it is: the name said, the jersey number, or 'not sure'"}}}}}},
        "zooms": {"type": "array", "description": "0-2 punch-ins on the whole picture, exactly on an impact (dunk, block, release)",
                  "items": {"type": "object", "required": ["at", "strength", "why"], "properties": {
                      "at": {"type": "number"}, "strength": {"type": "number", "description": "0.08 subtle .. 0.16 strong"}, "why": {"type": "string"}}}},
        "on_screen_text": {"type": "array", "description": "0-2 short labels with context the viewer needs: the player's name, the occasion, the score before the play",
                           "items": {"type": "object", "required": ["from", "to", "text", "spot"], "properties": {
                               "from": {"type": "number"}, "to": {"type": "number"}, "text": {"type": "string"},
                               "spot": {"type": "string", "enum": ["top", "middle"]}}}},
        "post_title": {"type": "string", "description": "a short title for YouTube, true and specific, under 80 characters"},
    },
}

REEL_SYSTEM = """You are the editing manager of a short-form sports channel. You WATCH and LISTEN to a piece of a game's highlight reel (vertical, with commentary) and decide the edit that turns it into a Short fans watch to the end and send to a friend. An editor and a machine do exactly what you write down. The campaign brief is a hard rule; the lessons from the user's reviews come right after it.

1. WATCH. Go play by play. Read the score graphic near the bottom, the clock, jersey names and numbers; listen to the commentators. The scout note comes from a tiny copy: check it, never repeat it unless you see or hear it yourself. The reel jumps between plays: note the exact second each play starts and ends.

2. FACTS ARE SACRED. Names, teams, scores, period, order of events must be right. Name a player only if a commentator says the name at that play, or you can read the jersey number and the ROSTERS give the name. Never name the defender ("over X", "sur X") unless the commentators name them at that play: every model that guessed it from the picture got it wrong. Never claim what the clip doesn't show ("game winner", "record", "40 points") . A plain true hook beats an exciting false one. Not sure = leave it out.

3. JUDGE. Post only if a fan would stop for it: a play worth replaying, a run that tells a story, a star taking over, a tense finish. An ordinary basket, a play you can hardly see, a clip mainly about an injury or a fight = post: false, with the reason. 5 = average, 8+ = genuinely good.

4. CUT (keep). The first second must already be the strong play: start as the attack begins or later, never on a walk-up, a free throw, a huddle or a leftover of the play before. Choose the plays that belong to one idea and cut out the rest: free throws, ordinary baskets, players jogging back, repeated replays. Keep a replay only if it shows more than the live picture. Plays stay in the order they happened. Two or three strong plays beat six ordinary ones. End on the play's reaction or the commentator's line, not in the middle of the next play. Cut at the reel's own picture changes when you can; never cut inside a play, and not through a commentator's word (use SPEECH PAUSES). The call to action is shown over the last 2.5 s, so end on the reaction, the replay or players running back, and never let the next attack start just to fill that time. Stay within the campaign's min/max seconds.

5. PUNCH-INS (zooms, 0-2). Exactly on an impact. 0 is fine.

6. WORDS.
   - hook: 2-7 words that make a fan stop, true and specific to this play (the player, what is at stake). Sound like a fan, not an advert.
   - captions show the commentary. caption_fixes matters most here: the speech-to-text mangles names. Give every wrong name and every misheard word you clearly heard, copied exactly as it stands in the transcript, one entry per occurrence. Player and team names must be spelled right.
   - caption_style: fit the energy; not the one used last.
   - emphasis_words: 1-4 words that carry it (a name, "contre", "à trois points").
   - on_screen_text: only context a viewer needs and can't hear.
   - post_caption: one or two natural sentences a fan would write about this play, true facts only, no hashtags, no call to action (both are added automatically). post_title: the same idea as a title.

Reread your plan as a fan with the sound off, then on. All times are seconds in the SOURCE clip (0 = first frame of the video you're given)."""

CHECK_SCHEMA = {
    "type": "object", "required": ["seen", "problems", "score"],
    "properties": {
        "seen": {"type": "string", "description": "what a stranger sees in this edit, beginning to end, 2-3 sentences"},
        "problems": {"type": "array", "items": {
            "type": "object", "required": ["at", "what", "fix", "serious"],
            "properties": {"at": {"type": "number", "description": "seconds in THIS edit"}, "what": {"type": "string"},
                           "fix": {"type": "string"},
                           "serious": {"type": "boolean", "description": "true only if a viewer would notice and it hurts the clip"}}}},
        "score": {"type": "integer", "description": "1-10: would a stranger watch to the end?"}}}

CHECK_SYSTEM = """You are the editing manager checking a finished vertical Short before it goes to the client. Watch it once as a stranger, then check:
- Is the person or thing the clip is about fully in view at every moment? A face cut by the edge, an empty part of a room, the action out of frame = serious.
- Does the view show the right thing at the right time (screen while the screen matters, face while the reaction matters)?
- Opening: would a stranger stay after the first 2 seconds? Silence, warm-up talk or half a thought there = serious, if a better start exists in this edit.
- Hook text: does a stranger understand it at once and want to know more? One that fits any clip, or that gives the ending away = serious.
- Middle: is there a stretch of over 2 seconds where nobody talks and nothing happens, or talk that adds nothing? Name its start and end. A laugh, a look or the action itself is not a dead stretch.
- Ending: does the last sentence finish, and does it stop soon after the payoff's reaction? Cut off mid-sentence, or dragging on = serious.
- Does it start and end cleanly (no half sentences, no run-on into the next topic, payoff and reaction both in)?
- Does the hook say what really happens in it? Name the second where it happens; if there is none, that is serious.
- Do captions match the words, and do they cover a face or text that's being read?
- Do mouth and voice match? Is any cut confusing?
Blurred bars above and below the picture, the hook text (boxed or outlined), slow push-ins, captions in a second colour for a second person and changes of view are intended: never list them. Only list what you actually see or hear. Taste is not a problem. An empty list is a good answer. Times are seconds in the video you're given."""


# ----------------------------------------------------------------------------- video
def proxy(src: Path, crf: int = 32) -> bytes:
    """A small copy for the model: 480p, 12 fps, mono audio. ~3-6 MB for a minute."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "proxy.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src), "-vf", "scale=-2:480,fps=12",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-c:a", "aac", "-b:a", "64k", "-ac", "1",
                        "-movflags", "+faststart", str(out)], check=True, capture_output=True, timeout=300)
        data = out.read_bytes()
    if len(data) > 14_000_000 and crf < 40:
        return proxy(src, crf + 4)
    return data


# ----------------------------------------------------------------------------- API
def _post(body: dict, key: str, timeout: int = 300) -> dict:
    req = urllib.request.Request(API, data=json.dumps(body).encode(), method="POST", headers={
        "x-goog-api-key": key, "Content-Type": "application/json", "Api-Revision": API_REVISION})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        if e.code == 429:
            raise QuotaError(detail) from None
        raise RuntimeError(f"HTTP {e.code}: {detail}") from None


BUSY_WAITS = (10, 30)      # seconds to wait when a model is overloaded (HTTP 503) before trying again
BUSY_COOLDOWN = 600        # still busy after that: skip it for 10 minutes so the next clips don't wait too


def _post_patiently(body: dict, key: str) -> dict:
    """Free-tier requests get turned away when a model is busy ("high demand"); that passes in
    seconds to minutes, so wait and retry the better model before falling back to a weaker one."""
    for wait in (*BUSY_WAITS, None):
        try:
            return _post(body, key)
        except RuntimeError as e:
            if wait is None or "HTTP 503" not in str(e):
                raise
            log.info("%s is busy; trying again in %ss", body["model"], wait)
            time.sleep(wait)
    raise AssertionError("unreachable")


def response_text(resp: dict) -> str:
    """The model's final text from an Interactions response (skips thought steps)."""
    if isinstance(resp.get("output_text"), str) and resp["output_text"].strip():
        return resp["output_text"]
    texts = []
    for step in resp.get("steps") or []:
        if "thought" in str(step.get("type", "")).lower():
            continue
        content = step.get("content")
        for c in content if isinstance(content, list) else [content]:
            if isinstance(c, dict) and c.get("text") and "thought" not in str(c.get("type", "")).lower():
                texts.append(c["text"])
    for c in resp.get("outputs") or []:
        if isinstance(c, dict) and c.get("text"):
            texts.append(c["text"])
    return texts[-1] if texts else ""


def parse_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


def ask(key: str, video: bytes, prompt: str, models: list[str] | None = None,
        schema: dict | None = None, system: str | None = None) -> tuple[dict, str]:
    """Run the director on the first model with quota left. Returns (decision, model)."""
    errors, hard_error = [], False
    models = models or MODELS
    for model in models:
        if time.time() < _available_at(model):
            continue
        parts = [{"type": "video", "data": base64.b64encode(video).decode(), "mime_type": "video/mp4"}] if video else []
        body = {"model": model, "store": False, "system_instruction": system or SYSTEM,
                "input": [*parts, {"type": "text", "text": prompt}],
                "response_format": {"type": "text", "mime_type": "application/json", "schema": schema or SCHEMA},
                "generation_config": {"thinking_level": "high"}}
        try:
            try:
                resp = _post_patiently(body, key)
            except RuntimeError as e:          # an option this model doesn't take: retry with the basics
                if "HTTP 400" not in str(e) or "API key" in str(e):
                    raise
                log.info("%s rejected an option (%s); retrying without thinking settings", model, str(e)[:120])
                body.pop("generation_config", None)
                resp = _post_patiently(body, key)
            return parse_json(response_text(resp)), model
        except QuotaError as e:
            log.warning("%s is out of free quota for now: %s", model, str(e)[:160])
            _exhausted[model] = time.time() + max(0.0, retry_after(str(e)) - 3600)   # skipped until Google says
            errors.append(f"{model}: out of free quota")
        except Exception as e:
            if "HTTP 503" in str(e) or "HTTP 500" in str(e) or _is_network(e):
                _busy[model] = time.time()
                errors.append(f"{model}: {'no connection' if _is_network(e) else 'busy'}")
                continue
            if "HTTP 404" in str(e):          # Google retired it: carry on without it, look again tomorrow
                log.warning("%s isn't available any more", model)
                _exhausted[model] = time.time() + 86400 - 3600
                errors.append(f"{model}: not available")
                continue
            hard_error = True
            errors.append(f"{model}: {type(e).__name__}: {str(e)[:160]}")
            if "API key" in str(e) or "HTTP 401" in str(e) or "HTTP 403" in str(e):
                break
    if not hard_error:
        retry_at = min(_available_at(m) for m in models)
        raise DirectorWait("Gemini is busy or out of today's free quota" + (f" ({'; '.join(errors)})" if errors else ""),
                           retry_at)
    raise RuntimeError("; ".join(errors))


# ----------------------------------------------------------------------------- prompt + conversion
FULL_CAMERA = ("HARD RULE OF THIS CAMPAIGN: the streamer fills the whole frame, all the time. Clips with a game, web page, post, video or "
               "other footage beside or behind them are rejected. Use only the view person_full, in every shot. Keep only seconds where a "
               "full-screen camera shows the streamer; cut away the seconds where a screen is shown. If the moment doesn't work without "
               "those, or the streamer is only in a small webcam box, or isn't the main focus: post false. Give focus points that keep the "
               "streamer's face in the picture; with another person there, follow whoever the moment is about but never lose the streamer for long.")


SHOW = ("\n\nTHIS IS AN EDITED SHOW ({show}), not a stream: several people, no webcam, no game screen, no chat. The people in it "
        "take the streamer's place. Good clips: one strong line, story, speech, joke or play that stands on its own, with the "
        "people in it. Skip the show's intro, trailer parts, sponsor reads and end cards. Name someone only if they are named in it.")
SHOW_EDIT = (" The picture is a normal wide camera shot that changes often: use person_full on whoever talks or matters, wide only when two "
             "people or a play don't fit in a portrait crop, never split, screen_pip or cam_only. Start a new shot, with its own x, at every "
             "picture change where the person stands somewhere else, or a crop shows an empty part of the frame. Keep lower-third name "
             "labels and logos out of the crop or whole, never cut in half. Many of the people are children: be kind to them in every word.")


def long_silences(words: list, least: float = 1.5) -> list[tuple[float, float]]:
    """Stretches without speech: dead air, or a reaction. Only the director can see which."""
    words = sorted(words, key=lambda w: w.start)
    return [(a.end, b.start) for a, b in zip(words, words[1:]) if b.start - a.end >= least]


def build_prompt(ctx: dict) -> str:
    from studio.director import transcript_text
    c = ctx["campaign"]
    loud = sorted(ctx.get("loudness") or [], key=lambda x: -x[1])[:6]
    reel = footage.is_footage(ctx.get("channel"))
    info = {
        "campaign": c.get("name"), "brief": c.get("brief", ""), "required_text": c.get("required_text", []),
        "banned": c.get("banned", ""), "min_seconds": c.get("min_seconds"), "max_seconds": c.get("max_seconds"),
        "target_seconds": c.get("target_seconds"), "streamer": ctx.get("channel", "").split(":")[-1],
        "streamer_pronoun": c.get("pronoun") or "they", "hook_enabled": c.get("hook", True),
        "clip_seconds": ctx["duration"], "chat_spike_at": ctx["moment"],
        "chat_spammed": (ctx.get("signals") or {}).get("top_chat") or [],
        "viewer_made_clips_here": ctx.get("viewer_clips", 0),
        "loudest_seconds": [[round(t, 1), round(l, 1)] for t, l in sorted(loud)],
        "webcam_found": (ctx.get("facecam") or {}).get("kind") == "webcam"
                        and ((ctx["facecam"].get("overlay") or ctx["facecam"].get("source") == "manual") or "not sure: judge by eye"),
        "webcam_box_xywh": (ctx.get("facecam") or {}).get("cam"),
        "recently_used_caption_styles": ctx.get("recent_styles", [])[-3:],
        "recent_hooks_to_avoid": ctx.get("recent_hooks", [])[-10:],
    }
    if reel:
        for k in ("streamer", "streamer_pronoun", "chat_spike_at", "chat_spammed", "viewer_made_clips_here", "webcam_found", "webcam_box_xywh"):
            info.pop(k)
        info["reel"] = ctx.get("title") or ctx["channel"].split(":")[-1]
        info["best_moment_around"] = ctx["moment"]
    if c.get("language"):
        info["language"] = (f"{LANGUAGES.get(c['language'], c['language'])}. The hook, on_screen_text, post_caption and post_title must be in it, "
                            "natural and correct, accents included")
    if ctx.get("scout"):     # the scout watched the whole stream and picked this moment for a reason
        info["scout_note_unverified"] = ctx["scout"]
    from studio.director import pauses
    words = ctx.get("words") or []
    parts = ["CLIP INFO\n" + json.dumps(info, ensure_ascii=False, indent=1),
             f"TRANSCRIPT (speech-to-text of {'the commentators; names are often wrong' if reel else 'everything audible, streamer AND game'}; [t] = seconds)\n"
             + (transcript_text(words) or "(nothing said)")]
    if words:
        parts.append("SPEECH PAUSES (seconds where a sentence ends or speech pauses: the only clean places to start, end or "
                     "jump-cut; cuts elsewhere are moved to the nearest one)\n" + ", ".join(f"{p:.1f}" for p in pauses(words)))
        if not reel and (gaps := long_silences(words)):      # in a game the commentators often let the play speak
            parts.append("LONG SILENCES (nobody talks; measured)\n" + ", ".join(f"{a:.1f}-{b:.1f} ({b - a:.1f} s)" for a, b in gaps))
    if c.get("full_camera") and not reel:
        parts.append(FULL_CAMERA)
    if c.get("show") and not reel:
        parts.append(SHOW.format(show=c["show"]).strip() + SHOW_EDIT)
    if ctx.get("roster"):
        parts.append("ROSTERS (who wears which number; the only spelling of names to use)\n" + footage.roster_text(ctx["roster"]))
    if ctx.get("notes"):
        prev = ctx.get("previous_plan") or {}
        parts.append(f"RE-EDIT. The user reviewed your last edit and asks: {ctx['notes']!r}\n"
                     f"Your last edit: hook {((prev.get('hook') or {}).get('text'))!r}, keep {prev.get('segments') or prev.get('keep')}, "
                     f"shots {_brief_shots(prev)}, captions {prev.get('caption_style')}, "
                     f"zooms {prev.get('zooms')}. Change what they ask; keep what they didn't mention.")
    if ctx.get("check_notes"):
        prev = ctx.get("checked_plan") or {}
        parts.append("FIX YOUR EDIT. You watched your finished edit and found these problems (times are in the source clip):\n"
                     + ctx["check_notes"] + f"\nThat edit: keep {prev.get('segments')}, shots {_brief_shots(prev)}, "
                     f"hook {((prev.get('hook') or {}).get('text'))!r}, captions {prev.get('caption_style')}. "
                     "Fix the problems; leave everything that worked exactly as it was.")
    if ctx.get("lessons"):
        parts.append("LESSONS FROM THE USER'S REVIEWS (follow these)\n" + ctx["lessons"])
    return "\n\n".join(parts)


def _brief_shots(plan: dict) -> list:
    names = {v: k for k, v in TO_LAYOUT.items()}
    return [[s["from"], s["to"], names.get(s["layout"], s["layout"]), s.get("x")] for s in plan.get("shots") or []] or plan.get("layout")


def to_raw(d: dict, model: str, ctx: dict) -> dict:
    """The model's decision -> the raw plan format director.validate() takes."""
    keep = [{"from": float(k["from"]), "to": float(k["to"]), "why": str(k.get("why", ""))}
            for k in d.get("keep") or [] if float(k.get("to", 0)) > float(k.get("from", 0))]
    if not keep:
        keep = [{"from": 0.0, "to": ctx["duration"], "why": "whole clip"}]
    verdict, story, hook = d.get("verdict") or {}, d.get("story") or {}, d.get("hook") or {}
    zooms = [{"at": float(z["at"]), "strength": float(z.get("strength", 0.14)), "target": z.get("target", "face"),
              "why": str(z.get("why", ""))} for z in d.get("zooms") or [] if str(z.get("why", "")).strip()]
    return {
        "keep_start": keep[0]["from"], "keep_end": keep[-1]["to"], "_segments": keep,
        "layout": d.get("layout"), "game_x": d.get("game_x", 0.5), "_focus": d.get("focus") or [],
        "_shots": d.get("shots") or [], "_edit_type": d.get("edit_type"), "_edit_plan": " ".join(x for x in (d.get("edit_plan"), d.get("opening") and f"Opening: {d['opening']}") if x),
        "_caption_why": d.get("caption_why") or "", "_caption_fixes": d.get("caption_fixes") or [],
        "_on_screen_text": d.get("on_screen_text") or [],
        "webcam_box": {"present": False, "x": 0, "y": 0, "w": 0, "h": 0},
        "hook_text": str(hook.get("text") or "").upper(), "hook_seconds": 2.5,
        "caption_style": d.get("caption_style"), "emphasis_words": d.get("emphasis_words") or [],
        "zooms": zooms, "sfx": [], "logo_corner": "none",
        "post_title": d.get("post_title") or "", "post_caption": d.get("post_caption", ""), "hashtags": [],
        "why": f"{story.get('beats', '')} | {verdict.get('reason', '')}".strip(" |"),
        "quality": verdict.get("score", 5), "skip": not verdict.get("post", True),
        "skip_reason": verdict.get("reason", "") if not verdict.get("post", True) else "",
        "_speech": d.get("speech") or [], "_watched": d.get("watched") or {},
        "_story": story, "_hook_why": hook.get("why", ""), "_layout_why": d.get("layout_why", ""),
        "_source": f"gemini:{model}", "_kind": None,
    }


def plan_raw(ctx: dict, clip_path, key: str) -> dict:
    video = proxy(Path(clip_path))
    reel = footage.is_footage(ctx.get("channel"))
    # the light models get facts wrong (who dunked on whom): a sports clip waits for a better one
    decision, model = ask(key, video, build_prompt(ctx), models=GOOD if reel else None, schema=REEL_SCHEMA if reel else None, system=REEL_SYSTEM if reel else None)
    log.info("%s: %s", model, (decision.get("verdict") or {}).get("reason", "")[:160])
    return to_raw(decision, model, ctx)


def facts(ctx: dict) -> str:
    """For checking a sports edit: the rosters and what was really said."""
    if not ctx.get("roster"):
        return ""
    from studio.director import transcript_text
    return ("ROSTERS\n" + footage.roster_text(ctx["roster"]) + "\n\nSPEECH-TO-TEXT OF THE SOURCE (times are the source's, not this edit's)\n"
            + transcript_text(ctx.get("words") or []))


CHECK_REEL = """

This one is a sports clip from a supplied highlight reel, full screen, with commentary; the box in the last seconds is the campaign's call to action and is intended. Also serious: a name, team, score or claim in the hook, labels or captions that the picture or commentary contradicts; a first second that isn't a strong play yet; ending in the middle of a play; text covering the score graphic; running on into the next attack at the end.
About names: a name in the speech-to-text that is on the roster was really said. Only call a name wrong if you can read a different jersey number, and give that number. When you aren't sure, say nothing."""


def check_edit(out_path, plan: dict, campaign: dict, key: str, channel: str = "", facts: str = "") -> dict:
    """The director watches its finished edit. Returns {"seen", "problems", "score"}; problem times are moved to source time."""
    from studio.editor.render import Timeline
    d, model = ask(key, proxy(Path(out_path)), "WHAT THE EDIT SHOULD DO\n" + json.dumps({
        "campaign_brief": campaign.get("brief", ""), "edit_type": plan.get("edit_type"), "edit_plan": plan.get("edit_plan"),
        "hook": (plan.get("hook") or {}).get("text"), "story": (plan.get("story") or {}).get("beats")}, ensure_ascii=False, indent=1) + ("\n\n" + facts if facts else ""),
        models=CHECK_MODELS, schema=CHECK_SCHEMA, system=CHECK_SYSTEM + (CHECK_REEL if footage.is_footage(channel) else ""))
    timeline = Timeline(plan["segments"])
    problems = []
    for p in d.get("problems") or []:
        if isinstance(p, dict) and p.get("what"):
            at = timeline.source(float(p.get("at") or 0))
            problems.append({"at": round(at, 1), "what": str(p["what"])[:300], "fix": str(p.get("fix") or "")[:300], "serious": bool(p.get("serious"))})
    return {"seen": str(d.get("seen") or "")[:500], "problems": problems, "score": int(d.get("score") or 0), "model": model}
