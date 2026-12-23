"""New campaign from a link or a pasted brief: fill in the campaign form for the user to check.

Reads the campaign page (Content Rewards, Reach...), plus whatever the user pasted, and turns it
into campaign fields: name, the whole brief, streamers, length, required text, pronoun, games.
Gemini does the reading when there's a key; without one, simple rules still find links,
hashtags and lengths. Streamer channels are checked on Twitch and YouTube before they're
suggested, so a guessed handle that doesn't exist never ends up in the form.
"""
from __future__ import annotations

import html as htmllib
import json
import logging
import re
import urllib.parse
import urllib.request

log = logging.getLogger("campaign_draft")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}
TEXT_MODELS = ["gemini-3.6-flash", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.8-flash"]   # keep the top model's quota for clips
CHANNEL_RE = re.compile(r"(?:https?://)?(?:www\.|m\.)?(twitch\.tv|kick\.com|youtube\.com)/(@?[\w.-]+)", re.I)
SKIP_PATHS = {"videos", "watch", "shorts", "channel", "c", "user", "results", "directory", "p", "embed", "clip", "live"}


def fetch_page(url: str) -> tuple[str, list[str]]:
    """The readable text of a page, and the links in it."""
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
        raw = r.read(3_000_000).decode("utf-8", "replace")
    links = re.findall(r'href="(https?://[^"]+)"', raw)
    meta = " ".join(htmllib.unescape(m) for m in re.findall(r'<meta[^>]+(?:og:title|og:description)[^>]+content="([^"]*)"', raw))
    text = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"<(br|/p|/div|/li|/h\d)[^>]*>", "\n", text, flags=re.I)
    text = htmllib.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return (meta + "\n" + text)[:40000], links


def channels_in(text: str) -> list[dict]:
    out, seen = [], set()
    for host, name in CHANNEL_RE.findall(text):
        plat = {"twitch.tv": "twitch", "kick.com": "kick", "youtube.com": "youtube"}[host.lower()]
        name = name.rstrip(".")
        if name.lower() in SKIP_PATHS or (plat == "youtube" and not name.startswith("@")):
            continue
        login = name.lstrip("@") if plat == "youtube" else name.lower()
        if (plat, login.lower()) not in seen:
            seen.add((plat, login.lower()))
            out.append({"platform": plat, "login": login, "facecam": "auto"})
    return out


def quick(text: str) -> dict:
    """What simple rules can find without Gemini."""
    from studio import footage
    d: dict = {"channels": channels_in(text), "footage": footage.links(text)}
    tags = list(dict.fromkeys(re.findall(r"(?<![\w#])#[A-Za-z]\w{2,}", text)))
    ats = list(dict.fromkeys(m.rstrip(".") for m in re.findall(r"(?<![\w@/.])@[A-Za-z][\w.]{2,}", text)))
    d["required_text"] = tags + ats[:3]
    m = re.search(r"(\d{1,3})\s*(?:-|–|to)\s*(\d{1,3})\s*(?:s\b|sec|seconds)", text, re.I)
    if m:
        d["min_seconds"], d["max_seconds"] = sorted((int(m.group(1)), int(m.group(2))))
    she = len(re.findall(r"\b(she|her|hers)\b", text, re.I))
    he = len(re.findall(r"\b(he|him|his)\b", text, re.I))
    d["pronoun"] = "she" if she > he * 2 and she >= 2 else "he" if he > she * 2 and he >= 2 else "they"
    return d


SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "short campaign name, e.g. 'Gabby Golf Girl' or 'Lauren Hamden GTA 6'"},
        "brief": {"type": "string", "description": "everything a clipper must know, rewritten as a clean brief with sections WHAT TO CLIP, POSTING, NEVER. Keep every rule; drop payout/budget/sign-up/marketing text."},
        "streamer_name": {"type": "string", "description": "the person/creator being clipped"},
        "handles": {"type": "array", "items": {"type": "string"}, "description": "likely channel handles of the creator (no @), from the text or the name, e.g. 'gabbygolfgirl'. Up to 4."},
        "channels": {"type": "array", "items": {"type": "object", "properties": {
            "platform": {"type": "string", "enum": ["twitch", "kick", "youtube"]}, "login": {"type": "string"}},
            "required": ["platform", "login"]}, "description": "only channels named in the text (links or handles)"},
        "min_seconds": {"type": "integer"}, "max_seconds": {"type": "integer"},
        "required_text": {"type": "array", "items": {"type": "string"}, "description": "hashtags, @tags and words every caption must contain, exactly as the rules give them"},
        "banned": {"type": "string", "description": "what is not allowed, in one or two sentences"},
        "cta": {"type": "string", "description": "a call to action the campaign wants IN THE POST CAPTION, or empty (bio links etc. go in the brief, not here)"},
        "pronoun": {"type": "string", "enum": ["she", "he", "they"]},
        "language": {"type": "string", "description": "two-letter code of the language the posts must be in ('fr'), only if the text asks for one"},
        "games": {"type": "array", "items": {"type": "string"}, "description": "only if the campaign is about specific games, the game names as Twitch lists them"},
        "full_camera": {"type": "boolean", "description": "true only if the rules ban split screen or say the creator must fill the whole frame"},
        "platforms": {"type": "array", "items": {"type": "string"}, "description": "where clips may be posted: TikTok, Instagram Reels, YouTube Shorts..."},
        "missing": {"type": "array", "items": {"type": "string"}, "description": "important things the text doesn't say or hides (e.g. 'rules only visible after joining'), short"},
    },
    "required": ["name", "brief", "streamer_name", "handles", "channels", "required_text", "banned", "pronoun", "games", "platforms", "missing"],
}
SYSTEM = ("You set up clipping campaigns. You get the text of a campaign page and/or a brief the clipper pasted. "
          "Fill in the campaign. Only state rules the text really gives; never invent hashtags, lengths or channels. "
          "If the page hides its rules (e.g. 'visible once you join'), say so in `missing`.")


def with_gemini(text: str, key: str) -> dict:
    from studio import gemini_director as gd
    d, model = gd.ask(key, b"", f"CAMPAIGN TEXT:\n{text[:30000]}", TEXT_MODELS, SCHEMA, SYSTEM)
    d["_model"] = model
    return d


def twitch_exists(login: str) -> bool:
    from studio.sweep import _gql
    if not re.fullmatch(r"\w{3,25}", login):
        return False
    try:
        return bool(((_gql(f'{{ user(login: "{login.lower()}") {{ id }} }}').get("data") or {}).get("user")))
    except Exception:
        return False


def twitch_game(name: str) -> str:
    """The category name as Twitch spells it ("GTA 6" -> "Grand Theft Auto VI"): the games filter
    matches Twitch's own chapter names, so a nickname would block every clip. Unchanged if unsure."""
    from studio.sweep import _gql
    q = name.strip()
    if not q or '"' in q or "\\" in q:
        return name
    try:
        edges = ((_gql('query { searchCategories(query: "%s", first: 1) { edges { node { name } } } }' % q)
                  .get("data") or {}).get("searchCategories") or {}).get("edges") or []
        return edges[0]["node"]["name"] if edges else name
    except Exception:
        return name


def fix_games(games: list[str]) -> list[str]:
    return list(dict.fromkeys(twitch_game(g) for g in games if g.strip()))


def youtube_exists(handle: str) -> bool:
    if not re.fullmatch(r"[\w.-]{3,30}", handle):
        return False
    try:
        with urllib.request.urlopen(urllib.request.Request(f"https://www.youtube.com/@{urllib.parse.quote(handle)}", headers=UA), timeout=15) as r:
            return r.status == 200
    except Exception:
        return False


