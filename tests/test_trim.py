"""Per-video start and end points: API validation, where TV playback starts, and stopping at the end point."""
import time

from test_private import clip, env  # noqa: F401  (fixtures: one app with users admin, kid and bob)

from ctv import player as player_mod
from ctv.targets import PLAYING, STOPPED


class FakeTv:
    """Plays at 4× speed. After Play it is "loading" (TRANSITIONING) for `load` seconds, then PLAYING.
    Like the LG it may refuse seeks for a while after Play (`refuse_for`), or take the first one and forget it
    (`drop_first`). With `mute=True` it has the webOS mute control; `muted` is its starting state."""

    def __init__(self, seek_before_play=False, load=0.0, refuse_for=0.0, drop_first=False, mute=False, muted=False):
        self.seek_before_play, self.load, self.refuse_for, self.drop_first = seek_before_play, load, refuse_for, drop_first
        self.capabilities = frozenset({"mute"}) if mute else frozenset()
        self.muted, self.mute_log = muted, []
        self.played, self.seeks, self.stops, self.starts = [], [], 0, []
        self.state, self.t0, self.at, self.played_at = STOPPED, 0.0, 0.0, 0.0
        self.refused, self.seek_after = 0, []

    async def play(self, req):
        self.played.append(req.url)
        self.starts.append(req.start_at)
        self.state, self.played_at = PLAYING, time.monotonic()
        self.t0 = self.played_at + self.load                  # the picture starts after loading
        self.at = req.start_at if self.seek_before_play else 0.0

    async def seek(self, s):
        self.seeks.append(s)
        self.seek_after.append(time.monotonic() - self.played_at)   # seconds after Play
        if self.drop_first and len(self.seeks) == 1:
            return                                            # taken, but playback goes on from where it was
        self.t0, self.at = max(time.monotonic(), self.t0), s

    async def try_seek(self, s):
        if time.monotonic() - self.played_at < self.refuse_for:
            self.refused += 1
            return False
        await self.seek(s)
        return True

    async def stop(self):
        self.stops += 1
        self.state = STOPPED

    async def status(self):
        now = time.monotonic()
        if self.state == PLAYING and now < self.t0:
            return {"state": "TRANSITIONING", "position": 0}
        pos = self.at + (now - self.t0) * 4 if self.state == PLAYING else 0
        return {"state": self.state, "position": pos}

    async def get_muted(self):
        return self.muted

    async def set_muted(self, on):
        self.muted = on
        self.mute_log.append(on)

    async def notify(self, m): pass
    async def close(self): pass


def tv(env, **kw):
    pm = env.app.state.svc.player
    tv_id = env.app.state.svc.db.insert("tvs", {"name": "Test TV"})
    fake = FakeTv(**kw)
    pm._targets[tv_id] = fake
    return pm, tv_id, fake


def patch(env, who, vid, **body):
    return env.req(who, "patch", f"/api/videos/{vid}", json=body)


def test_setting_points(env):
    vid = env.submit("kid", 1)["id"]                     # the test clip is 4 s long
    assert patch(env, "bob", vid, play_start=1).status_code == 403
    v = patch(env, "kid", vid, play_start=1.04, play_end=3).json()
    assert (v["play_start"], v["play_end"]) == (1.0, 3.0)
    assert patch(env, "kid", vid, play_end=1.5).status_code == 400            # end must be after start
    assert patch(env, "kid", vid, play_start=9).status_code == 400            # after the end of the video
    v = patch(env, "kid", vid, title="Renamed").json()
    assert (v["play_start"], v["play_end"]) == (1.0, 3.0)                     # fields not sent are kept
    v = patch(env, "kid", vid, play_end=3.8).json()
    assert v["play_end"] is None                                              # (almost) the real end: none
    v = patch(env, "admin", vid, play_start=None).json()
    assert v["play_start"] is None


def test_start_point_and_resume(env, monkeypatch):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 60)   # no monitor interference
    vid = env.submit("kid", 1)["id"]
    db = env.app.state.svc.db
    db.update("videos", vid, {"duration": 600})
    patch(env, "kid", vid, play_start=120, play_end=500)
    pm, tv_id, fake = tv(env)

    def play(**params):
        fake.seeks.clear()
        assert env.req("kid", "post", f"/api/player/{tv_id}/play/{vid}", params=params).status_code == 200
        time.sleep(0.6)
        return list(fake.seeks)

    assert play() == [120] and fake.starts[-1] == 120      # asked to start there, then corrected quickly
    db.run("UPDATE user_videos SET resume_position=300 WHERE video_id=?", [vid])
    assert play() == [120]                                # the start point wins over the resume position
    assert play(resume="true") == [300]                   # ⏯ Continue
    assert play(from_start="true") == [120]               # "from start" = the start point
    db.run("UPDATE user_videos SET resume_position=50 WHERE video_id=?", [vid])
    assert play(resume="true") == [120]                   # before the start point: start there
    # without a start point the setting resumes as before
    patch(env, "kid", vid, play_start=None, play_end=None)
    db.run("UPDATE user_videos SET resume_position=300 WHERE video_id=?", [vid])
    assert play() == [300]
    assert play(from_start="true") == [] and fake.starts[-1] == 0


