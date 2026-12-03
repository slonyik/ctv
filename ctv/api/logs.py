"""CTV's log for the web UI: query (with live follow via ?after=), download, debug switch."""
from __future__ import annotations

import time

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .. import logbuffer
from ..auth import ADMIN
from .deps import svc

router = APIRouter(dependencies=[ADMIN], prefix="/api/logs")

# UI "area" → logger name prefixes
AREAS = {
    "downloads": ["ctv.pipeline", "ctv.sources"],
    "tv": ["ctv.player", "ctv.targets", "async_upnp_client", "aiowebostv"],
    "library": ["ctv.scanner", "ctv.api.library"],
    "updates": ["ctv.updater", "ctv.boot", "ctv.system"],
    "server": ["ctv", "uvicorn"],
}


@router.get("")
async def get_logs(after: int = 0, level: str = "INFO", q: str = "", area: str = "", access: bool = False,
                   limit: int = 1000):
    areas = None
    if area in AREAS:
        areas = AREAS[area]
    records = logbuffer.buffer.query(after, level, q, areas, access, min(limit, 5000))
    if area == "server":   # "server" = CTV core + web server, not the specific areas above
        specific = [p for k, v in AREAS.items() if k != "server" for p in v]
        records = [r for r in records if not any(r["logger"] == p or r["logger"].startswith(p + ".") for p in specific)]
    return {"records": records, "last_id": logbuffer.buffer.last_id, "debug": logbuffer.debug_enabled()}


class DebugBody(BaseModel):
    enabled: bool


@router.post("/debug")
async def set_debug(body: DebugBody):
    logbuffer.set_debug(body.enabled)
    import logging
    logging.getLogger("ctv").warning("Debug logging %s (until the next restart)", "ENABLED" if body.enabled else "disabled")
    return {"debug": logbuffer.debug_enabled()}


@router.get("/download")
async def download(request: Request):
    files = logbuffer.log_files(svc(request).cfg.data_dir)

    def stream():
        for f in files:
            with open(f, "rb") as fh:
                while chunk := fh.read(65536):
                    yield chunk
    name = f"ctv-log-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    return StreamingResponse(stream(), media_type="text/plain; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})
