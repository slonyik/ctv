"""Submit links, jobs, settings, live events."""
from __future__ import annotations

import asyncio
import logging

import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel

from .. import access, backup, configio, system
from ..sources import SourceError
from ..auth import ADMIN, MEMBER, VIEWER
from .deps import client_name, current_user, submitter, svc

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)


class SubmitBody(BaseModel):
    url: str
    action: str = "play"         # play | download | queue | stream (play without saving)
    tv_id: int | None = None
    folder: str | None = None
    private: bool = False        # keep it in the sender's private space
    audio_only: bool = False     # only the sound, with a black picture


def _submit(request: Request, body: SubmitBody, owner_id: int | None = None) -> dict:
    """owner_id: who the video belongs to (default: the caller). Retry passes the original owner."""
    s, user = svc(request), current_user(request)
    if body.action not in ("play", "download", "queue", "stream"):
        raise HTTPException(400, "action must be play, download, queue or stream")
    try:
        res = s.jobs.submit(body.url, body.action, body.tv_id, submitter(request), body.folder,
                            owner_id=owner_id if owner_id is not None else (user["id"] if user else None),
                            private=body.private, audio_only=body.audio_only)
    except SourceError as e:
        raise HTTPException(400, str(e))
    uid = user["id"] if user else None
    if res["existing"] and body.action in ("play", "queue", "stream"):
        # Already in the library (or downloading): play/queue it straight away.
        try:
            tv_id = s.player.tv(body.tv_id)["id"]
        except Exception as e:
            raise HTTPException(409, str(e))
        if body.action in ("play", "stream"):
            asyncio.create_task(s.player.play_video(tv_id, res["video_id"], raise_errors=False, user_id=uid))
        else:
            asyncio.create_task(s.player.enqueue(tv_id, [res["video_id"]], user_id=uid))
    return res


@router.post("/submit", dependencies=[MEMBER])
async def submit_json(request: Request, body: SubmitBody):
    return _submit(request, body)


@router.post("/submit/form", dependencies=[MEMBER])
async def submit_form(request: Request, url: str = Form(...), action: str = Form("play"),
                      tv_id: int | None = Form(None), private: bool = Form(False),
                      audio_only: bool = Form(False)):
    """For curl -d url=... and phone shortcut apps (sign in with a token field or header)."""
    return _submit(request, SubmitBody(url=url, action=action, tv_id=tv_id, private=private, audio_only=audio_only))


@router.get("/submit", response_class=HTMLResponse, dependencies=[MEMBER])
async def submit_get(request: Request, url: str = Query(...), action: str = "play", tv_id: int | None = None,
                     private: bool = False, audio_only: bool = False):
    """Bookmarklet-friendly: opens a tiny confirmation page."""
    try:
        res = _submit(request, SubmitBody(url=url, action=action, tv_id=tv_id, private=private,
                                          audio_only=audio_only))
        msg = {"play": "Already in library — sent to TV ▶", "download": "Already in library",
               "queue": "Already in library — added to queue", "stream": "Already in library — sent to TV ▶"}[action] \
            if res["existing"] else {"play": "Sent to TV ▶", "download": "Downloading ⤓", "queue": "Added to queue",
                                     "stream": "Playing without saving ▶"}[action]
    except HTTPException as e:
        msg = f"Error: {e.detail}"
    from html import escape
    return HTMLResponse(f"""<!doctype html><meta name=viewport content="width=device-width">
<title>CTV</title><body style="font:16px system-ui;padding:2em;background:#111;color:#eee">
<p>{escape(msg)}</p><p style="opacity:.6;word-break:break-all">{escape(url)}</p>
<p><a style="color:#8cf" href="/">Open library</a></p><script>setTimeout(()=>{{history.length>1?history.back():window.close()}},2500)</script>""")


@router.get("/jobs", dependencies=[VIEWER])
async def jobs(request: Request):
    user = current_user(request)
    return [j for j in svc(request).jobs.active() if access.can_see(user, j)]


