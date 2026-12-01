"""The text you paste when you upload a clip.

Some campaigns want a different tag per platform, on the FIRST line (Foltyn: IG @realfoltyn,
YT @FoltynFamily, TT @klfoltyn). With `platform_tags` set on the campaign, every clip gets one
caption per platform: that platform's tag on line one, and none of the other platforms' tags
anywhere in it. Without them, there's one caption for everywhere, as before.
"""
from __future__ import annotations

import re

PLATFORMS = {"instagram": "Instagram", "youtube": "YouTube Shorts", "tiktok": "TikTok"}


def base_parts(plan: dict | None) -> tuple[str, str, list[str]]:
    post = (plan or {}).get("post") or {}
    return post.get("title", "") or "", post.get("caption", "") or "", list(post.get("hashtags") or [])


def _strip(text: str, tags: list[str]) -> str:
    for t in tags:
        text = re.sub(rf"(?<![\w@]){re.escape(t)}(?!\w)", "", text, flags=re.I)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def captions(plan: dict | None, campaign: dict | None) -> dict[str, str]:
    """{"all": text} or {"instagram": text, "youtube": text, "tiktok": text}."""
    title, cap, tags = base_parts(plan)
    ptags = {k: v.strip() for k, v in ((campaign or {}).get("platform_tags") or {}).items() if k in PLATFORMS and v and v.strip()}
    if not ptags:
        return {"all": "\n\n".join(x for x in [title, cap, " ".join(tags)] if x)}
    every = list(ptags.values())
    out = {}
    for plat, tag in ptags.items():
        rest = [t for t in tags if t.lower() not in {x.lower() for x in every}]
        body = "\n\n".join(x for x in [_strip(title, every), _strip(cap, every), " ".join(rest)] if x)
        out[plat] = f"{tag}\n{body}".strip() if body else tag
    return out


def caption_file(plan: dict | None, campaign: dict | None) -> str:
    """What goes in the .caption.txt next to the video (and in the zip)."""
    caps = captions(plan, campaign)
    if "all" in caps:
        return caps["all"] + "\n"
    return "\n\n".join(f"===== {PLATFORMS[p].upper()} =====\n{t}" for p, t in caps.items()) + "\n"
