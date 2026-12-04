"""Per-TV playback sessions: play, queue/auto-advance, resume position, remote control."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from . import watch
from .config import Config
from .db import DB, now
from .events import EventBus
from .pipeline import Job, JobManager
from .targets import KINDS, PAUSED, PLAYING, STOPPED, TRANSITIONING, PlayRequest, Target, TargetError

log = logging.getLogger(__name__)

MIME = {"ts": "video/mp2t", "m2ts": "video/mp2t", "mkv": "video/x-matroska", "mp4": "video/mp4", "m4v": "video/mp4",
        "webm": "video/webm", "mov": "video/quicktime", "avi": "video/x-msvideo", "mpg": "video/mpeg",
        "mpeg": "video/mpeg", "wmv": "video/x-ms-wmv", "flv": "video/x-flv", "3gp": "video/3gpp"}
POLL_SECONDS = 2.0
WAKE_TIMEOUT = 60      # seconds to keep retrying playback while a TV turns on
WAKE_RETRY = 3
IDLE_STOP_SECONDS = 600


KEEP = object()   # play_video/enqueue: keep the session's current viewer


@dataclass
class Session:
    tv_id: int
    queue: list[int] = field(default_factory=list)
    current: int | None = None
    current_kind: str = ""          # stream | file
    current_url: str = ""           # what we told the TV to play; status for other URIs is ignored
    play_id: int | None = None
    user_id: int | None = None      # who started playback (watched state is per user); None = guest
    seen_playing: bool = False      # ignore STOPPED until the new item actually started
    manual_stop: bool = False
    status: dict = field(default_factory=dict)
    monitor: asyncio.Task | None = None
    idle_since: float | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def to_dict(self) -> dict:
        return {"tv_id": self.tv_id, "queue": list(self.queue), "current": self.current,
                "current_kind": self.current_kind, **self.status}


class PlayerManager:
    def __init__(self, cfg: Config, db: DB, bus: EventBus, jobs: JobManager):
        self.cfg, self.db, self.bus, self.jobs = cfg, db, bus, jobs
        self._targets: dict[int, Target] = {}
        self.sessions: dict[int, Session] = {}
        jobs.on_ready = self._on_job_ready
        db.run("UPDATE plays SET ended_at=COALESCE(ended_at, started_at) WHERE ended_at IS NULL")  # after restart

    # -- targets ------------------------------------------------------------
    def tv(self, tv_id: int | None) -> dict:
        row = (self.db.one("SELECT * FROM tvs WHERE id=?", [tv_id]) if tv_id else
               self.db.one("SELECT * FROM tvs ORDER BY is_default DESC, id LIMIT 1"))
        if not row:
            raise TargetError("No TV configured: open the TVs page to discover or add one")
        return row

    def target(self, tv_id: int) -> Target:
        t = self._targets.get(tv_id)
        if t is None:
            tv = self.tv(tv_id)
            cls = KINDS.get(tv["kind"], KINDS["dlna"])
            kwargs = {"on_location_change": self._location_changed}
            if tv["kind"] == "lg_webos":
                kwargs["on_paired"] = self._paired
            t = cls(tv, **kwargs)
            self._targets[tv_id] = t
        return t

    async def forget_target(self, tv_id: int) -> None:
        t = self._targets.pop(tv_id, None)
        if t:
            await t.close()

    def _location_changed(self, tv_id: int, found: dict) -> None:
        self.db.update("tvs", tv_id, {"dlna_location": found["dlna_location"], "udn": found.get("udn") or "",
                                      "last_seen": now(), **({"mac": found["mac"]} if found.get("mac") else {})})

    def _paired(self, tv_id: int, key: str) -> None:
        self.db.update("tvs", tv_id, {"webos_client_key": key})

    def session(self, tv_id: int) -> Session:
        return self.sessions.setdefault(tv_id, Session(tv_id))

    # -- playback -------------------------------------------------------------
    async def _on_job_ready(self, job: Job, existing: bool = False) -> None:
        """Called by the pipeline once enough is buffered (or for an already-downloaded duplicate)."""
        try:
            tv_id = self.tv(job.tv_id)["id"]
        except TargetError as e:
            self.bus.publish("toast", {"level": "error", "message": str(e)})
            return
        if job.action == "queue":
            await self.enqueue(tv_id, [job.video_id], user_id=job.owner_id)
        else:
            await self.play_video(tv_id, job.video_id, raise_errors=False, user_id=job.owner_id)

    async def play_video(self, tv_id: int, vid: int, resume: bool | None = None, raise_errors: bool = True,
                         user_id: int | None | object = KEEP) -> None:
        """user_id: who is watching from now on; KEEP = whoever started the session (queue auto-advance)."""
        s = self.session(tv_id)
        if user_id is not KEEP:
            s.user_id = user_id
        try:
            async with s.lock:
                await self._start(tv_id, vid, resume)
        except (TargetError, ValueError) as e:
            log.warning("Play video %s on TV %s failed: %s", vid, tv_id, e)
            self.bus.publish("toast", {"level": "error", "message": str(e)})
            if raise_errors:
                raise

    async def _start(self, tv_id: int, vid: int, resume: bool | None) -> None:
        tv = self.tv(tv_id)
        video = self.db.video(vid)
        if not video:
            raise ValueError(f"Video {vid} not found")
        job = self.jobs.jobs.get(vid)
        if video["status"] != "done" and job and not job.failed:
            if tv["stream_mode"] == "wait":
                await job.done.wait()
            else:
                await job.ready.wait()
            if job.failed:
                raise ValueError(f"'{video['title']}' failed: {job.error}")
            video = self.db.video(vid) or video
        base = self.cfg.base_url_for(tv["ip"])
        # The TV can't sign in: a private video's URL carries its secret key instead.
        key = f"/p/{video['media_key']}" if video.get("private") and video.get("media_key") else ""
        if video["status"] == "done" and video["path"]:
            ext = video["path"].rsplit(".", 1)[-1].lower()
            req = PlayRequest(url=f"{base}/media{key}/{vid}.{ext}", title=video["title"], mime=MIME.get(ext, "video/mp4"),
                              seekable=True, duration=video["duration"])
            kind = "file"
        elif job and job.cache_path and not job.failed:
            req = PlayRequest(url=f"{base}/stream{key}/{vid}.{job.container}", title=video["title"],
                              mime=MIME[job.container], seekable=False, duration=video["duration"])
            kind = "stream"
        else:
            raise ValueError(f"'{video['title']}' is not playable (status: {video['status']})")

        target = self.target(tv_id)
        s = self.session(tv_id)
        self._close_play(s)
        s.manual_stop, s.seen_playing = False, False
        s.current, s.current_url = None, ""   # don't attribute polls during the switch to any video
        log.info("TV %s (%s): playing video %s \"%s\" (%s) %s", tv_id, tv["name"], vid, video["title"], kind, req.url)
        await self._play_waking(tv, target, req)
        s.current, s.current_kind, s.current_url, s.idle_since = vid, kind, req.url, None
        s.play_id = self.db.insert("plays", {"video_id": vid, "tv_id": tv_id, "started_at": now(), "user_id": s.user_id})
        self.db.run("UPDATE videos SET play_count=play_count+1, last_played_at=? WHERE id=?", [now(), vid])
        if s.user_id is not None:
            watch.started(self.db, s.user_id, vid)
        self.bus.publish("video_updated", {"video_id": vid})
        settings = self.db.settings()
        if settings["notify_on_tv"]:
            asyncio.create_task(target.notify(f"▶ {video['title']}"))
        if resume is None:
            resume = bool(settings["resume_playback"])
        pos = watch.position(self.db, s.user_id, vid) if s.user_id is not None else video["resume_position"] or 0
        dur = video["duration"] or 0
        if resume and kind == "file" and pos > 30 and (not dur or pos < dur - 30):
            asyncio.create_task(self._seek_when_playing(tv_id, pos))
        self._ensure_monitor(s)
        self._publish(s)

    async def _play_waking(self, tv: dict, target: Target, req: PlayRequest) -> None:
        """Play; with auto_wake, turn the TV on first if it says it is off, or after a failed attempt,
        then keep retrying while it boots (its DLNA renderer appears some seconds after the screen)."""
        can_wake = self.db.settings()["auto_wake"] and "wake" in target.capabilities
        if can_wake and await target.is_on() is False:
            await self._wake(tv, target)
        else:
            try:
                return await target.play(req)
            except TargetError as e:
                if not can_wake:
                    raise
                log.info("TV %s did not accept playback (%s); turning it on", tv["name"], e)
                await self._wake(tv, target)
        deadline = time.monotonic() + WAKE_TIMEOUT
        while True:
            try:
                return await target.play(req)
            except TargetError as e:
                if time.monotonic() >= deadline:
                    raise TargetError(f"TV '{tv['name']}' did not come on within {WAKE_TIMEOUT} s: {e}") from None
                await asyncio.sleep(WAKE_RETRY)

    async def _wake(self, tv: dict, target: Target) -> None:
        self.bus.publish("toast", {"level": "info", "message": f"Turning on {tv['name']}…"})
        log.info("TV %s (%s): turning on before playback", tv["id"], tv["name"])
        await target.wake()
        await asyncio.sleep(WAKE_RETRY)

    async def _seek_when_playing(self, tv_id: int, pos: float) -> None:
        for _ in range(15):
            await asyncio.sleep(1)
            if self.session(tv_id).status.get("state") == PLAYING:
                try:
                    await self.target(tv_id).seek(pos)
                except TargetError as e:
                    log.info("resume seek failed: %s", e)
                return

    async def enqueue(self, tv_id: int, ids: list[int], play_now: bool = False, replace: bool = False,
                      user_id: int | None | object = KEEP) -> None:
        s = self.session(tv_id)
        idle = s.current is None or s.status.get("state") in (None, STOPPED)
        if user_id is not KEEP and (replace or play_now or idle):
            s.user_id = user_id   # adding to someone else's running queue does not take it over
        if replace:
            s.queue.clear()
        s.queue.extend(i for i in ids if i not in s.queue)
        if (play_now or idle) and s.queue:
            await self.play_next(tv_id)
        else:
            self._ensure_monitor(s)
            self._publish(s)

    async def play_next(self, tv_id: int) -> bool:
        s = self.session(tv_id)
        while s.queue:
            vid = s.queue.pop(0)
            try:
                await self.play_video(tv_id, vid, raise_errors=True)
                return True
            except (TargetError, ValueError) as e:
                log.info("skipping %s: %s", vid, e)
                if isinstance(e, TargetError):
                    s.queue.insert(0, vid)  # TV problem, not the video's: keep it queued
                    self._publish(s)
                    return False
        self._publish(s)
        return False

    async def control(self, tv_id: int, action: str, value: float | None = None) -> dict:
        t = self.target(tv_id)
        s = self.session(tv_id)
        if action == "pause":
            await t.pause()
        elif action == "resume":
            await t.resume()
        elif action == "stop":
            s.manual_stop = True
            await t.stop()
        elif action == "next":
            await self.play_next(tv_id)
        elif action == "seek" and value is not None:
            if s.current_kind == "stream" and s.current:
                video = self.db.video(s.current)
                if video and video["status"] == "done":
                    # download finished meanwhile: switch to the seekable library file at the requested spot
                    self._save_position(s, value)
                    await self.play_video(tv_id, s.current, resume=True)
                    return s.to_dict()
                raise TargetError("Seeking is available once the download finishes")
            await t.seek(value)
        elif action == "volume" and value is not None:
            await t.set_volume(int(value))
        elif action == "clear_queue":
            s.queue.clear()
        elif action == "wake":
            await t.wake()
        elif action == "power_off":
            if s.current is not None:   # stop first so the resume position is kept and the queue does not advance
                s.manual_stop = True
                try:
                    await t.stop()
                except TargetError:
                    pass
            await t.power_off()
        else:
            raise ValueError(f"Unknown action {action}")
        self._ensure_monitor(s)
        self._publish(s)
        return s.to_dict()

    async def refresh_status(self, tv_id: int) -> dict:
        s = self.session(tv_id)
        try:
            s.status = await self.target(tv_id).status()
            s.status["online"] = True
        except TargetError as e:
            s.status = {"state": "OFFLINE", "online": False, "error": str(e)}
        return s.to_dict()

    # -- monitor loop -------------------------------------------------------------
    def _ensure_monitor(self, s: Session) -> None:
        if s.monitor is None or s.monitor.done():
            s.monitor = asyncio.create_task(self._monitor(s))

    async def _monitor(self, s: Session) -> None:
        loop = asyncio.get_running_loop()
        prev = None
        fails = 0
        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                st = await self.target(s.tv_id).status()
                fails = 0
            except TargetError:
                fails += 1
                if fails >= 5:
                    log.warning("TV %s stopped answering status requests: considered offline", s.tv_id)
                    s.status = {"state": "OFFLINE", "online": False}
                    self._publish(s)
                    return
                continue
            st["online"] = True
            s.status = st
            state = st.get("state")
            mine = bool(s.current_url) and st.get("uri") in (s.current_url, None, "")
            if state in (PLAYING, PAUSED) and mine:
                s.seen_playing, s.idle_since = True, None
                self._save_position(s, st.get("position"))
            ended = (s.current is not None and s.seen_playing and state == STOPPED
                     and prev in (PLAYING, PAUSED, TRANSITIONING) and not s.manual_stop)
            if state == STOPPED and s.manual_stop and s.play_id:
                self._close_play(s)          # stopped from our UI: keep resume position, close history row
            if ended:
                ended_vid = s.current
                reached_end = self._finish_current(s)
                log.info("TV %s: video %s ended (%s)", s.tv_id, ended_vid, "watched to the end" if reached_end else "stopped")
                if s.queue and reached_end:  # stop pressed on the TV remote mid-video: don't advance
                    asyncio.create_task(self.play_next(s.tv_id))
            if state == STOPPED and not s.queue:
                s.idle_since = s.idle_since or loop.time()
                if loop.time() - s.idle_since > IDLE_STOP_SECONDS:
                    self._publish(s)
                    return
            if state in (PLAYING, PAUSED) and not mine and s.current is not None:
                # someone started something else on the TV (its own app / another sender)
                self._close_play(s)
                s.current, s.current_url, s.seen_playing = None, "", False
            if st != getattr(s, "_last_published", None):
                self._publish(s)
            prev = state

    def _save_position(self, s: Session, pos: float | None) -> None:
        if s.current and pos is not None and pos > 0:
            self.db.run("UPDATE videos SET resume_position=? WHERE id=?", [pos, s.current])
            if s.user_id is not None:
                watch.save_position(self.db, s.user_id, s.current, pos)
            if s.play_id:
                self.db.run("UPDATE plays SET position=? WHERE id=?", [pos, s.play_id])

    def _finish_current(self, s: Session) -> bool:
        """Close the current play; returns True if it was watched (nearly) to the end."""
        if s.current is None:
            return False
        v = self.db.video(s.current)
        dur = (v or {}).get("duration") or 0
        pos = watch.position(self.db, s.user_id, s.current) if s.user_id is not None else (v or {}).get("resume_position") or 0
        reached_end = bool(v) and (not dur or pos >= dur - 30)
        if reached_end:
            self.db.update("videos", s.current, {"resume_position": 0})
            if s.user_id is not None:
                watch.save_position(self.db, s.user_id, s.current, 0)
        self._close_play(s)
        s.current = None
        s.seen_playing = False
        return reached_end

    def _close_play(self, s: Session) -> None:
        if s.play_id:
            self.db.run("UPDATE plays SET ended_at=? WHERE id=? AND ended_at IS NULL", [now(), s.play_id])
            s.play_id = None

    def _publish(self, s: Session) -> None:
        s._last_published = dict(s.status)  # type: ignore[attr-defined]
        self.bus.publish("player", s.to_dict())

    async def close(self) -> None:
        for s in self.sessions.values():
            if s.monitor:
                s.monitor.cancel()
        for t in self._targets.values():
            await t.close()
