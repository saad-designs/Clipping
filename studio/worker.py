"""Background worker for the PC dashboard.

Loop: pull new captures from the Oracle server -> for each queued clip: transcribe ->
find the webcam -> director plans the edit -> render the vertical video -> "review".
Also runs "Add video" jobs (VOD links / uploaded files) through VOD moment picking.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from studio import director, footage, gemini_director
from studio.client import Client, ServerError
from studio.editor import facecam as facecam_mod
from studio.editor import render as render_mod
from studio.editor import livecam, shots, transcribe
from studio.editor.pipeline import probe
from studio.store import Store
from watcher import audio
from studio.sync import safe

log = logging.getLogger("worker")
_leftovers: list[Path] = []      # originals Windows wouldn't let go of; deleted on a later try


def move_file(src: Path, dest: Path, tries: int = 10) -> None:
    """Move a clip, even while a browser is still playing it. On Windows an open file can't be
    moved (WinError 32), so wait a little and retry; if it's still held, copy it and delete the
    original later. Approve / Mark posted never fails because a video was playing."""
    src, dest = Path(src), Path(dest)
    for _ in list(_leftovers):              # earlier leftovers: their players are long gone by now
        try:
            _leftovers[0].unlink(missing_ok=True)
            _leftovers.pop(0)
        except OSError:
            break
    for i in range(tries):
        try:
            shutil.move(str(src), dest)
            return
        except PermissionError:
            if dest.exists() and src.exists():  # shutil copied it, then couldn't delete the original
                _leftovers.append(src)
                return
            time.sleep(0.3 * (i + 1))
    shutil.copy2(str(src), dest)
    _leftovers.append(src)
    log.info("%s is still open somewhere: copied it, the original goes later", src.name)


def clip_stem(clip: dict) -> str:
    when = datetime.fromtimestamp(clip["created"]).strftime("%Y%m%d_%H%M%S")
    chan = safe((clip["channel"] or clip["source"]).replace(":", "_"))
    return f"{chan}_{when}_{clip['id']}"


def extend_clip(store: Store, cid: int, before: float, after: float) -> dict:
    """Download [clip start - before, clip end + after] of the stream into a new source file.
    Returns the clip's meta, with every time moved to the new file's clock."""
    from studio import sweep
    clip = store.clip(cid)
    meta = dict(clip["meta"] or {})
    url = meta.get("vod")
    if not url or meta.get("vod_time") is None:
        raise ValueError("only clips from finished streams can get more footage")
    old_start = meta.get("clip_start")
    if old_start is None:
        old_start = float(meta["vod_time"]) - float(meta.get("moment_offset") or 0)
    duration, _ = probe(Path(clip["src_path"]))
    start, stop = max(0.0, old_start - before), old_start + duration + after
    src = Path(clip["src_path"])
    new = src.with_name(src.stem.replace("_long", "") + "_long.mp4")
    tmp = src.with_name(src.stem + ".new.mp4")
    if footage.is_footage(clip["channel"]):
        real = footage.cut(footage.media_url(url), start, stop, tmp)
    elif "youtube.com" in url or "youtu.be" in url:
        real = sweep._ytdlp_section(url, start, stop, tmp)
    else:
        real = sweep.hls_section(sweep.media_url(url), start, stop, tmp)
    if not sweep.has_video(tmp):
        tmp.unlink(missing_ok=True)
        raise RuntimeError("the download has no picture")
    shift = old_start - real
    move_file(tmp, new)
    store.update_clip(cid, src_path=str(new))
    meta["moment_offset"] = round(float(meta.get("moment_offset") or 0) + shift, 2)
    meta["clip_start"] = round(real, 2)
    if isinstance(meta.get("scout"), dict):
        meta["scout"] = {**meta["scout"], **{k: round(meta["scout"][k] + shift, 1) for k in ("start", "peak", "end")
                                             if isinstance(meta["scout"].get(k), (int, float))}}
    meta.pop("loudness", None)
    return meta


class Worker:
    """Edits queued clips one after another. Finding new moments (the finished-streams check:
    scouting and downloading) runs in its own thread, so clips get edited and reach Review while
    the rest of a long check is still going."""

    def __init__(self, store: Store):
        self.store = store
        self.edit_status = "idle"       # what the editing loop is doing
        self.sweep_status = ""          # what the stream check is doing ("" = not running)
        self._sweep_thread: threading.Thread | None = None
        self.current: int | None = None
        self.last_sync: dict = {}
        self.jobs: list[dict] = []      # pending "Add video" jobs
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_sweep: dict = {}
        self._sweep_now = False
        self.director_wait_until = 0.0  # Gemini busy / out of quota: hold editing until then
        self.next_sweep_at = 0.0        # when the next finished-streams check runs
        self.started_at = time.time()

    @property
    def status(self) -> str:
        """Shown on the dashboard: both jobs when both are running."""
        parts = [p for p in (self.edit_status if self.edit_status != "idle" else "", self.sweep_status) if p]
        return " · ".join(parts) or "idle"

    @status.setter
    def status(self, value: str) -> None:
        self.edit_status = value

    @property
    def sweeping(self) -> bool:
        return bool(self._sweep_thread and self._sweep_thread.is_alive())

    # ---- control --------------------------------------------------------------
    def start(self) -> None:
        self.store.reset_stuck()
        self._thread = threading.Thread(target=self._loop, name="studio-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def add_job(self, job: dict) -> None:
        self.jobs.append(job)
        self.wake()

    def _sweep_in_background(self, s: dict) -> None:
        def run():
            r = self.sweep_once()
            retry = 600 if r.get("errors") and not r.get("vods") else float(s.get("sweep_hours") or 2) * 3600
            self.next_sweep_at = time.time() + retry
            self.wake()
        self.next_sweep_at = 0.0                    # "not scheduled": the running check blocks another one
        self._sweep_thread = threading.Thread(target=run, name="studio-sweep", daemon=True)
        self._sweep_thread.start()

    def _loop(self) -> None:
        next_sync = 0.0
        while not self._stop.is_set():
            s = self.store.settings()
            if s.get("find_mode", "vods") == "vods":
                if not self.sweeping and (self._sweep_now or time.time() >= self.next_sweep_at):
                    self._sweep_now = False
                    self._sweep_in_background(s)
            elif s.get("server_url") and time.time() >= next_sync:
                r = self.sync_once()
                # a failed check (e.g. the watcher on this PC is still starting) is retried soon
                next_sync = time.time() + (20 if r.get("error") else float(s.get("poll_minutes") or 3) * 60)
            if self.jobs:
                self._run_job(self.jobs.pop(0))
                continue
            clip = self.store.next_queued()
            waiting = time.time() < self.director_wait_until and s.get("director") == "gemini"
            if clip and waiting:         # clips whose edit is already decided don't need the director: do those now
                clip = next((c for c in self.store.clips() if c["status"] == "queued" and c["lock_plan"] and c["plan"]), clip)
            if clip and waiting and not (clip["lock_plan"] and clip["plan"]):
                self.status = "waiting for Gemini (busy or out of today's free quota) until " \
                              + time.strftime("%H:%M", time.localtime(self.director_wait_until))
                self._wake.wait(timeout=min(30, max(1, self.director_wait_until - time.time())))
                self._wake.clear()
                continue
            if clip:
                self.process(clip)
                continue
            self.status = "idle"
            self._wake.wait(timeout=10)
            self._wake.clear()

    def find_more(self, campaign: str, want: int = 3, days: float = 14) -> None:
        """"Find more clips" for one campaign, in the stream-check thread (one at a time)."""
        if self.sweeping:
            raise RuntimeError("Loose Cut is already checking streams. Try again when that's done.")
        from studio import sweep

        def run():
            try:
                r = sweep.more(self.store, campaign, want, days,
                               on_status=lambda m: (setattr(self, "sweep_status", m), self.wake()))
            except Exception as e:
                log.exception("find more failed")
                r = {"new_clips": 0, "vods": 0, "errors": [f"{type(e).__name__}: {e}"]}
            self.last_sweep = {**r, "at": time.time(), "more": campaign}
            self.sweep_status = ""
            self.wake()
        self.sweep_status = f"looking for more {campaign} clips"
        self._sweep_thread = threading.Thread(target=run, name="studio-more", daemon=True)
        self._sweep_thread.start()

    def request_sweep(self) -> None:
        self._sweep_now = True
        self.wake()

    def sweep_once(self) -> dict:
        from studio import sweep
        s = self.store.settings()
        try:
            r = sweep.sweep(self.store, float(s.get("sweep_days") or 3),
                            on_status=lambda m: (setattr(self, "sweep_status", m), self.wake()))
        except Exception as e:
            log.exception("sweep failed")
            r = {"new_clips": 0, "vods": 0, "errors": [f"{type(e).__name__}: {e}"]}
        self.last_sweep = {**r, "at": time.time()}
        self.sweep_status = ""
        return r

    # ---- pulling captures from the server -----------------------------------------
    def sync_once(self) -> dict:
        s = self.store.settings()
        result = {"at": time.time(), "new": 0, "error": None}
        try:
            self.status = "checking the server for new captures"
            client = Client(s["server_url"], s["token"])
            local = {c["name"]: c for c in self.store.campaigns()}
            for m in client.get("/api/moments?status=new&has_clip=true&limit=100"):
                camps = [c for c in m["campaigns"] if c in local] or ([next(iter(local))] if len(local) == 1 else [])
                if not camps:
                    continue
                dest = self.store.root / "clips" / f"server_{m['id']}.mp4"
                if not dest.exists():
                    client.download(m["clip_url"], dest)
                meta = {"moment_offset": m.get("moment_offset"), "signals": m.get("signals"), "score": m.get("score"),
                        "at": m.get("at"), "viewer_clips": m.get("viewer_clips", 0)}
                for name in camps:
                    if self.store.add_clip(name, str(dest), m["channel"], "live", m["id"], meta):
                        result["new"] += 1
                client.post(f"/api/moments/{m['id']}/downloaded")
        except ServerError as e:
            result["error"] = str(e)
            log.warning("sync: %s", e)
        except Exception as e:   # never let a bad response kill the worker
            result["error"] = f"{type(e).__name__}: {e}"
            log.exception("sync failed")
        self.last_sync = result
        return result

    # ---- "Add video" jobs -------------------------------------------------------
    def _run_job(self, job: dict) -> None:
        if job.get("kind") == "extend":
            return self._extend(job)
        from studio import vod
        camp = self.store.campaign(job["campaign"])
        if not camp:
            return
        self.status = f"finding the best moments in {job.get('label') or job['source']}"
        try:
            if footage.links(job["source"]):          # a supplied highlight reel
                from studio import sweep
                found, problems = footage.reels(self.store, {**camp, "footage": footage.links(job["source"])})
                if problems and not found:
                    raise RuntimeError(problems[0])
                for v in found:
                    done = tuple(sweep.clipped_at(self.store, camp["name"], footage.PLATFORM, v["id"]))
                    sweep.clip_vod(self.store, camp, v["channel"], v, [], job.get("top", 5),
                                   on_status=lambda m: setattr(self, "status", m), avoid=done)
                    self.store.mark_vod(footage.key(v["id"], camp))
                return
            s = self.store.settings()
            if re.search(r"(youtube\.com|youtu\.be)/", job["source"]) and s.get("director") == "gemini" and s.get("gemini_api_key"):
                from studio import sweep                # the scout watches it, like a new video of a channel
                ch, v = sweep.youtube_video(job["source"])
                sweep.clip_vod(self.store, {**camp, "games": []}, ch, v, [], job.get("top", 5), on_status=lambda m: setattr(self, "status", m),
                               avoid=tuple(sweep.clipped_at(self.store, camp["name"], "youtube", v["id"])))
                self.store.mark_vod(f"youtube:{v['id']}:{camp['name']}")
                return
            cfg = {"output_dir": self.store.root / "vod_work", "vod": {"top": job.get("top", 5), "min_gap_seconds": 90,
                                                                       "whisper_model": "base"}}
            picks = vod.run(job["source"], "picks", cfg, job.get("top", 5),
                            {"min_seconds": camp["min_seconds"], "max_seconds": camp["max_seconds"]},
                            transcribe_no_chat=False)
            for p in picks:
                side = json.loads(p.with_suffix(".json").read_text())
                dest = self.store.root / "clips" / p.name
                shutil.move(str(p), dest)
                p.with_suffix(".json").unlink(missing_ok=True)
                self.store.add_clip(camp["name"], str(dest), side.get("channel") or "vod", "vod", None,
                                    {"moment_offset": side.get("moment_offset"), "score": side.get("score"),
                                     "vod": job["source"], "vod_time": side.get("vod_time")})
        except Exception as e:
            log.exception("add video failed")
            self.last_sync = {**self.last_sync, "job_error": f"{type(e).__name__}: {e}"}

    def _extend(self, job: dict) -> None:
        """More footage for a clip: download a wider part of the stream and edit it again."""
        cid = job["id"]
        try:
            self.keep_version(self.store.clip(cid))
            self.status = f"#{cid}: downloading more of the stream"
            meta = extend_clip(self.store, cid, job.get("before", 0), job.get("after", 0))
            note = job.get("notes") or ""
            added = " and ".join(x for x in (f"{job['before']:.0f}s before" if job.get("before") else "",
                                              f"{job['after']:.0f}s after" if job.get("after") else "") if x)
            notes = (note + "\n" if note else "") + f"The source now has {added} the old clip: use the extra footage if it helps the story."
            self.store.update_clip(cid, status="queued", meta=meta, words=None, notes=notes, lock_plan=0, error=None)
        except Exception as e:
            log.exception("extending clip #%s failed", cid)
            self.store.update_clip(cid, status="failed", error=f"Couldn't get more footage: {type(e).__name__}: {str(e)[-300:]}")

    # ---- earlier versions --------------------------------------------------------
    def keep_version(self, clip: dict) -> None:
        """Before a clip is rendered again, keep the current video and its plan so the user can go back."""
        out = Path(clip.get("out_path") or "")
        if not out.is_file() or not clip.get("plan"):
            return
        vdir = self.store.root / "versions" / str(clip["id"])
        vdir.mkdir(parents=True, exist_ok=True)
        nums = [int(f.stem) for f in vdir.glob("*.json") if f.stem.isdigit()]
        if nums and json.loads((vdir / f"{max(nums)}.json").read_text(encoding="utf-8")).get("plan") == clip["plan"]:
            return                    # this exact edit is already kept
        n = 1 + max(nums, default=0)
        shutil.copy2(out, vdir / f"{n}.mp4")      # a copy: if the new render fails, the clip still has its video
        (vdir / f"{n}.json").write_text(json.dumps({"plan": clip["plan"], "at": time.time(), "src_path": clip["src_path"],
                                                     "meta": clip["meta"], "words": clip["words"]}), encoding="utf-8")

    def versions(self, cid: int) -> list[dict]:
        vdir = self.store.root / "versions" / str(cid)
        out = []
        for f in sorted(vdir.glob("*.json"), key=lambda f: -int(f.stem)) if vdir.exists() else []:
            d = json.loads(f.read_text(encoding="utf-8"))
            if f.with_suffix(".mp4").exists():
                p = d.get("plan") or {}
                out.append({"n": int(f.stem), "at": d.get("at"), "hook": (p.get("hook") or {}).get("text") or "",
                            "layout": p.get("layout"), "length": sum(b - a for a, b in p.get("segments") or [p.get("keep") or [0, 0]])})
        return out

    def use_version(self, cid: int, n: int) -> dict:
        """Swap an earlier version back in (the current one becomes a version itself)."""
        clip = self.store.clip(cid)
        vdir = self.store.root / "versions" / str(cid)
        video, info = vdir / f"{n}.mp4", vdir / f"{n}.json"
        if not video.exists() or not info.exists():
            raise FileNotFoundError("that version is gone")
        d = json.loads(info.read_text(encoding="utf-8"))
        camp = self.store.campaign(clip["campaign"]) or {"name": clip["campaign"]}
        out = Path(clip["out_path"]) if clip.get("out_path") and clip["status"] in ("review", "approved", "posted") \
            else self.store.output_dir() / safe(camp["name"]) / "review" / f"{clip_stem(clip)}.mp4"
        tmp = vdir / f"{n}.restoring.mp4"
        move_file(video, tmp)
        self.keep_version({**clip, "out_path": str(out)})
        out.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(10):
            try:
                out.unlink(missing_ok=True)
                break
            except PermissionError:          # still playing in a browser for a moment
                time.sleep(0.5)
        move_file(tmp, out)
        info.unlink(missing_ok=True)
        fields = {"plan": d["plan"], "out_path": str(out), "error": None}
        if d.get("src_path") and Path(d["src_path"]).exists():
            fields.update(src_path=d["src_path"], meta=d.get("meta") or clip["meta"], words=d.get("words"))
        if clip["status"] not in ("approved", "posted"):
            fields["status"] = "review"
        self.store.update_clip(cid, **fields)
        if clip["status"] == "approved":
            from studio.postcopy import caption_file
            out.with_suffix(".caption.txt").write_text(caption_file(d["plan"], self.store.campaign(clip["campaign"])), encoding="utf-8")
        return self.store.clip(cid)

    # ---- editing one clip --------------------------------------------------------
    def process(self, clip: dict) -> None:
        cid = clip["id"]
        self.current = cid
        s = self.store.settings()
        camp = self.store.campaign(clip["campaign"])
        if not camp:
            self.store.update_clip(cid, status="failed", error=f"campaign '{clip['campaign']}' no longer exists")
            return
        self.store.update_clip(cid, status="editing", error=None)
        src = Path(clip["src_path"])
        try:
            duration, has_audio = probe(src)
            words, meta = clip["words"], dict(clip["meta"])
            reel = footage.is_footage(clip["channel"])
            roster = footage.rosters(self.store, meta.get("vod_title") or "") if reel else {}
            if not words and has_audio:      # empty = nothing said, or whisper failed last time: try again
                self.status = f"#{cid}: transcribing"
                ws, lang = transcribe.transcribe_full(src, transcribe.best_model(s.get("whisper_model") or "small", camp.get("language")),
                                                      camp.get("language") or s.get("language"), hint=". ".join([meta.get("vod_title") or "", ", ".join(footage.players(roster) or meta.get("names") or [])]) if reel else (meta.get("vod_title") or "") if camp.get("show") else "") \
                    if has_audio else ([], None)
                words = [[round(w.start, 2), round(w.end, 2), w.text] for w in ws]
                meta["language"] = lang
                self.store.update_clip(cid, words=words, meta=meta)
            if has_audio and "loudness" not in meta:       # per-second loudness: finds the real payoff
                self.status = f"#{cid}: measuring the audio"
                try:
                    meta["loudness"] = [[t, round(l, 1)] for t, l in audio.analyze(src, 0, timeout=300)]
                except Exception as e:
                    log.warning("loudness analysis failed: %s", e)
                    meta["loudness"] = []
                self.store.update_clip(cid, meta=meta)
            word_objs = [transcribe.Word(*w) for w in words]

            fc = clip["facecam"]
            if fc is None:
                fc = self._facecam(src, camp, clip["channel"])
                self.store.update_clip(cid, facecam=fc)

            if clip["lock_plan"] and clip["plan"]:
                plan = clip["plan"]
            else:
                self.status = f"#{cid}: director is planning the edit"
                ctx = director.build_context({**meta, "channel": clip["channel"]}, camp, word_objs, fc, duration,
                                             self.store.recent_styles(camp["name"]), clip["notes"], clip["plan"],
                                             meta.get("loudness"), meta.get("language"), self.store.recent_hooks(camp["name"]))
                ctx["roster"] = roster
                from studio import learn
                ctx["lessons"] = learn.lessons(self.store, camp["name"])     # what the user disliked before
                try:
                    plan = director.plan(ctx, src, s)
                except gemini_director.DirectorWait as e:
                    self.director_wait_until = e.retry_at
                    self.store.update_clip(cid, status="queued", error=f"Waiting for the director: {str(e)[:200]}")
                    log.info("clip #%s waits for Gemini until %s", cid, time.strftime("%H:%M", time.localtime(e.retry_at)))
                    return

            if plan.get("skip") and str(plan.get("source", "")).startswith("gemini") and not clip["notes"] \
                    and not clip["lock_plan"]:
                # the watching director saw it and turned it down (cutscene, nothing happens...): don't waste a render
                self.store.update_clip(cid, status="rejected", plan=plan,
                                       error=f"Director skipped it: {plan.get('skip_reason') or 'not worth posting'}")
                log.info("clip #%s skipped by the director: %s", cid, plan.get("skip_reason"))
                return
            if not clip["notes"] and not clip["lock_plan"] \
                    and livecam.is_frozen(src, plan.get("segments") or [plan["keep"]], plan.get("facecam") or fc):
                self.store.update_clip(cid, status="rejected", plan=plan,
                                       error="Skipped: the camera is frozen while the voice goes on")
                log.info("clip #%s skipped: frozen camera", cid)
                return
            directed = not clip["lock_plan"] and str(plan.get("source", "")).startswith("gemini")
            if directed:
                plan = self._frame(src, plan, camp, word_objs)
            self.status = f"#{cid}: rendering"
            out_dir = self.store.output_dir() / safe(camp["name"]) / "review"
            out = out_dir / f"{clip_stem(clip)}.mp4"


            self.keep_version(clip)       # a re-edit never throws the old edit away

            def render(p):
                p["music"] = bool(camp.get("music_path") and Path(camp["music_path"]).is_file())      # checked before posting
                render_mod.render(src, p, out, camp, director.streamer_words(word_objs, p), p.get("facecam") or fc,
                                  {"size": 104, "words_per_line": 3, "uppercase": True}, s.get("encoder") or "auto")
            render(plan)
            if directed and s.get("gemini_api_key"):
                plan = self._check_and_fix(cid, clip, camp, ctx, src, out, plan, s, render)
            if roster and directed:
                plan = director.check_names(plan, word_objs, roster)
            self.store.update_clip(cid, status="review", plan=plan, out_path=str(out), lock_plan=0, notes="")
            log.info("clip #%s ready for review (%s, %s)", cid, plan["layout"], plan.get("source"))
        except Exception as e:
            log.exception("clip #%s failed", cid)
            self.store.update_clip(cid, status="failed", error=f"{type(e).__name__}: {str(e)[-600:]}")
        finally:
            self.current = None

    def _check_and_fix(self, cid, clip, camp, ctx, src, out, plan, s, render) -> dict:
        """The director watches its finished edit and gets one chance to fix what's wrong with it.
        Never blocks a clip: if Gemini is busy, the first edit goes to Review, marked as not checked."""
        self.status = f"#{cid}: director is checking the edit"
        try:
            check = gemini_director.check_edit(out, plan, camp, s["gemini_api_key"], clip["channel"],
                                                facts=gemini_director.facts(ctx))
        except Exception as e:
            log.info("clip #%s: edit not checked (%s)", cid, str(e)[:160])
            return {**plan, "check": {"done": False}}
        serious = [p for p in check["problems"] if p["serious"]]
        plan = {**plan, "check": {"done": True, "fixed": False, **check}}
        if not serious:
            return plan
        self.status = f"#{cid}: director is fixing the edit"
        notes = "\n".join(f"- at {p['at']}s: {p['what']} Fix: {p['fix']}" for p in serious)
        try:
            raw = gemini_director.plan_raw({**ctx, "check_notes": notes, "checked_plan": plan}, src, s["gemini_api_key"])
            new = director.validate(raw, ctx)
        except Exception as e:
            log.info("clip #%s: problems found but not fixed (%s)", cid, str(e)[:160])
            return plan
        if new.get("skip") and not clip["notes"]:       # seen again, it can't be saved: say so on the clip, the user decides
            return {**plan, "skip": True, "skip_reason": new.get("skip_reason") or serious[0]["what"]}
        new = self._frame(src, new, camp, [transcribe.Word(*w) for w in self.store.clip(cid)["words"] or []])
        self.status = f"#{cid}: rendering the fixed edit"
        render(new)
        return {**new, "check": {**plan["check"], "fixed": True}}

    def _frame(self, src: Path, plan: dict, camp: dict, words) -> dict:
        """Put the followed person where they really are. An edited show also has its own cuts to respect."""
        if camp.get("show"):
            try:
                self.status = "matching the edit to the video's own cuts"
                return shots.follow_cuts(src, plan, words, float(camp.get("min_seconds") or 0))
            except Exception as e:
                log.warning("couldn't follow the video's cuts: %s", e)
        plan["focus"] = shots.track(src, plan) or plan.get("focus") or []
        return plan

    def _facecam(self, src: Path, camp: dict, channel: str) -> dict:
        """The campaign's per-channel setting wins: a drawn box, 'none', or automatic detection."""
        if footage.is_footage(channel):          # a broadcast: no webcam
            return {"kind": "none", "source": "footage"}
        if camp.get("show"):                     # an edited show: faces everywhere, never a webcam box
            return {"kind": "none", "source": "campaign"}
        if camp.get("full_camera"):
            return {"kind": "camera", "source": "campaign"}
        setting = "auto"
        for ch in camp.get("channels") or []:
            if f"{ch['platform']}:{ch['login']}" == channel:
                setting = ch.get("facecam") or "auto"
        if isinstance(setting, list) and len(setting) == 4:
            return {"kind": "webcam", "cam": setting, "source": "manual"}
        if setting == "none":
            return {"kind": "none", "source": "manual"}
        self.status = "finding the webcam"
        found = {**facecam_mod.detect(src).to_dict(), "source": "auto"}
        if found.get("kind") == "webcam" and not found.get("overlay"):
            borrowed = self._overlay_from_same_stream(src, channel, found)
            if borrowed:
                found.update(cam=borrowed, overlay=True, notes=["overlay borrowed from another clip of this stream"])
        return found

    def _overlay_from_same_stream(self, src: Path, channel: str, found: dict) -> list | None:
        """A streamer's overlay stays put within a stream (until they move it): reuse the border
        another clip of the same stream found, if the face seen here sits inside it. The nearest
        clip in time wins (overlays get moved mid-stream)."""
        vod, _, sec = src.stem.rpartition("_")         # twitch_<vodid>_<seconds>
        cx, cy = found["face"][0] + found["face"][2] / 2, found["face"][1] + found["face"][3] / 2
        best, best_dt = None, None
        for c in self.store.clips():
            fc = c.get("facecam") or {}
            name = Path(c["src_path"]).stem
            if c["channel"] != channel or not fc.get("overlay") or not name.startswith(vod + "_"):
                continue
            x, y, w, h = fc["cam"]
            if not (x <= cx <= x + w and y <= cy <= y + h):
                continue
            try:
                dt = abs(float(name.rpartition("_")[2]) - float(sec))
            except ValueError:
                dt = 1e9
            if best_dt is None or dt < best_dt:
                best, best_dt = fc["cam"], dt
        return best

    # ---- review actions ---------------------------------------------------------
    def approve(self, cid: int) -> dict:
        clip = self.store.clip(cid)
        camp = self.store.campaign(clip["campaign"]) or {"name": clip["campaign"]}
        ready = self.store.output_dir() / safe(camp["name"]) / "ready"
        ready.mkdir(parents=True, exist_ok=True)
        src = Path(clip["out_path"])
        dest = ready / src.name
        move_file(src, dest)
        from studio.postcopy import caption_file
        dest.with_suffix(".caption.txt").write_text(caption_file(clip["plan"], self.store.campaign(clip["campaign"])),
                                                    encoding="utf-8")
        self.store.update_clip(cid, status="approved", out_path=str(dest))
        return self.store.clip(cid)

    def posted(self, cid: int) -> dict:
        clip = self.store.clip(cid)
        src = Path(clip["out_path"])
        posted = src.parent.parent / "posted"
        posted.mkdir(parents=True, exist_ok=True)
        for f in (src, src.with_suffix(".caption.txt")):
            if f.exists():
                move_file(f, posted / f.name)
        self.store.update_clip(cid, status="posted", out_path=str(posted / src.name))
        return self.store.clip(cid)

    def unpost(self, cid: int) -> dict:
        """Undo "Mark posted": back to ready/ with its caption file."""
        clip = self.store.clip(cid)
        src = Path(clip["out_path"])
        ready = src.parent.parent / "ready"
        ready.mkdir(parents=True, exist_ok=True)
        for f in (src, src.with_suffix(".caption.txt")):
            if f.exists():
                move_file(f, ready / f.name)
        self.store.update_clip(cid, status="approved", out_path=str(ready / src.name))
        return self.store.clip(cid)