def changeable_video(request: Request, vid: int) -> dict:
    """The video, if the caller may change it (404 if they can't even see it, 403 if not theirs)."""
    user, v = current_user(request), svc(request).db.video(vid)
    if not v or not access.can_see(user, v):
        raise HTTPException(404, "No such video")
    if not access.can_change(user, v):
        raise HTTPException(403, "Only the person who added this video, or an admin, can change it")
    return v


@router.post("/jobs/{vid}/cancel", dependencies=[MEMBER])
async def cancel(request: Request, vid: int):
    changeable_video(request, vid)
    if not svc(request).jobs.cancel(vid):
        raise HTTPException(404, "No active job")
    return {"ok": True}


@router.post("/videos/{vid}/retry", dependencies=[MEMBER])
async def retry(request: Request, vid: int):
    s = svc(request)
    v = changeable_video(request, vid)
    if v["status"] not in ("failed", "cancelled"):
        raise HTTPException(400, "Only failed videos can be retried")
    if v.get("external"):
        asyncio.create_task(s.scanner.reprocess(vid))
        return {"video_id": vid, "existing": True}
    if v.get("stream_only"):   # played without saving: back to a placeholder, ▶ streams it again
        s.db.update("videos", vid, {"status": "linked", "error": ""})
        s.bus.publish("video_updated", {"video_id": vid})
        return {"video_id": vid, "existing": True}
    # download again on the same row: its tags, playlists and watched state stay, and nothing is lost if refused
    if v["private"] and v["owner_id"] is not None and (msg := access.check_room(s.db, v["owner_id"])):
        raise HTTPException(400, msg)
    try:
        s.jobs.start_on(vid, "download")
    except SourceError as e:
        raise HTTPException(400, str(e))
    log.info("Video %s: retry requested by %s", vid, client_name(request))
    return {"video_id": vid, "existing": False}


@router.get("/settings", dependencies=[VIEWER])
async def get_settings(request: Request):
    s = svc(request)
    return {**s.db.settings(), "_data_dir": str(s.cfg.data_dir), "_port": s.cfg.port}


@router.put("/settings", dependencies=[ADMIN])
async def put_settings(request: Request, values: dict):
    s = svc(request)
    try:
        values = configio.validate_settings({k: v for k, v in values.items() if not k.startswith("_")})
        out = s.db.set_settings(values)
        log.info("Settings changed by %s: %s", client_name(request), ", ".join(f"{k}={v}" for k, v in values.items()))
    except (KeyError, ValueError) as e:
        raise HTTPException(400, f"Invalid setting: {e}")
    if {"retention_gb", "min_free_gb", "private_quota_gb"} & set(values):
        await s.jobs.enforce_space()
    if "scan_folders" in values:
        s.scanner.start()
    return out


# -- configuration export / import ----------------------------------------------
@router.get("/config/export", dependencies=[ADMIN])
async def config_export(request: Request, keys: bool = True):
    """Settings, TVs and folder names as a downloadable JSON file (keys=false leaves out LG pairing keys)."""
    s = svc(request)
    data = configio.export_config(s.db, include_keys=keys)
    log.info("Configuration exported by %s (%d TV(s)%s)", client_name(request), len(data["tvs"]),
             ", with pairing keys" if keys else "")
    name = f"ctv-config-{data['exported_at'][:10]}.json"
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/config/import", dependencies=[ADMIN])
async def config_import(request: Request, data: dict, dry_run: bool = False, replace_tvs: bool = False):
    """Check (dry_run) or apply a configuration file. All or nothing."""
    s = svc(request)
    before = s.db.settings()
    try:
        res = configio.import_config(s.db, data, replace_tvs=replace_tvs, dry_run=dry_run)
    except (configio.ConfigError, KeyError) as e:
        raise HTTPException(400, str(e))
    if dry_run:
        return res
    log.info("Configuration imported by %s: %d setting(s) changed, TVs +%d ~%d -%d, %d folder(s) added",
             client_name(request), len(res["settings_changed"]), len(res["tvs_added"]), len(res["tvs_updated"]),
             len(res["tvs_removed"]), len(res["folders_added"]))
    for w in res["warnings"]:
        log.warning("Configuration import: %s", w)
    for f in res["folders_added"]:
        (s.cfg.media_dir / f).mkdir(parents=True, exist_ok=True)
    for tv_id in res.pop("removed_tv_ids") + res.pop("touched_tv_ids"):
        await s.player.forget_target(tv_id)
    changed = res["settings_changed"]
    if {"retention_gb", "min_free_gb", "private_quota_gb"} & set(changed):
        await s.jobs.enforce_space()
    if "scan_folders" in changed or ("scan_interval_minutes" in changed and before["scan_folders"]):
        s.scanner.start()
    return res


