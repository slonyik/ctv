"""Playing a video that is still downloading waits for it without blocking the TV, and Stop cancels the wait."""
import asyncio

import pytest

from ctv.config import Config
from ctv.db import DB, now
from ctv.events import EventBus
from ctv.pipeline import Job, JobManager
from ctv.player import PlayerManager


class FakeTarget:
    capabilities = frozenset()

    def __init__(self):
        self.played = []

    async def play(self, req): self.played.append(req.url)
    async def stop(self): pass
    async def notify(self, m): pass
    async def status(self): return {"state": "PLAYING", "uri": self.played[-1] if self.played else ""}
    async def close(self): pass


@pytest.fixture
def setup(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    db = DB(cfg.db_path)
    db.set_settings({"auto_wake": False, "notify_on_tv": False})
    jm = JobManager(cfg, db, EventBus())
    pm = PlayerManager(cfg, db, jm.bus, jm)
    tv_id = db.insert("tvs", {"name": "TV", "ip": "127.0.0.1"})
    target = FakeTarget()
    pm._targets[tv_id] = target

    def video(status, path=""):
        return db.insert("videos", {"url": "https://x.test", "title": "V", "status": status, "path": path,
                                    "created_at": now()})
    return pm, jm, tv_id, target, video


def downloading(jm, vid):
    job = Job(video_id=vid, url="https://x.test", action="download", tv_id=None, state="downloading")
    job.cache_path = jm.cfg.cache_dir / f"{vid}.ts"
    job.cache_path.write_bytes(b"x")
    jm.jobs[vid] = job
    return job


def test_stop_while_waiting_for_the_download_cancels_the_play(setup):
    pm, jm, tv_id, target, video = setup

    async def go():
        vid = video("downloading")
        job = downloading(jm, vid)
        waiting = asyncio.create_task(pm.play_video(tv_id, vid))
        await asyncio.sleep(0.05)
        await pm.control(tv_id, "stop")
        job.ready.set()
        await waiting
        await pm.close()
    asyncio.run(go())
    assert target.played == []


def test_another_video_plays_at_once_and_the_waiting_one_is_dropped(setup):
    pm, jm, tv_id, target, video = setup

    async def go():
        slow, ready = video("downloading"), video("done", "ready.mp4")
        job = downloading(jm, slow)
        waiting = asyncio.create_task(pm.play_video(tv_id, slow))
        await asyncio.sleep(0.05)
        await asyncio.wait_for(pm.play_video(tv_id, ready), 2)   # not blocked by the wait
        job.ready.set()
        await waiting
        await pm.close()
        return ready
    ready = asyncio.run(go())
    assert len(target.played) == 1 and target.played[0].endswith(f"/media/{ready}.mp4")