def draft(url: str = "", pasted: str = "", key: str = "", lookup: bool = True) -> dict:
    """A campaign ready to check and save, plus `_notes` (what to look at) for the user."""
    notes, parts, links = [], [], []
    if url.strip():
        try:
            text, links = fetch_page(url.strip())
            parts.append(text)
        except Exception as e:
            notes.append(f"Couldn't read the link ({type(e).__name__}). Paste the brief text instead.")
    if pasted.strip():
        parts.append(pasted.strip())
    text = "\n\n".join(parts)
    if len(text) < 80:
        raise ValueError(notes[0] if notes else "Paste the campaign link or the brief first.")
    found = quick(text + "\n" + "\n".join(links))
    out = {"url": url.strip(), "channels": found["channels"], "required_text": found["required_text"],
           "footage": found["footage"], "pronoun": found["pronoun"], "brief": pasted.strip() or text[:6000]}
    for k in ("min_seconds", "max_seconds"):
        if k in found:
            out[k] = found[k]
    g = None
    if key:
        try:
            g = with_gemini(text + ("\n\nLINKS ON THE PAGE:\n" + "\n".join(links[:80]) if links else ""), key)
        except Exception as e:
            notes.append(f"Gemini couldn't read it right now ({str(e)[:120]}), so only the basics were filled in. Check the brief.")
    else:
        notes.append("No Gemini key in Settings, so only links, hashtags and lengths were filled in. Tidy the brief yourself.")
    if g:
        out.update({k: g[k] for k in ("name", "brief", "banned", "cta", "pronoun", "language") if g.get(k)})
        out["games"] = fix_games(g.get("games") or []) if lookup else [x for x in g.get("games") or [] if x.strip()]
        if g.get("full_camera") is True:
            out["full_camera"] = True
        if g.get("required_text"):
            out["required_text"] = list(dict.fromkeys(t.strip() for t in g["required_text"] if t.strip()))
        for k in ("min_seconds", "max_seconds"):
            if g.get(k) and 3 <= int(g[k]) <= 600:
                out[k] = int(g[k])
        have = {(c["platform"], c["login"].lower()) for c in out["channels"]}
        for c in g.get("channels") or []:
            login = c["login"].strip().lstrip("@")
            if login and (c["platform"], login.lower()) not in have:
                out["channels"].append({"platform": c["platform"], "login": login if c["platform"] == "youtube" else login.lower(), "facecam": "auto"})
                have.add((c["platform"], login.lower()))
        if g.get("platforms"):
            notes.append("Post on: " + ", ".join(g["platforms"]) + ". Pick your account for each one under Posting.")
            said = " ".join(g["platforms"]).lower()
            out["platforms"] = [p for p, w in (("instagram", ("instagram", "reel")), ("youtube", ("youtube", "shorts")), ("tiktok", ("tiktok", "tik tok")))
                                if any(x in said for x in w)]
        notes += [f"Not on the page: {m}" for m in g.get("missing") or []]
        if lookup and not out["channels"] and not out["footage"]:      # guess from the name only when the page names no channel
            for h in list(dict.fromkeys(x.strip().lstrip("@").lower() for x in g.get("handles") or [] if x.strip()))[:4]:
                for plat, ok in (("twitch", twitch_exists), ("youtube", youtube_exists)):
                    if (plat, h) not in have and ok(h):
                        out["channels"].append({"platform": plat, "login": h, "facecam": "auto"})
                        have.add((plat, h))
                        notes.append(f"Found {plat} channel '{h}' by its name. Check it's really {g.get('streamer_name') or 'them'}.")
    if not out.get("name"):
        m = re.search(r"^(.{3,80}?)(?:\s+Clipping Campaign|\s+—|\s*:|\n)", text.strip())
        out["name"] = (m.group(1) if m else "New campaign").strip().lstrip("$0123456789,. ")
    if out["footage"]:
        notes.append(f"{len(out['footage'])} links to supplied highlight videos found: they're under Supplied footage.")
    elif not out["channels"]:
        notes.append("No streamer channels found: add them under Streamers.")
    out["_notes"] = notes
    return out
