"""TVs (discovery, add by IP, pairing) and remote control."""
from __future__ import annotations

import json
import logging
import time

from html import escape

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .. import access
from ..auth import ADMIN, MEMBER, VIEWER
from ..db import now
from ..targets import KINDS, TargetError, discovery
from ..timers import next_occurrence, zone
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
async def play(request: Request, tv_id: int, vid: int, from_start: bool = False, resume: bool = False,
               screen_off: bool = False):
    s = svc(request)
    v = s.db.video(vid)
    if not v or not access.can_see(current_user(request), v):
        raise HTTPException(404, "No such video")
    try:
        user = current_user(request)
        await s.player.play_video(tv_id, vid, resume=True if resume else False if from_start else None,
                                  user_id=user["id"] if user else None, screen_off=screen_off or None)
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
    time: str | None = None         # 'HH:MM': the next such time, or with days a repeating timer
    days: list[int] | None = None   # with time: repeat on these weekdays (0=Mon..6=Sun)
    tz: str | None = None           # the browser's time zone (IANA name) for time
    after: str | None = None        # stop only: video | queue
    video_ids: list[int] | None = None   # start: these, in order (replace the queue); none = what is queued then
    playlist_id: int | None = None       # start: this playlist as it is when the timer fires
    label: str = ""
    power_off: bool = False
    screen_off: bool = False        # start: play with the screen off (sound only, LG)


@router.get("/timers", dependencies=[VIEWER])
async def list_timers(request: Request, tv_id: int | None = None):
    return svc(request).timers.list(tv_id)


def _timer_args(request: Request, body: TimerBody) -> dict:
    """Checks a timer request and turns it into TimerManager.create arguments."""
    s, user = svc(request), current_user(request)
    try:
        tv_id = s.player.tv(body.tv_id)["id"]
    except TargetError as e:
        raise HTTPException(409, str(e))
    whens = [x is not None for x in (body.in_minutes, body.at, body.time, body.after)]
    if sum(whens) != 1:
        raise HTTPException(400, "Give one of: in how many minutes, a date and time, a time of day, or when it ends")
    repeat = None
    if body.days is not None and body.time is None:
        raise HTTPException(400, "Repeating needs a time of day")
    if body.time is not None:
        if body.tz and not zone(body.tz):
            raise HTTPException(400, f"Unknown time zone {body.tz}")
        if body.days is not None:
            if not body.days or any(d not in range(7) for d in body.days):
                raise HTTPException(400, "Choose at least one day")
            repeat = "".join(str(d) for d in sorted(set(body.days)))
        try:
            fire_at = next_occurrence(body.time, repeat, body.tz, time.time())
        except ValueError as e:
            raise HTTPException(400, str(e))
    else:
        fire_at = time.time() + body.in_minutes * 60 if body.in_minutes is not None else body.at
    ids, label = None, body.label
    if body.kind == "start" and body.playlist_id is not None:
        if user is None:
            raise HTTPException(401, "Sign in first")
        pl = s.db.one("SELECT name FROM playlists WHERE id=?", [body.playlist_id])
        if not pl:
            raise HTTPException(404, "No such playlist")
        label = f"Playlist: {pl['name']}"
    elif body.kind == "start" and body.video_ids:
        rows = {r["id"]: r for r in s.db.all(
            f"SELECT id, private, owner_id FROM videos WHERE id IN ({','.join('?' * len(body.video_ids))})", body.video_ids)}
        ids = [i for i in body.video_ids if i in rows and access.can_see(user, rows[i])]
        if not ids:
            raise HTTPException(404, "No such video")
    return dict(tv_id=tv_id, kind=body.kind, fire_at=fire_at, after=body.after, video_ids=ids,
                playlist_id=body.playlist_id if body.kind == "start" else None, label=label, power_off=body.power_off,
                screen_off=body.screen_off and body.kind == "start",
                user_id=user["id"] if user else None, repeat_days=repeat, time_of_day=body.time if repeat else None,
                tz=body.tz if repeat else None)


def _create_timer(request: Request, body: TimerBody) -> dict:
    args = _timer_args(request, body)
    try:
        return svc(request).timers.create(args.pop("tv_id"), args.pop("kind"), **args)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/timers", dependencies=[VIEWER])
