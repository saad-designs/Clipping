"""Background worker for the PC dashboard.

Loop: pull new captures from the Oracle server -> for each queued clip: transcribe ->
find the webcam -> director plans the edit -> render the vertical video -> "review".
Also runs "Add video" jobs (VOD links / uploaded files) through VOD moment picking.
"""
from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from studio import director, gemini_director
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
        from studio import vod
        camp = self.store.campaign(job["campaign"])
        if not camp:
            return
        self.status = f"finding the best moments in {job.get('label') or job['source']}"
        try:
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
            if not words and has_audio:      # empty = nothing said, or whisper failed last time: try again
                self.status = f"#{cid}: transcribing"
                ws, lang = transcribe.transcribe_full(src, s.get("whisper_model") or "small", s.get("language")) \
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
                plan["focus"] = shots.track(src, plan) or plan.get("focus") or []
            self.status = f"#{cid}: rendering"
            out_dir = self.store.output_dir() / safe(camp["name"]) / "review"
            out = out_dir / f"{clip_stem(clip)}.mp4"


            def render(p):
                render_mod.render(src, p, out, camp, director.streamer_words(word_objs, p), p.get("facecam") or fc,
                                  {"size": 104, "words_per_line": 3, "uppercase": True}, s.get("encoder") or "auto")
            render(plan)
            if directed and s.get("gemini_api_key"):
                plan = self._check_and_fix(cid, clip, camp, ctx, src, out, plan, s, render)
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
            check = gemini_director.check_edit(out, plan, camp, s["gemini_api_key"])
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
        new["focus"] = shots.track(src, new) or new.get("focus") or []
        self.status = f"#{cid}: rendering the fixed edit"
        render(new)
        return {**new, "check": {**plan["check"], "fixed": True}}

    def _facecam(self, src: Path, camp: dict, channel: str) -> dict:
        """The campaign's per-channel setting wins: a drawn box, 'none', or automatic detection."""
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
