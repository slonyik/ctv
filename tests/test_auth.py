"""Sign-in, roles, guest mode, API tokens, and that every /api route has an access level."""
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from conftest import ADMIN
from ctv import auth
from ctv.config import Config
from ctv.db import now
from ctv.main import create_app

USER = {"username": "kid", "password": "kid-pass-1"}


@pytest.fixture
def app(tmp_path):
    return create_app(Config(data_dir=tmp_path / "data"))


@pytest.fixture
def admin(app):
    with TestClient(app) as c:
        assert c.get("/api/auth/status").json()["needs_setup"] is True
        assert c.post("/api/auth/setup", json=ADMIN).status_code == 200
        yield c


def _client(app, creds=None):
    c = TestClient(app)
    if creds:
        assert c.post("/api/auth/login", json=creds).status_code == 200
    return c


@pytest.fixture
def user(app, admin):
    assert admin.post("/api/users", json=USER).status_code == 200
    return _client(app, USER)


def _add_video(app, tmp_path, owner: str | None = None) -> int:
    db = app.state.svc.db
    f = app.state.svc.cfg.media_dir / "clip.mp4"
    f.write_bytes(b"\0" * 1000)
    owner_id = db.one("SELECT id FROM users WHERE username=?", [owner])["id"] if owner else None
    return db.insert("videos", {"url": "https://example.test/v", "title": "Clip", "path": "clip.mp4", "status": "done",
                                "created_at": now(), "submitted_by": owner or "admin", "owner_id": owner_id})


def test_password_hashing():
    h = auth.hash_password("secret-1")
    assert h.startswith("scrypt$") and "secret-1" not in h
    assert auth.verify_password("secret-1", h) and not auth.verify_password("secret-2", h)
    assert not auth.verify_password("x", "garbage")


def test_setup_once_login_logout(app, admin):
    assert admin.post("/api/auth/setup", json={"username": "x", "password": "another1"}).status_code == 409
    me = admin.get("/api/auth/status").json()
    assert me["needs_setup"] is False and me["user"]["username"] == "admin" and me["user"]["is_admin"]
    assert me["user"]["api_token"].startswith("ctv_")

    anon = _client(app)
    assert anon.get("/api/videos").status_code == 401
    assert anon.post("/api/auth/login", json={**ADMIN, "password": "wrong"}).status_code == 401
    assert anon.post("/api/auth/login", json={"username": "ADMIN", "password": ADMIN["password"]}).status_code == 200
    assert anon.get("/api/videos").status_code == 200        # username is case-insensitive
    assert anon.post("/api/auth/logout").status_code == 200
    assert anon.get("/api/videos").status_code == 401


def test_user_role(app, admin, user, tmp_path):
    for method, path, body in [("put", "/api/settings", {"max_height": 720}), ("get", "/api/users", None),
                               ("get", "/api/updates", None), ("get", "/api/logs", None),
                               ("post", "/api/system/restart", {"confirm": "RESTART"}), ("post", "/api/tvs", {"ip": "1.2.3.4"}),
                               ("get", "/api/config/export", None), ("post", "/api/users", USER)]:
        r = getattr(user, method)(path, **({"json": body} if body else {}))
        assert r.status_code == 403, (path, r.status_code)
    vid = _add_video(app, tmp_path, owner="kid")
    assert user.get("/api/settings").status_code == 200
    assert user.patch(f"/api/videos/{vid}", json={"title": "Renamed"}).json()["title"] == "Renamed"
    assert user.post("/api/folders", json={"name": "Kids"}).status_code == 200
    assert user.delete(f"/api/videos/{vid}").status_code == 200


def test_guest_mode(app, admin, tmp_path):
    vid = _add_video(app, tmp_path)
    anon = _client(app)
    assert anon.get("/api/videos").status_code == 401
    assert admin.put("/api/settings", json={"guest_access": True}).json()["guest_access"] is True
    st = anon.get("/api/auth/status").json()
    assert st["guest_access"] is True and st["user"] is None
    assert anon.get("/api/videos").json()["total"] == 1
    assert anon.get(f"/api/videos/{vid}").status_code == 200
    assert anon.post("/api/tv/on").status_code == 409             # allowed, but no TV is saved
    assert anon.post("/api/videos/bulk", json={"action": "queue", "ids": [vid]}).status_code == 409   # same
    assert anon.post("/api/videos/bulk", json={"action": "delete", "ids": [vid]}).status_code == 401
    assert anon.delete(f"/api/videos/{vid}").status_code == 401
    assert anon.post("/api/submit", json={"url": "https://example.test/x"}).status_code == 401
    assert anon.put("/api/settings", json={"guest_access": False}).status_code == 401
    assert app.state.svc.db.video(vid) is not None


