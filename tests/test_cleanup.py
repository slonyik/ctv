"""Temporary and half-written files are removed when a download fails or is cancelled."""
import asyncio

import pytest

from ctv.config import Config
from ctv.db import DB
from ctv.events import EventBus
from ctv.pipeline import Job, JobManager
from ctv.sources.base import Input, Resolved, SourceError


@pytest.fixture
def jm(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    return JobManager(cfg, DB(cfg.db_path), EventBus())


def test_failed_staged_download_leaves_no_partial_files(jm):
    async def go():
        job = Job(video_id=1, url="https://example.test/v", action="download", tv_id=None)
        job.cache_path = jm.cfg.cache_dir / "1.ts"
        r = Resolved(source="fake", source_id="1", url=job.url, vcodec="avc1", acodec="mp4a", inputs=[
            Input(cmd=["sh", "-c", "head -c 200000 /dev/zero; echo broken >&2; exit 1"])])
        with pytest.raises(SourceError, match="broken"):
            await jm._mux(job, r, staged=True)
    asyncio.run(go())
    assert list(jm.cfg.cache_dir.iterdir()) == []


def test_cancel_while_finalizing_kills_ffmpeg_and_leaves_no_file(jm, tmp_path, monkeypatch):
    from ctv import media
    started = []
    real_run = media.run

    async def slow_run(*cmd, timeout=600):
        if cmd[0] == "ffmpeg" and str(cmd[-1]).endswith(media.TMP_SUFFIX):   # the remux: write, then hang
            cmd = ("sh", "-c", f"echo partial > '{cmd[-1]}'; exec sleep 30")
            started.append(True)
        return await real_run(*cmd, timeout=timeout)
    monkeypatch.setattr(media, "run", slow_run)

    async def go():
        vid = jm.db.insert("videos", {"url": "https://example.test/v", "title": "T", "status": "downloading",
                                      "created_at": "2024-01-01T00:00:00+00:00"})
        job = Job(video_id=vid, url="https://example.test/v", action="download", tv_id=None)
        job.cache_path = jm.cfg.cache_dir / f"{vid}.ts"
        job.cache_path.write_bytes(b"x")
        r = Resolved(source="fake", source_id="abc", url=job.url, title="T")
        task = asyncio.create_task(jm._finalize(job, r))
        while not started:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)
    asyncio.run(go())
    assert [p for p in jm.cfg.media_dir.rglob("*") if p.is_file()] == []
    import subprocess
    assert "sleep 30" not in subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout


def test_startup_removes_interrupted_remux_files(jm):
    (jm.cfg.media_dir / "f").mkdir()
    left = jm.cfg.media_dir / "f" / "Title [x].tmp.mp4"
    left.write_bytes(b"x")
    keep = jm.cfg.media_dir / "f" / "Title [x].mp4"
    keep.write_bytes(b"x")
    jm.recover_interrupted()
    assert not left.exists() and keep.exists()


def test_account_change_ends_that_users_event_streams():
    bus = EventBus()
    kid, other = bus.subscribe({"id": 2, "is_admin": True}), bus.subscribe({"id": 3, "is_admin": False})
    bus.disconnect_user(2)
    assert kid.get_nowait() is None                       # the stream ends; the browser reconnects as who they are now
    bus.publish("job", {"x": 1}, only_for=9)              # private to someone else: the old admin no longer gets it
    assert kid.empty() and other.empty()


def test_info_json_with_an_unusual_id_is_removed(jm):
    f = jm.cfg.cache_dir / "Vimeo-a_b_c.info.json"      # yt-dlp's file for extractor Vimeo, id "a/b:c"
    f.write_text("{}")
    jm._drop_info_json("vimeo", "a/b:c")
    assert not f.exists()


def test_folder_name_that_cleans_up_to_nothing_is_refused(tmp_path, signin):
    from fastapi.testclient import TestClient
    from ctv.main import create_app
    with TestClient(create_app(Config(data_dir=tmp_path / "data"))) as c:
        signin(c)
        assert c.delete("/api/folders/%2E%2E").status_code in (400, 404)
        assert c.delete("/api/folders/%20").status_code == 400
        assert (tmp_path / "data" / "media").is_dir()
