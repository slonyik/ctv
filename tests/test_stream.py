"""Play without saving (action "stream"): placeholders, temporary file lifecycle, downloading later, hiding."""
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from ctv import pipeline as pipeline_mod
from ctv.config import Config
from ctv.main import create_app
from ctv.sources.base import Input, Resolved


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("src") / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=12",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-shortest", "-movflags", "frag_keyframe+empty_moov", str(path)], check=True)
    return path


class FakeSource:
    """…/slow/<n> links keep downloading for a long time after the clip (to stop them midway)."""
    def __init__(self, clip):
        self.clip = clip

    def resolve(self, url, quality, work_dir):
        n = url.rsplit("/", 1)[-1]
        cmd = ["sh", "-c", f'cat "{self.clip}"; sleep 30'] if "/slow/" in url else ["cat", str(self.clip)]
        return Resolved(source="fake", source_id=n, url=url, title=f"Clip {n}", duration=12, height=180,
                        vcodec="avc1", acodec="mp4a", inputs=[Input(cmd=cmd)])


@pytest.fixture
def client(tmp_path, clip, monkeypatch, signin):
    monkeypatch.setattr(pipeline_mod, "source_for", lambda url: FakeSource(clip))
    with TestClient(create_app(Config(data_dir=tmp_path / "data"))) as c:
        signin(c)
        yield c


def jobs(c):
    return c.app.state.svc.jobs


def wait_status(c, vid, statuses, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        v = c.get(f"/api/videos/{vid}").json()
        if v.get("status") in statuses:
            return v
        time.sleep(0.2)
    raise AssertionError(f"timeout waiting for {statuses}")


def media_files(c):
    return [p for p in c.app.state.svc.cfg.media_dir.rglob("*") if p.is_file()]


def stream(c, url):
    r = c.post("/api/submit", json={"url": url, "action": "stream"})
    assert r.status_code == 200, r.text
    return r.json()["video_id"]


def test_stream_leaves_a_placeholder_and_deletes_the_file_when_released(client):
    c = client
    vid = stream(c, "https://example.com/v/a")
    v = wait_status(c, vid, ("linked", "failed"))
    assert v["status"] == "linked" and v["stream_only"] == 1 and not v["path"] and v["filesize"] is None
    assert v["thumb"] and v["duration"]
    assert media_files(c) == []
    job = jobs(c).jobs[vid]
    assert job.cache_path.exists()              # kept for the TV (seekable) until playback ends
    assert c.get(f"/stream/{vid}.ts").status_code == 200
    c.portal.call(jobs(c).release_stream, vid)
    assert not job.cache_path.exists()
    assert c.get(f"/api/videos/{vid}").json()["status"] == "linked"
    # not counted as library space
    assert c.get("/api/videos").json()["total_bytes"] == 0


def test_release_while_downloading_keeps_a_placeholder(client):
    c = client
    vid = stream(c, "https://example.com/slow/b")
    end = time.time() + 30
    while not (vid in jobs(c).jobs and jobs(c).jobs[vid].ready.is_set()):
        assert time.time() < end
        time.sleep(0.2)
    job = jobs(c).jobs[vid]
    c.portal.call(jobs(c).release_stream, vid)
    v = wait_status(c, vid, ("linked", "failed", "cancelled"))
    assert v["status"] == "linked" and not v["error"]
    end = time.time() + 10
    while job.cache_path.exists():
        assert time.time() < end
        time.sleep(0.1)


def test_unplayed_stream_is_released_by_the_safety_net(client, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "STREAM_CHECK_SECONDS", 0.2)
    c = client
    vid = stream(c, "https://example.com/v/c")
    wait_status(c, vid, ("linked",))
    job = jobs(c).jobs[vid]
    end = time.time() + 10
    while job.cache_path.exists():
        assert time.time() < end
        time.sleep(0.1)
    assert job.released


def test_same_link_reuses_the_placeholder_and_download_keeps_it(client):
    c = client
    vid = stream(c, "https://example.com/v/d")
    wait_status(c, vid, ("linked",))
    c.portal.call(jobs(c).release_stream, vid)
    again = c.portal.call(lambda: jobs(c).submit("https://example.com/v/d", "stream", owner_id=1))
    assert again == {"video_id": vid, "existing": True}      # no second row (the API then plays it on a TV)
    r = c.post("/api/submit", json={"url": "https://example.com/v/d", "action": "download"})
    assert r.json()["video_id"] == vid
    v = wait_status(c, vid, ("done", "failed"))
    assert v["status"] == "done" and v["stream_only"] == 0 and v["path"]
    assert len(c.get("/api/videos").json()["items"]) == 1


def test_download_button_keeps_a_finished_stream_from_its_temporary_file(client):
    c = client
    vid = stream(c, "https://example.com/v/e")
    wait_status(c, vid, ("linked",))
    assert c.post(f"/api/videos/{vid}/download").status_code == 200
    v = wait_status(c, vid, ("done", "failed"))
    assert v["status"] == "done" and v["stream_only"] == 0 and media_files(c)
    assert c.post(f"/api/videos/{vid}/download").status_code == 400   # already in the library


def test_hiding_placeholders_and_prefs(client):
    c = client
    vid = stream(c, "https://example.com/v/f")
    wait_status(c, vid, ("linked",))
    assert [v["id"] for v in c.get("/api/videos").json()["items"]] == [vid]
    assert c.get("/api/videos", params={"streams": "hide"}).json()["items"] == []
    assert c.get("/api/videos", params={"status": "linked"}).json()["total"] == 1
    assert c.get("/api/auth/status").json()["user"]["prefs"] == {"show_stream_placeholders": True}
    r = c.put("/api/auth/prefs", json={"show_stream_placeholders": False})
    assert r.status_code == 200 and r.json() == {"show_stream_placeholders": False}
    assert c.get("/api/auth/status").json()["user"]["prefs"]["show_stream_placeholders"] is False
    assert c.put("/api/auth/prefs", json={"nope": 1}).status_code == 400
    assert c.put("/api/auth/prefs", json={"show_stream_placeholders": "yes"}).status_code == 400


def test_restart_during_a_stream_keeps_a_placeholder(tmp_path):
    from ctv.db import DB, now
    cfg = Config(data_dir=tmp_path / "data")
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    db = DB(cfg.data_dir / "test.db")
    a = db.insert("videos", {"url": "u1", "status": "downloading", "stream_only": 1, "created_at": now()})
    b = db.insert("videos", {"url": "u2", "status": "downloading", "created_at": now()})
    pipeline_mod.JobManager(cfg, db, bus=None).recover_interrupted()
    assert db.video(a)["status"] == "linked" and db.video(b)["status"] == "failed"


def test_tv_plays_the_stream_stop_deletes_it_and_play_streams_again(client, monkeypatch):
    from test_trim import FakeTv
    from ctv import player as player_mod
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 0.1)
    c = client
    svc = c.app.state.svc
    tv_id = svc.db.insert("tvs", {"name": "Test TV"})
    fake = FakeTv()
    svc.player._targets[tv_id] = fake
    vid = c.post("/api/submit", json={"url": "https://example.com/v/g", "action": "stream", "tv_id": tv_id}).json()["video_id"]
    wait_status(c, vid, ("linked",))
    end = time.time() + 10
    while not fake.played:
        assert time.time() < end
        time.sleep(0.1)
    assert fake.played[0].endswith(f"/stream/{vid}.ts")
    job = svc.jobs.jobs[vid]
    assert job.cache_path.exists()
    assert c.post(f"/api/player/{tv_id}/stop").status_code == 200
    end = time.time() + 10
    while job.cache_path.exists():
        assert time.time() < end
        time.sleep(0.1)
    # ▶ on the placeholder: streamed again on the same row
    assert c.post(f"/api/player/{tv_id}/play/{vid}").status_code == 200
    end = time.time() + 30
    while len(fake.played) < 2:
        assert time.time() < end
        time.sleep(0.1)
    assert fake.played[1].endswith(f"/stream/{vid}.ts") and svc.jobs.jobs[vid] is not job
    assert wait_status(c, vid, ("linked",))["stream_only"] == 1
    assert media_files(c) == []


