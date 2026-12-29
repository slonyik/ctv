"""Library: list/search/filter/group, single video ops, bulk ops, folders."""
from __future__ import annotations

import json
import shutil

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import access, library, tagging, watch
from ..auth import MEMBER, VIEWER
from ..pipeline import safe_folder
from ..sources import SourceError
from ..targets import TargetError
from . import playlists
from .core import changeable_video
from .deps import current_user, svc

router = APIRouter(prefix="/api")


def _filter(params: dict | None) -> library.Filter:
    try:
        return library.Filter.from_dict(params or {})
    except (ValueError, TypeError) as e:
        raise HTTPException(400, f"Bad filter: {e}")


@router.get("/videos", dependencies=[VIEWER])
async def list_videos(request: Request, sort: str = "added", order: str = "desc", group: str | None = None,
                      limit: int = 500, offset: int = 0):
    params = dict(request.query_params)
    f = _filter(params)
    return library.query(svc(request).db, f, sort, order, group, min(limit, 2000), offset, current_user(request))


@router.get("/facets", dependencies=[VIEWER])
async def facets(request: Request):
    s = svc(request)
    out = library.facets(s.db, current_user(request))
    out["folders"] = _folders(request)
    return out


def _visible(request: Request, vid: int) -> dict:
    v = svc(request).db.video(vid)
    if not v or not access.can_see(current_user(request), v):
        raise HTTPException(404, "No such video")
    return access.annotate(current_user(request), v)


@router.get("/videos/{vid}", dependencies=[VIEWER])
async def get_video(request: Request, vid: int):
    s = svc(request)
    v = _visible(request, vid)
    v["later"] = bool(current_user(request) and s.db.one(
        "SELECT 1 FROM watch_later WHERE user_id=? AND video_id=?", [current_user(request)["id"], vid]))
    v["caption"] = s.db.one("SELECT language FROM captions WHERE video_id=?", [vid])
    v["plays"] = s.db.all("SELECT p.*, t.name AS tv_name, u.username AS user FROM plays p LEFT JOIN tvs t ON t.id=p.tv_id "
                          "LEFT JOIN users u ON u.id=p.user_id WHERE video_id=? ORDER BY p.id DESC LIMIT 50", [vid])
    user = current_user(request)
    mine = s.db.one("SELECT * FROM user_videos WHERE user_id=? AND video_id=?", [user["id"], vid]) or {} if user else {
        "play_count": v["play_count"], "last_played_at": v["last_played_at"], "resume_position": v["resume_position"]}
    for k in ("play_count", "last_played_at", "resume_position"):
        v["my_" + k] = mine.get(k) or (None if k == "last_played_at" else 0)
    job = s.jobs.jobs.get(vid)
    v["job"] = job.to_dict() if job else None
    v["cutting"] = vid in s.jobs.cutting
    v["labels"] = tagging.labels(s.db, [vid])[vid]
    # below the free-space floor, the original of a new cut would be removed right away
    v["space_low"] = shutil.disk_usage(s.cfg.media_dir).free < float(s.db.settings()["min_free_gb"] or 0) * 1024**3
    o = s.jobs.original(vid)
    v["original"] = {"filesize": o["filesize"], "created_at": o["created_at"], "lead_in": o["lead_in"],
                     "name": o["path"].rsplit("/", 1)[-1]} if o else None
    return v


def _playing_on(s, vid: int) -> str | None:
    """Name of a TV that is playing (or paused on) this video right now."""
    for sess in s.player.sessions.values():
        if sess.current == vid and sess.status.get("state") in ("PLAYING", "PAUSED", "TRANSITIONING"):
            tv = s.db.one("SELECT name FROM tvs WHERE id=?", [sess.tv_id]) or {}
            return tv.get("name") or "a TV"
    return None


@router.post("/videos/{vid}/cut", dependencies=[MEMBER], status_code=202)
async def cut_video(request: Request, vid: int):
    """Replace the file with the part between the start and end points (in the background). The original is kept
    as __remove__<name> until space runs low; /uncut puts it back."""
    s = svc(request)
    v = changeable_video(request, vid)
    if problem := s.jobs.cut_problem(v):
        raise HTTPException(400, problem)
    if tv := _playing_on(s, vid):
        raise HTTPException(409, f"It is playing on {tv}: stop it first")
    user = current_user(request)
    s.jobs.start_cut(vid, user["id"] if user else None)
    return {"ok": True}


