"""Private videos, owners and the private-space quota, end to end with the real pipeline (fake source)."""
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN
from ctv import pipeline as pipeline_mod
from ctv.config import Config
from ctv.main import create_app
from ctv.sources.base import Input, Resolved


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("src") / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=4",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-shortest", "-movflags", "frag_keyframe+empty_moov", str(path)], check=True)
    return path


class FakeSource:
    est_size = None

    def __init__(self, clip):
        self.clip = clip

    def resolve(self, url, quality, work_dir):
        n = url.rsplit("/", 1)[-1]
        return Resolved(source="fake", source_id=n, url=url, title=f"Clip {n}", duration=4, height=180,
                        vcodec="avc1", acodec="mp4a", est_size=FakeSource.est_size,
                        inputs=[Input(cmd=["cat", str(self.clip)])])


class Env:
    """One app; requests are made as a user by sending their API token (the client keeps no cookie)."""

    def __init__(self, c: TestClient):
        self.c = c
        self.tokens = {"admin": c.post("/api/auth/setup", json=ADMIN).json()["user"]["api_token"]}
        c.cookies.clear()
        for name in ("kid", "bob"):
            self.req("admin", "post", "/api/users", json={"username": name, "password": name + "-pass1"})
            c.post("/api/auth/login", json={"username": name, "password": name + "-pass1"})
            self.tokens[name] = c.get("/api/auth/status").json()["user"]["api_token"]
            c.cookies.clear()
        self.ids = {u["username"]: u["id"] for u in self.req("admin", "get", "/api/users").json()}

    def req(self, who, method, path, **kw):
        headers = {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}
        return getattr(self.c, method)(path, headers=headers, **kw)

    def submit(self, who, n, private=False):
        r = self.req(who, "post", "/api/submit", json={"url": f"https://example.test/v/{n}", "action": "download",
                                                       "private": private})
        assert r.status_code == 200, r.text
        return self.wait(r.json()["video_id"])

    def wait(self, vid):
        end = time.time() + 60
        while time.time() < end:
            v = self.req("admin", "get", f"/api/videos/{vid}").json()
            if v.get("status") in ("done", "failed"):
                return v
            time.sleep(0.1)
        raise AssertionError("timeout")

    def visible(self, who):
        return {v["id"] for v in self.req(who, "get", "/api/videos").json()["items"]}


@pytest.fixture
def env(tmp_path, clip, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "source_for", lambda url: FakeSource(clip))
    FakeSource.est_size = None
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as c:
        e = Env(c)
        e.app = app
        yield e


def test_private_video_is_only_for_owner_and_admins(env):
    v = env.submit("kid", 1, private=True)
    assert v["status"] == "done" and v["private"] and v["owner_id"] == env.ids["kid"]
    assert v["path"].startswith(f".private/{env.ids['kid']}/") and v["media_key"] in v["thumb"]
    vid = v["id"]
    assert vid in env.visible("kid") and vid in env.visible("admin")
    assert vid not in env.visible("bob")
    assert env.req("bob", "get", f"/api/videos/{vid}").status_code == 404
    assert env.req("bob", "post", "/api/videos/bulk", json={"action": "browser", "filter": {}}).json()["ids"] == []
    assert env.req("bob", "post", f"/api/player/1/play/{vid}").status_code == 404
    facets = env.req("bob", "get", "/api/facets").json()
    assert all(f["n"] == 0 or not f["value"].startswith(".private") for f in facets["folders"])
    assert not any(f["value"].startswith(".private") for f in env.req("admin", "get", "/api/folders").json())
    # files: the TV gets a key in the path; without it only a signed-in owner/admin may fetch the file
    assert env.req(None, "get", f"/media/{vid}").status_code == 404
    assert env.req("bob", "get", f"/media/{vid}").status_code == 404
    assert env.req("kid", "get", f"/media/{vid}").status_code == 200
    assert env.req(None, "get", f"/media/p/{v['media_key']}/{vid}.mp4").status_code == 200
    assert env.req(None, "get", f"/media/p/wrong/{vid}.mp4").status_code == 404
    assert env.req(None, "get", f"/thumbs/{vid}.jpg").status_code == 404       # not guessable
    assert env.req(None, "get", f"/thumbs/{v['thumb']}").status_code == 200
    # guests never see it either
    env.req("admin", "put", "/api/settings", json={"guest_access": True})
    assert vid not in env.visible(None)


