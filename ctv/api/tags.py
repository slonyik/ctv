"""Tags: list, tag/untag a video, rename/merge, delete everywhere, auto-tag rules, re-tag everything.

Tags are shared: anyone signed in may tag or untag a video they can see. Renaming or deleting a tag for
everyone is for whoever created it, or an admin (tags CTV made itself: admins).
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import access, tagging
from ..auth import ADMIN, MEMBER, VIEWER
from ..db import now
from .deps import client_name, current_user, svc

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


def _can_change(user: dict | None, created_by: int | None) -> bool:
    return user is not None and (access.is_admin(user) or (created_by is not None and created_by == user["id"]))


def _changeable(request: Request, tid: int) -> dict:
    t = svc(request).db.one("SELECT * FROM tags WHERE id=? AND alias_of IS NULL AND ignored=0", [tid])
    if not t:
        raise HTTPException(404, "No such tag")
    if not _can_change(current_user(request), t["created_by"]):
        raise HTTPException(403, "Only whoever made this tag, or an admin, can change it for everyone")
    return t


def retag_in_background(s) -> None:
    async def run():
        try:
            await asyncio.to_thread(tagging.retag_all, s.db)
        except Exception:
            log.exception("re-tagging failed")
        s.bus.publish("video_updated", {"video_id": None})
    asyncio.create_task(run())


@router.get("/tags", dependencies=[VIEWER])
async def list_tags(request: Request):
    s, user = svc(request), current_user(request)
    cond, args = access.visible_sql(user)
    rows = s.db.all(
        "SELECT t.id, t.name, t.created_by, u.username AS creator, "
        "COUNT(DISTINCT CASE WHEN vt.source <> 'hidden' THEN v.id END) AS n, "
        "COUNT(DISTINCT CASE WHEN vt.source = 'user' THEN v.id END) AS n_user, "
        "COUNT(DISTINCT CASE WHEN vt.source <> 'hidden' THEN vt.video_id END) AS n_all, "
        "(SELECT COUNT(*) FROM tag_rules r WHERE r.tag_id = t.id) AS rules "
        "FROM tags t LEFT JOIN users u ON u.id = t.created_by "
        "LEFT JOIN video_tags vt ON vt.tag_id = t.id "
        f"LEFT JOIN videos v ON v.id = vt.video_id{' AND ' + cond if cond else ''} "
        "WHERE t.alias_of IS NULL AND t.ignored = 0 GROUP BY t.id ORDER BY t.name COLLATE NOCASE", args)
    # a tag that is only on videos this user may not see (private ones) would give them away: left out,
    # unless it is theirs or a rule's (those are listed even before they match anything)
    uid = user["id"] if user else None
    rows = [r for r in rows if access.is_admin(user) or r["n"] or not r["n_all"] or r["rules"] or
            (uid is not None and r["created_by"] == uid)]
    for r in rows:
        r.pop("n_all")
        r["auto"] = r["created_by"] is None
        r["can_change"] = _can_change(user, r["created_by"])
    return rows


class TagChange(BaseModel):
    add: list[str] = []
    remove: list[str] = []


@router.post("/videos/{vid}/tags", dependencies=[MEMBER])
async def tag_video(request: Request, vid: int, body: TagChange):
    s, user = svc(request), current_user(request)
    v = s.db.video(vid)
    if not v or not access.can_see(user, v):
        raise HTTPException(404, "No such video")
    if any(not tagging.clean_name(n) for n in body.add):
        raise HTTPException(400, "A tag needs a name")
    tagging.set_tags(s.db, vid, body.add, body.remove, user)
    s.bus.publish("video_updated", {"video_id": vid})
    return {"labels": tagging.labels(s.db, [vid])[vid]}


class Rename(BaseModel):
    name: str


@router.patch("/tags/{tid}", dependencies=[MEMBER])
async def rename_tag(request: Request, tid: int, body: Rename):
    """Rename; giving the name of another tag merges the two."""
    s = svc(request)
    _changeable(request, tid)
    try:
        t = tagging.rename_tag(s.db, tid, body.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    log.info("Tag %s renamed to %r by %s", tid, t["name"], client_name(request))
    s.bus.publish("video_updated", {"video_id": None})
    return {"id": t["id"], "name": t["name"], "merged": t["id"] != tid}


@router.delete("/tags/{tid}", dependencies=[MEMBER])
async def delete_tag(request: Request, tid: int):
    s = svc(request)
    t = _changeable(request, tid)
    tagging.delete_tag(s.db, tid)
    log.info("Tag %r deleted by %s", t["name"], client_name(request))
    s.bus.publish("video_updated", {"video_id": None})
    return {"ok": True}


@router.post("/tags/retag", dependencies=[ADMIN])
async def retag(request: Request):
    """Recompute the tags CTV makes (folders, metadata, rules) for every video, in the background."""
    retag_in_background(svc(request))
    return {"ok": True}


# -- auto-tag rules ---------------------------------------------------------------------------------
@router.get("/tag-rules", dependencies=[MEMBER])
async def list_rules(request: Request):
    user = current_user(request)
    rows = svc(request).db.all(
        "SELECT r.id, r.field, r.contains, r.created_by, t.name AS tag, u.username AS creator FROM tag_rules r "
        "JOIN tags t ON t.id = r.tag_id LEFT JOIN users u ON u.id = r.created_by ORDER BY t.name COLLATE NOCASE, r.id")
    for r in rows:
        r["can_change"] = _can_change(user, r["created_by"])
    return rows


class RuleBody(BaseModel):
    tag: str
    field: str = "any"
    contains: str


@router.post("/tag-rules", dependencies=[MEMBER])
async def add_rule(request: Request, body: RuleBody):
    s, user = svc(request), current_user(request)
    text = " ".join(body.contains.split())[:100]
    if body.field not in tagging.RULE_FIELDS:
        raise HTTPException(400, "Unknown field")
    if not text:
        raise HTTPException(400, "Give the text to look for")
    t = tagging.ensure_tag(s.db, body.tag, user)
    if not t:
        raise HTTPException(400, "Give the tag")
    rid = s.db.insert("tag_rules", {"tag_id": t["id"], "field": body.field, "contains": text,
                                    "created_by": user["id"], "created_at": now()})
    log.info("Tag rule %s: %s contains %r → %r, by %s", rid, body.field, text, t["name"], client_name(request))
    retag_in_background(s)
    return {"id": rid, "tag": t["name"], "field": body.field, "contains": text, "can_change": True}


@router.delete("/tag-rules/{rid}", dependencies=[MEMBER])
async def delete_rule(request: Request, rid: int):
    s = svc(request)
    r = s.db.one("SELECT * FROM tag_rules WHERE id=?", [rid])
    if not r:
        raise HTTPException(404, "No such rule")
    if not _can_change(current_user(request), r["created_by"]):
        raise HTTPException(403, "Only whoever made this rule, or an admin, can delete it")
    s.db.run("DELETE FROM tag_rules WHERE id=?", [rid])
    retag_in_background(s)
    return {"ok": True}