@router.post("/videos/{vid}/download", dependencies=[MEMBER])
async def download_video(request: Request, vid: int):
    """Keep a video that was played without saving: download it into the library (same video, same id)."""
    s = svc(request)
    v = changeable_video(request, vid)
    if not v["stream_only"]:
        raise HTTPException(400, "Already in the library")
    if v["private"] and (msg := access.check_room(s.db, v["owner_id"])):
        raise HTTPException(400, msg)
    try:
        s.jobs.download_placeholder(vid)
    except SourceError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@router.post("/videos/{vid}/uncut", dependencies=[MEMBER])
async def uncut_video(request: Request, vid: int):
    s = svc(request)
    changeable_video(request, vid)
    if tv := _playing_on(s, vid):
        raise HTTPException(409, f"It is playing on {tv}: stop it first")
    try:
        await s.jobs.undo_cut(vid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return access.annotate(current_user(request), s.db.video(vid))


class VideoPatch(BaseModel):
    title: str | None = None
    pinned: bool | None = None
    folder: str | None = None
    private: bool | None = None      # owner or admin
    owner_id: int | None = None      # admin only; 0 = no owner
    play_start: float | None = None  # seconds; null (sent explicitly) = from the beginning
    play_end: float | None = None    # seconds; null (sent explicitly) = to the end


@router.patch("/videos/{vid}", dependencies=[MEMBER])
async def patch_video(request: Request, vid: int, body: VideoPatch):
    s, user = svc(request), current_user(request)
    v = changeable_video(request, vid)
    if body.folder is not None and (body.private if body.private is not None else v["private"]):
        raise HTTPException(400, "Private videos stay in your private space: share it first to put it in a folder")
    try:
        if body.owner_id is not None:
            if not access.is_admin(user):
                raise HTTPException(403, "Only an admin can change the owner")
            if body.owner_id and not s.db.one("SELECT 1 FROM users WHERE id=?", [body.owner_id]):
                raise HTTPException(400, "No such user")
            s.jobs.set_owner(vid, body.owner_id or None)
        if body.private is not None:
            s.jobs.set_private(vid, body.private)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if body.folder is not None:
        s.jobs.move_video(vid, body.folder)
    fields = {}
    if body.title is not None:
        fields["title"] = body.title.strip()
    if body.pinned is not None:
        fields["pinned"] = int(body.pinned)
    if {"play_start", "play_end"} & body.model_fields_set:
        fields.update(trim_points(v, body))
    s.db.update("videos", vid, fields)
    if "title" in fields:   # rules may look at the title (a new folder is handled by move_video)
        tagging.retag(s.db, vid)
    s.bus.publish("video_updated", {"video_id": vid})
    return access.annotate(user, s.db.video(vid))


def trim_points(v: dict, body: VideoPatch) -> dict:
    """Validated start/end points; a field that was not sent keeps its current value."""
    start = body.play_start if "play_start" in body.model_fields_set else v.get("play_start")
    end = body.play_end if "play_end" in body.model_fields_set else v.get("play_end")
    dur = v.get("duration") or 0
    if (start is not None and start < 0) or (end is not None and end <= 0):
        raise HTTPException(400, "Times must be positive")
    if start is not None and start <= 0.5:
        start = None
    if end is not None and dur and end >= dur - 0.5:
        end = None
    if start is not None and dur and start >= dur:
        raise HTTPException(400, "The start is after the end of the video")
    if start is not None and end is not None and start >= end - 1:
        raise HTTPException(400, "The end must be after the start")
    r = lambda x: None if x is None else round(float(x), 1)   # noqa: E731
    return {"play_start": r(start), "play_end": r(end)}


@router.delete("/videos/{vid}", dependencies=[MEMBER])
async def delete_video(request: Request, vid: int):
    changeable_video(request, vid)
    svc(request).jobs.delete_video(vid)
    return {"ok": True}


class Bulk(BaseModel):
    action: str                        # delete | move | play | queue | pin | unpin | browser | private | share | owner
                                       # | watched | unwatched | playlist | tag | untag
    ids: list[int] | None = None       # explicit selection ...
    filter: dict | None = None         # ... or "everything matching this filter"
    sort: str = "added"
    order: str = "desc"
    folder: str | None = None
    tv_id: int | None = None
    owner_id: int | None = None        # action "owner" (admin): 0 = no owner
    playlist_id: int | None = None     # action "playlist"
    tags: list[str] = []               # actions "tag" / "untag"


@router.post("/videos/bulk", dependencies=[VIEWER])
async def bulk(request: Request, body: Bulk):
    s, user = svc(request), current_user(request)
    if body.ids is not None:
        ids = body.ids
        if body.action in ("play", "queue", "browser", "ids"):  # keep the order the user sees
            order = library.matching_ids(s.db, _filter(body.filter), body.sort, body.order, user)
            pos = {v: i for i, v in enumerate(order)}
            ids = sorted(ids, key=lambda i: pos.get(i, len(pos)))
    elif body.filter is not None:
        ids = library.matching_ids(s.db, _filter(body.filter), body.sort, body.order, user)
    else:
        raise HTTPException(400, "Give ids or filter")
    if body.action not in ("play", "queue", "browser", "ids") and user is None:
        raise HTTPException(401, "Sign in first")   # guests may only play
    # only videos this user may see, and for changes only their own (admins: all)
    rows = {r["id"]: r for r in s.db.all(
        f"SELECT id, private, owner_id FROM videos WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
    if body.action == "owner":
        if not access.is_admin(user):
            raise HTTPException(403, "Only an admin can change the owner")
        if body.owner_id is None or (body.owner_id and not s.db.one("SELECT 1 FROM users WHERE id=?", [body.owner_id])):
            raise HTTPException(400, "No such user")
    if body.action == "playlist":
        pl = playlists.changeable(s.db, user, body.playlist_id)
    if body.action in ("tag", "untag") and not [t for t in body.tags if tagging.clean_name(t)]:
        raise HTTPException(400, "Give the tags")
    check = access.can_see if body.action in ("play", "queue", "browser", "ids", "watched", "unwatched", "playlist",
                                              "tag", "untag") else access.can_change
    allowed = [i for i in ids if i in rows and check(user, rows[i])]
    skipped, ids = len(ids) - len(allowed), allowed
    if body.action == "move":
        private = [i for i in ids if rows[i]["private"]]
        skipped, ids = skipped + len(private), [i for i in ids if not rows[i]["private"]]
    if body.action == "delete":
        for vid in ids:
            s.jobs.delete_video(vid)
    elif body.action == "move":
        if body.folder is None:
            raise HTTPException(400, "folder required")
        for vid in ids:
            s.jobs.move_video(vid, body.folder)
    elif body.action in ("private", "share", "owner"):
        errors: list[str] = []
        done = []
        for vid in ids:
            try:
                if body.action == "owner":
                    s.jobs.set_owner(vid, body.owner_id or None)
                else:
                    s.jobs.set_private(vid, body.action == "private")
                done.append(vid)
            except ValueError as e:
                if str(e) not in errors:
                    errors.append(str(e))
        return {"ok": True, "count": len(done), "skipped": skipped + len(ids) - len(done), "errors": errors}
    elif body.action in ("watched", "unwatched"):
        for vid in ids:
            watch.mark(s.db, user["id"], vid, body.action == "watched")
        s.bus.publish("video_updated", {"video_id": None})
    elif body.action == "playlist":
        added = playlists.add(s.db, pl["id"], ids)
        return {"ok": True, "count": added, "skipped": skipped + len(ids) - added}
    elif body.action in ("tag", "untag"):
        names = [t for t in body.tags if tagging.clean_name(t)]
        for vid in ids:
            tagging.set_tags(s.db, vid, names if body.action == "tag" else [], names if body.action == "untag" else [], user)
        s.bus.publish("video_updated", {"video_id": None})
    elif body.action in ("pin", "unpin"):
        for vid in ids:
            s.db.update("videos", vid, {"pinned": 1 if body.action == "pin" else 0})
            s.bus.publish("video_updated", {"video_id": vid})
    elif body.action in ("play", "queue"):
        playable = {r["id"] for r in s.db.all(
            f"SELECT id FROM videos WHERE id IN ({','.join('?' * len(ids))}) AND status NOT IN ('failed','cancelled')", ids)} if ids else set()
        ids = [i for i in ids if i in playable]
        try:
            tv_id = s.player.tv(body.tv_id)["id"]
            await s.player.enqueue(tv_id, ids, play_now=body.action == "play", replace=body.action == "play",
                                   user_id=user["id"] if user else None)
        except TargetError as e:
            raise HTTPException(409, str(e))
    elif body.action == "ids":   # nothing changes: the playable ones, in order (e.g. for a timer)
        ok = {r["id"] for r in s.db.all(
            f"SELECT id FROM videos WHERE id IN ({','.join('?' * len(ids))}) AND status NOT IN ('failed','cancelled')", ids)} if ids else set()
        playable = [i for i in ids if i in ok]
        return {"ok": True, "count": len(playable), "ids": playable, "skipped": skipped + len(ids) - len(playable)}
    elif body.action == "browser":   # nothing changes: the finished files, in order, for the browser player
        done = {r["id"] for r in s.db.all(
            f"SELECT id FROM videos WHERE id IN ({','.join('?' * len(ids))}) AND status='done'", ids)} if ids else set()
        playable = [i for i in ids if i in done]
        return {"ok": True, "count": len(playable), "ids": playable, "skipped": skipped + len(ids) - len(playable)}
    else:
        raise HTTPException(400, f"Unknown action {body.action}")
    return {"ok": True, "count": len(ids), "skipped": skipped}


# -- folders ------------------------------------------------------------------
def _folders(request: Request) -> list[dict]:
    s = svc(request)
    counts = {r["value"]: r["n"] for r in library.facets(s.db, current_user(request))["folders"]}
    names = set(counts) | {r["name"] for r in s.db.all("SELECT name FROM folders")}
    for p in s.cfg.media_dir.rglob("*"):
        rel = str(p.relative_to(s.cfg.media_dir))
        if p.is_dir() and rel.split("/")[0] != access.PRIVATE_DIR:
            names.add(rel)
    names.discard("")
    return [{"value": "", "n": counts.get("", 0)}] + [{"value": n, "n": counts.get(n, 0)} for n in sorted(names, key=str.lower)]


@router.get("/folders", dependencies=[VIEWER])
async def folders(request: Request):
    return _folders(request)


class FolderBody(BaseModel):
    name: str


@router.post("/folders", dependencies=[MEMBER])
async def create_folder(request: Request, body: FolderBody):
    s = svc(request)
    name = safe_folder(body.name)
    if not name:
        raise HTTPException(400, "Invalid folder name")
    (s.cfg.media_dir / name).mkdir(parents=True, exist_ok=True)
    s.db.run("INSERT OR IGNORE INTO folders(name) VALUES(?)", [name])
    return {"name": name}


@router.delete("/folders/{name:path}", dependencies=[MEMBER])
async def delete_folder(request: Request, name: str):
    s = svc(request)
    name = safe_folder(name)
    if not name:   # would be the library root itself
        raise HTTPException(400, "Invalid folder name")
    if s.db.one("SELECT 1 FROM videos WHERE folder=? OR folder LIKE ?", [name, name + "/%"]):
        raise HTTPException(409, "Folder is not empty")
    p = s.cfg.media_dir / name
    try:
        if p.is_dir():
            p.rmdir()
    except OSError:
        raise HTTPException(409, "Folder contains other files")
    s.db.run("DELETE FROM folders WHERE name=?", [name])
    return {"ok": True}


@router.get("/videos/{vid}/info.json", dependencies=[VIEWER])
async def export_one(request: Request, vid: int):
    v = _visible(request, vid)
    v["labels"] = [t["name"] for t in tagging.labels(svc(request).db, [vid])[vid]]
    return json.loads(json.dumps(v, default=str))


@router.put("/videos/{vid}/later", dependencies=[MEMBER])
@router.delete("/videos/{vid}/later", dependencies=[MEMBER])
async def watch_later(request: Request, vid: int):
    _visible(request, vid)
    sql = ("INSERT OR IGNORE INTO watch_later(user_id,video_id) VALUES(?,?)" if request.method == "PUT"
           else "DELETE FROM watch_later WHERE user_id=? AND video_id=?")
    svc(request).db.run(sql, [current_user(request)["id"], vid])
    return {"later": request.method == "PUT"}


@router.post("/videos/{vid}/dismiss", dependencies=[MEMBER])
async def dismiss(request: Request, vid: int):
    _visible(request, vid)
    svc(request).db.run("UPDATE user_videos SET dismissed=1 WHERE user_id=? AND video_id=?",
                        [current_user(request)["id"], vid])
    return {"ok": True}