def test_api_token(app, admin, user):
    token = user.get("/api/auth/status").json()["user"]["api_token"]
    anon = _client(app)
    for kw in ({"headers": {"Authorization": f"Bearer {token}"}}, {"headers": {"X-CTV-Token": token}},
               {"params": {"token": token}}):
        assert anon.get("/api/jobs", **kw).status_code == 200, kw
    assert anon.post("/api/tv/on", params={"token": token}).status_code == 409    # signed in; no TV saved
    # form field, as phone share shortcuts send it; the submission is attributed to the token's owner
    r = anon.post("/api/submit/form", data={"url": "notaurl", "token": token})
    assert r.status_code == 400   # signed in, the URL is refused
    assert anon.post("/api/submit/form", data={"url": "notaurl", "token": "nope"}).status_code == 401
    # regenerate: the old token stops working
    new = user.post("/api/auth/token").json()["api_token"]
    assert new != token
    assert anon.get("/api/jobs", params={"token": token}).status_code == 401
    assert anon.get("/api/jobs", params={"token": new}).status_code == 200


def test_admin_guards_and_password_change(app, admin, user):
    me = admin.get("/api/auth/status").json()["user"]
    assert admin.delete(f"/api/users/{me['id']}").status_code == 400            # last admin
    assert admin.patch(f"/api/users/{me['id']}", json={"is_admin": False}).status_code == 400
    kid = next(u for u in admin.get("/api/users").json() if u["username"] == "kid")
    assert admin.patch(f"/api/users/{kid['id']}", json={"is_admin": True}).json()["is_admin"] is True
    assert admin.patch(f"/api/users/{me['id']}", json={"is_admin": False}).status_code == 200   # kid is admin now
    assert admin.get("/api/users").status_code == 403
    assert admin.post("/api/users", json={"username": "kid", "password": "whatever1"}).status_code == 403
    assert user.post("/api/users", json={"username": "Kid", "password": "whatever1"}).status_code == 400   # exists
    assert user.post("/api/users", json={"username": "x", "password": "short"}).status_code == 400

    # changing a password keeps this session and ends the others
    other = _client(app, USER)
    assert user.put("/api/auth/password", json={"current": "wrong", "new": "brand-new-1"}).status_code == 400
    assert user.put("/api/auth/password", json={"current": USER["password"], "new": "brand-new-1"}).status_code == 200
    assert user.get("/api/jobs").status_code == 200
    assert other.get("/api/jobs").status_code == 401
    # deleting a user ends their sessions
    assert user.delete(f"/api/users/{me['id']}").status_code == 200
    assert admin.get("/api/jobs").status_code == 401


def test_media_needs_no_sign_in(app, admin, tmp_path):
    vid = _add_video(app, tmp_path)
    anon = _client(app)
    assert anon.get(f"/media/{vid}").status_code == 200       # the TV fetches these without a session
    assert anon.get("/").status_code == 200
    assert anon.get("/api/health").json()["boot_id"]           # Docker HEALTHCHECK and the updater's self-test


PUBLIC = {"/api/auth/status", "/api/auth/setup", "/api/auth/login", "/api/health"}


def test_every_api_route_has_one_access_level(app):
    missing = []
    for r in app.routes:
        if not isinstance(r, APIRoute) or not r.path.startswith("/api"):
            continue
        levels = [auth.LEVELS[d.call] for d in r.dependant.dependencies if d.call in auth.LEVELS]
        if r.path in PUBLIC:
            assert not levels, r.path
        elif len(levels) != 1:
            missing.append(f"{sorted(r.methods)} {r.path}: {levels}")
    assert not missing, "routes without exactly one access level:\n" + "\n".join(missing)
