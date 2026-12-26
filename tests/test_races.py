"""Things that change while something else is under way: power off while a play waits for its download, a seek
while switching from the stream to the file, a folder move or a privacy change while finalizing, and the viewer
of a video found under another link."""
import asyncio
import subprocess
import time

import pytest

from ctv import media
from ctv import pipeline as pipeline_mod
from ctv import tagging
from ctv.config import Config
from ctv.db import DB, now
from ctv.events import EventBus
from ctv.pipeline import Job, JobManager
from ctv.player import PlayerManager
from ctv.sources.base import Resolved
from test_pipeline import FakeSource, client, clip, wait_done  # noqa: F401  (fixtures)


class Target:
    capabilities = frozenset({"power_off"})

    def __init__(self):
        self.reqs, self.offs, self.wakes = [], 0, 0

    async def play(self, req): self.reqs.append(req)
    async def stop(self): pass
    async def notify(self, m): pass
    async def power_off(self): self.offs += 1
    async def wake(self): self.wakes += 1
    async def status(self): return {"state": "PLAYING", "uri": self.reqs[-1].url if self.reqs else ""}
    async def close(self): pass


@pytest.fixture
def pm(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    db = DB(cfg.db_path)
    db.set_settings({"auto_wake": False, "notify_on_tv": False})
    jm = JobManager(cfg, db, EventBus())
    pm = PlayerManager(cfg, db, jm.bus, jm)
    tv_id = db.insert("tvs", {"name": "TV", "ip": "127.0.0.1"})
    pm._targets[tv_id] = Target()
    return pm, tv_id


# -- CTV-06 -----------------------------------------------------------------------------------------------------
def test_power_off_while_a_play_waits_for_its_download_does_not_start_it(pm):
    pm, tv_id = pm
    db, target = pm.db, pm._targets[tv_id]
    vid = db.insert("videos", {"url": "https://x.test", "title": "V", "status": "downloading", "created_at": now()})
    other = db.insert("videos", {"url": "https://x.test/2", "title": "Q", "status": "done", "path": "q.mp4",
                                 "duration": 60, "created_at": now()})
    job = Job(video_id=vid, url="https://x.test", action="stream", tv_id=tv_id, state="downloading")
    pm.jobs.jobs[vid] = job

    async def go():
        s = pm.session(tv_id)
        s.waiting, s.queue = vid, [other]
        waiter = asyncio.create_task(pm._play_when_downloaded(tv_id, vid, job))
        await asyncio.sleep(0)
        await pm.control(tv_id, "power_off")
        db.update("videos", vid, {"status": "done", "path": "v.mp4"})
        job.state = "done"
        job.done.set()
        await waiter
        assert s.waiting is None and s.current is None and s.queue == [other]   # the queue is kept
        assert target.reqs == [] and target.offs == 1 and target.wakes == 0
        await pm.play_video(tv_id, other)                                       # playing by hand still works
        assert target.reqs[-1].url.endswith(f"/media/{other}.mp4")
        s.monitor.cancel()
    asyncio.run(go())


# -- CTV-08 -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("seek,start,end,expect", [
    (0, 0, 0, 0), (15, 0, 0, 15), (120, 0, 0, 120), (230, 0, 0, 230),
    (5, 20, 200, 20),      # before the start point: the start point
    (230, 20, 200, 200),   # after the end point: the end point
    (100, 20, 200, 100),
])
def test_seek_while_switching_from_the_stream_to_the_file_starts_there(pm, seek, start, end, expect):
    pm, tv_id = pm
    db, target = pm.db, pm._targets[tv_id]
    db.set_settings({"resume_playback": True})
    vid = db.insert("videos", {"url": "https://x.test", "title": "V", "status": "done", "path": "v.mp4", "duration": 240,
                               "play_start": start or None, "play_end": end or None, "resume_position": 90,
                               "created_at": now()})

    async def go():
        s = pm.session(tv_id)
        s.current, s.current_kind = vid, "stream"
        await pm.control(tv_id, "seek", seek)
        assert target.reqs[-1].start_at == expect
        for t in [s.monitor, *asyncio.all_tasks()]:
            if t and t is not asyncio.current_task():
                t.cancel()
    asyncio.run(go())


