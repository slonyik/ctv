"""Download pipeline: resolve → download+merge into a growing cache file → (TV plays it) → finalize.

    yt-dlp (video) ─┐ FIFO
                    ├─► ffmpeg -c copy ─► cache/<id>.ts|.mkv  (grows at download speed, ~10-20x realtime)
    yt-dlp (audio) ─┘ FIFO                     │
                                               └─► GET /stream/<id> follows the file → TV
    finalize: remux to media/<folder>/<title> [<id>].mp4, ffprobe, screenshot, animated preview.

Play without saving (action "stream"): the same, but instead of finalizing, the row becomes a placeholder
(status 'linked', stream_only=1: metadata, thumbnail and link, no file). The cache file is kept while the TV plays
it (seekable once complete) and deleted when playback ends (release_stream). Playing the placeholder streams it
again on the same row; downloading it turns it into a normal library video.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

import secrets

from . import access, media, sitelogins, tagging
from .config import Config
from .db import DB, now
from .events import EventBus
from .sources import Quality, Resolved, SourceError, source_for
from .sources.ytdlp import _safe as _info_safe

log = logging.getLogger(__name__)

ACTIVE = ("queued", "resolving", "downloading", "finalizing")
INPUT_GRACE_SECONDS = 10   # after ffmpeg exits, how long an input process may take to finish before it is killed
STREAM_CHECK_SECONDS = 60   # how often a finished stream checks whether a TV still plays it
BLACK_HEIGHT = 360   # audio-only videos: size of the black picture
REMOVE_PREFIX = "__remove__"   # the kept original of a cut video, removed first when space runs low
CUT_SAVED = ("duration", "width", "height", "vcodec", "acodec", "fps", "bitrate", "filesize", "play_start", "play_end")


_ROW = object()   # start_on: the row's owner asked


@dataclass
class Job:
    video_id: int
    url: str
    action: str                      # play | download | queue | stream (play without saving)
    tv_id: int | None
    title: str = ""
    state: str = "queued"
    container: str = "ts"
    cache_path: Path | None = None
    duration: float | None = None
    out_time: float = 0.0            # seconds of media written so far
    bytes: int = 0
    speed: float = 0.0               # x realtime
    est_size: int | None = None
    error: str = ""
    readers: int = 0                 # HTTP clients currently reading the cache file
    ready: asyncio.Event = field(default_factory=asyncio.Event)     # buffer reached (or failed)
    finished: asyncio.Event = field(default_factory=asyncio.Event)  # cache file complete (or failed)
    done: asyncio.Event = field(default_factory=asyncio.Event)      # finalized into library (or failed)
    procs: list = field(default_factory=list)
    task: asyncio.Task | None = None
    cache_obsolete: bool = False     # finalized; delete cache once no reader is left
    owner_id: int | None = None
    private: bool = False
    notify_ready: bool = True        # call on_ready at the buffer threshold (False: the player waits itself)
    released: bool = False           # stream: playback left it; stop downloading, keep the placeholder
    audio_only: bool = False         # only the sound, with a black picture (less data and disk)
    auth: object | None = None       # the SiteLogin used (its temporary cookies file is deleted at the end)

    @property
    def failed(self) -> bool:
        return self.state in ("failed", "cancelled")

    def to_dict(self) -> dict:
        pct = None
        if self.duration:
            pct = min(100.0, round(self.out_time / self.duration * 100, 1))
        if self.state == "finalizing" or self.state == "done":
            pct = 100.0
        return {"video_id": self.video_id, "title": self.title or self.url, "action": self.action, "tv_id": self.tv_id,
                "state": self.state, "progress": pct, "bytes": self.bytes,
                "speed": round(self.speed, 1), "out_time": round(self.out_time, 1), "duration": self.duration,
                "error": self.error, "container": self.container, "private": self.private, "owner_id": self.owner_id}


class JobManager:
    def __init__(self, cfg: Config, db: DB, bus: EventBus):
        self.cfg, self.db, self.bus = cfg, db, bus
        self.jobs: dict[int, Job] = {}
        self._sem = asyncio.Semaphore(cfg.max_parallel_downloads)
        self.on_ready = None   # async callback(job) -> start playback; set by PlayerManager
        self.on_resolved = None  # async callback(job, Resolved) for playlists etc.
        self.in_use = lambda vid: False  # is a TV playing this video right now? set by PlayerManager
        self.busy = lambda vid: False    # playing, queued or awaited on a TV (retention leaves it alone); PlayerManager
        self.on_removed = lambda vid: None   # a video row was deleted: PlayerManager drops it from queues
        self.cutting: set[int] = set()   # videos being cut right now
        self._cut_tasks: set[asyncio.Task] = set()

    # -- public ---------------------------------------------------------------
    def submit(self, url: str, action: str = "play", tv_id: int | None = None, submitted_by: str = "",
               folder: str | None = None, owner_id: int | None = None, private: bool = False,
               audio_only: bool = False) -> dict:
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            raise SourceError("Link must start with http:// or https://")
        if private and owner_id is None:
            raise SourceError("Sign in to keep videos private")
        cond, cargs = self._reusable(owner_id, private, audio_only)
        existing = self.db.one(f"SELECT id, status FROM videos WHERE url=? AND {cond} AND status IN ('done','queued','resolving','downloading','finalizing') ORDER BY id DESC LIMIT 1", [url, *cargs])
        if existing:
            log.info("Link already in library as video %s: %s", existing["id"], url)
            if action != "stream" and self.db.one("SELECT stream_only FROM videos WHERE id=?", [existing["id"]])["stream_only"]:
                self.download_placeholder(existing["id"])   # being streamed right now: keep it after all
            return {"video_id": existing["id"], "existing": True}
        placeholder = self.db.one(f"SELECT id FROM videos WHERE url=? AND {cond} AND status='linked' ORDER BY id DESC LIMIT 1",
                                  [url, *cargs])
        if placeholder:
            if action == "stream":   # the player streams it again (start_on) when it plays it
                log.info("Link already in library as video %s (not saved): %s", placeholder["id"], url)
                return {"video_id": placeholder["id"], "existing": True}
            if private and (msg := access.check_room(self.db, owner_id)):
                raise SourceError(msg)
            log.info("Video %s: %s requested by %s (was played without saving): %s", placeholder["id"], action,
                     submitted_by or "?", url)
            self.start_on(placeholder["id"], action, tv_id)
            return {"video_id": placeholder["id"], "existing": False}
        if private and action != "stream" and (msg := access.check_room(self.db, owner_id)):
            raise SourceError(msg)   # played without saving uses no private space
        settings = self.db.settings()
        vid = self.db.insert("videos", {
            "url": url, "title": url, "status": "queued", "submitted_by": submitted_by, "created_at": now(),
            "folder": access.private_dir(owner_id) if private else folder if folder is not None else settings["default_folder"],
            "owner_id": owner_id, "private": int(private), "media_key": secrets.token_urlsafe(12) if private else "",
            "stream_only": int(action == "stream"), "audio_only": int(audio_only),
        })
        job = Job(video_id=vid, url=url, action=action, tv_id=tv_id, owner_id=owner_id, private=private,
                  audio_only=audio_only)
        self.jobs[vid] = job
        log.info("Video %s: %s requested by %s: %s", vid, action, submitted_by or "?", url)
        job.task = asyncio.create_task(self._run(job, submitted_by, folder))
        self._emit(job)
        return {"video_id": vid, "existing": False}

    def start_on(self, vid: int, action: str, tv_id: int | None = None, notify_ready: bool = True,
                 requester: int | None | object = _ROW) -> Job:
        """Run a job on an existing row (a placeholder that is streamed again or downloaded): same id, so playlists,
        watched state and resume positions stay. Any running job of the row is returned as it is.
        requester: who asked (they watch it, their sign-ins and messages); default: the row's owner."""
        job = self.jobs.get(vid)
        if job and job.state in ACTIVE:
            return job
        row = self.db.video(vid)
        if row is None:
            raise SourceError("No such video")
        prev = job.task if job and job.task and not job.task.done() else None
        if job:   # an earlier stream of this row, finished: let its cache go
            self._release_finished(job)
        self.db.update("videos", vid, {"status": "queued", "error": "", "stream_only": int(action == "stream")})
        job = Job(video_id=vid, url=row["url"], action=action, tv_id=tv_id,
                  owner_id=row["owner_id"] if requester is _ROW else requester,
                  private=bool(row["private"]), title=row["title"], notify_ready=notify_ready,
                  audio_only=bool(row.get("audio_only")))
        self.jobs[vid] = job
        job.task = asyncio.create_task(self._run_after(prev, job, row["submitted_by"], row["folder"]))
        self._emit(job)
        self.bus.publish("video_updated", {"video_id": vid})
        return job

    async def _run_after(self, prev: asyncio.Task | None, job: Job, submitted_by: str, folder: str | None) -> None:
        if prev:   # the row's previous job is still cleaning up (same cache file name): let it finish first
            await asyncio.wait([prev])
        await self._run(job, submitted_by, folder)

    def download_placeholder(self, vid: int) -> None:
        """Keep a video that was played without saving: finish the running stream into the library, or download it."""
        row = self.db.video(vid)
        if row is None or not row["stream_only"]:
            return
        job = self.jobs.get(vid)
        if job and job.action == "stream" and job.state in ACTIVE and not job.released:
            job.action = "download"          # _run finalizes it once the download is complete
            self.db.update("videos", vid, {"stream_only": 0})
            log.info("Video %s: will be kept in the library", vid)
            self._emit(job)
            self.bus.publish("video_updated", {"video_id": vid})
            return
        if job and job.action == "stream" and not job.released and job.finished.is_set() \
                and job.cache_path and job.cache_path.exists():
            # complete in the cache (maybe still playing): put that file in the library, no new download
            job.action = "download"
            task = asyncio.create_task(self._keep_cached(job, row))
            self._cut_tasks.add(task)
            task.add_done_callback(self._cut_tasks.discard)
            return
        log.info("Video %s: downloading (was played without saving)", vid)
        self.start_on(vid, "download")

    async def _keep_cached(self, job: Job, row: dict) -> None:
        log.info("Video %s: keeping it in the library (from the temporary file)", job.video_id)
        r = Resolved(source=row["source"], source_id=row["source_id"], url=row["url"], title=row["title"],
                     duration=row["duration"])
        try:
            await self._finalize(job, r)
        except Exception as e:
            log.exception("job %s failed", job.video_id)
            self._fail(job, f"{type(e).__name__}: {e}")
            job.cache_obsolete = True
            if job.readers <= 0:
                self._drop_cache(job)
        asyncio.get_running_loop().call_later(300, self._forget, job)

    def release_stream(self, vid: int) -> None:
        """Playback left a video that is played without saving: stop downloading it and delete its cache file."""
        job = self.jobs.get(vid)
        if not job or job.action != "stream" or job.released:
            return
        job.released = True
        if job.state in ACTIVE:
            log.info("Video %s: playback ended before the download finished: stopping it (not saved)", vid)
            self.cancel(vid)
        else:
            self._release_finished(job)

    def _release_finished(self, job: Job) -> None:
        job.released = True
        job.cache_obsolete = True
        if job.readers <= 0:
            self._drop_cache(job)
            log.info("Video %s: temporary file deleted (played without saving)", job.video_id)

    async def _watch_stream(self, job: Job) -> None:
        """Safety net: a finished stream nobody plays any more (the TV never started it, or something else took
        over the TV) is released after two checks a minute apart."""
        idle = 0
        while not job.released and job.action == "stream" and self.jobs.get(job.video_id) is job:
            await asyncio.sleep(STREAM_CHECK_SECONDS)
            idle = 0 if (self.in_use(job.video_id) or job.readers > 0) else idle + 1
            if idle >= 2:
                log.info("Video %s: not playing any more: releasing its temporary file", job.video_id)
                self.release_stream(job.video_id)
        if job.action == "stream":   # a kept one (_keep_cached) schedules its own
            asyncio.get_running_loop().call_later(300, self._forget, job)

    @staticmethod
    def _reusable(owner_id: int | None, private: bool, audio_only: bool = False) -> tuple[str, list]:
        """Which existing copies a new request may reuse instead of downloading again: a private request only
        the owner's own private copy; a shared one any shared copy or the requester's own. An audio-only copy
        and the full video are different copies."""
        kind = f"audio_only={int(bool(audio_only))} AND "
        if private:
            return kind + "private=1 AND owner_id=?", [owner_id]
        if owner_id is None:
            return kind + "private=0", []
        return kind + "(private=0 OR owner_id=?)", [owner_id]

    def cancel(self, vid: int) -> bool:
        job = self.jobs.get(vid)
        if not job or job.state not in ACTIVE:
            return False
        job.state = "cancelled"
        log.info("Video %s: download cancelled", vid)
        for p in job.procs:
            if p.returncode is None:
                p.kill()
        if job.task:
            job.task.cancel()
        return True

    def active(self) -> list[dict]:
        return [j.to_dict() for j in self.jobs.values() if j.state in ACTIVE]

    def release_reader(self, job: Job) -> None:
        job.readers -= 1
        if job.readers <= 0 and job.cache_obsolete:
            self._drop_cache(job)

    # -- pipeline -----------------------------------------------------------
    async def _run(self, job: Job, submitted_by: str, folder: str | None) -> None:
        try:
            r = await self._resolve(job)
            if r is None:
                return
            if r.playlist is not None:
                await self._expand_playlist(job, r, submitted_by, folder)
                return
            if job.action in ("play", "stream"):   # play-now jumps the download queue
                await self._download(job, r)
            else:
                async with self._sem:
                    await self._download(job, r)
            if job.action == "stream":
                await self._end_stream(job)
            else:
                await self._finalize(job, r)
        except asyncio.CancelledError:
            if job.action == "stream":   # playback ended early or cancelled: nothing to keep but the placeholder
                job.released = True
                await self._end_stream(job, partial=True)
            else:
                self._fail(job, "Cancelled", state="cancelled")
        except SourceError as e:
            if job.action == "stream" and job.released:   # killed by release_stream before the cancel landed
                await self._end_stream(job, partial=True)
            else:
                self._fail(job, str(e))
        except Exception as e:  # keep the server alive, surface the error in the UI
            log.exception("job %s failed", job.video_id)
            self._fail(job, f"{type(e).__name__}: {e}")
        finally:
            if job.auth:
                job.auth.cleanup()   # the temporary cookies file
            for ev in (job.ready, job.finished, job.done):
                ev.set()
            for p in job.procs:
                if p.returncode is None:
                    p.kill()
            if (job.failed or job.released) and job.cache_path:
                job.cache_obsolete = True
                if job.readers <= 0:
                    self._drop_cache(job)
            if job.action == "stream" and not job.released and job.state == "done":
                asyncio.create_task(self._watch_stream(job))   # _forget keeps it while the cache file is needed
            else:
                asyncio.get_running_loop().call_later(300, self._forget, job)

    async def _resolve(self, job: Job) -> Resolved | None:
        self._set_state(job, "resolving")
        settings = self.db.settings()
        max_h = int(settings["max_height"])
        if job.tv_id:
            tv = self.db.one("SELECT max_height FROM tvs WHERE id=?", [job.tv_id])
            if tv and tv["max_height"]:
                max_h = min(max_h, tv["max_height"])
        q = Quality(min_height=min(int(settings["min_height"]), max_h), max_height=max_h, audio_only=job.audio_only)
        src = source_for(job.url)
        job.auth = sitelogins.for_url(self.db, job.url, job.owner_id)
        if job.auth:
            log.info("Video %s: using sign-in '%s'", job.video_id, job.auth.name)
            r = await asyncio.to_thread(src.resolve, job.url, q, str(self.cfg.cache_dir), auth=job.auth)
        else:
            r = await asyncio.to_thread(src.resolve, job.url, q, str(self.cfg.cache_dir))
        if r.playlist is not None:
            return r
        # Same video already in the library or being downloaded right now (possibly via a different
        # URL form) → reuse it instead of downloading twice. No await between this check and the
        # source_id update below, so two simultaneous requests cannot both pass it.
        cond, cargs = self._reusable(job.owner_id, job.private, job.audio_only)
        dup = self.db.one(
            f"SELECT id, status, title, stream_only FROM videos WHERE source=? AND source_id=? AND id<>? AND {cond} "
            f"AND status IN ('done', 'linked', {', '.join('?' * len(ACTIVE))}) "
            "ORDER BY status='done' DESC, status='linked', id LIMIT 1",
            [r.source, r.source_id, job.video_id, *cargs, *ACTIVE])
        if dup:
            self.db.run("DELETE FROM videos WHERE id=?", [job.video_id])
            self._removed(job.video_id)
            self.jobs.pop(job.video_id, None)
            job.state = "done"
            if dup["status"] == "linked" and job.action != "stream":
                # played without saving earlier: download it on that row (keeps its watched state)
                log.info("Video %s is the same as video %s (not saved): downloading that one", job.video_id, dup["id"])
                self.start_on(dup["id"], job.action, job.tv_id, requester=job.owner_id)
                return None
            if job.action != "stream" and dup["stream_only"]:
                self.download_placeholder(dup["id"])   # being streamed right now: keep it after all
            if dup["status"] not in ("done", "linked"):
                log.info("Video %s is the same as video %s, which is still downloading: attaching", job.video_id, dup["id"])
                self.bus.publish("toast", {"level": "info", "message":
                                 f"Already downloading: {dup['title']}" +
                                 (" (will play when ready)" if job.action in ("play", "stream") else "")},
                                 only_for=job.owner_id)
            if job.action in ("play", "queue", "stream") and self.on_ready:
                # playback waits for the running download's buffer if it isn't finished yet
                # (a placeholder is streamed again by the player)
                handle = Job(video_id=dup["id"], url=job.url, action=job.action, tv_id=job.tv_id,
                             owner_id=job.owner_id)   # the requester watches it (their history and resume position)
                asyncio.create_task(self.on_ready(handle, existing=True))
            return None
        if job.audio_only:
            # the picture is made here: black H.264; sound other than AAC/MP3 becomes AAC, so it fits MPEG-TS
            r.vcodec, r.height = "avc1", BLACK_HEIGHT
        if job.private and job.action != "stream" and r.est_size and \
                (msg := access.check_room(self.db, job.owner_id, r.est_size)):
            raise SourceError(msg)
        self.db.update("videos", job.video_id, {
            "source": r.source, "source_id": r.source_id, "url": r.url, "title": r.title or job.url,
            "channel": r.channel, "channel_url": r.channel_url, "upload_date": r.upload_date,
            "description": r.description, "tags": json.dumps(r.tags), "categories": json.dumps(r.categories),
            "duration": r.duration,
            "height": r.height, "vcodec": r.vcodec, "acodec": r.acodec,
        })
        job.duration, job.container, job.est_size, job.title = r.duration, r.container, r.est_size, r.title
        if job.audio_only:
            job.container = "ts"   # black H.264 + AAC/MP3 (other sound is converted to AAC)
        self.bus.publish("video_updated", {"video_id": job.video_id})
        return r

    async def _expand_playlist(self, job: Job, r: Resolved, submitted_by: str, folder: str | None) -> None:
        self.db.run("DELETE FROM videos WHERE id=?", [job.video_id])
        self._removed(job.video_id)
        job.state = "done"
        first: int | None = None
        later: list[int] = []   # played without saving: placeholders queued on the TV after the first one
        for i, entry in enumerate(r.playlist or []):
            action = job.action if i == 0 else ("queue" if job.action in ("play", "queue") else job.action)
            try:
                if action == "stream" and i > 0:   # no download yet: streamed when its turn comes
                    later.append(self._placeholder_for(entry, job, submitted_by, folder))
                    continue
                res = self.submit(entry, action, job.tv_id, submitted_by, folder, job.owner_id, job.private,
                                  job.audio_only)
                if i == 0:
                    first = res["video_id"]
                    if res["existing"] and action == "stream" and self.on_ready:
                        await self.on_ready(Job(video_id=first, url=entry, action="stream", tv_id=job.tv_id,
                                                owner_id=job.owner_id), existing=True)
            except SourceError as e:   # e.g. private space full: skip the rest
                self._toast(job, f"Playlist stopped after {i} video(s): {e}", "error")
                break
        if later and self.on_ready:
            # queue them only once the first one plays, or the idle TV would start the queue first
            fj = self.jobs.get(first) if first is not None else None
            if fj and fj.state in ACTIVE:
                await fj.ready.wait()
                await asyncio.sleep(5)
            for vid in later:
                await self.on_ready(Job(video_id=vid, url="", action="queue", tv_id=job.tv_id, owner_id=job.owner_id),
                                    existing=True)

    def _placeholder_for(self, url: str, job: Job, submitted_by: str, folder: str | None) -> int:
        """A playlist entry played without saving: its existing row, or a new placeholder (title = the link until
        it is streamed)."""
        cond, cargs = self._reusable(job.owner_id, job.private, job.audio_only)
        row = self.db.one(f"SELECT id FROM videos WHERE url=? AND {cond} AND status IN ('done','linked',"
                          f"{', '.join('?' * len(ACTIVE))}) ORDER BY id DESC LIMIT 1", [url, *cargs, *ACTIVE])
        if row:
            return row["id"]
        vid = self.db.insert("videos", {
            "url": url, "title": url, "status": "linked", "stream_only": 1, "submitted_by": submitted_by,
            "created_at": now(), "owner_id": job.owner_id, "private": int(job.private),
            "folder": access.private_dir(job.owner_id) if job.private else folder if folder is not None
            else self.db.settings()["default_folder"],
            "media_key": secrets.token_urlsafe(12) if job.private else "", "audio_only": int(job.audio_only),
        })
        self.bus.publish("video_updated", {"video_id": vid})
        return vid

    async def _download(self, job: Job, r: Resolved) -> None:
        self._set_state(job, "downloading")
        log.info("Video %s: downloading \"%s\" [%s %s] %sp %s+%s → %s", job.video_id, r.title, r.source, r.source_id,
                 r.height or "?", r.vcodec or "?", r.acodec or "?", job.container)
        started = time.monotonic()
        job.cache_path = self.cfg.cache_dir / f"{job.video_id}.{job.container}"
        try:
            await self._mux(job, r, staged=False)
        except _PipeUnsupported as e:
            # e.g. a plain MP4 with its index at the end can't be demuxed from a pipe:
            # download the input(s) to disk first, then merge (playback starts later).
            log.info("Video %s: piping not possible (%s); downloading to disk first", job.video_id, e)
            await self._mux(job, r, staged=True)
        log.info("Video %s: downloaded %.0f MB in %.0f s", job.video_id, job.bytes / 1e6, time.monotonic() - started)

    async def _mux(self, job: Job, r: Resolved, staged: bool) -> None:
        cache = self.cfg.cache_dir
        assert job.cache_path
        job.cache_path.unlink(missing_ok=True)
        job.procs.clear()
        buffer_s = float(self.db.settings()["buffer_seconds"])
        temp: list[Path] = []
        sources: list[str] = []
        args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-y"]

        try:   # the temporary inputs (FIFOs, staged downloads) are deleted whatever happens
            if staged:
                sources = await self._stage_inputs(job, r, temp)
            for i, inp in enumerate(r.inputs):
                if staged and inp.cmd:
                    args += ["-i", sources[i]]
                elif inp.cmd:
                    fifo = cache / f"{job.video_id}.in{i}"
                    fifo.unlink(missing_ok=True)
                    os.mkfifo(fifo)
                    temp.append(fifo)
                    # The shell (not us) blocks opening the FIFO until ffmpeg opens it for reading.
                    p = await asyncio.create_subprocess_exec(
                        "sh", "-c", 'exec "$@" > "$0"', str(fifo), *inp.cmd,
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                    job.procs.append(p)
                    args += ["-i", str(fifo)]
                else:
                    if inp.headers:
                        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in inp.headers.items())]
                    args += ["-i", inp.url]
            if job.audio_only:
                args += black_video_args(len(r.inputs), r.acodec)
            else:
                for i in range(len(r.inputs)):
                    args += ["-map", f"{i}:v:0?", "-map", f"{i}:a:0?"]
                args += ["-c", "copy"]
            args += ["-f", "mpegts"] if job.container == "ts" else ["-f", "matroska"]
            args.append(str(job.cache_path))

            ff = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            job.procs.append(ff)
            stderr_task = asyncio.create_task(ff.stderr.read())
            last_emit = 0.0
            loop = asyncio.get_running_loop()
            assert ff.stdout
            async for raw in ff.stdout:
                key, _, val = raw.decode(errors="replace").strip().partition("=")
                if key == "out_time_us" and val.isdigit():
                    job.out_time = int(val) / 1e6
                elif key == "total_size" and val.isdigit():
                    job.bytes = int(val)
                elif key == "speed" and val.endswith("x"):
                    try:
                        job.speed = float(val[:-1])
                    except ValueError:
                        pass
                elif key == "progress":
                    wrote = job.out_time > 0
                    if not job.ready.is_set() and wrote and (job.out_time >= buffer_s or val == "end"):
                        job.ready.set()
                        if job.action in ("play", "queue", "stream") and job.notify_ready and self.on_ready:
                            asyncio.create_task(self.on_ready(job))
                    if loop.time() - last_emit > 1 or val == "end":
                        last_emit = loop.time()
                        self._emit(job)
            rc = await ff.wait()
            err = (await stderr_task).decode(errors="replace").strip()
            sub_errors = []
            for p in job.procs[:-1]:
                try:
                    prc = await asyncio.wait_for(p.wait(), INPUT_GRACE_SECONDS)
                except asyncio.TimeoutError:
                    # ffmpeg is gone (e.g. the other input failed): a writer still waiting to open its FIFO
                    # would wait forever
                    p.kill()
                    prc = await p.wait()
                perr = (await p.stderr.read()).decode(errors="replace").strip() if p.stderr else ""
                if prc != 0:
                    sub_errors.append(_last_line(perr) or f"exit {prc}")
        finally:
            for t in temp:
                t.unlink(missing_ok=True)
        size = job.cache_path.stat().st_size if job.cache_path.exists() else 0
        if rc != 0 or sub_errors or size == 0:
            piped = any(inp.cmd for inp in r.inputs)
            if not staged and piped and job.out_time == 0:
                raise _PipeUnsupported(_last_line(err) or f"ffmpeg exit {rc}")
            detail = "; ".join(sub_errors) or _last_line(err) or f"ffmpeg exit {rc}"
            raise SourceError(f"Download failed: {detail}")
        job.bytes = size
        job.finished.set()
        job.ready.set()

    async def _stage_inputs(self, job: Job, r: Resolved, temp: list[Path]) -> list[str]:
        """Run every command input into a file on disk (in parallel); returns paths by input index."""
        paths: list[str] = [""] * len(r.inputs)
        procs = []
        for i, inp in enumerate(r.inputs):
            if not inp.cmd:
                continue
            path = self.cfg.cache_dir / f"{job.video_id}.in{i}.part"
            temp.append(path)
            paths[i] = str(path)
            with open(path, "wb") as out:
                p = await asyncio.create_subprocess_exec(*inp.cmd, stdout=out, stderr=asyncio.subprocess.PIPE)
            job.procs.append(p)
            procs.append(p)
        waiter = asyncio.gather(*(p.wait() for p in procs))
        while not waiter.done():
            await asyncio.wait([waiter], timeout=1)
            job.bytes = sum(Path(x).stat().st_size for x in paths if x and Path(x).exists())
            self._emit(job)
        errors = []
        for p in procs:
            if p.returncode != 0:
                errors.append(_last_line((await p.stderr.read()).decode(errors="replace")) or f"exit {p.returncode}")
        if errors:
            raise SourceError("Download failed: " + "; ".join(errors))
        job.procs.clear()
        return paths

    async def _end_stream(self, job: Job, partial: bool = False) -> None:
        """Played without saving: the row becomes a placeholder (status 'linked'). The cache file stays for the TV
        (complete: seekable) until release_stream; a partial one (playback ended early) is deleted by _run."""
        row = self.db.video(job.video_id)
        if row is None or self.jobs.get(job.video_id) is not job:   # deleted while streaming, or replaced
            job.cache_obsolete = True
            job.state = "done"
            return
        fields: dict = {"status": "linked", "error": "", "path": "", "filesize": None}
        src = job.cache_path if job.cache_path and job.cache_path.exists() else None
        if src and not partial:
            info = await media.probe(src)
            fields.update({k: v for k, v in info.items() if v not in (None, "") and k != "filesize"})
        if src and not row["thumb"]:
            thumb = self.cfg.thumbs_dir / f"{_art_name(row)}.jpg"
            dur = (None if partial else fields.get("duration")) or job.out_time or row["duration"]
            if await media.screenshot(src, thumb, dur):
                fields["thumb"] = thumb.name
        self.db.update("videos", job.video_id, fields)
        self._drop_info_json(row["source"], row["source_id"])
        job.state = "done"
        job.done.set()
        log.info("Video %s: played without saving%s", job.video_id, " (stopped before the end)" if partial else "")
        self._emit(job)
        self.bus.publish("video_updated", {"video_id": job.video_id})

    async def _finalize(self, job: Job, r: Resolved) -> None:
        self._set_state(job, "finalizing")
        settings = self.db.settings()
        row = self.db.video(job.video_id)
        if row is None:  # deleted while downloading
            job.cache_obsolete = True
            return
        folder = access.private_dir(row["owner_id"]) if row["private"] else safe_folder(row["folder"])
        dest_dir = self.cfg.media_dir / folder
        dest_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{safe_filename(r.title or 'video')} [{safe_filename(r.source_id)}]"
        dest = unique_path(dest_dir / f"{stem}.mp4")
        assert job.cache_path
        base = _art_name(row)
        thumb = self.cfg.thumbs_dir / f"{base}.jpg"
        pfmt = settings["preview_format"] if settings["preview_format"] in ("gif", "webp") else "webp"
        prev = self.cfg.previews_dir / f"{base}.{pfmt}"
        new_art = [p for p in (thumb, prev) if not p.exists()]   # a placeholder being kept may have a thumbnail
        try:
            if not await media.remux(job.cache_path, dest):
                # Unusual codec combination: keep the original container.
                dest = unique_path(dest_dir / f"{stem}.{job.container}")
                await asyncio.to_thread(shutil.copyfile, job.cache_path, dest)
            info = await media.probe(dest)
            dur = info.get("duration") or r.duration
            if job.audio_only:   # the picture is black: the source's thumbnail, no animated preview
                ok_t = bool(r.thumbnail_url) and await media.fetch_image(r.thumbnail_url, thumb)
                ok_p = False
            else:
                ok_t = await media.screenshot(dest, thumb, dur)
                ok_p = await media.preview(dest, prev, dur, int(settings["preview_seconds"]), pfmt)
        except BaseException:   # cancelled or failed before the library knows the file: don't leave it behind
            for p in (dest, *new_art):
                p.unlink(missing_ok=True)
            raise
        # Moved to another folder, made private / shared or deleted while this ran: follow the row as it is now
        # (no await from here to the update, so nothing can change it in between).
        row = self.db.video(job.video_id)
        if row is None:
            for p in (dest, *new_art):
                p.unlink(missing_ok=True)
            job.cache_obsolete = True
            return
        now_folder = access.private_dir(row["owner_id"]) if row["private"] else safe_folder(row["folder"])
        if now_folder != folder:
            folder = now_folder
            (self.cfg.media_dir / folder).mkdir(parents=True, exist_ok=True)
            moved = unique_path(self.cfg.media_dir / folder / dest.name)
            shutil.move(dest, moved)
            dest = moved
        if (now_base := _art_name(row)) != base:   # made private / shared: artwork names carry the private key
            for old in (thumb, prev):
                new_p = old.with_name(now_base + old.suffix)
                if old.exists():
                    old.replace(new_p)
                new_art = [new_p if p == old else p for p in new_art]
            thumb, prev = thumb.with_name(now_base + thumb.suffix), prev.with_name(now_base + prev.suffix)
        self.db.update("videos", job.video_id, {
            **{k: v for k, v in info.items() if v not in (None, "")},
            "path": str(dest.relative_to(self.cfg.media_dir)), "folder": folder,
            "thumb": thumb.name if ok_t else "", "preview": prev.name if ok_p else "",
            "status": "done", "error": "", "stream_only": 0,
        })
        tagging.retag(self.db, job.video_id)
        job.cache_obsolete = True
        if job.readers <= 0:
            self._drop_cache(job)
        job.state = "done"
        job.done.set()
        log.info("Video %s: added to library as %s", job.video_id, dest.relative_to(self.cfg.media_dir))
        self._emit(job)
        self.bus.publish("video_updated", {"video_id": job.video_id})
        self._drop_info_json(r.source, r.source_id)
        await self.enforce_space(keep_id=job.video_id)

    async def enforce_retention(self, keep_id: int | None = None) -> list[int]:
        limit_gb = float(self.db.settings()["retention_gb"] or 0)
        if limit_gb <= 0:
            return []
        # Only downloaded videos count: removing scanned entries would not free any space.
        # Private videos have their own quota and are never removed automatically.
        rows = self.db.all("SELECT id, filesize FROM videos WHERE status='done' AND external=0 AND private=0 ORDER BY COALESCE(last_played_at, created_at)")
        total = sum(r["filesize"] or 0 for r in rows) + self._originals_bytes(private=0)
        # not the new download, nor what a TV plays, has queued or waits for, nor a video being cut
        removable = [r for r in self.db.all(
            "SELECT id, filesize FROM videos WHERE status='done' AND pinned=0 AND external=0 AND private=0 ORDER BY COALESCE(last_played_at, created_at)")
            if r["id"] != keep_id and r["id"] not in self.cutting and not self.busy(r["id"])]
        victims = pick_retention_victims(total, int(limit_gb * 1024**3), removable)
        for vid in victims:
            self.delete_video(vid)
        return victims

    async def enforce_space(self, keep_id: int | None = None) -> dict:
        """Kept originals of cut videos go first (oldest first) when a private space or the library limit is exceeded
        or the disk runs low; then the library limit removes videos as before. Never removes videos for disk space."""
        dropped: list[int] = []
        for r in self.db.all("SELECT DISTINCT v.owner_id AS uid FROM cut_originals c JOIN videos v ON v.id=c.video_id "
                             "WHERE v.private=1 AND v.owner_id IS NOT NULL"):
            q = access.quota(self.db, r["uid"])
            over = q["used"] - q["limit"]
            for o in self._originals("v.private=1 AND v.owner_id=?", [r["uid"]]):
                if over <= 0:
                    break
                self.drop_original(o["video_id"], "private space full")
                dropped.append(o["video_id"])
                over -= o["filesize"]
        limit_gb = float(self.db.settings()["retention_gb"] or 0)
        if limit_gb > 0:
            total = self.db.one("SELECT COALESCE(SUM(filesize),0) n FROM videos WHERE status='done' AND external=0 AND private=0")["n"]
            over = total + self._originals_bytes(private=0) - int(limit_gb * 1024**3)
            for o in self._originals("v.private=0", []):
                if over <= 0:
                    break
                self.drop_original(o["video_id"], "library size limit")
                dropped.append(o["video_id"])
                over -= o["filesize"]
        min_free = float(self.db.settings().get("min_free_gb") or 0) * 1024**3
        if min_free > 0:
            for o in self._originals("1", []):
                if shutil.disk_usage(self.cfg.media_dir).free >= min_free:
                    break
                self.drop_original(o["video_id"], "low disk space")
                dropped.append(o["video_id"])
        return {"originals": dropped, "videos": await self.enforce_retention(keep_id)}

    def _originals(self, where: str, args: list) -> list[dict]:
        return self.db.all(f"SELECT c.* FROM cut_originals c JOIN videos v ON v.id=c.video_id WHERE {where} "
                           "ORDER BY c.created_at, c.video_id", args)

    def _originals_bytes(self, private: int) -> int:
        return self.db.one("SELECT COALESCE(SUM(c.filesize),0) n FROM cut_originals c JOIN videos v ON v.id=c.video_id "
                           "WHERE v.private=?", [private])["n"]

    # -- cutting: replace the file with its start–end part, keeping the original until space is needed -----------
    def original(self, vid: int) -> dict | None:
        return self.db.one("SELECT * FROM cut_originals WHERE video_id=?", [vid])

    def drop_original(self, vid: int, reason: str = "") -> None:
        o = self.original(vid)
        if not o:
            return
        (self.cfg.media_dir / o["path"]).unlink(missing_ok=True)
        self.db.run("DELETE FROM cut_originals WHERE video_id=?", [vid])
        log.info("Removed kept original of video %s (%s MB)%s", vid, round(o["filesize"] / 1024**2),
                 f": {reason}" if reason else "")
        self.bus.publish("video_updated", {"video_id": vid})

    def cut_problem(self, row: dict, running_ok: bool = False) -> str | None:
        if row.get("external"):
            return "Videos from server folders can't be cut (CTV doesn't manage their files)"
        if row["status"] != "done" or not row["path"]:
            return "The video isn't in the library yet"
        if row.get("play_start") is None and row.get("play_end") is None:
            return "Set a start or end point first"
        if row["id"] in self.cutting and not running_ok:
            return "This video is already being cut"
        return None

    def start_cut(self, vid: int, user_id: int | None) -> None:
        """Cut in the background; the result arrives as a toast and video_updated."""
        self.cutting.add(vid)
        self.bus.publish("video_updated", {"video_id": vid})

        async def go():
            try:
                res = await self.cut_video(vid)
                how = (f"exact, {res['reencoded']:.1f} s re-encoded" if res["exact"]
                       else f"at a keyframe {res['lead_in']:.1f} s before the start point, which playback skips")
                msg, level = f"Cut saved ({how})", "info"
            except (media.CutError, OSError, ValueError) as e:
                log.warning("Cutting video %s failed: %s", vid, e)
                msg, level = f"Cutting failed: {e}", "error"
            finally:
                self.cutting.discard(vid)
                self.bus.publish("video_updated", {"video_id": vid})
            self.bus.publish("toast", {"level": level, "message": msg}, only_for=user_id)
        t = asyncio.create_task(go())
        self._cut_tasks.add(t)
        t.add_done_callback(self._cut_tasks.discard)

    async def cut_video(self, vid: int) -> dict:
        row = self.db.video(vid)
        if not row:
            raise ValueError("No such video")
        if problem := self.cut_problem(row, running_ok=True):
            raise ValueError(problem)
        src = self.cfg.media_dir / row["path"]
        if not src.exists():
            raise ValueError("The video file is missing")
        dur = row["duration"] or 0
        start = row["play_start"] or 0.0
        end = row["play_end"] or dur
        need = int((row["filesize"] or src.stat().st_size) * ((end - start) / dur if dur else 1)) + 64 * 1024**2
        if shutil.disk_usage(src.parent).free < need:
            raise ValueError(f"Not enough free disk space for the cut (it needs about {need // 1024**2} MB)")
        work = self.cfg.cache_dir / f"cut-{vid}-{secrets.token_hex(4)}"
        work.mkdir(parents=True)
        out = src.with_name(f".ctv-cut-{secrets.token_hex(4)}{src.suffix}")   # same folder: the final rename is atomic
        t0 = time.monotonic()
        try:
            res = await media.smart_cut(src, out, start, end, work)
            now_row = self.db.video(vid)
            if not now_row or now_row["path"] != row["path"]:
                raise ValueError("The video was moved or removed while it was being cut")
            orig = self.original(vid)
            if orig is None:
                keep = unique_path(src.with_name(REMOVE_PREFIX + src.name))
                src.rename(keep)
                saved = {k: row[k] for k in CUT_SAVED}
                self.db.run("INSERT INTO cut_originals (video_id, path, filesize, offset, lead_in, saved, created_at) "
                            "VALUES (?,?,?,?,?,?,?)",
                            [vid, str(keep.relative_to(self.cfg.media_dir)), keep.stat().st_size, res["offset"],
                             res["lead_in"], json.dumps(saved), now()])
            else:   # cutting a cut: the full original stays, offsets add up
                src.unlink(missing_ok=True)
                self.db.run("UPDATE cut_originals SET offset=?, lead_in=? WHERE video_id=?",
                            [orig["offset"] + res["offset"], res["lead_in"], vid])
            out.replace(src)
        finally:
            out.unlink(missing_ok=True)
            shutil.rmtree(work, ignore_errors=True)
        info = await self._refresh_file(vid, src)
        self.db.update("videos", vid, {"play_start": res["lead_in"] or None, "play_end": None})
        self._shift_resume(vid, -res["offset"], info.get("duration") or 0)
        log.info("Video %s cut to %.1f–%.1f s in %.1f s (%s)", vid, start, end, time.monotonic() - t0,
                 "exact" if res["exact"] else f"keyframe, lead-in {res['lead_in']:.2f} s")
        await self.enforce_space()
        return res

    async def undo_cut(self, vid: int) -> None:
        if vid in self.cutting:
            raise ValueError("This video is being cut right now")
        row, orig = self.db.video(vid), self.original(vid)
        if not row or not orig:
            raise ValueError("There is no kept original (it was removed to free space)")
        keep = self.cfg.media_dir / orig["path"]
        if not keep.exists():
            self.db.run("DELETE FROM cut_originals WHERE video_id=?", [vid])
            raise ValueError("The kept original is gone from the disk")
        cur = self.cfg.media_dir / row["path"]
        keep.replace(cur)
        self.db.run("DELETE FROM cut_originals WHERE video_id=?", [vid])
        saved = json.loads(orig["saved"] or "{}")
        info = await self._refresh_file(vid, cur)
        self.db.update("videos", vid, {"play_start": saved.get("play_start"), "play_end": saved.get("play_end")})
        self._shift_resume(vid, orig["offset"], info.get("duration") or 0)
        log.info("Video %s: cut undone, original restored", vid)
        self.bus.publish("video_updated", {"video_id": vid})

    async def _refresh_file(self, vid: int, path: Path) -> dict:
        """After the file changed: probe it again and redo thumbnail and preview."""
        self.db.run("DELETE FROM captions WHERE video_id=?", [vid])
        self.db.update("videos", vid, {"completed_at": None})
        row = self.db.video(vid)
        info = await media.probe(path)
        settings = self.db.settings()
        base = _art_name(row)
        pfmt = settings["preview_format"] if settings["preview_format"] in ("gif", "webp") else "webp"
        thumb, prev = self.cfg.thumbs_dir / f"{base}.jpg", self.cfg.previews_dir / f"{base}.{pfmt}"
        dur = info.get("duration")
        fields = {k: v for k, v in info.items() if v not in (None, "")}
        if await media.screenshot(path, thumb, dur):
            fields["thumb"] = thumb.name
        if await media.preview(path, prev, dur, int(settings["preview_seconds"]), pfmt):
            fields["preview"] = prev.name
        self.db.update("videos", vid, fields)
        return info

    def _shift_resume(self, vid: int, delta: float, duration: float) -> None:
        """Keep resume positions on the same picture after the file's timeline moved by delta seconds."""
        for table, key in (("videos", "id"), ("user_videos", "video_id")):
            self.db.run(f"UPDATE {table} SET resume_position = CASE WHEN resume_position + ? <= 0 "
                        f"OR (? > 0 AND resume_position + ? >= ?) THEN 0 ELSE resume_position + ? END "
                        f"WHERE {key}=? AND resume_position > 0", [delta, duration, delta, duration, delta, vid])

    def _move_original(self, vid: int, dst_dir: Path) -> None:
        o = self.original(vid)
        if not o:
            return
        src = self.cfg.media_dir / o["path"]
        if src.parent == dst_dir or not src.exists():
            return
        dst = unique_path(dst_dir / src.name)
        shutil.move(src, dst)
        self.db.run("UPDATE cut_originals SET path=? WHERE video_id=?", [str(dst.relative_to(self.cfg.media_dir)), vid])

    # -- library file ops (used by API) ---------------------------------------
    def delete_video(self, vid: int) -> None:
        self.cancel(vid)
        row = self.db.video(vid)
        if not row:
            return
        if o := self.original(vid):
            (self.cfg.media_dir / o["path"]).unlink(missing_ok=True)
        if row["path"] and not row.get("external"):   # scanned files are never deleted, only unlisted
            (self.cfg.media_dir / row["path"]).unlink(missing_ok=True)
        if row["thumb"]:
            (self.cfg.thumbs_dir / row["thumb"]).unlink(missing_ok=True)
        if row["preview"]:
            (self.cfg.previews_dir / row["preview"]).unlink(missing_ok=True)
        self.db.run("DELETE FROM videos WHERE id=?", [vid])
        self._removed(vid)

    def _removed(self, vid: int) -> None:
        self.bus.publish("video_removed", {"video_id": vid})
        try:
            self.on_removed(vid)
        except Exception:
            log.exception("Video %s: removing it from the TV queues failed", vid)

    def move_video(self, vid: int, folder: str) -> None:
        folder = safe_folder(folder)
        row = self.db.video(vid)
        if not row or row["private"]:   # private videos stay in the owner's private folder
            return
        if row.get("external"):  # file stays where it is; the folder is only a library label
            self.db.update("videos", vid, {"folder": folder})
        elif row["path"] and row["status"] == "done":
            src = self.cfg.media_dir / row["path"]
            dst_dir = self.cfg.media_dir / folder
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = unique_path(dst_dir / src.name) if src.parent != dst_dir else src
            if src.exists() and src != dst:
                shutil.move(src, dst)
            self._move_original(vid, dst_dir)
            self.db.update("videos", vid, {"folder": folder, "path": str(dst.relative_to(self.cfg.media_dir))})
        else:  # still downloading: finalize picks the folder up
            self.db.update("videos", vid, {"folder": folder})
        tagging.retag(self.db, vid)   # folder names are tags
        self.bus.publish("video_updated", {"video_id": vid})

    def set_private(self, vid: int, private: bool) -> None:
        """Move a video into its owner's private space (if it fits) or out of it into the library.
        Raises ValueError with a user-facing message."""
        row = self.db.video(vid)
        if not row or bool(row["private"]) == private:
            return
        if private:
            if row.get("external"):
                raise ValueError("Videos from server folders can't be private (CTV doesn't manage their files)")
            if row["owner_id"] is None:
                raise ValueError("This video has no owner: an admin must assign one first")
            if msg := access.check_room(self.db, row["owner_id"], (row["filesize"] or 0) if row["status"] == "done" else 0):
                raise ValueError(msg)
            fields = {"private": 1, "media_key": secrets.token_urlsafe(12), "folder": access.private_dir(row["owner_id"])}
        else:
            fields = {"private": 0, "folder": safe_folder(self.db.settings()["default_folder"])}
        self._relocate(row, {**row, **fields}, fields)
        log.info("Video %s is now %s", vid, "private" if private else "shared")
        self.bus.publish("video_updated", {"video_id": vid})

    def set_owner(self, vid: int, owner_id: int | None) -> None:
        row = self.db.video(vid)
        if not row or row["owner_id"] == owner_id:
            return
        if row["private"] and owner_id is None:
            raise ValueError("A private video needs an owner: share it first")
        fields = {"owner_id": owner_id}
        if row["private"]:   # follows its new owner into their private folder
            fields["folder"] = access.private_dir(owner_id)
        self._relocate(row, {**row, **fields}, fields)
        self.bus.publish("video_updated", {"video_id": vid})

    def _relocate(self, row: dict, new: dict, fields: dict) -> None:
        """Apply `fields`, moving the file to new['folder'] and renaming thumbnail/preview to match the key."""
        if row["path"] and row["status"] == "done" and not row.get("external"):
            src = self.cfg.media_dir / row["path"]
            dst_dir = self.cfg.media_dir / new["folder"]
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = src if src.parent == dst_dir else unique_path(dst_dir / src.name)
            if src.exists() and src != dst:
                shutil.move(src, dst)
            self._move_original(row["id"], dst_dir)
            fields["path"] = str(dst.relative_to(self.cfg.media_dir))
        base = _art_name(new)
        for col, d in (("thumb", self.cfg.thumbs_dir), ("preview", self.cfg.previews_dir)):
            if row[col]:
                name = base + Path(row[col]).suffix
                if name != row[col] and (d / row[col]).exists():
                    (d / row[col]).rename(d / name)
                fields[col] = name
        self.db.update("videos", row["id"], fields)

    def recover_interrupted(self) -> None:
        """On startup: anything left mid-pipeline by a crash/restart is marked failed (retry from UI)."""
        # played without saving: there is nothing to keep, the placeholder stays
        self.db.run("UPDATE videos SET status='linked', error='', path='', filesize=NULL "
                    "WHERE external=0 AND stream_only=1 AND status IN (?,?,?,?)", ACTIVE)
        self.db.run("UPDATE videos SET status='failed', error='Interrupted by server restart' "
                    "WHERE external=0 AND status IN (?,?,?,?)", ACTIVE)
        # scanned files: the scanner picks 'queued' ones up again
        self.db.run("UPDATE videos SET status='queued' WHERE external=1 AND status IN (?,?,?,?)", ACTIVE)
        for p in self.cfg.cache_dir.iterdir():
            if p.is_file() or p.is_fifo():
                p.unlink(missing_ok=True)
            elif p.is_dir() and p.name.startswith("cut-"):
                shutil.rmtree(p, ignore_errors=True)
        for p in self.cfg.media_dir.rglob(".ctv-cut-*"):   # a cut interrupted before its final rename
            p.unlink(missing_ok=True)
        for p in self.cfg.media_dir.rglob("*" + media.TMP_SUFFIX):   # a remux interrupted by a crash
            p.unlink(missing_ok=True)

    # -- helpers ----------------------------------------------------------------
    def _set_state(self, job: Job, state: str) -> None:
        job.state = state
        self.db.update("videos", job.video_id, {"status": state})
        self._emit(job)

    def _fail(self, job: Job, msg: str, state: str = "failed") -> None:
        if state == "failed":
            log.warning("Video %s failed: %s (%s)", job.video_id, msg, job.url)
        job.state, job.error = state, msg
        if self.db.one("SELECT 1 FROM videos WHERE id=?", [job.video_id]):
            self.db.update("videos", job.video_id, {"status": state, "error": msg})
        self._emit(job)
        self.bus.publish("video_updated", {"video_id": job.video_id})

    def _emit(self, job: Job) -> None:
        self.bus.publish("job", job.to_dict(), only_for=job.owner_id if job.private else None)

    def _toast(self, job: Job, message: str, level: str = "info") -> None:
        self.bus.publish("toast", {"level": level, "message": message}, only_for=job.owner_id)

    def _drop_info_json(self, source: str, source_id: str) -> None:
        """yt-dlp's metadata file for the download (kept in the cache folder until the video is done)."""
        name = f"{_info_safe(source)}-{_info_safe(source_id)}.info.json".lower()   # as ytdlp names it
        for p in self.cfg.cache_dir.glob("*.info.json"):
            if p.name.lower() == name:
                p.unlink(missing_ok=True)

    def _drop_cache(self, job: Job) -> None:
        if job.cache_path:
            job.cache_path.unlink(missing_ok=True)

    def _forget(self, job: Job) -> None:
        if self.jobs.get(job.video_id) is job and job.state not in ACTIVE and job.readers <= 0:
            del self.jobs[job.video_id]