# -- full backup / restore (the whole database) ----------------------------------------
@router.get("/backup/download", dependencies=[ADMIN])
async def backup_download(request: Request):
    s = svc(request)
    tmp = s.cfg.data_dir / f"backup-{secrets.token_hex(6)}.tmp"
    await asyncio.to_thread(backup.snapshot, s.db, tmp)
    log.info("Full backup downloaded by %s (%s)", client_name(request), f"{tmp.stat().st_size / 1024**2:.1f} MB")
    name = f"ctv-backup-{datetime.now():%Y-%m-%d-%H%M}.db"
    return FileResponse(tmp, filename=name, media_type="application/vnd.sqlite3",
                        background=BackgroundTask(tmp.unlink, missing_ok=True))


@router.post("/backup/restore", dependencies=[ADMIN])
async def backup_restore(request: Request, file: UploadFile, confirm: str = Form(""), dry_run: bool = False):
    """Check an uploaded backup (dry_run) or schedule it and restart. confirm must be RESTORE."""
    s = svc(request)
    if not dry_run and confirm.strip() != "RESTORE":
        raise HTTPException(400, "Type RESTORE to confirm")
    tmp = s.cfg.data_dir / f"restore-{secrets.token_hex(6)}.tmp"
    try:
        with tmp.open("wb") as out:
            while chunk := await file.read(1 << 20):
                out.write(chunk)
        summary = await asyncio.to_thread(backup.check, tmp)
        if dry_run:
            return summary
        tmp.replace(s.cfg.data_dir / backup.PENDING)
    except backup.BackupError as e:
        raise HTTPException(400, str(e))
    finally:
        tmp.unlink(missing_ok=True)
    log.warning("FULL RESTORE of the database requested by %s (%d videos, %d users): restarting",
                client_name(request), summary["videos"], summary["users"])
    s.bus.publish("toast", {"level": "error", "message": f"CTV is restoring a backup and restarting ({client_name(request)})…"})
    s.bus.publish("restarting", {})
    asyncio.get_running_loop().call_later(0.5, system.control.request)
    return {"restarting": True, "boot_id": system.BOOT_ID, **summary}


@router.get("/scan", dependencies=[ADMIN])
async def scan_status(request: Request):
    return svc(request).scanner.status()


@router.post("/scan", dependencies=[ADMIN])
async def scan_now(request: Request):
    s = svc(request)
    if not s.db.settings()["scan_folders"]:
        raise HTTPException(400, "No folders configured (Settings → Server folders)")
    started = s.scanner.start()
    return {"started": started, **s.scanner.status()}


@router.get("/events", dependencies=[VIEWER])
async def events(request: Request):
    bus = svc(request).bus
    q = bus.subscribe(current_user(request))

    async def gen():
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), 15)
                    if msg is None:   # disconnected by the server (the user's account changed)
                        break
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                if await request.is_disconnected():
                    break
        finally:
            bus.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


@router.get("/health")
async def health():
    """Public liveness check (Docker HEALTHCHECK, the updater's self-test). Reveals nothing else."""
    return {"ok": True, "boot_id": system.BOOT_ID}


@router.get("/system", dependencies=[VIEWER])
async def system_info(request: Request):
    s = svc(request)
    playing = [sess.tv_id for sess in s.player.sessions.values()
               if sess.current is not None and sess.status.get("state") in ("PLAYING", "PAUSED", "TRANSITIONING")]
    return {**system.info(), "active_downloads": len(s.jobs.active()), "playing_tvs": len(playing),
            "scan_running": s.scanner.status()["running"], "confirm_word": system.CONFIRM_WORD}


class RestartBody(BaseModel):
    confirm: str