def test_ordinary_resume_is_unchanged(pm):
    pm, tv_id = pm
    db, target = pm.db, pm._targets[tv_id]
    vid = db.insert("videos", {"url": "https://x.test", "title": "V", "status": "done", "path": "v.mp4", "duration": 240,
                               "resume_position": 15, "created_at": now()})

    async def go():
        await pm.play_video(tv_id, vid, resume=True)
        assert target.reqs[-1].start_at == 0          # the first 30 s: starts from the beginning, as before
        db.update("videos", vid, {"resume_position": 90})
        await pm.play_video(tv_id, vid, resume=True)
        assert target.reqs[-1].start_at == 90
        pm.session(tv_id).monitor.cancel()
    asyncio.run(go())


# -- CTV-07 -----------------------------------------------------------------------------------------------------
def test_a_video_found_under_another_link_plays_for_the_one_who_asked(client, monkeypatch):  # noqa: F811
    c = client
    svc = c.app.state.svc
    first = c.post("/api/submit", json={"url": "https://example.test/v/7", "action": "download"}).json()
    wait_done(c, first["video_id"])
    seen = []

    async def on_ready(job, existing=False):
        seen.append((job.video_id, job.owner_id, existing))
    svc.jobs.on_ready = on_ready
    svc.db.insert("tvs", {"name": "TV"})
    me_id = svc.db.one("SELECT id FROM users WHERE username='admin'")["id"]
    second = c.post("/api/submit", json={"url": "https://short.test/7", "action": "play"}).json()   # same source_id
    assert second["existing"] is False
    end = time.time() + 20
    while not seen and time.time() < end:
        time.sleep(0.1)
    assert seen == [(first["video_id"], me_id, True)]


# -- CTV-09 -----------------------------------------------------------------------------------------------------
@pytest.fixture
def finalizing(tmp_path, monkeypatch):
    """A download about to be finalized whose remux waits until `go` is set."""
    cfg = Config(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    db = DB(cfg.db_path)
    jm = JobManager(cfg, db, EventBus())
    uid = db.insert("users", {"username": "kid", "password_hash": "x", "api_token": "t", "created_at": now()})
    vid = db.insert("videos", {"url": "https://x.test/v", "title": "Clip", "status": "finalizing", "folder": "Old",
                               "owner_id": uid, "created_at": now()})
    cache = cfg.cache_dir / f"{vid}.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=2",
                    "-c:v", "libx264", "-preset", "ultrafast", str(cache)], check=True)
    job = Job(video_id=vid, url="https://x.test/v", action="download", tv_id=None, state="finalizing", container="mp4")
    job.cache_path = cache
    jm.jobs[vid] = job
    gate = asyncio.Event()
    real = media.remux

    async def remux(src, dst):
        await gate.wait()
        return await real(src, dst)
    monkeypatch.setattr(media, "remux", remux)
    r = Resolved(source="fake", source_id="abc", url=job.url, title="Clip", duration=2)

    async def run(change):
        task = asyncio.create_task(jm._finalize(job, r))
        await asyncio.sleep(0.1)
        change()
        gate.set()
        await task
    return jm, vid, uid, run


def files(cfg):
    return sorted(str(p.relative_to(cfg.media_dir)) for p in cfg.media_dir.rglob("*") if p.is_file())


def test_folder_move_while_finalizing_is_kept(finalizing):
    jm, vid, _, run = finalizing
    asyncio.run(run(lambda: jm.move_video(vid, "New/Place")))
    v = jm.db.video(vid)
    assert v["status"] == "done" and v["folder"] == "New/Place" and v["path"].startswith("New/Place/")
    assert files(jm.cfg) == [v["path"]]
    assert {t["name"] for t in tagging.labels(jm.db, [vid])[vid]} >= set(tagging.folder_tags("New/Place"))


def test_made_private_while_finalizing_lands_in_the_private_folder(finalizing):
    jm, vid, uid, run = finalizing
    asyncio.run(run(lambda: jm.set_private(vid, True)))
    v = jm.db.video(vid)
    assert v["private"] and v["path"].startswith(f"{pipeline_mod.access.private_dir(uid)}/")
    assert files(jm.cfg) == [v["path"]]
    assert v["thumb"].startswith(f"{vid}-{v['media_key']}") and (jm.cfg.thumbs_dir / v["thumb"]).exists()
    assert not (jm.cfg.thumbs_dir / f"{vid}.jpg").exists()     # no guessable thumbnail of a private video


def test_deleted_while_finalizing_leaves_no_file(finalizing):
    jm, vid, _, run = finalizing
    asyncio.run(run(lambda: jm.db.run("DELETE FROM videos WHERE id=?", [vid])))
    assert files(jm.cfg) == [] and list(jm.cfg.thumbs_dir.iterdir()) == []