class _PipeUnsupported(Exception):
    """ffmpeg could not read the input from a pipe (needs a seekable file)."""


def black_video_args(n_inputs: int, acodec: str) -> list[str]:
    """ffmpeg arguments after the inputs for an audio-only video: the sound of the inputs plus a generated black
    picture (tiny: a few kB per minute; keyframes every 5 s for seeking). -shortest ends it with the sound."""
    args = ["-f", "lavfi", "-i", f"color=c=black:s={BLACK_HEIGHT * 16 // 9}x{BLACK_HEIGHT}:r=10",
            "-map", f"{n_inputs}:v:0"]
    for i in range(n_inputs):
        args += ["-map", f"{i}:a:0?"]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage", "-pix_fmt", "yuv420p", "-g", "50"]
    args += ["-c:a", "copy"] if acodec.lower().startswith(("mp4a", "aac", "mp3")) else ["-c:a", "aac", "-b:a", "160k"]
    return args + ["-shortest"]


def _last_line(text: str) -> str:
    lines = [l for l in (text or "").strip().splitlines() if l.strip()]
    return re.sub(r"^ERROR:\s*", "", lines[-1]) if lines else ""


def _art_name(row: dict) -> str:
    """Thumbnail/preview file stem: private videos get the secret key in it, so the public /thumbs and
    /previews folders don't give them away by guessing ids."""
    return f"{row['id']}-{row['media_key']}" if row.get("private") and row.get("media_key") else str(row["id"])


# -- pure helpers (unit tested) ----------------------------------------------------
def pick_retention_victims(total: int, limit: int, candidates: list[dict]) -> list[int]:
    """candidates ordered oldest-first; remove until total <= limit."""
    out = []
    for c in candidates:
        if total <= limit:
            break
        out.append(c["id"])
        total -= c["filesize"] or 0
    return out


def safe_filename(s: str) -> str:
    s = re.sub(r'[\x00-\x1f/\\:*?"<>|]+', " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:120] or "video"


def safe_folder(s: str) -> str:
    parts = [safe_filename(p) for p in re.split(r"[/\\]+", s or "") if p.strip() and p.strip() not in (".", "..")]
    return "/".join(parts)


def unique_path(p: Path) -> Path:
    if not p.exists():
        return p
    i = 2
    while True:
        cand = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not cand.exists():
            return cand
        i += 1
