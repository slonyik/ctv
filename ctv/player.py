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
SEEK_POLL = 0.1           # while waiting to seek to the resume / start point
SEEK_TIMEOUT = 15.0
WAKE_TIMEOUT = 60      # seconds to keep retrying playback while a TV turns on
WAKE_RETRY = 3
IDLE_STOP_SECONDS = 600
NEVER_STARTED_SECONDS = 20   # the TV took the video but sits in STOPPED this long without playing it: it failed


KEEP = object()   # play_video/enqueue: keep the session's current viewer


class NotStarted(TargetError):
    """The TV took the video's address but could not start it (e.g. an LG stuck loading a growing stream)."""


def bounds(video: dict) -> tuple[float, float]:
    """The part of a video that plays: (start, end) in seconds; end is 0 when the length is unknown."""
    return video.get("play_start") or 0.0, video.get("play_end") or video.get("duration") or 0.0


@dataclass
class Session:
    tv_id: int
    queue: list[int] = field(default_factory=list)
    current: int | None = None
    current_kind: str = ""          # stream (still downloading, not seekable) | file (seekable)
    current_url: str = ""           # what we told the TV to play; status for other URIs is ignored
    play_id: int | None = None
    user_id: int | None = None      # who started playback (watched state is per user); None = guest
    end_timer: asyncio.Task | None = None   # stops the TV at the video's end point
    end_play_id: int | None = None          # the play the end timer was set for (once per play)
    muted_by_us: bool = False               # muted so the beginning isn't heard before the jump
    seek_gen: int = 0                       # which play the running jump belongs to
    seen_playing: bool = False      # ignore STOPPED until the new item actually started
    accepted_at: float = 0.0        # when the TV took the current video (loop time)
    manual_stop: bool = False
    waiting: int | None = None      # couldn't start while downloading: plays when the download is complete
    screen_off: bool = False        # keep the TV's screen off (sound only) while it plays, queue included
    play_gen: int = 0               # bumped by every play request: a request still waiting for its download is dropped
    stop_gen: int = 0               # bumped by Stop / power off: ... and so is one waiting when Stop is pressed
    requested: int | None = None    # the video of the latest play request
    status: dict = field(default_factory=dict)
    monitor: asyncio.Task | None = None
    idle_since: float | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def to_dict(self) -> dict:
        return {"tv_id": self.tv_id, "queue": list(self.queue), "current": self.current,
                "current_kind": self.current_kind, "waiting": self.waiting,
                "screen_off": self.screen_off, **self.status}