def test_tv_that_seeks_before_play_needs_no_correction(env, monkeypatch):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 60)
    vid = env.submit("kid", 1)["id"]
    env.app.state.svc.db.update("videos", vid, {"duration": 600})
    patch(env, "kid", vid, play_start=90)
    pm, tv_id, fake = tv(env, seek_before_play=True)
    assert env.req("kid", "post", f"/api/player/{tv_id}/play/{vid}").status_code == 200
    time.sleep(0.6)
    assert fake.starts == [90] and fake.seeks == []


def test_end_point_finishes_and_advances_the_queue(env, monkeypatch):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 0.1)
    a, b = env.submit("kid", 1)["id"], env.submit("kid", 2)["id"]
    patch(env, "kid", a, play_end=2)
    env.app.state.svc.db.update("videos", b, {"created_at": "2099-01-01T00:00:00+00:00"})   # a is older: plays first
    pm, tv_id, fake = tv(env)
    assert env.req("kid", "post", "/api/videos/bulk", json={"action": "play", "ids": [a, b], "tv_id": tv_id, "sort": "added", "order": "asc"}).status_code == 200
    end = time.time() + 5
    while time.time() < end and len(fake.played) < 2:
        time.sleep(0.05)
    assert fake.stops == 1 and fake.played[1].endswith(f"/{b}.mp4")          # stopped at 2 s, then the next one
    me = env.req("kid", "get", f"/api/videos/{a}").json()
    assert me["my_play_count"] == 1 and me["my_resume_position"] == 0         # finished: no resume next time


def _trimmed(env, start=120):
    vid = env.submit("kid", 1)["id"]
    env.app.state.svc.db.update("videos", vid, {"duration": 600})
    patch(env, "kid", vid, play_start=start)
    return vid


def _play_and_wait(env, tv_id, vid, fake, until):
    assert env.req("kid", "post", f"/api/player/{tv_id}/play/{vid}").status_code == 200
    end = time.time() + 5
    while time.time() < end and not until():
        time.sleep(0.05)


def test_seek_lands_while_the_tv_is_still_loading(env, monkeypatch):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 60)
    vid = _trimmed(env)
    pm, tv_id, fake = tv(env, load=1.0, refuse_for=0.3)
    _play_and_wait(env, tv_id, vid, fake, lambda: fake.seeks)
    time.sleep(0.2)
    assert fake.refused >= 1 and fake.seeks == [120]               # refused at first, then taken once
    assert 0.3 <= fake.seek_after[0] < 1.0                          # while loading: before the picture starts
    assert fake.at == 120


def test_a_dropped_seek_is_repeated(env, monkeypatch):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 60)
    vid = _trimmed(env)
    pm, tv_id, fake = tv(env, drop_first=True)
    _play_and_wait(env, tv_id, vid, fake, lambda: len(fake.seeks) >= 2)
    assert fake.seeks == [120, 120]


def test_mute_during_the_jump(env, monkeypatch):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 60)
    vid = _trimmed(env)
    pm, tv_id, fake = tv(env, load=0.3, mute=True)
    _play_and_wait(env, tv_id, vid, fake, lambda: len(fake.mute_log) >= 2)
    assert fake.mute_log == [True, False] and not fake.muted and fake.seeks == [120]
    # a TV the user muted stays muted
    pm2, tv2, muted_tv = tv(env, mute=True, muted=True)
    _play_and_wait(env, tv2, vid, muted_tv, lambda: muted_tv.seeks)
    time.sleep(0.5)
    assert muted_tv.mute_log == [] and muted_tv.muted


def test_unmuted_even_when_the_seek_never_works(env, monkeypatch):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 60)
    monkeypatch.setattr(player_mod, "SEEK_TIMEOUT", 0.8)
    vid = _trimmed(env)
    pm, tv_id, fake = tv(env, refuse_for=99, mute=True)
    _play_and_wait(env, tv_id, vid, fake, lambda: len(fake.mute_log) >= 2)
    assert fake.mute_log == [True, False] and fake.seeks == []