def test_sharing_and_owner_rule(env):
    v = env.submit("kid", 2, private=True)
    vid = v["id"]
    assert env.req("bob", "patch", f"/api/videos/{vid}", json={"private": False}).status_code == 404
    r = env.req("kid", "patch", f"/api/videos/{vid}", json={"private": False}).json()
    assert r["private"] is False and not r["path"].startswith(".private") and r["thumb"] == f"{vid}.jpg"
    assert vid in env.visible("bob")
    assert env.req(None, "get", f"/media/{vid}").status_code == 200           # shared: open as before
    # shared, but still only kid's to change
    assert env.req("bob", "patch", f"/api/videos/{vid}", json={"title": "mine now"}).status_code == 403
    assert env.req("bob", "delete", f"/api/videos/{vid}").status_code == 403
    r = env.req("bob", "post", "/api/videos/bulk", json={"action": "delete", "ids": [vid]}).json()
    assert r["count"] == 0 and r["skipped"] == 1
    assert env.req("kid", "patch", f"/api/videos/{vid}", json={"title": "Kid's"}).json()["title"] == "Kid's"
    # private again: the file moves back, with a new key
    r = env.req("kid", "patch", f"/api/videos/{vid}", json={"private": True}).json()
    assert r["private"] and r["media_key"] != v["media_key"] and r["path"].startswith(".private/")
    assert env.req("kid", "patch", f"/api/videos/{vid}", json={"folder": "Films"}).status_code == 400
    # admins change anything; videos without an owner are admin-only until one is assigned
    legacy = env.submit("bob", 3)
    env.app.state.svc.db.update("videos", legacy["id"], {"owner_id": None})
    assert env.req("bob", "patch", f"/api/videos/{legacy['id']}", json={"pinned": True}).status_code == 403
    assert env.req("bob", "patch", f"/api/videos/{legacy['id']}", json={"owner_id": env.ids["bob"]}).status_code == 403
    assert env.req("admin", "patch", f"/api/videos/{legacy['id']}", json={"owner_id": env.ids["bob"]}).status_code == 200
    assert env.req("bob", "patch", f"/api/videos/{legacy['id']}", json={"pinned": True}).json()["pinned"] is True
    assert env.req("admin", "delete", f"/api/videos/{vid}").status_code == 200


def test_quota(env):
    db = env.app.state.svc.db
    db.update("users", env.ids["kid"], {"private_quota_mb": 1})                 # 1 MB
    v = env.submit("kid", 4, private=True)
    assert v["status"] == "done"
    db.update("videos", v["id"], {"filesize": 2 * 1024**2})                    # now over the limit
    r = env.req("kid", "post", "/api/submit", json={"url": "https://example.test/v/5", "private": True})
    assert r.status_code == 400 and "private space" in r.json()["detail"]
    st = env.req("kid", "get", "/api/auth/status").json()["user"]["private"]
    assert st == {"used": 2 * 1024**2, "limit": 1024**2, "originals": 0}
    # sharing frees the space; making it private again doesn't fit
    env.req("kid", "patch", f"/api/videos/{v['id']}", json={"private": False})
    r = env.req("kid", "patch", f"/api/videos/{v['id']}", json={"private": True})
    assert r.status_code == 400 and "private space" in r.json()["detail"]
    # a size known in advance that doesn't fit fails before downloading
    FakeSource.est_size = 5 * 1024**2
    v = env.submit("kid", 6, private=True)
    assert v["status"] == "failed" and "private space" in v["error"]
    # the admin can change a user's quota; -1 = back to the default (1 GB)
    assert env.req("admin", "patch", f"/api/users/{env.ids['kid']}", json={"private_quota_mb": -1}).status_code == 200
    kid = next(u for u in env.req("admin", "get", "/api/users").json() if u["username"] == "kid")
    assert kid["private"]["limit"] == 1024**3 and kid["private_quota_mb"] is None
    assert env.req("kid", "patch", f"/api/users/{env.ids['kid']}", json={"private_quota_mb": 9999}).status_code == 403