class PlayerManager:
    def __init__(self, cfg: Config, db: DB, bus: EventBus, jobs: JobManager):
        self.cfg, self.db, self.bus, self.jobs = cfg, db, bus, jobs
        self._targets: dict[int, Target] = {}
        self.sessions: dict[int, Session] = {}
        jobs.on_ready = self._on_job_ready
        jobs.in_use = self._in_use
        jobs.busy = self._busy
        jobs.on_removed = self.forget_video
        self.after_end = None        # set by the timers: (tv_id, continues) -> True = stop here, don't advance
        self.stopped_by_hand = None  # set by the timers: (tv_id) on Stop / power off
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
                         user_id: int | None | object = KEEP, screen_off: bool | None = None,
                         at: float | None = None) -> None:
        """user_id: who is watching from now on; KEEP = whoever started the session (queue auto-advance).
        screen_off: True = play with the screen off (sound only); None = as before.
        at: start exactly here (a seek asked for), within the part that plays; None = start point or resume."""
        s = self.session(tv_id)
        if user_id is not KEEP:
            s.user_id = user_id
        if screen_off and "screen" in self.target(tv_id).capabilities:
            s.screen_off = True
        s.play_gen += 1
        s.requested = vid
        gen, stops = s.play_gen, s.stop_gen
        try:
            # wait for a download's buffer without holding the session: Stop and other videos aren't blocked by it
            await self._wait_playable(tv_id, vid)
            if s.play_gen != gen or s.stop_gen != stops:
                log.info("TV %s: video %s is ready, but it was stopped or something else was played meanwhile", tv_id, vid)
                if s.requested != vid or s.play_gen == gen:   # not asked for again meanwhile: let its stream go
                    self._left(vid)
                return
            async with s.lock:
                await self._start(tv_id, vid, resume, at)
        except (TargetError, ValueError) as e:
            log.warning("Play video %s on TV %s failed: %s", vid, tv_id, e)
            self.bus.publish("toast", {"level": "error", "message": str(e)}, only_for=self.audience([vid]))
            if raise_errors:
                raise

    async def _wait_playable(self, tv_id: int, vid: int) -> None:
        """Until the video can be sent to the TV: a running download has buffered enough (stream_mode 'wait':
        finished). A placeholder played without saving starts streaming again."""
        tv = self.tv(tv_id)
        video = self.db.video(vid)
        if not video:
            raise ValueError(f"Video {vid} not found")
        job = self.jobs.jobs.get(vid)
        if video["status"] == "linked" and not self._live_stream(job):
            job = self.jobs.start_on(vid, "stream", tv_id, notify_ready=False)
        if video["status"] != "done" and job and not job.failed:
            await (job.done if tv["stream_mode"] == "wait" else job.ready).wait()

    async def _start(self, tv_id: int, vid: int, resume: bool | None, at: float | None = None) -> None:
        tv = self.tv(tv_id)
        video = self.db.video(vid)
        if not video:
            raise ValueError(f"Video {vid} not found")
        job = self.jobs.jobs.get(vid)
        if video["status"] == "linked" and not self._live_stream(job):
            # played without saving earlier: stream it again (on the same row)
            job = self.jobs.start_on(vid, "stream", tv_id, notify_ready=False)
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
            if self.db.one("SELECT 1 FROM captions WHERE video_id=?", [vid]):
                req.caption_url = f"{base}/captions{key}/{vid}.srt"
            kind = "file"
        elif job and job.cache_path and not job.failed:
            # complete (played without saving): /stream serves the cache file with seeking
            complete = job.finished.is_set() and job.cache_path.exists()
            req = PlayRequest(url=f"{base}/stream{key}/{vid}.{job.container}", title=video["title"],
                              mime=MIME[job.container], seekable=complete, duration=video["duration"])
            kind = "file" if complete else "stream"
        else:
            raise ValueError(f"'{video['title']}' is not playable (status: {video['status']})")

        target = self.target(tv_id)
        s = self.session(tv_id)
        # where to begin: the start point, or (asked to continue, or by the setting for videos without a start point)
        # the resume position if it lies in the part that plays
        start, end = bounds(video)
        if resume is None:
            resume = bool(self.db.settings()["resume_playback"]) and not start
        pos = watch.position(self.db, s.user_id, vid) if s.user_id is not None else video["resume_position"] or 0
        begin = 0.0
        if kind == "file" and at is not None:   # a seek asked for: there, even near the start or the end
            begin = max(start, min(at, end)) if end else max(start, at)
        elif kind == "file":   # a stream that is still downloading can't seek: it starts at 0
            begin = pos if resume and pos > max(30, start + 1) and (not end or pos < end - 30) else start
        req.start_at = begin
        s.seek_gen += 1
        if begin and "mute" in target.capabilities and not s.muted_by_us:
            if await target.get_muted() is False:
                await target.set_muted(True)
                s.muted_by_us = True
        elif not begin and s.muted_by_us:   # an earlier jump was cut short by this play
            await self._unmute(s)
        self._close_play(s)
        if s.end_timer:
            s.end_timer.cancel()
        previous = s.current
        s.manual_stop, s.seen_playing, s.waiting = False, False, None
        # Known while the TV loads it (an LG can take 30 s to answer Play): Stop works, and the queue waits.
        s.current, s.current_kind, s.current_url = vid, kind, req.url
        if previous is not None and previous != vid:
            self._left(previous)
        self._ensure_monitor(s)
        self._publish(s)
        log.info("TV %s (%s): playing video %s \"%s\" (%s) %s", tv_id, tv["name"], vid, video["title"], kind, req.url)
        try:
            await self._play_waking(tv, target, req, s)
        except NotStarted as e:
            stopped = s.manual_stop
            try:
                await target.stop()          # the TV is stuck loading it: free it for the next video
            except TargetError:
                pass
            if s.muted_by_us:
                await self._unmute(s)
            s.current, s.current_url = None, ""
            if stopped:   # Stop pressed while the TV was loading it
                log.info("TV %s: stopped while loading video %s", tv_id, vid)
                self._left(vid)
            elif kind == "stream" and job and not job.failed:
                # The TV can't start it while it is still downloading (a growing stream): play the complete file
                log.info("TV %s could not start video %s while it downloads (%s): playing it when the download is "
                         "complete", tv_id, vid, e)
                s.waiting = vid
                self.bus.publish("toast", {"level": "info", "message":
                                 f"{tv['name']} can't start '{video['title']}' while it downloads: "
                                 "it starts when the download is complete"}, only_for=self.audience([vid]))
                asyncio.create_task(self._play_when_downloaded(tv_id, vid, job))
            else:
                self._publish(s)
                raise TargetError(f"{tv['name']} could not start '{video['title']}': {e}") from None
            self._publish(s)
            return
        except BaseException:
            s.current, s.current_url = None, ""
            if s.muted_by_us:
                await self._unmute(s)
            self._publish(s)
            raise
        s.current, s.current_kind, s.current_url, s.idle_since = vid, kind, req.url, None
        s.accepted_at = asyncio.get_running_loop().time()
        s.play_id = self.db.insert("plays", {"video_id": vid, "tv_id": tv_id, "started_at": now(), "user_id": s.user_id})
        self.db.run("UPDATE videos SET completed_at=NULL, play_count=play_count+1, last_played_at=? WHERE id=?", [now(), vid])
        if s.user_id is not None:
            watch.started(self.db, s.user_id, vid)
        self.bus.publish("video_updated", {"video_id": vid})
        settings = self.db.settings()
        if settings["notify_on_tv"]:
            asyncio.create_task(target.notify(f"▶ {video['title']}"))
        if begin:
            asyncio.create_task(self._seek_when_playing(tv_id, vid, begin, s.seek_gen))
        if s.screen_off:
            asyncio.create_task(self._dark_when_playing(tv_id, vid, s.seek_gen))
        self._ensure_monitor(s)
        self._publish(s)

    async def _play_when_downloaded(self, tv_id: int, vid: int, job: Job) -> None:
        s = self.session(tv_id)
        stops = s.stop_gen
        await job.done.wait()
        if s.waiting != vid or s.stop_gen != stops:   # stopped / turned off, or something else was played meanwhile
            return
        s.waiting = None
        if job.failed:
            self._publish(s)
            return
        await self.play_video(tv_id, vid, raise_errors=False)

    async def _holds(self, target: Target, url: str) -> bool:
        """Is the TV on and loaded with `url`? (Then a failed Play means it could not start it, not that it is off.)"""
        try:
            return (await target.status()).get("uri") == url
        except TargetError:
            return False

    async def _play_waking(self, tv: dict, target: Target, req: PlayRequest, s: Session | None = None) -> None:
        """Play; with auto_wake, turn the TV on first if it says it is off, or after a failed attempt,
        then keep retrying while it boots (its DLNA renderer appears some seconds after the screen)."""
        can_wake = self.db.settings()["auto_wake"] and "wake" in target.capabilities
        if can_wake and await target.is_on() is False:
            await self._wake(tv, target)
        else:
            try:
                return await target.play(req)
            except TargetError as e:
                if (s is not None and s.manual_stop) or await self._holds(target, req.url):
                    raise NotStarted(str(e)) from None   # stopped meanwhile, or the TV is on but can't start it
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

    async def _seek_when_playing(self, tv_id: int, vid: int, pos: float, gen: int) -> None:
        """Get playback to `pos` as early as the TV allows. Many TVs (LG) refuse a seek before Play, but may take
        one while still loading, before the first frame shows: so try every SEEK_POLL seconds from the moment
        Play returns, then make sure it held. Unmutes afterwards if we muted for the jump."""
        s, target = self.session(tv_id), self.target(tv_id)
        t0 = time.monotonic()
        accepted_at, tries = None, 0
        try:
            while time.monotonic() - t0 < SEEK_TIMEOUT:
                await asyncio.sleep(SEEK_POLL)
                if s.current != vid or s.manual_stop or s.seek_gen != gen:
                    return
                try:
                    st = await target.status()
                except TargetError:
                    continue
                state, at = st.get("state"), st.get("position")
                if state == PLAYING and at is not None and at >= pos - 3:
                    if accepted_at is None:
                        log.info("TV %s: playback started at %.0f s by itself", tv_id, at)
                    if s.muted_by_us:
                        await asyncio.sleep(0.3)   # let the TV play out what it had buffered from before the jump
                    return
                if accepted_at is not None and time.monotonic() - accepted_at < 1.0:
                    continue                       # give the seek a moment to show in the position
                if state in (PLAYING, PAUSED, TRANSITIONING) and tries < 4:
                    if await target.try_seek(pos):
                        tries += 1
                        accepted_at = time.monotonic()
                        log.info("TV %s: seek to %.0f s accepted %.1f s after Play (state %s, position %s)",
                                 tv_id, pos, accepted_at - t0, state, at)
            log.info("TV %s: could not seek to %.0f s within %.0f s", tv_id, pos, SEEK_TIMEOUT)
        finally:
            if s.muted_by_us and s.seek_gen == gen:
                await self._unmute(s)

    async def _dark_when_playing(self, tv_id: int, vid: int, gen: int) -> None:
        """Screen off once the TV plays the new item (it may light the screen when a video starts)."""
        s, target = self.session(tv_id), self.target(tv_id)
        t0 = time.monotonic()
        while time.monotonic() - t0 < SEEK_TIMEOUT:
            await asyncio.sleep(0.5)
            if s.current != vid or s.manual_stop or s.seek_gen != gen or not s.screen_off:
                return
            try:
                if (await target.status()).get("state") == PLAYING:
                    break
            except TargetError:
                continue
        await asyncio.sleep(1)   # LG: right at the start the player may still turn the screen on
        if s.current == vid and s.seek_gen == gen and s.screen_off:
            await self._set_screen(s, False)

    async def _set_screen(self, s: Session, on: bool) -> None:
        try:
            await self.target(s.tv_id).set_screen(on)
        except TargetError as e:
            log.info("TV %s: screen %s failed: %s", s.tv_id, "on" if on else "off", e)

    async def _screen_back(self, s: Session) -> None:
        """Playback is over: light the screen again."""
        if s.screen_off:
            s.screen_off = False
            await self._set_screen(s, True)

    async def _unmute(self, s: Session) -> None:
        s.muted_by_us = False
        await self.target(s.tv_id).set_muted(False)

    async def enqueue(self, tv_id: int, ids: list[int], play_now: bool = False, replace: bool = False,
                      user_id: int | None | object = KEEP, screen_off: bool | None = None, first: bool = False) -> None:
        s = self.session(tv_id)
        if screen_off and "screen" in self.target(tv_id).capabilities:
            s.screen_off = True
        # Old or missing status while a new play starts must never interrupt it.
        idle = (s.current is None or s.manual_stop) and s.waiting is None
        if user_id is not KEEP and (replace or play_now or idle):
            s.user_id = user_id   # adding to someone else's running queue does not take it over
        if replace:
            s.queue.clear()
        if first:
            s.queue[:] = list(dict.fromkeys([*ids, *s.queue]))
        else:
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
            s.stop_gen += 1
            if self.stopped_by_hand:
                self.stopped_by_hand(tv_id)
            s.manual_stop = True
            self._drop_waiting(s)
            await t.stop()
            await self._screen_back(s)
        elif action == "next":
            await self.play_next(tv_id)
        elif action == "seek" and value is not None:
            if s.current_kind == "stream" and s.current:
                video = self.db.video(s.current)
                job = self.jobs.jobs.get(s.current)
                if video and (video["status"] == "done" or (self._live_stream(job) and job.finished.is_set())):
                    # download finished meanwhile: switch to the seekable file at the requested spot
                    self._save_position(s, value)
                    await self.play_video(tv_id, s.current, at=value)
                    return s.to_dict()
                raise TargetError("Seeking is available once the download finishes")
            await t.seek(value)
        elif action == "volume" and value is not None:
            await t.set_volume(int(value))
        elif action in ("screen_off", "screen_on"):
            if "screen" not in t.capabilities:
                raise ValueError("This TV can't turn its screen off")
            await t.set_screen(action == "screen_on")
            s.screen_off = action == "screen_off"
        elif action == "clear_queue":
            s.queue.clear()
        elif action == "wake":
            await t.wake()
        elif action == "power_off":
            s.stop_gen += 1
            if self.stopped_by_hand:
                self.stopped_by_hand(tv_id)
            self._drop_waiting(s)   # before any TV command: the download may complete meanwhile
            if s.current is not None:   # stop first so the resume position is kept and the queue does not advance
                s.manual_stop = True
                try:
                    await t.stop()
                except TargetError:
                    pass
                self._left(s.current, but=s)
            s.screen_off = False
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
                    if s.current is not None and not s.seen_playing and s.play_id and not s.manual_stop:
                        self._never_started(s)
                    self._publish(s)
                    return
                continue
            state = st.get("state")
            try:
                st["online"] = True
                s.status = st
                mine = bool(s.current_url) and st.get("uri") in (s.current_url, None, "")
                if state in (PLAYING, PAUSED) and mine:
                    s.seen_playing, s.idle_since = True, None
                    self._save_position(s, st.get("position"))
                    if state == PLAYING:
                        self._watch_end_point(s, st.get("position"))
                ended = (s.current is not None and s.seen_playing and state == STOPPED
                         and prev in (PLAYING, PAUSED, TRANSITIONING) and not s.manual_stop)
                if (state == STOPPED and s.current is not None and not s.seen_playing and s.play_id
                        and not s.manual_stop and loop.time() - s.accepted_at > NEVER_STARTED_SECONDS):
                    self._never_started(s)
                if state == STOPPED and s.manual_stop and s.play_id:
                    self._close_play(s)          # stopped from our UI: keep resume position, close history row
                    self._left(s.current, but=s)
                if ended:
                    ended_vid = s.current
                    reached_end = self._finish_current(s)
                    log.info("TV %s: video %s ended (%s)", s.tv_id, ended_vid, "watched to the end" if reached_end else "stopped")
                    continues = bool(s.queue) and reached_end   # stop pressed on the TV remote mid-video: don't advance
                    if self.after_end and self.after_end(s.tv_id, continues):
                        continues = False                       # a "stop when this video ends" timer
                    if continues:
                        asyncio.create_task(self.play_next(s.tv_id))
                    elif s.screen_off:
                        asyncio.create_task(self._screen_back(s))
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
            except Exception:   # a bug (or a row deleted under us) must not end the monitoring of this TV
                log.exception("TV %s: status handling failed", s.tv_id)
                prev = state

    def _never_started(self, s: Session) -> None:
        """The TV took the video but never played it (a format it can't play, a broken file): it no longer counts
        as current, so the next Play or Queue starts at once and the video isn't held as in use."""
        vid = s.current
        log.warning("TV %s took video %s but never started it: no longer current", s.tv_id, vid)
        self._close_play(s)
        s.current, s.current_url = None, ""
        self._left(vid)
        v = self.db.video(vid) if vid is not None else None
        if v is not None:
            self.bus.publish("toast", {"level": "error", "message": f"The TV did not start '{v['title']}'"},
                             only_for=self.audience([vid]))
        self._publish(s)

    def _watch_end_point(self, s: Session, pos: float | None) -> None:
        """Close to the video's end point: stop the TV right on time (the poll alone is every POLL_SECONDS)."""
        if pos is None or s.current is None or s.end_play_id == s.play_id:
            return
        v = self.db.video(s.current)
        end = (v or {}).get("play_end")
        if end and pos >= end - POLL_SECONDS - 0.5:
            s.end_play_id = s.play_id
            s.end_timer = asyncio.create_task(self._stop_at_end(s, s.current, max(0.0, end - pos)))

    async def _stop_at_end(self, s: Session, vid: int, delay: float) -> None:
        await asyncio.sleep(delay)
        if s.current != vid or s.manual_stop:
            return
        v = self.db.video(vid)
        end = (v or {}).get("play_end")
        if not end:
            return
        log.info("TV %s: video %s reached its end point %.0f s", s.tv_id, vid, end)
        self._save_position(s, end)       # counts as watched to the end; the monitor then sees STOPPED → ended
        try:
            await self.target(s.tv_id).stop()
        except TargetError as e:
            log.info("stop at end point failed: %s", e)

    def _save_position(self, s: Session, pos: float | None) -> None:
        if s.current and pos is not None and pos > 0 and self.db.video(s.current) is not None:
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
        if v is None:   # deleted while it played: nothing to save; the queue goes on
            s.play_id = None
            vid, s.current = s.current, None
            s.seen_playing = False
            self._left(vid)
            return True
        end = bounds(v)[1]
        pos = watch.position(self.db, s.user_id, s.current) if s.user_id is not None else v.get("resume_position") or 0
        reached_end = not end or pos >= end - 30
        if reached_end and end and pos >= max(end * 0.9, end - 30):
            self.db.update("videos", s.current, {"completed_at": now()})
        if reached_end:
            self.db.update("videos", s.current, {"resume_position": 0})
            if s.user_id is not None:
                watch.save_position(self.db, s.user_id, s.current, 0)
        self._close_play(s)
        vid, s.current = s.current, None
        s.seen_playing = False
        self._left(vid)
        return reached_end

    def _live_stream(self, job: Job | None) -> bool:
        """A stream job (played without saving) whose cache file the TV can still play."""
        return bool(job and job.action == "stream" and not job.released and not job.failed and job.cache_path
                    and (job.state in ("queued", "resolving", "downloading") or job.cache_path.exists()))

    def audience(self, ids: list[int]) -> int | None:
        """only_for for a message naming these videos: a private one's owner (and admins), else everyone."""
        if not ids:
            return None
        rows = self.db.all(f"SELECT owner_id FROM videos WHERE private=1 AND id IN ({','.join('?' * len(ids))})", ids)
        if not rows:
            return None
        owners = {r["owner_id"] for r in rows}
        return owners.pop() if len(owners) == 1 and None not in owners else -1   # -1: admins only

    def _in_use(self, vid: int) -> bool:
        return any(s.current == vid and s.status.get("state") in (PLAYING, PAUSED, TRANSITIONING)
                   for s in self.sessions.values())

    def _drop_waiting(self, s: Session) -> None:
        """Stop / power off: a video waiting for its download is not started when the download completes."""
        if s.waiting is not None:
            self._left(s.waiting, but=s)
            s.waiting = None

    def _busy(self, vid: int) -> bool:
        """Playing, queued or waited for on some TV: the library size limit doesn't remove it."""
        return self._in_use(vid) or any(
            s.waiting == vid or vid in s.queue or (s.current == vid and not s.manual_stop and not s.seen_playing)
            for s in self.sessions.values())

    def forget_video(self, vid: int) -> None:
        """The video was deleted: no TV queue or waiting play keeps its id. A TV playing it plays on (it may have
        the file buffered), but nothing more is saved for it and its end moves on to the next queued video."""
        for s in self.sessions.values():
            changed = False
            if vid in s.queue:
                s.queue[:] = [i for i in s.queue if i != vid]
                changed = True
            if s.waiting == vid:
                s.waiting = None
                changed = True
            if s.current == vid:
                s.play_id = None   # its plays row went with the video
                changed = True
            if changed:
                self._publish(s)

    def _left(self, vid: int | None, but: Session | None = None) -> None:
        """Playback left `vid` (ended, stopped, replaced): a video played without saving loses its temporary file,
        unless another TV still plays it."""
        if vid is None or any(o.current == vid for o in self.sessions.values() if o is not but):
            return
        self.jobs.release_stream(vid)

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
