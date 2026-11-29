"""FastAPI app: wires DB, event bus, download pipeline, player and HTTP routes."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import streaming
from .api import core, library, tvs
from .config import Config, config
from .db import DB
from .events import EventBus
from .pipeline import JobManager
from .player import PlayerManager
from .scanner import Scanner

log = logging.getLogger("ctv")
STATIC = Path(__file__).parent / "static"


@dataclass
class Services:
    cfg: Config
    db: DB
    bus: EventBus
    jobs: JobManager
    player: PlayerManager
    scanner: Scanner


def create_app(cfg: Config = config) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg.ensure_dirs()
        db = DB(cfg.db_path)
        bus = EventBus()
        jobs = JobManager(cfg, db, bus)
        jobs.recover_interrupted()
        player = PlayerManager(cfg, db, bus, jobs)
        scanner = Scanner(cfg, db, bus, jobs)
        app.state.svc = Services(cfg, db, bus, jobs, player, scanner)
        scan_task = asyncio.create_task(scanner.run_forever())
        log.info("CTV ready on http://%s:%s  data=%s", cfg.public_host or "<this-host>", cfg.port, cfg.data_dir)
        yield
        scan_task.cancel()
        for vid in list(jobs.jobs):
            jobs.cancel(vid)
        await player.close()

    app = FastAPI(title="CTV", lifespan=lifespan)
    app.include_router(core.router)
    app.include_router(library.router)
    app.include_router(tvs.router)
    app.include_router(streaming.router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.mount("/thumbs", StaticFiles(directory=cfg.thumbs_dir, check_dir=False), name="thumbs")
    app.mount("/previews", StaticFiles(directory=cfg.previews_dir, check_dir=False), name="previews")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    return app


app = create_app()


def run() -> None:
    import uvicorn
    from . import system
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # TVs keep media connections open for the whole film: don't wait for them on shutdown.
    server = uvicorn.Server(uvicorn.Config(app, host=config.host, port=config.port, log_level="info",
                                           timeout_graceful_shutdown=3))
    system.control.server = server
    server.run()
    if system.control.requested is not None:   # "full restart" from the UI
        system.perform_restart(system.control.requested["update_ytdlp"])


if __name__ == "__main__":
    run()
