"""Users, passwords, sessions, API tokens and the three access levels used by the API routes.

Levels (every /api route uses exactly one, see tests/test_auth.py):
  viewer  signed in, or a guest when the guest_access setting is on: browse and play
  member  any signed-in user: everything except administration
  admin   admin users: settings, TVs, updates, logs, restart, users
"""
from __future__ import annotations

import hashlib
import json
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, Request

from .db import DB, now

COOKIE = "ctv_session"
COOKIE_MAX_AGE = 365 * 24 * 3600
MIN_PASSWORD = 6
_SCRYPT = (2 ** 14, 8, 1)   # n, r, p: ~16 MB, ~50 ms


class AuthError(ValueError):
    """A user-facing problem with an account operation (bad name, last admin, ...)."""


# -- passwords ------------------------------------------------------------------------------------
def hash_password(password: str) -> str:
    n, r, p = _SCRYPT
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024)
    return f"scrypt${n}${r}${p}${salt.hex()}${h.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, h = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


def _check_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise AuthError(f"Password must have at least {MIN_PASSWORD} characters")


# -- users ----------------------------------------------------------------------------------------
# Per-user preferences (users.prefs, JSON) and their defaults.
DEFAULT_PREFS = {"show_stream_placeholders": True}   # list videos played without saving in the library


def prefs(u: dict) -> dict:
    try:
        stored = json.loads(u.get("prefs") or "{}")
    except ValueError:
        stored = {}
    return {k: stored.get(k, v) if isinstance(stored.get(k, v), type(v)) else v for k, v in DEFAULT_PREFS.items()}


def set_prefs(db, user_id: int, values: dict) -> dict:
    """Merge known preferences (wrong type → AuthError) into the user's; returns all of them."""
    u = db.one("SELECT * FROM users WHERE id=?", [user_id])
    cur = prefs(u)
    for k, v in values.items():
        if k not in DEFAULT_PREFS:
            raise AuthError(f"Unknown preference: {k}")
        if not isinstance(v, type(DEFAULT_PREFS[k])):
            raise AuthError(f"Wrong value for {k}")
        cur[k] = v
    db.run("UPDATE users SET prefs=? WHERE id=?", [json.dumps(cur), user_id])
    return cur


def public_user(u: dict, with_token: bool = False) -> dict:
    out = {"id": u["id"], "username": u["username"], "is_admin": bool(u["is_admin"]),
           "created_at": u["created_at"], "last_login": u["last_login"], "prefs": prefs(u)}
    if with_token:
        out["api_token"] = u["api_token"]
    return out


def user_count(db: DB) -> int:
    return db.one("SELECT COUNT(*) n FROM users")["n"]


def get_user(db: DB, user_id: int) -> dict | None:
    return db.one("SELECT * FROM users WHERE id=?", [user_id])


def find_user(db: DB, username: str) -> dict | None:
    return db.one("SELECT * FROM users WHERE username=?", [(username or "").strip()])


def create_user(db: DB, username: str, password: str, is_admin: bool = False) -> dict:
    username = (username or "").strip()
    if not username or len(username) > 40 or any(c in username for c in "()<>\"'\n\r\t"):
        raise AuthError("Username must be 1–40 characters, without ( ) < > or quotes")
    _check_password(password)
    with db.lock:
        if find_user(db, username):
            raise AuthError(f"User {username} already exists")
        uid = db.insert("users", {"username": username, "password_hash": hash_password(password),
                                  "is_admin": int(is_admin), "api_token": new_api_token(), "created_at": now()})
    return get_user(db, uid)


def set_password(db: DB, user_id: int, password: str, keep_session: str | None = None) -> None:
    """Change a password and sign the user out everywhere (except keep_session, the caller's own cookie)."""
    _check_password(password)
    db.update("users", user_id, {"password_hash": hash_password(password)})
    db.run("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", [user_id, _hash(keep_session or "")])


def _admins_besides(db: DB, user_id: int) -> int:
    return db.one("SELECT COUNT(*) n FROM users WHERE is_admin=1 AND id<>?", [user_id])["n"]


def set_admin(db: DB, user_id: int, is_admin: bool) -> None:
    with db.lock:
        if not is_admin and not _admins_besides(db, user_id):
            raise AuthError("CTV needs at least one admin")
        db.update("users", user_id, {"is_admin": int(is_admin)})


def delete_user(db: DB, user_id: int) -> None:
    with db.lock:
        u = get_user(db, user_id)
        if u and u["is_admin"] and not _admins_besides(db, user_id):
            raise AuthError("CTV needs at least one admin")
        db.run("DELETE FROM users WHERE id=?", [user_id])


def new_api_token() -> str:
    return "ctv_" + secrets.token_urlsafe(24)


def regenerate_api_token(db: DB, user_id: int) -> str:
    token = new_api_token()
    db.update("users", user_id, {"api_token": token})
    return token


# -- sessions -------------------------------------------------------------------------------------
def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(db: DB, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    ts = now()
    db.insert("sessions", {"token_hash": _hash(token), "user_id": user_id, "created_at": ts, "last_seen": ts})
    db.run("UPDATE users SET last_login=? WHERE id=?", [ts, user_id])
    return token


def delete_session(db: DB, token: str) -> None:
    db.run("DELETE FROM sessions WHERE token_hash=?", [_hash(token)])


def _session_user(db: DB, token: str) -> dict | None:
    h = _hash(token)
    u = db.one("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?", [h])
    if u:   # touch at most once a minute
        stale = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds")
        db.run("UPDATE sessions SET last_seen=? WHERE token_hash=? AND last_seen<?", [now(), h, stale])
    return u


def _token_user(db: DB, token: str) -> dict | None:
    return db.one("SELECT * FROM users WHERE api_token=?", [token]) if token else None


async def resolve_user(request: Request) -> dict | None:
    """The signed-in user: session cookie, then API token (Bearer / X-CTV-Token header, ?token=, form field)."""
    if "ctv_user" in request.scope:
        return request.scope["ctv_user"]
    db: DB = request.app.state.svc.db
    user = None
    if cookie := request.cookies.get(COOKIE):
        user = _session_user(db, cookie)
    if user is None:
        auth = request.headers.get("authorization", "")
        token = (auth[7:].strip() if auth.lower().startswith("bearer ") else "") \
            or request.headers.get("x-ctv-token", "") or request.query_params.get("token", "")
        if not token and request.headers.get("content-type", "").startswith(
                ("application/x-www-form-urlencoded", "multipart/form-data")):
            token = str((await request.form()).get("token") or "")   # Starlette caches the parsed form
        user = _token_user(db, token.strip())
    request.scope["ctv_user"] = user
    return user


# -- FastAPI dependencies -------------------------------------------------------------------------
def _deny(user: dict | None) -> None:
    if user is None:
        raise HTTPException(401, "Sign in first")
    raise HTTPException(403, "Only an admin can do this")


async def require_viewer(request: Request) -> dict | None:
    user = await resolve_user(request)
    if user is None and not request.app.state.svc.db.settings()["guest_access"]:
        _deny(None)
    request.state.user = user
    return user


async def require_member(request: Request) -> dict:
    user = await resolve_user(request)
    if user is None:
        _deny(None)
    request.state.user = user
    return user


async def require_admin(request: Request) -> dict:
    user = await resolve_user(request)
    if user is None or not user["is_admin"]:
        _deny(user)
    request.state.user = user
    return user


LEVELS = {require_viewer: "viewer", require_member: "member", require_admin: "admin"}
VIEWER = Depends(require_viewer)
MEMBER = Depends(require_member)
ADMIN = Depends(require_admin)