@router.post("/system/restart", dependencies=[ADMIN])
async def restart(request: Request, body: RestartBody):
    """Full restart of the CTV process. Cancels downloads and can interrupt playback."""
    if body.confirm.strip() != system.CONFIRM_WORD:
        raise HTTPException(400, f'Type {system.CONFIRM_WORD} to confirm')
    s = svc(request)
    log.warning("FULL RESTART requested by %s", client_name(request))
    s.bus.publish("toast", {"level": "error", "message": f"CTV is restarting (requested by {client_name(request)})…"})
    s.bus.publish("restarting", {})
    # respond first, then shut down
    asyncio.get_running_loop().call_later(0.5, system.control.request)
    return {"restarting": True, "mode": system.runtime_mode(), "boot_id": system.BOOT_ID}


@router.get("/storage", dependencies=[ADMIN])
async def storage(request: Request, days: int = 30):
    """Where the disk space goes, and what could be cleaned up (shared, unpinned, downloaded videos)."""
    import shutil
    s = svc(request)
    du = shutil.disk_usage(s.cfg.data_dir)
    done = "status='done'"
    by = lambda expr, extra="", limit=50: s.db.all(   # noqa: E731
        f"SELECT {expr} AS name, COUNT(*) AS n, COALESCE(SUM(filesize),0) AS bytes FROM videos v WHERE {done}{extra} "
        f"GROUP BY 1 ORDER BY bytes DESC LIMIT {limit}")
    days = max(0, min(days, 36500))
    cutoff = f"date('now', 'localtime', '-{days} days')"   # same as the library's date filter "to <that day>"
    base = f"{done} AND pinned=0 AND private=0 AND external=0"
    one = lambda where, args: s.db.one(   # noqa: E731
        f"SELECT COUNT(*) AS n, COALESCE(SUM(filesize),0) AS bytes FROM videos WHERE {base} AND {where}", args)
    return {
        "disk_total": du.total, "disk_free": du.free, "disk_used": du.total - du.free,
        "retention_gb": s.db.settings()["retention_gb"], "min_free_gb": s.db.settings()["min_free_gb"],
        "originals": s.db.one("SELECT COUNT(*) AS n, COALESCE(SUM(filesize),0) AS bytes FROM cut_originals"),
        "library": s.db.one(f"SELECT COUNT(*) AS n, COALESCE(SUM(filesize),0) AS bytes FROM videos WHERE {done} AND external=0"),
        "external": s.db.one(f"SELECT COUNT(*) AS n, COALESCE(SUM(filesize),0) AS bytes FROM videos WHERE {done} AND external=1"),
        "by_folder": by("CASE WHEN private=1 THEN '🔒 private' ELSE folder END", " AND external=0"),
        "by_channel": by("COALESCE(NULLIF(channel,''),'(unknown)')", " AND external=0", 15),
        "by_owner": s.db.all(
            f"SELECT COALESCE(u.username, '(no owner)') AS name, SUM(v.private=0) AS shared_n, "
            f"COALESCE(SUM(CASE WHEN v.private=0 THEN v.filesize END),0) AS shared_bytes, SUM(v.private=1) AS private_n, "
            f"COALESCE(SUM(CASE WHEN v.private=1 THEN v.filesize END),0) AS private_bytes "
            f"FROM videos v LEFT JOIN users u ON u.id=v.owner_id WHERE v.{done} AND v.external=0 GROUP BY 1 "
            f"ORDER BY shared_bytes + private_bytes DESC"),
        "days": days,
        "cutoff": s.db.one(f"SELECT {cutoff} AS d")["d"],
        "stale_watched": one(f"play_count > 0 AND date(last_played_at, 'localtime') <= {cutoff}", []),
        "never_watched": one(f"play_count = 0 AND date(created_at, 'localtime') <= {cutoff}", []),
    }


@router.get("/stats", dependencies=[VIEWER])
async def stats(request: Request):
    s = svc(request)
    import shutil
    du = shutil.disk_usage(s.cfg.data_dir)
    row = s.db.one("SELECT COUNT(*) n, COALESCE(SUM(filesize),0) bytes, COALESCE(SUM(duration),0) secs FROM videos WHERE status='done'")
    return {**row, "disk_free": du.free, "disk_total": du.total}
