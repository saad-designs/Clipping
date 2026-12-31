"""Local state for the PC dashboard: settings, campaigns (+ their files) and clips."""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path

SETTING_DEFAULTS = {
    "server_url": "", "token": "", "anthropic_api_key": "", "model": "claude-opus-5-5", "effort": "medium",
    "director": "free", "gemini_api_key": "", "openrouter_api_key": "", "encoder": "auto", "whisper_model": "small", "language": None, "poll_minutes": 3,
    "output_dir": "Campaigns",
    # one-PC mode: the stream watcher runs on this PC, started by Studio
    "find_mode": "vods",                 # vods: clip finished streams (free) | local: live on this PC | server
    "sweep_hours": 2, "sweep_days": 3,   # vods mode: check every N hours; look back N days the first time
    "local_watcher": False, "local_token": "", "twitch_client_id": "", "twitch_client_secret": "",
    "max_recording": 3, "quality": "720p",
    # automatic posting (studio/posting.py)
    "posting_on": False, "buffer_api_key": "", "zernio_api_key": "", "buffer2_api_key": "", "zernio2_api_key": "",      # 2: a second login
    "account_pause": {},             # account -> when its daily limit is over
    "post_every_minutes": 30, "post_per_account_day": 15,      # one clip every N minutes over all accounts; most per account in 24 h
    "posting_accounts": [], "posting_accounts_at": 0,          # last answer from Buffer/Zernio
}

CAMPAIGN_DEFAULTS = {
    "name": "", "url": "", "brief": "", "active": True, "channels": [],     # [{platform, login, facecam}]
    "footage": [],                       # links to highlight reels the campaign supplies (studio/footage.py)
    "language": "",                      # language of the footage, hooks and captions ("fr"); "" = find out per clip
    "cta_on_clip": False,                # show the call to action at the end of the clip too
    "min_seconds": 15, "max_seconds": 60, "target_seconds": 22, "required_text": [], "cta": "", "banned": "",
    "layout": None, "caption_style": None, "hook": True, "brand_color": "#E8202A",
    "clips_per_stream": 5,
    "platform_tags": {},                 # {"instagram": "@x", "youtube": "@y", "tiktok": "@z"}: first line, per platform
    "platforms": None,                   # where clips get posted: ["instagram", "tiktok", ...]; None = read from the brief
    "accounts": {},                      # which account per platform: {"instagram": "buffer:<id>"}. Only the user picks these
    "post_hours": None,                  # only post between these hours: [9, 23]; None = any time
    "post_first": False,                 # its clips go ahead of the other campaigns' waiting posts (it ends soon)
    "submit_minutes": 0,                 # links must be handed in within N minutes of posting; 0 = no limit
    "submit_url": "",                    # the campaign's page on contentrewards.com, clipster.com or vyro.com, if `url` is another site
    "tiktok_mild": False,                # clips with slurs or sexual talk stay off TikTok (posting.RISKY): a strike can cost the account
    "submit_pages": {},                  # platform -> its own page there, when a campaign is listed per platform
    "auto_submit": False,                # hand in links there through the Chrome add-on (studio/submit.py); only the user turns it on
    "paid_label": True,                  # TikTok's "Paid partnership" label
    "pronoun": "they",                   # streamer's pronoun in hooks: she | he | they
    "full_camera": False,                # the streamer must fill the frame: no split views, no game or page beside them
    "needs_music": False,                # the campaign turns down clips without background music: such clips are never posted
    "show": "",                          # an edited show on a YouTube channel: only its videos (name in the title or at the top of the description), no webcam
    "games": [],                         # only clip these games (Twitch category / stream title); [] = any
    "logo_path": None, "logo_corner": None, "logo_scale": 0.16, "logo_opacity": 0.92,
    "intro_path": None, "outro_path": None, "music_path": None, "font_path": None, "font_name": None, "extra_hype_tokens": [],
}