async def create_timer(request: Request, body: TimerBody):
    return _create_timer(request, body)


@router.delete("/timers/{tid}", dependencies=[VIEWER])
async def delete_timer(request: Request, tid: int):
    if not svc(request).timers.delete(tid):
        raise HTTPException(404, "No such timer")
    return {"ok": True}


# saved timers: a timer kept under a name, set again with one click
class PresetBody(BaseModel):
    name: str
    timer: TimerBody


def _preset(row: dict) -> dict:
    return {**row, "spec": json.loads(row["spec"])}


@router.get("/timer-presets", dependencies=[VIEWER])
async def list_presets(request: Request, tv_id: int | None = None):
    s = svc(request)
    where, args = ("WHERE p.tv_id=?", [tv_id]) if tv_id is not None else ("", [])
    return [_preset(r) for r in s.db.all(
        "SELECT p.*, u.username AS user FROM timer_presets p LEFT JOIN users u ON u.id = p.user_id "
        f"{where} ORDER BY p.name COLLATE NOCASE", args)]


@router.post("/timer-presets", dependencies=[MEMBER])
async def save_preset(request: Request, body: PresetBody):
    s, user = svc(request), current_user(request)
    name = body.name.strip()[:80]
    if not name:
        raise HTTPException(400, "Give it a name")
    if body.timer.at is not None:
        raise HTTPException(400, "A saved timer uses a time of day, not a date")
    args = _timer_args(request, body.timer)   # checks it now, so using it later works
    spec = body.timer.model_dump(exclude_none=True, exclude={"tv_id", "at"})
    spec["label"] = args["label"]
    pid = s.db.insert("timer_presets", {"name": name, "tv_id": args["tv_id"], "spec": json.dumps(spec),
                                        "user_id": user["id"], "created_at": now()})
    s.bus.publish("timers", {"tv_id": args["tv_id"]})
    return _preset(s.db.one("SELECT * FROM timer_presets WHERE id=?", [pid]))


@router.post("/timer-presets/{pid}/use", dependencies=[VIEWER])
async def use_preset(request: Request, pid: int):
    row = svc(request).db.one("SELECT * FROM timer_presets WHERE id=?", [pid])
    if not row:
        raise HTTPException(404, "No such saved timer")
    return _create_timer(request, TimerBody(**json.loads(row["spec"]), tv_id=row["tv_id"]))


@router.delete("/timer-presets/{pid}", dependencies=[MEMBER])
async def delete_preset(request: Request, pid: int):
    s, user = svc(request), current_user(request)
    row = s.db.one("SELECT * FROM timer_presets WHERE id=?", [pid])
    if not row:
        raise HTTPException(404, "No such saved timer")
    if not (access.is_admin(user) or row["user_id"] == user["id"]):
        raise HTTPException(403, "Only who saved it or an admin can delete it")
    s.db.run("DELETE FROM timer_presets WHERE id=?", [pid])
    s.bus.publish("timers", {"tv_id": row["tv_id"]})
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


class QueueOrder(BaseModel):
    expected: list[int]
    order: list[int]


@router.put("/player/{tv_id}/queue/order", dependencies=[VIEWER])
async def queue_order(request: Request, tv_id: int, body: QueueOrder):
    player = svc(request).player
    session = player.session(tv_id)
    if body.expected != session.queue:
        raise HTTPException(409, "Queue changed. Refreshing the order.")
    if sorted(body.order) != sorted(session.queue):
        raise HTTPException(400, "Only existing queue entries may be moved")
    session.queue[:] = body.order
    player._publish(session)
    return session.to_dict()


@router.post("/player/{tv_id}/queue/next/{vid}", dependencies=[VIEWER])
async def queue_next(request: Request, tv_id: int, vid: int):
    s, user = svc(request), current_user(request)
    video = s.db.video(vid)
    if not video or not access.can_see(user, video):
        raise HTTPException(404, "No such video")
    if video["status"] in ("failed", "cancelled"):
        raise HTTPException(409, "Retry the download first")
    try:
        s.player.tv(tv_id)
        await s.player.enqueue(tv_id, [vid], user_id=user["id"] if user else None, first=True)
    except (TargetError, ValueError) as e:
        raise HTTPException(409, str(e))
    return s.player.session(tv_id).to_dict()
