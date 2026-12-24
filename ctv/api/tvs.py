"""TVs (discovery, add by IP, pairing) and remote control."""
from __future__ import annotations

import logging
import time

from html import escape

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .. import access
from ..auth import ADMIN, VIEWER
from ..db import now
from ..targets import KINDS, TargetError, discovery
from .deps import client_name, current_user, svc

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)

TV_FIELDS = ("name", "kind", "ip", "mac", "udn", "dlna_location", "max_height", "stream_mode", "is_default")


def _public(tv: dict) -> dict:
    tv = dict(tv)
    tv["paired"] = bool(tv.pop("webos_client_key", ""))
    tv["capabilities"] = sorted(KINDS.get(tv["kind"], KINDS["dlna"]).capabilities)
    return tv


@router.get("/tvs", dependencies=[VIEWER])
async def list_tvs(request: Request):
    return [_public(t) for t in svc(request).db.all("SELECT * FROM tvs ORDER BY is_default DESC, name")]


@router.post("/tvs/discover", dependencies=[ADMIN])
async def discover(request: Request):
    """Scan the LAN. Known TVs get their address refreshed; new ones are returned for the user to add."""
    s = svc(request)
    found = await discovery.discover(timeout=4)
    log.info("TV discovery found %d device(s): %s", len(found), ", ".join(f"{d['name']} ({d['ip']})" for d in found) or "none")
    known = s.db.all("SELECT * FROM tvs")
    out = []
    for d in found:
        match = next((t for t in known if (d["udn"] and t["udn"] == d["udn"]) or (not t["udn"] and t["ip"] == d["ip"])), None)
        if match:
            s.db.update("tvs", match["id"], {"ip": d["ip"], "dlna_location": d["dlna_location"] or match["dlna_location"],
                                             "udn": d["udn"] or match["udn"], "mac": d["mac"] or match["mac"], "last_seen": now()})
            await s.player.forget_target(match["id"])
        out.append({**d, "saved_id": match["id"] if match else None})
    return out


class TvBody(BaseModel):
    name: str | None = None
    kind: str | None = None
    ip: str | None = None
    mac: str | None = None
    udn: str | None = None
    dlna_location: str | None = None
    max_height: int | None = None
    stream_mode: str | None = None
    is_default: bool | None = None


@router.post("/tvs", dependencies=[ADMIN])
async def add_tv(request: Request, body: TvBody):
    """Save a discovered TV (pass its fields) or add one by IP only (we probe it)."""
    s = svc(request)
    data = body.model_dump(exclude_none=True)
    if not data.get("dlna_location") and data.get("ip"):
        probed = await discovery.probe_ip(data["ip"])
        if probed is None and not data.get("kind"):
            raise HTTPException(404, f"No DLNA renderer or LG TV answered at {data['ip']}. Is the TV on and on the same network?")
        data = {**(probed or {}), **data}
    if not data.get("ip"):
        raise HTTPException(400, "ip required")
    if data.get("kind") not in KINDS:
        data["kind"] = "dlna"
    if data.get("udn") and s.db.one("SELECT 1 FROM tvs WHERE udn=?", [data["udn"]]):
        raise HTTPException(409, "This TV is already saved")
    row = {k: data[k] for k in TV_FIELDS if k in data}
    row.setdefault("name", data.get("name") or f"TV {data['ip']}")
    row["is_default"] = 1 if (data.get("is_default") or not s.db.one("SELECT 1 FROM tvs")) else 0
    row["last_seen"] = now()
    if row["is_default"]:
        s.db.run("UPDATE tvs SET is_default=0")
    tv_id = s.db.insert("tvs", row)
    log.info("TV added: %s (%s, %s)", row["name"], row.get("kind"), row.get("ip"))
    return _public(s.db.one("SELECT * FROM tvs WHERE id=?", [tv_id]))


@router.patch("/tvs/{tv_id}", dependencies=[ADMIN])
async def update_tv(request: Request, tv_id: int, body: TvBody):
    s = svc(request)
    if not s.db.one("SELECT 1 FROM tvs WHERE id=?", [tv_id]):
        raise HTTPException(404)
    data = body.model_dump(exclude_none=True)
    if data.get("is_default"):
        s.db.run("UPDATE tvs SET is_default=0")
    if "stream_mode" in data and data["stream_mode"] not in ("stream", "wait"):
        raise HTTPException(400, "stream_mode must be stream or wait")
    s.db.update("tvs", tv_id, {k: (int(v) if isinstance(v, bool) else v) for k, v in data.items() if k in TV_FIELDS})
    await s.player.forget_target(tv_id)
    return _public(s.db.one("SELECT * FROM tvs WHERE id=?", [tv_id]))


@router.delete("/tvs/{tv_id}", dependencies=[ADMIN])
async def delete_tv(request: Request, tv_id: int):
    s = svc(request)
    await s.player.forget_target(tv_id)
    s.db.run("DELETE FROM tvs WHERE id=?", [tv_id])
    return {"ok": True}


@router.post("/tvs/{tv_id}/pair", dependencies=[ADMIN])
async def pair(request: Request, tv_id: int):
    """LG: TV shows an 'allow connection' prompt; accept it with the remote within 60 s."""
    s = svc(request)
    try:
        t = s.player.target(tv_id)
        res = await t.pair()
        detected = await t.detect_max_height()
        if detected:
            s.db.update("tvs", tv_id, {"max_height": detected})
            res["max_height"] = detected
        return res
    except TargetError as e:
        raise HTTPException(409, str(e))