CLIP_STATUSES = ("queued", "editing", "review", "approved", "rejected", "posted", "failed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'live',      -- live | vod | upload
    moment_id INTEGER,                        -- the server's moment id (live captures)
    src_path TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',          -- moment_offset, signals, score, ...
    status TEXT NOT NULL DEFAULT 'queued',
    plan TEXT,                                -- the director's validated plan
    lock_plan INTEGER NOT NULL DEFAULT 0,     -- 1 = re-render this exact plan (text edits), skip the director
    notes TEXT NOT NULL DEFAULT '',           -- re-edit instructions from the user
    out_path TEXT,
    words TEXT,                               -- cached transcript
    facecam TEXT,                             -- cached webcam detection
    error TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_clips_status ON clips(status, updated);
CREATE TABLE IF NOT EXISTS seen_vods (key TEXT PRIMARY KEY, at REAL NOT NULL);       -- streams already clipped
CREATE TABLE IF NOT EXISTS sweeps (channel TEXT PRIMARY KEY, at REAL NOT NULL);      -- last check per streamer
CREATE UNIQUE INDEX IF NOT EXISTS idx_clips_moment ON clips(moment_id, campaign) WHERE moment_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS posts (                     -- automatic posting: one row per clip and platform
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id INTEGER NOT NULL,
    campaign TEXT NOT NULL,
    platform TEXT NOT NULL,                   -- instagram | youtube | tiktok
    account TEXT NOT NULL,                    -- buffer:<id> | zernio:<id>
    status TEXT NOT NULL DEFAULT 'waiting',   -- waiting | sending | sent | posted | failed
    due REAL,                                 -- when it goes out
    service_id TEXT, request TEXT, key TEXT,  -- the post on the service, and what was sent
    url TEXT, error TEXT,
    tries INTEGER NOT NULL DEFAULT 0, checks INTEGER NOT NULL DEFAULT 0, retry_at REAL,
    posted_at REAL, submitted_at REAL,        -- live since; link handed in to the campaign
    created REAL NOT NULL, updated REAL NOT NULL,
    UNIQUE (clip_id, platform)
);
CREATE TABLE IF NOT EXISTS feedback (                  -- what the user said about clips: the scout and director learn from it
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign TEXT NOT NULL,
    clip_id INTEGER,
    kind TEXT NOT NULL,                       -- reject | reedit
    tags TEXT NOT NULL DEFAULT '[]',          -- quick reasons, e.g. ["boring", "facecam"]
    reason TEXT NOT NULL DEFAULT '',          -- the user's own words
    clip TEXT NOT NULL DEFAULT '{}',          -- what the clip was: hook, what happened, layout, quality
    created REAL NOT NULL
);
"""


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "campaign"


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "campaigns").mkdir(exist_ok=True)
        (self.root / "clips").mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.root / "studio.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(posts)")}
        for col, kind in (("submit_state", "TEXT"), ("submit_note", "TEXT"), ("submit_tries", "INTEGER NOT NULL DEFAULT 0")):
            if col not in have:         # done | unsure | failed; NULL = not tried or trying
                self.db.execute(f"ALTER TABLE posts ADD COLUMN {col} {kind}")
        self.db.commit()
        self.relocate()

    def moved(self, path: str | None) -> str | None:
        """A file path written on another computer (or folder), pointed at the same file here.
        None if it's fine as it is or can't be found here either."""
        if not path or Path(path).exists():
            return None
        parts = Path(path.replace("\\", "/")).parts
        out = self.output_dir()
        for anchor, base in ((self.root.name, self.root), (out.name, out)):
            if anchor in parts:
                here = base.joinpath(*parts[len(parts) - parts[::-1].index(anchor):])
                if here.exists():
                    return str(here)
        return None

    def relocate(self) -> int:
        """After the folder was copied to another laptop or place: fix the saved file paths. Returns how many."""
        n = 0
        with self.lock:
            for r in self.db.execute("SELECT id, src_path, out_path FROM clips").fetchall():
                new = {k: self.moved(r[k]) for k in ("src_path", "out_path")}
                new = {k: v for k, v in new.items() if v}
                if new:
                    self.db.execute(f"UPDATE clips SET {', '.join(f'{k}=?' for k in new)} WHERE id=?", (*new.values(), r["id"]))
                    n += len(new)
            self.db.commit()
            for f in (self.root / "campaigns").glob("*/campaign.json"):
                c = json.loads(f.read_text(encoding="utf-8"))
                fixed = {k: self.moved(v) for k, v in c.items() if k.endswith("_path") and isinstance(v, str)}
                fixed = {k: v for k, v in fixed.items() if v}
                if fixed:
                    f.write_text(json.dumps({**c, **fixed}, indent=2, ensure_ascii=False), encoding="utf-8")
                    n += len(fixed)
        return n

    # ---- settings -----------------------------------------------------------
    def settings(self) -> dict:
        with self.lock:
            rows = {r["key"]: json.loads(r["value"]) for r in self.db.execute("SELECT * FROM settings")}
        s = {**SETTING_DEFAULTS, **rows}
        s["local_watcher"] = s.get("find_mode") == "local"
        if s.get("local_watcher"):      # the watcher runs on this PC: talk to it directly
            s["server_url"], s["token"] = "http://127.0.0.1:8787", s.get("local_token", "")
        return s

    def save_settings(self, values: dict) -> dict:
        with self.lock:
            for k, v in values.items():
                if k in SETTING_DEFAULTS:
                    self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (k, json.dumps(v)))
            self.db.commit()
        return self.settings()

    def output_dir(self) -> Path:
        out = Path(self.settings()["output_dir"]).expanduser()
        return out if out.is_absolute() else self.root.parent / out

    # ---- campaigns ----------------------------------------------------------
    def campaign_dir(self, slug: str) -> Path:
        return self.root / "campaigns" / slug

    def campaigns(self) -> list[dict]:
        out = []
        for f in sorted((self.root / "campaigns").glob("*/campaign.json")):
            out.append({**CAMPAIGN_DEFAULTS, **json.loads(f.read_text(encoding="utf-8"))})
        return out

    def campaign(self, slug_or_name: str) -> dict | None:
        for c in self.campaigns():
            if c["slug"] == slug_or_name or c["name"] == slug_or_name:
                return c
        return None

    def save_campaign(self, data: dict) -> dict:
        with self.lock:
            existing = self.campaign(data.get("slug") or "") or {}
            c = {**CAMPAIGN_DEFAULTS, **existing, **data}
            c["name"] = (c["name"] or "").strip()
            if not c["name"]:
                raise ValueError("campaign needs a name")
            c["slug"] = existing.get("slug") or slugify(c["name"])
            c["required_text"] = [t.strip() for t in c.get("required_text") or [] if t and t.strip()]
            from studio import footage
            asked = c.get("footage") or []
            c["footage"] = footage.links(asked)
            if asked and str(asked).strip() and not c["footage"]:
                raise ValueError("no clipro.tv links found in the supplied footage")
            c["show"] = (c.get("show") or "").strip()
            c["language"] = (c.get("language") or "").strip().lower()[:2]
            chans = []
            for ch in c.get("channels") or []:
                login = str(ch.get("login", "")).strip().lstrip("@")
                if login:
                    plat = (ch.get("platform") or "twitch").lower()
                    chans.append({"platform": plat, "login": login if plat == "youtube" else login.lower(),
                                  "facecam": ch.get("facecam") or "auto"})   # auto | none | [x,y,w,h]
            c["channels"] = chans
            c["accounts"] = {k: v for k, v in (c.get("accounts") or {}).items() if v}
            d = self.campaign_dir(c["slug"])
            d.mkdir(parents=True, exist_ok=True)
            (d / "campaign.json").write_text(json.dumps(c, indent=2, ensure_ascii=False), encoding="utf-8")
            return c

    def save_asset(self, slug: str, kind: str, filename: str, data: bytes) -> dict:
        c = self.campaign(slug)
        if not c:
            raise KeyError(slug)
        ext = Path(filename).suffix.lower() or ".bin"
        path = self.campaign_dir(slug) / f"{kind}{ext}"
        for old in self.campaign_dir(slug).glob(f"{kind}.*"):
            old.unlink(missing_ok=True)
        path.write_bytes(data)
        c[f"{kind}_path"] = str(path)
        if kind == "font":
            c["font_name"] = _font_family(path) or c.get("font_name")
        return self.save_campaign(c)

    def delete_campaign(self, slug: str) -> None:
        shutil.rmtree(self.campaign_dir(slug), ignore_errors=True)

    # ---- clips --------------------------------------------------------------
    def add_clip(self, campaign: str, src_path: str, channel: str = "", source: str = "live",
                 moment_id: int | None = None, meta: dict | None = None) -> int | None:
        now = time.time()
        with self.lock:
            try:
                cur = self.db.execute(
                    "INSERT INTO clips (campaign, channel, source, moment_id, src_path, meta, created, updated) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (campaign, channel, source, moment_id, src_path, json.dumps(meta or {}), now, now))
            except sqlite3.IntegrityError:      # this moment is already in this campaign
                return None
            self.db.commit()
            return cur.lastrowid

    def clip(self, cid: int) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM clips WHERE id=?", (cid,)).fetchone()
        return _clip_dict(r) if r else None

    def clips(self, status: str | None = None, limit: int = 300) -> list[dict]:
        q, args = "SELECT * FROM clips", []
        if status:
            statuses = status.split(",")
            q += f" WHERE status IN ({','.join('?' * len(statuses))})"
            args += statuses
        q += " ORDER BY updated DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            return [_clip_dict(r) for r in self.db.execute(q, args).fetchall()]

    def update_clip(self, cid: int, **fields) -> None:
        if not fields:
            return
        for k in ("meta", "plan", "words", "facecam"):
            if k in fields and not isinstance(fields[k], (str, type(None))):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        fields["updated"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.db.execute(f"UPDATE clips SET {sets} WHERE id=?", (*fields.values(), cid))
            self.db.commit()

    def next_queued(self) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM clips WHERE status='queued' ORDER BY created LIMIT 1").fetchone()
        return _clip_dict(r) if r else None

    def recent_styles(self, campaign: str, n: int = 4) -> list[str]:
        with self.lock:
            rows = self.db.execute("SELECT plan FROM clips WHERE campaign=? AND plan IS NOT NULL "
                                   "ORDER BY updated DESC LIMIT ?", (campaign, n)).fetchall()
        return [json.loads(r["plan"]).get("caption_style") for r in rows][::-1]

    def recent_hooks(self, campaign: str, n: int = 6) -> list[str]:
        with self.lock:
            rows = self.db.execute("SELECT plan FROM clips WHERE campaign=? AND plan IS NOT NULL "
                                   "ORDER BY updated DESC LIMIT ?", (campaign, n)).fetchall()
        return [((json.loads(r["plan"]).get("hook") or {}).get("text") or "") for r in rows]

    def seen_vods(self) -> list[str]:
        with self.lock:
            return [r["key"] for r in self.db.execute("SELECT key FROM seen_vods")]

    def mark_vod(self, key: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO seen_vods VALUES (?, ?)", (key, time.time()))
            self.db.commit()

    def last_sweep(self, channel: str) -> float:
        with self.lock:
            r = self.db.execute("SELECT at FROM sweeps WHERE channel=?", (channel,)).fetchone()
        return r["at"] if r else 0.0

    def set_last_sweep(self, channel: str, at: float) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO sweeps VALUES (?, ?)", (channel, at))
            self.db.commit()

    def counts(self) -> dict:
        with self.lock:
            rows = self.db.execute("SELECT status, COUNT(*) n FROM clips GROUP BY status").fetchall()
        return {s: 0 for s in CLIP_STATUSES} | {r["status"]: r["n"] for r in rows}

    # ---- feedback (learning from the user) --------------------------------------
    def add_feedback(self, clip: dict, kind: str, tags: list[str], reason: str) -> int:
        p, m = clip.get("plan") or {}, clip.get("meta") or {}
        snap = {"hook": (p.get("hook") or {}).get("text"), "layout": p.get("layout"), "quality": p.get("quality"),
                "what": (p.get("watched") or {}).get("summary") or (m.get("scout") or {}).get("what"),
                "length": round(sum(b - a for a, b in p["segments"]), 1) if p.get("segments") else None,
                "channel": clip.get("channel")}
        with self.lock:
            cur = self.db.execute("INSERT INTO feedback (campaign, clip_id, kind, tags, reason, clip, created) VALUES (?,?,?,?,?,?,?)",
                                  (clip["campaign"], clip["id"], kind, json.dumps(tags), reason.strip(), json.dumps(snap, ensure_ascii=False), time.time()))
            self.db.commit()
            return cur.lastrowid

    def feedback(self, campaign: str, limit: int = 40) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM feedback WHERE campaign=? ORDER BY created DESC LIMIT ?", (campaign, limit)).fetchall()
        return [{**dict(r), "tags": json.loads(r["tags"]), "clip": json.loads(r["clip"])} for r in rows]

    def delete_feedback(self, fid: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM feedback WHERE id=?", (fid,))
            self.db.commit()

    def reset_stuck(self) -> None:
        """Clips left 'editing' by a crash go back to the queue on start."""
        with self.lock:
            self.db.execute("UPDATE clips SET status='queued' WHERE status='editing'")
            self.db.commit()


def _clip_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ("meta", "plan", "words", "facecam"):
        d[k] = json.loads(d[k]) if d.get(k) else ({} if k == "meta" else None)
    return d


def _font_family(path: Path) -> str | None:
    """Family name from a .ttf/.otf so captions can use an uploaded brand font."""
    try:
        from fontTools.ttLib import TTFont   # optional dependency
        names = TTFont(str(path))["name"]
        return str(names.getDebugName(1))
    except Exception:
        return path.stem.replace("-", " ").replace("_", " ")
