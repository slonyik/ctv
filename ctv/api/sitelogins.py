"""Site sign-ins for downloads (cookies, username/password): your own, plus admins' entries shared with everyone.
The cookies and passwords are write-only: responses only say whether they are set."""
from __future__ import annotations

import asyncio
import logging
import tempfile

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import sitelogins
from ..auth import MEMBER
from ..db import now
from ..sources import Quality, SourceError, source_for
from .deps import client_name, current_user, svc

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)


class LoginBody(BaseModel):
    name: str | None = None
    domains: str | list[str] | None = None
    cookies: str | None = None          # cookies.txt or a Cookie header line; leave out to keep the saved ones
    username: str | None = None
    password: str | None = None         # leave out to keep the saved one
    clear_cookies: bool = False
    clear_password: bool = False
    shared: bool | None = None          # admins: used for everyone


def _public(r: dict, user: dict) -> dict:
    return {"id": r["id"], "name": r["name"], "domains": r["domains"].split(), "shared": bool(r["shared"]),
            "mine": r["user_id"] == user["id"], "owner": r.get("owner") or "",
            "can_edit": r["user_id"] == user["id"] or bool(user["is_admin"] and r["shared"]),
            "cookies_count": sitelogins.count_cookies(r["cookies"]), "username": r["username"],
            "has_password": bool(r["password"]), "updated_at": r["updated_at"]}


def _row(request: Request, lid: int, edit: bool = True) -> dict:
    user = current_user(request)
    r = svc(request).db.one("SELECT * FROM site_logins WHERE id=?", [lid])
    mine = r is not None and r["user_id"] == user["id"]
    if r is None or not (mine or r["shared"]) or (edit and not mine and not user["is_admin"]):
        raise HTTPException(404, "No such sign-in")
    return r


def _domains(value) -> list[str]:
    text = " ".join(value) if isinstance(value, list) else value or ""
    try:
        return sitelogins.normalize_domains(text)
    except sitelogins.SiteLoginError as e:
        raise HTTPException(400, str(e))


def _cookies(text: str, domains: list[str]) -> str:
    try:
        return sitelogins.parse_cookies(text, domains)[0]
    except sitelogins.SiteLoginError as e:
        raise HTTPException(400, str(e))


@router.get("/site-logins", dependencies=[MEMBER])
async def list_logins(request: Request):
    user = current_user(request)
    rows = svc(request).db.all(
        "SELECT s.*, u.username AS owner FROM site_logins s LEFT JOIN users u ON u.id = s.user_id "
        "WHERE s.user_id=? OR s.shared=1 ORDER BY s.user_id<>? , lower(s.name)", [user["id"], user["id"]])
    return [_public(r, user) for r in rows]


@router.post("/site-logins", dependencies=[MEMBER])
async def create_login(request: Request, body: LoginBody):
    user, db = current_user(request), svc(request).db
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "Give the sign-in a name")
    if body.shared and not user["is_admin"]:
        raise HTTPException(403, "Only an admin can share a sign-in with everyone")
    domains = _domains(body.domains)
    cookies = _cookies(body.cookies or "", domains)
    if not (cookies or body.username or body.password):
        raise HTTPException(400, "Give cookies, or a username and password")
    lid = db.insert("site_logins", {
        "user_id": user["id"], "shared": int(bool(body.shared)), "name": name[:100], "domains": " ".join(domains),
        "cookies": cookies, "username": (body.username or "").strip(), "password": body.password or "",
        "created_at": now(), "updated_at": now()})
    log.info("%s added site sign-in %s '%s' for %s%s", client_name(request), lid, name, " ".join(domains),
             " (shared)" if body.shared else "")
    return _public(db.one("SELECT * FROM site_logins WHERE id=?", [lid]), user)


@router.patch("/site-logins/{lid}", dependencies=[MEMBER])
async def update_login(request: Request, lid: int, body: LoginBody):
    user, db = current_user(request), svc(request).db
    r = _row(request, lid)
    ch: dict = {}
    if body.name is not None:
        if not body.name.strip():
            raise HTTPException(400, "Give the sign-in a name")
        ch["name"] = body.name.strip()[:100]
    domains = _domains(body.domains) if body.domains is not None else r["domains"].split()
    if body.domains is not None:
        ch["domains"] = " ".join(domains)
    if body.clear_cookies:
        ch["cookies"] = ""
    elif body.cookies:
        ch["cookies"] = _cookies(body.cookies, domains)
    if body.username is not None:
        ch["username"] = body.username.strip()
    if body.clear_password:
        ch["password"] = ""
    elif body.password:
        ch["password"] = body.password
    if body.shared is not None:
        if not user["is_admin"]:
            raise HTTPException(403, "Only an admin can share a sign-in with everyone")
        ch["shared"] = int(body.shared)
    if ch:
        ch["updated_at"] = now()
        db.update("site_logins", lid, ch)
        log.info("%s changed site sign-in %s '%s' (%s)", client_name(request), lid, ch.get("name", r["name"]),
                 ", ".join(k for k in ch if k != "updated_at"))
    return _public(db.one("SELECT * FROM site_logins WHERE id=?", [lid]), user)


@router.delete("/site-logins/{lid}", dependencies=[MEMBER])
async def delete_login(request: Request, lid: int):
    r = _row(request, lid)
    svc(request).db.run("DELETE FROM site_logins WHERE id=?", [lid])
    log.info("%s deleted site sign-in %s '%s'", client_name(request), lid, r["name"])
    return {"ok": True}


@router.post("/site-logins/{lid}/test", dependencies=[MEMBER])
async def test_login(request: Request, lid: int, url: str):
    """Look up a link with this sign-in (no download): does it still work?"""
    r = _row(request, lid, edit=False)
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Link must start with http:// or https://")
    auth = sitelogins.SiteLogin(name=r["name"], domains=r["domains"].split(), cookies=r["cookies"],
                                username=r["username"], password=r["password"], id=r["id"])
    if not auth.matches(url):   # never send the sign-in (a shared one is an admin's) to another site
        raise HTTPException(400, f"This link is not on the sign-in's sites ({', '.join(auth.domains)})")
    with tempfile.TemporaryDirectory() as work:
        try:
            res = await asyncio.to_thread(source_for(url).resolve, url, Quality(), work, auth=auth)
        except SourceError as e:
            return {"ok": False, "error": str(e), "matches": True}
        finally:
            auth.cleanup()
    return {"ok": True, "title": res.title, "matches": True}
