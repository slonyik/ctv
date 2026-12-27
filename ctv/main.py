"""FastAPI app: wires DB, event bus, download pipeline, player and HTTP routes."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import automation, captions, backup, logbuffer, streaming, system, tagging
from .api import core, library, logs, playlists, sitelogins, tags, tvs, updates, users
from .config import Config, config
from .db import DB
from .events import EventBus
from .pipeline import JobManager
from .player import PlayerManager
from .scanner import Scanner
from .timers import TimerManager
from .updater import Updater

log = logging.getLogger("ctv")
STATIC = Path(__file__).parent / "static"


def _index_html() -> str:
    """index.html with ?v=<mtime> on app.js/app.css, so browsers fetch them again after every update
    instead of running a cached old copy against the new page."""
    html = (STATIC / "index.html").read_text()
    for name in ("app.js", "app.css"):
        version = max(p.stat().st_mtime_ns for p in STATIC.glob("*" + Path(name).suffix))
        html = html.replace(f"/static/{name}\"", f"/static/{name}?v={version}\"")
    return html


class _Revalidated(StaticFiles):
    """The page's files: browsers check for a newer copy each time (a cheap 304 when unchanged). app.js carries a
    ?v= version, but the modules it imports (home.js, queue.js) don't, so a cached old copy could run with a new one."""
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


@dataclass
class Services:
    cfg: Config
    db: DB
    bus: EventBus
    jobs: JobManager
    player: PlayerManager
    scanner: Scanner
    updater: Updater
    timers: TimerManager


def create_app(cfg: Config = config) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg.ensure_dirs()
        logbuffer.install(cfg.data_dir)
        log.info("──── CTV %s starting (pid %s, %s) ────", system.info()["ctv_version"], os.getpid(), system.runtime_mode())
        backup.apply_pending(cfg.data_dir)   # a restore waiting for this start
        db = DB(cfg.db_path)
        bus = EventBus()
        jobs = JobManager(cfg, db, bus)
        jobs.recover_interrupted()
        player = PlayerManager(cfg, db, bus, jobs)
        scanner = Scanner(cfg, db, bus, jobs)
        updater = Updater(cfg, db, bus)
        updater.clear_restart_flag_on_boot()
        updater.is_idle = lambda: (not jobs.active() and not jobs.cutting and not scanner.status()["running"] and not any(
            s.current is not None and s.status.get("state") in ("PLAYING", "PAUSED", "TRANSITIONING")
            for s in player.sessions.values()))
        timers = TimerManager(db, bus, player)
        app.state.svc = Services(cfg, db, bus, jobs, player, scanner, updater, timers)
        maintenance = asyncio.create_task(automation.run(app.state.svc))
        timer_task = asyncio.create_task(timers.run_forever())
        scan_task = asyncio.create_task(scanner.run_forever())
        update_task = asyncio.create_task(updater.run_forever())

        async def confirm_healthy():   # after an update: tell ctv.boot the new versions work
            await asyncio.sleep(20)
            updater.mark_boot_ok()
        health_task = asyncio.create_task(confirm_healthy())
        space_task = asyncio.create_task(jobs.enforce_space())
        tags_task = asyncio.create_task(asyncio.to_thread(tagging.seed_once, db))   # once, after the upgrade   # e.g. the disk filled up while CTV was off
        log.info("CTV ready on http://%s:%s  data=%s", cfg.public_host or "<this-host>", cfg.port, cfg.data_dir)
        yield
        for t in (maintenance, scan_task, update_task, health_task, space_task, timer_task, tags_task):
            t.cancel()
        for vid in list(jobs.jobs):
            jobs.cancel(vid)
        await player.close()

    app = FastAPI(title="CTV", lifespan=lifespan)
    app.include_router(automation.router)
    app.include_router(captions.router)
    app.include_router(core.router)
    app.include_router(library.router)
    app.include_router(playlists.router)
    app.include_router(tags.router)
    app.include_router(tvs.router)
    app.include_router(updates.router)
    app.include_router(logs.router)
    app.include_router(users.router)
    app.include_router(sitelogins.router)
    app.include_router(streaming.router)
    app.mount("/static", _Revalidated(directory=STATIC), name="static")
    app.mount("/thumbs", StaticFiles(directory=cfg.thumbs_dir, check_dir=False), name="thumbs")
    app.mount("/previews", StaticFiles(directory=cfg.previews_dir, check_dir=False), name="previews")

    @app.get("/", include_in_schema=False)
    async def index():
        return HTMLResponse(_index_html(), headers={"Cache-Control": "no-cache"})

    return app


app = create_app()


def run() -> None:
    import uvicorn
    from . import system
    logging.basicConfig(level=logging.INFO, format=logbuffer.FORMAT)
    # TVs keep media connections open for the whole film: don't wait for them on shutdown.
    server = uvicorn.Server(uvicorn.Config(app, host=config.host, port=config.port, log_level="info",
                                           timeout_graceful_shutdown=3))
    system.control.server = server
    server.run()
    if system.control.requested is not None:   # "full restart" (UI or after an update)
        system.perform_restart()
    if not server.started:
        # lets ctv.boot roll back a component update that broke startup
        raise RuntimeError("CTV failed to start (see the log above)")


if __name__ == "__main__":
    run()
