"""Component versions, update checks, fail-safe updates and undo."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..updater import NAMES
from ..auth import ADMIN
from .deps import svc

router = APIRouter(dependencies=[ADMIN], prefix="/api/updates")


@router.get("")
async def status(request: Request):
    return svc(request).updater.status()


def _not_busy(request: Request):
    u = svc(request).updater
    if u.busy:
        raise HTTPException(409, f"Busy: {u.busy} in progress")
    return u


@router.post("/check")
async def check(request: Request):
    return await _not_busy(request).check()


class InstallBody(BaseModel):
    packages: list[str] | None = None   # None = everything with an update available


@router.post("/install")
async def install(request: Request, body: InstallBody):
    u = _not_busy(request)
    unknown = [p for p in body.packages or [] if p not in NAMES]
    if unknown:
        raise HTTPException(400, f"Not updatable: {', '.join(unknown)}")
    asyncio.create_task(u.update(body.packages))   # takes minutes: progress arrives via /api/events
    return {"started": True}


@router.post("/undo")
async def undo(request: Request):
    u = _not_busy(request)
    asyncio.create_task(u.undo())
    return {"started": True}
