"""Library: list/search/filter/group, single video ops, bulk ops, folders."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import access, library
from ..auth import MEMBER, VIEWER
from ..pipeline import safe_folder
from ..targets import TargetError
from .core import changeable_video
from .deps import current_user, svc

router = APIRouter(prefix="/api")


@router.get("/videos", dependencies=[VIEWER])
async def list_videos(request: Request, sort: str = "added", order: str = "desc", group: str | None = None,
                      limit: int = 500, offset: int = 0):
    params = dict(request.query_params)
    f = library.Filter.from_dict(params)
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
    v["plays"] = s.db.all("SELECT p.*, t.name AS tv_name FROM plays p LEFT JOIN tvs t ON t.id=p.tv_id "
                          "WHERE video_id=? ORDER BY p.id DESC LIMIT 50", [vid])
    job = s.jobs.jobs.get(vid)
    v["job"] = job.to_dict() if job else None
    return v


class VideoPatch(BaseModel):
    title: str | None = None
    pinned: bool | None = None
    folder: str | None = None
    private: bool | None = None      # owner or admin
    owner_id: int | None = None      # admin only; 0 = no owner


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
    s.db.update("videos", vid, fields)
    s.bus.publish("video_updated", {"video_id": vid})
    return access.annotate(user, s.db.video(vid))


@router.delete("/videos/{vid}", dependencies=[MEMBER])
async def delete_video(request: Request, vid: int):
    changeable_video(request, vid)
    svc(request).jobs.delete_video(vid)
    return {"ok": True}


class Bulk(BaseModel):
    action: str                        # delete | move | play | queue | pin | unpin | browser
    ids: list[int] | None = None       # explicit selection ...
    filter: dict | None = None         # ... or "everything matching this filter"
    sort: str = "added"
    order: str = "desc"
    folder: str | None = None
    tv_id: int | None = None


@router.post("/videos/bulk", dependencies=[VIEWER])
async def bulk(request: Request, body: Bulk):
    s, user = svc(request), current_user(request)
    if body.ids is not None:
        ids = body.ids
        if body.action in ("play", "queue", "browser"):  # keep the order the user sees
            order = library.matching_ids(s.db, library.Filter.from_dict(body.filter or {}), body.sort, body.order, user)
            pos = {v: i for i, v in enumerate(order)}
            ids = sorted(ids, key=lambda i: pos.get(i, len(pos)))
    elif body.filter is not None:
        ids = library.matching_ids(s.db, library.Filter.from_dict(body.filter), body.sort, body.order, user)
    else:
        raise HTTPException(400, "Give ids or filter")
    if body.action not in ("play", "queue", "browser") and user is None:
        raise HTTPException(401, "Sign in first")   # guests may only play
    # only videos this user may see, and for changes only their own (admins: all)
    rows = {r["id"]: r for r in s.db.all(
        f"SELECT id, private, owner_id FROM videos WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
    check = access.can_see if body.action in ("play", "queue", "browser") else access.can_change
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
            await s.player.enqueue(tv_id, ids, play_now=body.action == "play", replace=body.action == "play")
        except TargetError as e:
            raise HTTPException(409, str(e))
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
    return json.loads(json.dumps(v, default=str))
