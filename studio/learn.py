"""Learning from the user's reviews.

When the user rejects a clip (with a reason) or asks for changes, it's saved as feedback for
that campaign. Before the scout picks moments and before the director edits a clip, the recent
feedback is turned into a short "lessons" note in their prompt, so the same mistakes stop coming
back: the scout gets what was wrong with the *moments*, the director gets everything (mostly
what was wrong with the *edits*).
"""
from __future__ import annotations

from collections import Counter

# quick reasons in the reject dialog: key -> (label shown, what it's about)
TAGS = {
    "boring": ("Boring / nothing happens", "moment"),
    "context": ("Needs context to get it", "moment"),
    "not_funny": ("Not funny", "moment"),
    "off_brief": ("Breaks the campaign rules", "moment"),
    "duplicate": ("Same moment as another clip", "moment"),
    "facecam": ("Facecam wrong", "edit"),
    "hook": ("Bad hook", "edit"),
    "captions": ("Captions wrong", "edit"),
    "too_long": ("Too long / slow start", "edit"),
    "too_short": ("Cuts off too early", "edit"),
    "audio": ("Audio problem", "edit"),
    "zooms": ("Zooms / cuts feel random", "edit"),
}


def _label(tag: str) -> str:
    return TAGS.get(tag, (tag.replace("_", " "), ""))[0]


def lessons(store, campaign: str, area: str = "all", limit: int = 15) -> str:
    """A short note of what the user disliked or changed recently ('' if nothing yet).
    area='moment': only feedback about which moments were picked (for the scout)."""
    items = store.feedback(campaign, 60)
    if area == "moment":
        items = [f for f in items if f["kind"] == "reject" and (
            any(TAGS.get(t, ("", ""))[1] == "moment" for t in f["tags"]) or (f["reason"] and not f["tags"]))]
    if not items:
        return ""
    counts = Counter(t for f in items for t in f["tags"])
    lines = []
    for f in items[:limit]:
        c = f["clip"]
        what = c.get("hook") or (c.get("what") or "")[:90] or f"clip #{f['clip_id']}"
        why = "; ".join([_label(t) for t in f["tags"]] + ([f'"{f["reason"]}"'] if f["reason"] else []))
        verb = "REJECTED" if f["kind"] == "reject" else "ASKED FOR CHANGES on"
        extra = f" (was {c['length']:.0f}s, {c.get('layout')})" if c.get("length") and area != "moment" else ""
        lines.append(f"- {verb} \"{what}\"{extra}: {why}")
    top = ", ".join(f"{_label(t)} ×{n}" for t, n in counts.most_common(4) if n > 1)
    head = ("The user reviewed earlier clips from this campaign. Learn from their feedback: don't repeat what they "
            "rejected, and apply what they asked for to every new clip without being asked again.")
    return head + (f"\nMost common complaints: {top}." if top else "") + "\n" + "\n".join(lines)
