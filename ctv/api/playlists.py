"""Playlists (named, ordered lists of videos) and saved library views.

Playlists are like folders: every signed-in user sees all of them, only the owner or an admin changes one.
Their videos are listed through the library (filter `playlist`, sort `position`), so a private video in a
playlist only shows for people who may see it. Saved views are personal.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import access
from ..auth import MEMBER
from ..db import DB, now
from .deps import current_user, svc

router = APIRouter(prefix="/api")


def _can_change(user: dict | None, pl: dict) -> bool:
    return user is not None and (access.is_admin(user) or pl["owner_id"] == user["id"])


def changeable(db: DB, user: dict | None, pid: int | None) -> dict:
    pl = db.one("SELECT * FROM playlists WHERE id=?", [pid]) if pid is not None else None
    if not pl:
        raise HTTPException(404, "No such playlist")
    if not _can_change(user, pl):
        raise HTTPException(403, "Only its owner or an admin can change this playlist")
    return pl


def add(db: DB, pid: int, ids: list[int]) -> int:
    """Append videos (in the given order) that are not in the playlist yet; returns how many were added."""
    pos = (db.one("SELECT MAX(position) AS m FROM playlist_items WHERE playlist_id=?", [pid]) or {}).get("m") or 0
    added = 0
    for vid in ids:
        if db.one("SELECT 1 FROM playlist_items WHERE playlist_id=? AND video_id=?", [pid, vid]):
            continue
        pos += 1
        db.run("INSERT INTO playlist_items (playlist_id, video_id, position) VALUES (?, ?, ?)", [pid, vid, pos])
        added += 1
    return added


def _clean_name(name: str) -> str:
    name = " ".join((name or "").split())[:80]
    if not name:
        raise HTTPException(400, "Give it a name")
    return name


# -- playlists ----------------------------------------------------------------
@router.get("/playlists", dependencies=[MEMBER])
async def list_playlists(request: Request):
    s, user = svc(request), current_user(request)
    cond, args = access.visible_sql(user)
    rows = s.db.all(
        "SELECT p.*, u.username AS owner, "
        f"(SELECT COUNT(*) FROM playlist_items i JOIN videos v ON v.id = i.video_id WHERE i.playlist_id = p.id"
        f"{' AND ' + cond if cond else ''}) AS n "
        "FROM playlists p LEFT JOIN users u ON u.id = p.owner_id ORDER BY p.name COLLATE NOCASE", args)
    for r in rows:
        r["can_change"] = _can_change(user, r)
    return rows


class PlaylistBody(BaseModel):
    name: str


@router.post("/playlists", dependencies=[MEMBER])
async def create_playlist(request: Request, body: PlaylistBody):
    s, user = svc(request), current_user(request)
    pid = s.db.insert("playlists", {"name": _clean_name(body.name), "owner_id": user["id"], "created_at": now()})
    s.bus.publish("video_updated", {"video_id": None})
    return {"id": pid, "name": _clean_name(body.name), "owner_id": user["id"], "n": 0, "can_change": True}


@router.patch("/playlists/{pid}", dependencies=[MEMBER])
async def rename_playlist(request: Request, pid: int, body: PlaylistBody):
    s = svc(request)
    changeable(s.db, current_user(request), pid)
    s.db.update("playlists", pid, {"name": _clean_name(body.name)})
    s.bus.publish("video_updated", {"video_id": None})
    return {"ok": True}


@router.delete("/playlists/{pid}", dependencies=[MEMBER])
async def delete_playlist(request: Request, pid: int):
    """Deletes the list only; its videos stay in the library."""
    s = svc(request)
    changeable(s.db, current_user(request), pid)
    timer_tvs = [r["tv_id"] for r in s.db.all("SELECT tv_id FROM timers WHERE playlist_id=?", [pid])]
    s.db.run("DELETE FROM playlists WHERE id=?", [pid])   # its timers go with it
    s.timers.playlist_deleted(timer_tvs)
    s.bus.publish("video_updated", {"video_id": None})
    return {"ok": True}


class Items(BaseModel):
    ids: list[int]


@router.post("/playlists/{pid}/remove", dependencies=[MEMBER])
async def remove_items(request: Request, pid: int, body: Items):
    s = svc(request)
    changeable(s.db, current_user(request), pid)
    n = 0
    for vid in body.ids:
        n += s.db.run("DELETE FROM playlist_items WHERE playlist_id=? AND video_id=?", [pid, vid])
    s.bus.publish("video_updated", {"video_id": None})
    return {"ok": True, "count": n}


class Move(BaseModel):
    video_id: int
    before_id: int | None = None     # None = to the end


@router.post("/playlists/{pid}/move", dependencies=[MEMBER])
async def move_item(request: Request, pid: int, body: Move):
    """Put a video right before another one (positions are renumbered 1, 2, 3, …)."""
    s = svc(request)
    changeable(s.db, current_user(request), pid)
    order = [r["video_id"] for r in s.db.all(
        "SELECT video_id FROM playlist_items WHERE playlist_id=? ORDER BY position, video_id", [pid])]
    if body.video_id not in order or (body.before_id is not None and body.before_id not in order):
        raise HTTPException(404, "Not in this playlist")
    order.remove(body.video_id)
    order.insert(order.index(body.before_id) if body.before_id is not None else len(order), body.video_id)
    with s.db.lock:
        for i, vid in enumerate(order, start=1):
            s.db.run("UPDATE playlist_items SET position=? WHERE playlist_id=? AND video_id=?", [i, pid, vid])
    s.bus.publish("video_updated", {"video_id": None})
    return {"ok": True}


# -- saved views ----------------------------------------------------------------
@router.get("/views", dependencies=[MEMBER])
async def list_views(request: Request):
    rows = svc(request).db.all("SELECT id, name, params FROM saved_views WHERE user_id=? ORDER BY name COLLATE NOCASE",
                               [current_user(request)["id"]])
    for r in rows:
        r["params"] = json.loads(r["params"] or "{}")
    return rows


class ViewBody(BaseModel):
    name: str
    params: dict


@router.post("/views", dependencies=[MEMBER])
async def save_view(request: Request, body: ViewBody):
    """Saves (or, with the same name, replaces) a view of the library."""
    s, uid = svc(request), current_user(request)["id"]
    name, params = _clean_name(body.name), json.dumps(body.params)
    if len(params) > 10000:
        raise HTTPException(400, "View is too big")
    s.db.run("INSERT INTO saved_views (user_id, name, params, created_at) VALUES (?, ?, ?, ?) "
             "ON CONFLICT (user_id, name) DO UPDATE SET params = excluded.params", [uid, name, params, now()])
    return s.db.one("SELECT id, name FROM saved_views WHERE user_id=? AND name=?", [uid, name])


@router.delete("/views/{view_id}", dependencies=[MEMBER])
async def delete_view(request: Request, view_id: int):
    n = svc(request).db.run("DELETE FROM saved_views WHERE id=? AND user_id=?", [view_id, current_user(request)["id"]])
    if not n:
        raise HTTPException(404, "No such view")
    return {"ok": True}
