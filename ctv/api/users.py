"""Sign-in (first-run setup, login, logout), your own account, and user management for admins."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from .. import access, auth
from ..auth import ADMIN, MEMBER
from .deps import client_name, svc

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)


class Credentials(BaseModel):
    username: str
    password: str


def _set_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(auth.COOKIE, token, max_age=auth.COOKIE_MAX_AGE, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https", path="/")


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


# -- public ---------------------------------------------------------------------------------------
@router.get("/auth/status")
async def status(request: Request):
    """Who am I? Also tells the page whether first-run setup is needed and whether guests may browse."""
    db = svc(request).db
    user = await auth.resolve_user(request)
    return {"needs_setup": auth.user_count(db) == 0, "guest_access": db.settings()["guest_access"],
            "user": {**auth.public_user(user, with_token=True), "private": access.quota(db, user["id"])} if user else None}


@router.post("/auth/setup")
async def setup(request: Request, response: Response, body: Credentials):
    """Create the first admin. Works only while there are no users."""
    db = svc(request).db
    with db.lock:
        if auth.user_count(db):
            raise HTTPException(409, "CTV is already set up: sign in instead")
        try:
            user = auth.create_user(db, body.username, body.password, is_admin=True)
        except auth.AuthError as e:
            raise HTTPException(400, str(e))
    log.warning("First admin account %s created from %s", user["username"], _ip(request))
    _set_cookie(request, response, auth.create_session(db, user["id"]))
    return {"user": auth.public_user(user, with_token=True)}


@router.post("/auth/login")
async def login(request: Request, response: Response, body: Credentials):
    db = svc(request).db
    user = auth.find_user(db, body.username)
    if not user or not auth.verify_password(body.password, user["password_hash"]):
        log.warning("Failed sign-in for %r from %s", body.username[:40], _ip(request))
        await asyncio.sleep(0.5)   # slow down guessing
        raise HTTPException(401, "Wrong username or password")
    _set_cookie(request, response, auth.create_session(db, user["id"]))
    log.info("%s signed in from %s", user["username"], _ip(request))
    return {"user": auth.public_user(user, with_token=True)}


# -- your own account -----------------------------------------------------------------------------
@router.post("/auth/logout", dependencies=[MEMBER])
async def logout(request: Request, response: Response):
    if token := request.cookies.get(auth.COOKIE):
        auth.delete_session(svc(request).db, token)
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


class PasswordChange(BaseModel):
    current: str
    new: str


@router.put("/auth/password", dependencies=[MEMBER])
async def change_password(request: Request, body: PasswordChange):
    db, user = svc(request).db, request.state.user
    if not auth.verify_password(body.current, user["password_hash"]):
        await asyncio.sleep(0.5)
        raise HTTPException(400, "Current password is wrong")
    try:
        auth.set_password(db, user["id"], body.new, keep_session=request.cookies.get(auth.COOKIE))
    except auth.AuthError as e:
        raise HTTPException(400, str(e))
    svc(request).bus.disconnect_user(user["id"])   # streams of the devices that were just signed out
    log.info("%s changed their password", client_name(request))
    return {"ok": True}


@router.put("/auth/prefs", dependencies=[MEMBER])
async def put_prefs(request: Request, values: dict):
    """Your own preferences (see auth.DEFAULT_PREFS); only the keys sent change."""
    try:
        return auth.set_prefs(svc(request).db, request.state.user["id"], values)
    except auth.AuthError as e:
        raise HTTPException(400, str(e))


@router.post("/auth/token", dependencies=[MEMBER])
async def new_token(request: Request):
    """Replace your API token: shortcuts that use the old one stop working."""
    token = auth.regenerate_api_token(svc(request).db, request.state.user["id"])
    log.info("%s generated a new API token", client_name(request))
    return {"api_token": token}


# -- user management (admin) ----------------------------------------------------------------------
class NewUser(Credentials):
    is_admin: bool = False


class UserPatch(BaseModel):
    password: str | None = None
    is_admin: bool | None = None
    private_quota_mb: int | None = None   # -1 = back to the default setting


def _user_or_404(request: Request, user_id: int) -> dict:
    u = auth.get_user(svc(request).db, user_id)
    if not u:
        raise HTTPException(404, "No such user")
    return u


@router.get("/users", dependencies=[ADMIN])
async def list_users(request: Request):
    db = svc(request).db
    return [{**auth.public_user(u), "private": access.quota(db, u["id"]), "private_quota_mb": u["private_quota_mb"]}
            for u in db.all("SELECT * FROM users ORDER BY username")]


@router.post("/users", dependencies=[ADMIN])
async def add_user(request: Request, body: NewUser):
    try:
        u = auth.create_user(svc(request).db, body.username, body.password, body.is_admin)
    except auth.AuthError as e:
        raise HTTPException(400, str(e))
    log.info("User %s%s added by %s", u["username"], " (admin)" if u["is_admin"] else "", client_name(request))
    return auth.public_user(u)


@router.patch("/users/{user_id}", dependencies=[ADMIN])
async def update_user(request: Request, user_id: int, body: UserPatch):
    db, u = svc(request).db, _user_or_404(request, user_id)
    try:
        if body.is_admin is not None and body.is_admin != bool(u["is_admin"]):
            auth.set_admin(db, user_id, body.is_admin)
            log.info("%s %s admin rights for %s", client_name(request), "gave" if body.is_admin else "removed",
                     u["username"])
        if body.private_quota_mb is not None:
            mb = None if body.private_quota_mb < 0 else body.private_quota_mb
            db.update("users", user_id, {"private_quota_mb": mb})
            log.info("Private space of %s set to %s by %s", u["username"], "the default" if mb is None else f"{mb} MB",
                     client_name(request))
            await svc(request).jobs.enforce_space()   # kept originals of cut videos go first
        if body.password:
            own = user_id == request.state.user["id"]
            auth.set_password(db, user_id, body.password, keep_session=request.cookies.get(auth.COOKIE) if own else None)
            log.info("Password of %s reset by %s", u["username"], client_name(request))
    except auth.AuthError as e:
        raise HTTPException(400, str(e))
    if body.is_admin is not None or body.password:   # open event streams still carry the old rights / session
        svc(request).bus.disconnect_user(user_id)
    return auth.public_user(auth.get_user(db, user_id))


@router.delete("/users/{user_id}", dependencies=[ADMIN])
async def remove_user(request: Request, user_id: int):
    s, u = svc(request), _user_or_404(request, user_id)
    if u["is_admin"] and not s.db.one("SELECT 1 FROM users WHERE is_admin=1 AND id<>?", [user_id]):
        raise HTTPException(400, "CTV needs at least one admin")
    n = delete_private_videos(s.jobs, s.db, user_id)
    try:
        auth.delete_user(s.db, user_id)
    except auth.AuthError as e:
        raise HTTPException(400, str(e))
    s.bus.disconnect_user(user_id)
    log.info("User %s removed by %s (%d private video(s) deleted)", u["username"], client_name(request), n)
    return {"ok": True}


def delete_private_videos(jobs, db, user_id: int) -> int:
    """A removed user's private videos go with them; their shared videos stay (admin-only from then on)."""
    ids = [r["id"] for r in db.all("SELECT id FROM videos WHERE owner_id=? AND private=1", [user_id])]
    for vid in ids:
        jobs.delete_video(vid)
    return len(ids)
