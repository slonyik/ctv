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