# -- player -----------------------------------------------------------------------
@router.get("/player/{tv_id}", dependencies=[VIEWER])
async def player_status(request: Request, tv_id: int):
    s = svc(request)
    try:
        return await s.player.refresh_status(tv_id)
    except TargetError as e:
        raise HTTPException(409, str(e))


class Control(BaseModel):
    value: float | None = None


@router.post("/player/{tv_id}/play/{vid}", dependencies=[VIEWER])
async def play(request: Request, tv_id: int, vid: int, from_start: bool = False, resume: bool = False):
    s = svc(request)
    v = s.db.video(vid)
    if not v or not access.can_see(current_user(request), v):
        raise HTTPException(404, "No such video")
    try:
        user = current_user(request)
        await s.player.play_video(tv_id, vid, resume=True if resume else False if from_start else None, user_id=user["id"] if user else None)
    except (TargetError, ValueError) as e:
        raise HTTPException(409, str(e))
    return s.player.session(tv_id).to_dict()


@router.post("/player/{tv_id}/{action}", dependencies=[VIEWER])
async def control(request: Request, tv_id: int, action: str, body: Control | None = None):
    s = svc(request)
    try:
        return await s.player.control(tv_id, action, body.value if body else None)
    except TargetError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/player/{tv_id}/queue/remove/{vid}", dependencies=[VIEWER])
async def queue_remove(request: Request, tv_id: int, vid: int):
    s = svc(request).player
    sess = s.session(tv_id)
    if vid in sess.queue:
        sess.queue.remove(vid)
    s._publish(sess)
    return sess.to_dict()


# -- timers: start or stop playback later ---------------------------------------------------------
class TimerBody(BaseModel):
    tv_id: int | None = None
    kind: str                       # start | stop
    in_minutes: float | None = None
    at: float | None = None         # unix seconds (the browser converts its local date and time)
    after: str | None = None        # stop only: video | queue
    video_ids: list[int] | None = None   # start: these, in order (replace the queue); none = what is queued then
    playlist_id: int | None = None       # start: this playlist as it is when the timer fires
    label: str = ""
    power_off: bool = False


@router.get("/timers", dependencies=[VIEWER])
async def list_timers(request: Request, tv_id: int | None = None):
    return svc(request).timers.list(tv_id)


@router.post("/timers", dependencies=[VIEWER])
async def create_timer(request: Request, body: TimerBody):
    s, user = svc(request), current_user(request)
    try:
        tv_id = s.player.tv(body.tv_id)["id"]
    except TargetError as e:
        raise HTTPException(409, str(e))
    whens = [x is not None for x in (body.in_minutes, body.at, body.after)]
    if sum(whens) != 1:
        raise HTTPException(400, "Give one of: in how many minutes, a date and time, or when it ends")
    fire_at = time.time() + body.in_minutes * 60 if body.in_minutes is not None else body.at
    ids = None
    if body.kind == "start" and body.playlist_id is not None:
        if user is None:
            raise HTTPException(401, "Sign in first")
        pl = s.db.one("SELECT name FROM playlists WHERE id=?", [body.playlist_id])
        if not pl:
            raise HTTPException(404, "No such playlist")
        body.label = f"Playlist: {pl['name']}"
    elif body.kind == "start" and body.video_ids:
        rows = {r["id"]: r for r in s.db.all(
            f"SELECT id, private, owner_id FROM videos WHERE id IN ({','.join('?' * len(body.video_ids))})", body.video_ids)}
        ids = [i for i in body.video_ids if i in rows and access.can_see(user, rows[i])]
        if not ids:
            raise HTTPException(404, "No such video")
    try:
        return s.timers.create(tv_id, body.kind, fire_at=fire_at, after=body.after, video_ids=ids, playlist_id=body.playlist_id if body.kind == "start" else None, label=body.label,
                               power_off=body.power_off, user_id=user["id"] if user else None)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.delete("/timers/{tid}", dependencies=[VIEWER])
async def delete_timer(request: Request, tid: int):
    if not svc(request).timers.delete(tid):
        raise HTTPException(404, "No such timer")
    return {"ok": True}


# -- one-tap power for phone shortcuts and bookmarks ----------------------------------------------
async def _power(request: Request, action: str, tv_id: int | None):
    """GET or POST, for the default TV or ?tv_id=. Browsers get a small page, shortcut apps get JSON."""
    s = svc(request)
    try:
        tv = s.player.tv(tv_id)
        await s.player.control(tv["id"], action)
        ok, msg = True, (f"Turning on {tv['name']}…" if action == "wake" else f"{tv['name']} turned off")
        log.info("%s via shortcut by %s", msg, client_name(request))
    except (TargetError, ValueError) as e:
        ok, msg = False, str(e)
        log.warning("Shortcut %s failed: %s", action, msg)
    if "text/html" in request.headers.get("accept", ""):
        return HTMLResponse(f"""<!doctype html><meta name=viewport content="width=device-width">
<title>CTV</title><body style="font:18px system-ui;padding:2em;background:#111;color:#eee">
<p style="color:{'#8f8' if ok else '#f88'}">{escape(msg)}</p><p><a style="color:#8cf" href="/">Open CTV</a></p>""",
                            status_code=200 if ok else 409)
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True, "message": msg}


@router.api_route("/tv/on", methods=["GET", "POST"], dependencies=[VIEWER])
async def tv_on(request: Request, tv_id: int | None = None):
    return await _power(request, "wake", tv_id)


@router.api_route("/tv/off", methods=["GET", "POST"], dependencies=[VIEWER])
async def tv_off(request: Request, tv_id: int | None = None):
    return await _power(request, "power_off", tv_id)
