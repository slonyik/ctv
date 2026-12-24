"""End-to-end pipeline test without network: a fake Source feeds a locally generated clip."""
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from ctv import pipeline as pipeline_mod
from ctv.config import Config
from ctv.main import create_app
from ctv.sources.base import Input, Resolved


@pytest.fixture(scope="module", params=["fragmented", "moov-at-end"])
def clip(request, tmp_path_factory):
    """fragmented MP4 (like YouTube DASH) streams through a pipe; a plain MP4 with the index
    at the end can't, and exercises the download-to-disk-first fallback."""
    path = tmp_path_factory.mktemp("src") / "clip.mp4"
    flags = ["-movflags", "frag_keyframe+empty_moov"] if request.param == "fragmented" else []
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:duration=12",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-shortest", *flags, str(path)], check=True)
    return path


class FakeSource:
    name = "fake"

    def __init__(self, clip):
        self.clip = clip

    def can_handle(self, url):
        return True

    def resolve(self, url, quality, work_dir):
        n = url.rsplit("/", 1)[-1]
        return Resolved(source="fake", source_id=n, url=url, title=f"Test clip {n}", channel="Test channel",
                        upload_date="20240102", duration=12, height=360, vcodec="avc1", acodec="mp4a",
                        tags=["testing"], inputs=[Input(cmd=["cat", str(self.clip)])])


@pytest.fixture
def client(tmp_path, clip, monkeypatch, signin):
    monkeypatch.setattr(pipeline_mod, "source_for", lambda url: FakeSource(clip))
    cfg = Config(data_dir=tmp_path / "data")
    with TestClient(create_app(cfg)) as c:
        signin(c)
        yield c


def wait_done(c, vid, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        v = c.get(f"/api/videos/{vid}").json()
        if v["status"] in ("done", "failed"):
            return v
        time.sleep(0.2)
    raise AssertionError("timeout")


def test_download_finalize_and_library_ops(client):
    c = client
    r = c.post("/api/submit", json={"url": "https://example.test/v/1", "action": "download"}).json()
    v = wait_done(c, r["video_id"])
    assert v["status"] == "done", v["error"]
    assert v["width"] == 640 and v["height"] == 360 and abs(v["duration"] - 12) < 0.5
    assert v["vcodec"] == "h264" and v["acodec"] == "aac" and v["filesize"] > 0
    assert v["thumb"] and v["preview"].endswith(".webp")
    assert v["submitted_by"] == "admin"   # the signed-in user
    assert c.get(f"/thumbs/{v['thumb']}").status_code == 200
    assert c.get(f"/previews/{v['preview']}").status_code == 200

    # library file is served with byte ranges + DLNA headers
    m = c.get(f"/media/{v['id']}.mp4", headers={"Range": "bytes=0-99"})
    assert m.status_code == 206 and len(m.content) == 100
    assert "DLNA.ORG_OP=01" in m.headers["contentfeatures.dlna.org"]

    # same URL again → deduplicated
    assert c.post("/api/submit", json={"url": "https://example.test/v/1", "action": "download"}).json() == {"video_id": v["id"], "existing": True}

    # browser player list: finished files only, nothing changes; unknown/unfinished ids are counted as skipped
    b = c.post("/api/videos/bulk", json={"action": "browser", "ids": [999999, v["id"]]}).json()
    assert b["ids"] == [v["id"]] and b["skipped"] == 1
    assert c.post("/api/videos/bulk", json={"action": "browser", "filter": {}}).json()["ids"] == [v["id"]]

    # search, move, delete
    assert [x["id"] for x in c.get("/api/videos", params={"q": "clip"}).json()["items"]] == [v["id"]]
    c.post("/api/videos/bulk", json={"action": "move", "ids": [v["id"]], "folder": "Tests/Unit"})
    moved = c.get(f"/api/videos/{v['id']}").json()
    assert moved["folder"] == "Tests/Unit" and moved["path"].startswith("Tests/Unit/")
    assert c.get("/api/videos", params={"folder": "Tests/Unit"}).json()["total"] == 1
    assert c.get(f"/media/{v['id']}").status_code == 200
    c.post("/api/videos/bulk", json={"action": "delete", "filter": {"folder": "Tests/Unit"}})
    assert c.get("/api/videos").json()["total"] == 0
    assert c.get(f"/media/{v['id']}").status_code == 404


def test_play_without_tv_reports_error(client):
    r = client.post("/api/videos/bulk", json={"action": "play", "ids": []})
    assert r.status_code == 409 and "No TV" in r.json()["detail"]


def test_failed_download_surfaces_error(client, monkeypatch):
    class Broken(FakeSource):
        def resolve(self, url, quality, work_dir):
            r = super().resolve(url, quality, work_dir)
            r.inputs = [Input(cmd=["sh", "-c", "echo 'ERROR: video unavailable' >&2; exit 1"])]
            return r
    monkeypatch.setattr(pipeline_mod, "source_for", lambda url: Broken(None))
    r = client.post("/api/submit", json={"url": "https://example.test/v/broken", "action": "download"}).json()
    v = wait_done(client, r["video_id"])
    assert v["status"] == "failed" and "video unavailable" in v["error"]


def test_same_video_requested_while_downloading_is_not_downloaded_twice(client, clip, monkeypatch):
    class SlowSource(FakeSource):
        """Different URL forms of one video (same source_id); the download takes ~2 s."""
        def resolve(self, url, quality, work_dir):
            r = super().resolve(url, quality, work_dir)
            r.source_id = "same-video"
            r.inputs = [Input(cmd=["sh", "-c", f"sleep 2; cat '{self.clip}'"])]
            return r
    monkeypatch.setattr(pipeline_mod, "source_for", lambda url: SlowSource(clip))
    c = client
    first = c.post("/api/submit", json={"url": "https://example.test/watch?v=same", "action": "download"}).json()
    time.sleep(0.5)  # first is resolved and downloading now
    assert c.get(f"/api/videos/{first['video_id']}").json()["status"] == "downloading"
    second = c.post("/api/submit", json={"url": "https://short.test/same", "action": "download"}).json()
    assert second["existing"] is False      # different URL: only detected after resolving
    wait_done(c, first["video_id"])
    time.sleep(0.3)
    rows = c.get("/api/videos").json()["items"]
    assert [(v["id"], v["status"]) for v in rows] == [(first["video_id"], "done")]
    assert c.get(f"/api/videos/{second['video_id']}").status_code == 404
    assert c.get("/api/jobs").json() == []


def test_failed_input_does_not_leave_the_download_hanging(client, clip, monkeypatch):
    """One input fails before ffmpeg opens the next: that writer used to wait forever to open its FIFO
    ('Downloading 0%' for good)."""
    monkeypatch.setattr(pipeline_mod, "INPUT_GRACE_SECONDS", 0.5)

    class TwoInputs(FakeSource):
        def resolve(self, url, quality, work_dir):
            r = super().resolve(url, quality, work_dir)
            r.inputs = [Input(cmd=["sh", "-c", "echo 'HTTP Error 403: Forbidden' >&2; exit 1"]),
                        Input(cmd=["cat", str(self.clip)])]
            return r

    monkeypatch.setattr(pipeline_mod, "source_for", lambda url: TwoInputs(clip))
    vid = client.post("/api/submit", json={"url": "https://example.com/v/403", "action": "download"}).json()["video_id"]
    v = wait_done(client, vid, timeout=20)
    assert v["status"] == "failed" and "403" in v["error"]