def test_no_reuse_of_someone_elses_private_copy_and_retention(env):
    a = env.submit("kid", 7, private=True)
    b = env.submit("bob", 7)                   # same link: bob gets his own shared copy
    assert b["id"] != a["id"] and not b["private"]
    c = env.submit("kid", 7)                   # a shared request reuses a copy kid can see: no new download
    assert c["id"] in (a["id"], b["id"])
    # retention never removes private videos
    db = env.app.state.svc.db
    db.update("videos", a["id"], {"filesize": 50 * 1024**3})
    db.update("videos", b["id"], {"filesize": 50 * 1024**3})
    env.req("admin", "put", "/api/settings", json={"retention_gb": 1})
    ids = {r["id"] for r in db.all("SELECT id FROM videos")}
    assert a["id"] in ids and b["id"] not in ids


def test_jobs_and_events_hide_private_downloads(env):
    bus = env.app.state.svc.bus
    users = {n: env.app.state.svc.db.one("SELECT * FROM users WHERE username=?", [n]) for n in ("kid", "bob", "admin")}
    qs = {n: bus.subscribe(u) for n, u in users.items()}
    qs["guest"] = bus.subscribe(None)
    bus.publish("job", {"video_id": 1, "title": "secret"}, only_for=users["kid"]["id"])
    assert qs["kid"].qsize() == 1 and qs["admin"].qsize() == 1
    assert qs["bob"].qsize() == 0 and qs["guest"].qsize() == 0
    job = env.app.state.svc.jobs
    from ctv.pipeline import Job
    job.jobs[99] = Job(video_id=99, url="u", action="download", tv_id=None, state="downloading",
                       owner_id=users["kid"]["id"], private=True)
    assert [j["video_id"] for j in env.req("kid", "get", "/api/jobs").json()] == [99]
    assert env.req("bob", "get", "/api/jobs").json() == []
    assert env.req("bob", "post", "/api/jobs/99/cancel").status_code == 404
    del job.jobs[99]


def test_deleting_a_user_deletes_their_private_videos(env):
    p = env.submit("kid", 8, private=True)
    s = env.submit("kid", 9)
    path = env.app.state.svc.cfg.media_dir / p["path"]
    assert path.exists()
    assert env.req("admin", "delete", f"/api/users/{env.ids['kid']}").status_code == 200
    db = env.app.state.svc.db
    assert db.video(p["id"]) is None and not path.exists()
    assert db.video(s["id"])["owner_id"] is None                               # shared one stays, admin-only


def test_retry_keeps_the_row_and_refuses_without_losing_it(env):
    db = env.app.state.svc.db
    db.update("users", env.ids["kid"], {"private_quota_mb": 1})
    FakeSource.est_size = 5 * 1024**2                         # too big: fails before downloading
    v = env.submit("kid", 6, private=True)
    assert v["status"] == "failed"
    env.req("kid", "post", f"/api/videos/{v['id']}/tags", json={"add": ["keep me"]})
    pl = env.req("kid", "post", "/api/playlists", json={"name": "Mine"}).json()["id"]
    env.req("kid", "post", "/api/videos/bulk", json={"action": "playlist", "ids": [v["id"]], "playlist_id": pl})
    # private space full: refused, and the video is still there
    full = env.submit("kid", 7)
    db.update("videos", full["id"], {"private": 1, "owner_id": env.ids["kid"], "filesize": 2 * 1024**2})
    r = env.req("kid", "post", f"/api/videos/{v['id']}/retry")
    assert r.status_code == 400 and "private space" in r.json()["detail"]
    assert db.one("SELECT status FROM videos WHERE id=?", [v["id"]])["status"] == "failed"
    # room again: the same video downloads, with its tags and playlist
    db.update("videos", full["id"], {"filesize": 1})
    FakeSource.est_size = None
    r = env.req("kid", "post", f"/api/videos/{v['id']}/retry")
    assert r.status_code == 200 and r.json()["video_id"] == v["id"]
    assert env.wait(v["id"])["status"] == "done"
    assert [t["name"] for t in env.req("kid", "get", f"/api/videos/{v['id']}").json()["labels"]] == ["keep me"]
    assert db.one("SELECT 1 FROM playlist_items WHERE playlist_id=? AND video_id=?", [pl, v["id"]])
