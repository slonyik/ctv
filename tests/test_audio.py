"""Sound with a black screen: LG screen off during playback, and audio-only downloads."""
import json
import subprocess
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ctv import pipeline as pipeline_mod
from ctv import player as player_mod
from ctv.config import Config
from ctv.db import now
from ctv.main import create_app
from ctv.sources.base import Input, Quality, Resolved
from ctv.sources.ytdlp import build_format
from ctv.targets import STOPPED
from test_stream import FakeSource, clip, wait_status  # noqa: F401  (clip is a fixture)
from test_trim import FakeTv


class DarkTv(FakeTv):
    """A TV that can turn its screen off (LG webOS)."""
    def __init__(self):
        super().__init__()
        self.capabilities = frozenset({"screen", "power_off"})
        self.screen = []   # what it was told: False = off, True = on

    async def set_screen(self, on):
        self.screen.append(on)

    async def power_off(self):
        self.state = STOPPED


def until(cond, timeout=10):
    end = time.time() + timeout
    while not cond():
        assert time.time() < end, "timeout"
        time.sleep(0.05)


@pytest.fixture
def tv(tmp_path, monkeypatch, signin):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 0.1)
    with TestClient(create_app(Config(data_dir=tmp_path / "data"))) as c:
        signin(c)
        svc = c.app.state.svc
        tv_id = svc.db.insert("tvs", {"name": "Test TV"})
        fake = DarkTv()
        svc.player._targets[tv_id] = fake
        ids = []
        for n in range(2):
            (svc.cfg.media_dir / f"v{n}.mp4").write_bytes(b"x" * 100)
            ids.append(svc.db.insert("videos", {"url": f"https://example.com/{n}", "title": f"Video {n}", "status": "done",
                                                "path": f"v{n}.mp4", "filesize": 100, "duration": 10, "created_at": now()}))
        yield SimpleNamespace(c=c, svc=svc, tv_id=tv_id, fake=fake, ids=ids)


def session(t):
    return t.svc.player.session(t.tv_id)


def test_screen_toggle_while_playing(tv):
    t = tv
    t.c.post(f"/api/player/{t.tv_id}/play/{t.ids[0]}").raise_for_status()
    r = t.c.post(f"/api/player/{t.tv_id}/screen_off").json()
    assert r["screen_off"] is True and t.fake.screen == [False]
    r = t.c.post(f"/api/player/{t.tv_id}/screen_on").json()
    assert r["screen_off"] is False and t.fake.screen == [False, True]


def test_play_with_screen_off_keeps_it_dark_through_the_queue_and_lights_it_at_the_end(tv):
    t = tv
    t.svc.player.session(t.tv_id).queue.append(t.ids[1])
    t.c.post(f"/api/player/{t.tv_id}/play/{t.ids[0]}?screen_off=true").raise_for_status()
    assert session(t).screen_off
    until(lambda: t.fake.screen == [False])            # once the TV plays it
    until(lambda: session(t).seen_playing)
    t.fake.state = STOPPED                              # first video ends: the next one starts, dark again
    until(lambda: session(t).current == t.ids[1] and len(t.fake.played) == 2)
    until(lambda: t.fake.screen == [False, False])
    until(lambda: session(t).seen_playing)
    t.fake.state = STOPPED                              # queue ends: screen back on
    until(lambda: t.fake.screen == [False, False, True])
    assert not session(t).screen_off


def test_stop_turns_the_screen_back_on(tv):
    t = tv
    t.c.post(f"/api/player/{t.tv_id}/play/{t.ids[0]}?screen_off=true").raise_for_status()
    until(lambda: t.fake.screen == [False])
    t.c.post(f"/api/player/{t.tv_id}/stop").raise_for_status()
    assert t.fake.screen == [False, True] and not session(t).screen_off


def test_tv_without_screen_control(tv):
    t = tv
    t.fake.capabilities = frozenset()
    assert t.c.post(f"/api/player/{t.tv_id}/screen_off").status_code == 400
    t.c.post(f"/api/player/{t.tv_id}/play/{t.ids[0]}?screen_off=true").raise_for_status()
    assert not session(t).screen_off


def test_start_timer_with_screen_off(tv):
    t = tv
    r = t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "start", "in_minutes": 1, "video_ids": [t.ids[0]],
                                      "screen_off": True})
    r.raise_for_status()
    assert r.json()["screen_off"] is True
    t.svc.db.run("UPDATE timers SET fire_at=?", [time.time() - 1])
    t.svc.timers._changed_now(t.tv_id)
    until(lambda: t.fake.played)
    assert session(t).screen_off
    until(lambda: t.fake.screen == [False])


def test_lg_screen_off_state_counts_as_on(monkeypatch):
    from ctv.targets.lg_webos import LgWebOsTarget
    lg = LgWebOsTarget({"id": 1, "name": "LG", "ip": "127.0.0.1", "webos_client_key": "k"})

    class Client:
        async def get_power_state(self):
            return {"state": "Screen Off"}

    async def webos():
        return Client()
    lg._webos = webos
    import asyncio
    assert asyncio.run(lg.is_on()) is True
    assert "screen" in lg.capabilities


# -- audio-only downloads ------------------------------------------------------------------------
def test_audio_only_format():
    f = build_format(Quality(audio_only=True))
    assert f.startswith("ba") and "height" not in f


def test_black_video_args():
    a = pipeline_mod.black_video_args(1, "mp4a.40.2")
    assert "lavfi" in a and a[a.index("-map") + 1] == "1:v:0" and "0:a:0?" in a
    assert a[a.index("-c:a") + 1] == "copy" and "-shortest" in a
    assert pipeline_mod.black_video_args(1, "opus")[-4:-1] == ["aac", "-b:a", "160k"]


class AudioSource(FakeSource):
    def resolve(self, url, quality, work_dir):
        r = super().resolve(url, quality, work_dir)
        self.asked_audio = quality.audio_only
        return r


@pytest.fixture
def client(tmp_path, clip, monkeypatch, signin):  # noqa: F811
    monkeypatch.setattr(pipeline_mod, "source_for", lambda url: AudioSource(clip))

    async def no_thumb(url, dst):
        return False
    monkeypatch.setattr(pipeline_mod.media, "fetch_image", no_thumb)
    with TestClient(create_app(Config(data_dir=tmp_path / "data"))) as c:
        signin(c)
        yield c


def test_audio_only_download_is_black_video_with_the_sound_and_kept_apart(client):
    c = client
    r = c.post("/api/submit", json={"url": "https://example.com/a/1", "action": "download", "audio_only": True}).json()
    v = wait_status(c, r["video_id"], ("done", "failed"))
    assert v["status"] == "done", v.get("error")
    assert v["audio_only"] == 1 and not v["preview"]
    path = c.app.state.svc.cfg.media_dir / v["path"]
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(path)],
                                      capture_output=True, text=True).stdout)
    streams = [(s["codec_type"], s["codec_name"], s.get("height")) for s in probe["streams"]]
    assert ("video", "h264", 360) in streams and any(s[0] == "audio" for s in streams)
    # the same link as a full video is a separate copy, and asking for audio again reuses the audio one
    full = c.post("/api/submit", json={"url": "https://example.com/a/1", "action": "download"}).json()
    assert not full["existing"] and full["video_id"] != r["video_id"]
    w = wait_status(c, full["video_id"], ("done", "failed"))
    assert w["status"] == "done" and w["audio_only"] == 0 and w["height"] == 180
    again = c.post("/api/submit", json={"url": "https://example.com/a/1", "action": "download", "audio_only": True}).json()
    assert again == {"video_id": r["video_id"], "existing": True}