def _stuck_tv(c):
    """A TV like the LG on 2026-12-22: takes a growing stream's address but can't start it (Play fails after a
    while, it stays loading); complete (seekable) files play."""
    from test_trim import FakeTv
    from ctv.targets import TargetError

    class StuckOnGrowing(FakeTv):
        uri = ""

        async def play(self, req):
            self.uri = req.url
            if not req.seekable:
                self.played.append(req.url)
                self.state = "TRANSITIONING"
                raise TargetError("Error during async_call(), action: Play, upnp error: 501 (Action Failed)")
            await super().play(req)

        async def status(self):
            return {**await super().status(), "uri": self.uri}

    svc = c.app.state.svc
    tv_id = svc.db.insert("tvs", {"name": "Test TV"})
    fake = StuckOnGrowing()
    svc.player._targets[tv_id] = fake
    return svc, tv_id, fake


def until(cond, timeout=30):
    end = time.time() + timeout
    while not cond():
        assert time.time() < end, "timeout"
        time.sleep(0.1)


def test_tv_that_cant_start_a_growing_stream_plays_it_when_the_download_is_complete(client, monkeypatch):
    from ctv import player as player_mod
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 0.1)
    c = client
    svc, tv_id, fake = _stuck_tv(c)
    vid = c.post("/api/submit", json={"url": "https://example.com/v/h", "action": "stream", "tv_id": tv_id}).json()["video_id"]
    until(lambda: len(fake.played) >= 2)
    assert fake.played[0] == fake.played[1] and fake.played[1].endswith(f"/stream/{vid}.ts")
    assert fake.stops >= 1                                  # the stuck load was stopped, not retried for 60 s
    s = svc.player.session(tv_id)
    assert s.current == vid and s.waiting is None and s.current_kind == "file"   # the complete file: seekable
    assert wait_status(c, vid, ("linked",))["stream_only"] == 1


def test_stop_while_waiting_for_the_download_cancels_it(client, monkeypatch):
    from ctv import player as player_mod
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 0.1)
    c = client
    svc, tv_id, fake = _stuck_tv(c)
    vid = c.post("/api/submit", json={"url": "https://example.com/slow/i", "action": "stream", "tv_id": tv_id}).json()["video_id"]
    s = svc.player.session(tv_id)
    until(lambda: s.waiting == vid)
    assert c.get(f"/api/player/{tv_id}").json()["waiting"] == vid
    # the queue doesn't start something else over the waiting video
    other = svc.db.insert("videos", {"url": "u", "title": "Other", "status": "linked", "stream_only": 1,
                                     "created_at": "2026-01-01T00:00:00+00:00"})
    c.portal.call(svc.player.enqueue, tv_id, [other])
    assert s.queue == [other] and len(fake.played) == 1
    assert c.post(f"/api/player/{tv_id}/stop").status_code == 200
    assert s.waiting is None
    v = wait_status(c, vid, ("linked",))                  # the download stopped: nothing to keep
    assert not v["error"] and len(fake.played) == 1
