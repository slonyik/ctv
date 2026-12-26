"""Timers: start or stop playback on a TV later."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ctv import player as player_mod
from ctv.config import Config
from ctv.db import DB, now
from ctv.main import create_app
from ctv.targets import STOPPED
from ctv.timers import TimerManager
from test_trim import FakeTv


class OffTv(FakeTv):
    def __init__(self):
        super().__init__()
        self.capabilities = frozenset({"power_off"})
        self.offs = 0

    async def power_off(self):
        self.offs += 1
        self.state = STOPPED


@pytest.fixture
def tv(tmp_path, monkeypatch, signin):
    """An app with a fake TV and three short finished videos."""
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 0.1)
    with TestClient(create_app(Config(data_dir=tmp_path / "data"))) as c:
        signin(c)
        svc = c.app.state.svc
        tv_id = svc.db.insert("tvs", {"name": "Test TV"})
        fake = OffTv()
        svc.player._targets[tv_id] = fake
        ids = []
        for n in range(3):
            (svc.cfg.media_dir / f"v{n}.mp4").write_bytes(b"x" * 100)
            ids.append(svc.db.insert("videos", {"url": f"https://example.com/{n}", "title": f"Video {n}", "status": "done",
                                                "path": f"v{n}.mp4", "filesize": 100, "duration": 10, "created_at": now()}))
        yield SimpleNamespace(c=c, svc=svc, tv_id=tv_id, fake=fake, ids=ids)


def until(cond, timeout=10):
    end = time.time() + timeout
    while not cond():
        assert time.time() < end, "timeout"
        time.sleep(0.05)


def timers(t):
    return t.c.get(f"/api/timers?tv_id={t.tv_id}").json()


def soon(seconds=0.3):
    return time.time() + seconds


def end_current(t):
    """The TV reaches the end of the video."""
    until(lambda: t.svc.player.session(t.tv_id).seen_playing)
    t.fake.state = STOPPED


def test_start_timer_plays_the_videos_in_order_when_it_is_time(tv):
    t = tv
    gone = t.svc.db.insert("videos", {"url": "https://example.com/x", "title": "Failed", "status": "failed", "created_at": now()})
    r = t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "start", "at": soon(), "label": "Playlist: Morning",
                                      "video_ids": [t.ids[1], gone, t.ids[0]]})
    assert r.status_code == 200, r.text
    assert [x["label"] for x in timers(t)] == ["Playlist: Morning"]
    assert not t.fake.played
    until(lambda: t.fake.played)
    assert t.fake.played[0].endswith(f"/media/{t.ids[1]}.mp4")
    s = t.svc.player.session(t.tv_id)
    assert s.current == t.ids[1] and s.queue == [t.ids[0]]
    assert timers(t) == []


def test_start_timer_without_videos_plays_the_queue(tv):
    t = tv
    t.svc.player.session(t.tv_id).queue[:] = [t.ids[2], t.ids[0]]
    assert t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "start", "in_minutes": 0.005}).status_code == 200
    until(lambda: t.fake.played)
    assert t.fake.played[0].endswith(f"/media/{t.ids[2]}.mp4")
    assert t.svc.player.session(t.tv_id).queue == [t.ids[0]]


@pytest.mark.parametrize("power_off", [False, True])
def test_stop_timer_stops_and_can_turn_the_tv_off(tv, power_off):
    t = tv
    assert t.c.post(f"/api/player/{t.tv_id}/play/{t.ids[0]}").status_code == 200
    assert t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "stop", "at": soon(), "power_off": power_off}).status_code == 200
    until(lambda: t.fake.stops >= 1)
    until(lambda: timers(t) == [])
    assert t.fake.offs == (1 if power_off else 0)


def test_stop_when_this_video_ends_keeps_the_queue(tv):
    t = tv
    t.c.post("/api/videos/bulk", json={"action": "play", "ids": t.ids[:2], "tv_id": t.tv_id})
    until(lambda: t.fake.played)
    assert t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "stop", "after": "video"}).status_code == 200
    end_current(t)
    until(lambda: timers(t) == [])
    time.sleep(0.5)
    assert len(t.fake.played) == 1 and t.fake.offs == 0
    first = int(t.fake.played[0].rsplit("/", 1)[1].split(".")[0])
    assert t.svc.player.session(t.tv_id).queue == [i for i in t.ids[:2] if i != first]   # (bulk sorts them like the library)


def test_stop_when_the_queue_ends_turns_the_tv_off_after_the_last_video(tv):
    t = tv
    t.c.post("/api/videos/bulk", json={"action": "play", "ids": t.ids[:2], "tv_id": t.tv_id})
    until(lambda: t.fake.played)
    assert t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "stop", "after": "queue", "power_off": True}).status_code == 200
    end_current(t)
    until(lambda: len(t.fake.played) == 2)    # the queue goes on
    assert len(timers(t)) == 1 and t.fake.offs == 0
    time.sleep(0.3)
    end_current(t)
    until(lambda: t.fake.offs == 1)
    assert timers(t) == []


def test_stopping_by_hand_cancels_a_when_it_ends_timer(tv):
    t = tv
    assert t.c.post(f"/api/player/{t.tv_id}/play/{t.ids[0]}").status_code == 200
    assert t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "stop", "after": "video", "power_off": True}).status_code == 200
    t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "stop", "in_minutes": 30})
    assert t.c.post(f"/api/player/{t.tv_id}/stop").status_code == 200
    assert [x["after"] for x in timers(t)] == [None]   # the clock timer stays


def test_cancel(tv):
    t = tv
    tid = t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "start", "in_minutes": 0.01, "video_ids": [t.ids[0]]}).json()["id"]
    assert t.c.delete(f"/api/timers/{tid}").status_code == 200
    time.sleep(1)
    assert not t.fake.played and timers(t) == []
    assert t.c.delete(f"/api/timers/{tid}").status_code == 404


@pytest.mark.parametrize("body, error", [
    ({"kind": "start", "at": 1000}, "passed"),
    ({"kind": "stop"}, "Give one"),
    ({"kind": "stop", "in_minutes": 5, "after": "video"}, "Give one"),
    ({"kind": "start", "after": "video"}, "Only stop timers"),
    ({"kind": "stop", "after": "video"}, "Nothing is playing"),
    ({"kind": "stop", "in_minutes": 60 * 24 * 40}, "30 days"),
    ({"kind": "start", "in_minutes": 5, "video_ids": [9999]}, "No such video"),
])
def test_invalid_timers_are_refused(tv, body, error):
    r = tv.c.post("/api/timers", json={"tv_id": tv.tv_id, **body})
    assert r.status_code in (400, 404) and error in r.json()["detail"], r.text


def test_timers_overdue_after_a_restart_are_dropped_unless_just_missed(tmp_path):
    db = DB(tmp_path / "t.db")
    tv_id = db.insert("tvs", {"name": "TV"})
    old = db.insert("timers", {"tv_id": tv_id, "kind": "stop", "fire_at": time.time() - 3600, "created_at": now()})
    just = db.insert("timers", {"tv_id": tv_id, "kind": "stop", "fire_at": time.time() - 60, "created_at": now()})
    after = db.insert("timers", {"tv_id": tv_id, "kind": "stop", "after": "queue", "created_at": now()})
    calls = []

    async def control(tv_id, action):
        calls.append(action)
    player = SimpleNamespace(tv=lambda i: {"id": i, "name": "TV"}, control=control)
    tm = TimerManager(db, SimpleNamespace(publish=lambda *a, **k: None), player)
    tm.drop_overdue()
    assert [r["id"] for r in db.all("SELECT id FROM timers")] == [just]

    async def fire():
        await asyncio.gather(*await tm.fire_due())
    asyncio.run(fire())
    assert calls == ["stop"] and db.all("SELECT id FROM timers") == []


def test_playlist_timer_plays_the_playlist_as_it_is_when_it_fires(tv):
    t = tv
    pid = t.c.post("/api/playlists", json={"name": "Morning"}).json()["id"]
    t.c.post("/api/videos/bulk", json={"action": "playlist", "ids": [t.ids[2]], "playlist_id": pid})
    r = t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "start", "at": soon(1), "playlist_id": pid})
    assert r.status_code == 200, r.text
    assert r.json()["label"] == "Playlist: Morning" and r.json()["video_ids"] is None
    # changed after the timer was set: the new videos play, in the playlist's order
    t.c.post("/api/videos/bulk", json={"action": "playlist", "ids": [t.ids[0]], "playlist_id": pid})
    t.c.patch(f"/api/playlists/{pid}", json={"name": "Wake up"})
    assert timers(t)[0]["label"] == "Playlist: Wake up"
    until(lambda: t.fake.played)
    assert t.fake.played[0].endswith(f"/media/{t.ids[2]}.mp4")
    assert t.svc.player.session(t.tv_id).queue == [t.ids[0]]


def test_deleting_the_playlist_removes_its_timers(tv):
    t = tv
    pid = t.c.post("/api/playlists", json={"name": "Evening"}).json()["id"]
    t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "start", "in_minutes": 30, "playlist_id": pid})
    t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "stop", "in_minutes": 60})
    assert len(timers(t)) == 2
    assert t.c.delete(f"/api/playlists/{pid}").status_code == 200
    assert [x["kind"] for x in timers(t)] == ["stop"]


def test_playlist_timer_plays_only_what_its_owner_may_see(tv):
    t = tv
    pid = t.c.post("/api/playlists", json={"name": "Mixed"}).json()["id"]
    t.c.post("/api/videos/bulk", json={"action": "playlist", "ids": t.ids, "playlist_id": pid})
    other = t.svc.db.insert("users", {"username": "bob", "password_hash": "x", "is_admin": 0, "api_token": "bob-token", "created_at": now()})
    admin = t.svc.db.one("SELECT id FROM users WHERE is_admin=1")["id"]
    t.svc.db.update("videos", t.ids[1], {"private": 1, "owner_id": admin})
    assert t.svc.timers.playlist_videos(pid, other) == [t.ids[0], t.ids[2]]
    assert t.svc.timers.playlist_videos(pid, None) == [t.ids[0], t.ids[2]]
    assert t.svc.timers.playlist_videos(pid, admin) == t.ids


def test_missing_playlist_is_refused(tv):
    r = tv.c.post("/api/timers", json={"tv_id": tv.tv_id, "kind": "start", "in_minutes": 5, "playlist_id": 999})
    assert r.status_code == 404


# -- repeating timers ------------------------------------------------------------------------------
from ctv.timers import next_occurrence  # noqa: E402


def test_next_occurrence_follows_days_and_the_time_zone():
    tz = "Europe/Bratislava"
    from datetime import datetime
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tz)
    thu_8 = datetime(2026, 12, 24, 8, 0, tzinfo=z).timestamp()          # a Thursday, 08:00
    at = lambda ts: datetime.fromtimestamp(ts, z).strftime("%a %H:%M")  # noqa: E731
    assert at(next_occurrence("07:00", None, tz, thu_8)) == "Fri 07:00"
    assert at(next_occurrence("09:30", None, tz, thu_8)) == "Thu 09:30"
    assert at(next_occurrence("07:00", "01234", tz, thu_8)) == "Fri 07:00"
    assert at(next_occurrence("07:00", "56", tz, thu_8)) == "Sat 07:00"
    assert next_occurrence("08:00", "3", tz, thu_8) - thu_8 == 7 * 86400   # exactly now on its only day: next week
    # across the switch to summer time the wall clock stays 07:00
    sat = datetime(2027, 3, 27, 12, 0, tzinfo=z).timestamp()
    assert at(next_occurrence("07:00", None, tz, sat)) == "Sun 07:00"
    assert datetime.fromtimestamp(next_occurrence("07:00", None, tz, sat), z).utcoffset().seconds == 7200


def test_repeating_timer_fires_and_moves_to_its_next_day(tv, monkeypatch):
    t = tv
    r = t.c.post("/api/timers", json={"tv_id": t.tv_id, "kind": "start", "time": "07:00", "days": [0, 1, 2, 3, 4],
                                      "tz": "Europe/Bratislava", "video_ids": [t.ids[0]]})
    assert r.status_code == 200, r.text
    tm = r.json()
    assert tm["repeat_days"] == "01234" and tm["time_of_day"] == "07:00"
    # make it due now
    t.svc.db.run("UPDATE timers SET fire_at=? WHERE id=?", [time.time() - 1, tm["id"]])
    t.svc.timers._changed.set()
    until(lambda: t.fake.played)
    until(lambda: timers(t) and timers(t)[0]["fire_at"] > time.time())
    left = timers(t)
    assert len(left) == 1 and left[0]["id"] == tm["id"]
    from datetime import datetime
    from zoneinfo import ZoneInfo
    nxt = datetime.fromtimestamp(left[0]["fire_at"], ZoneInfo("Europe/Bratislava"))
    assert nxt.strftime("%H:%M") == "07:00" and nxt.weekday() < 5


def test_overdue_repeating_timer_skips_to_its_next_day(tmp_path):
    db = DB(tmp_path / "t.db")
    tv_id = db.insert("tvs", {"name": "TV"})
    tid = db.insert("timers", {"tv_id": tv_id, "kind": "stop", "fire_at": time.time() - 86400, "repeat_days": "0123456",
                               "time_of_day": "07:00", "tz": "Europe/Bratislava", "created_at": now()})
    tm = TimerManager(db, SimpleNamespace(publish=lambda *a, **k: None), SimpleNamespace())
    tm.drop_overdue()
    row = db.one("SELECT fire_at FROM timers WHERE id=?", [tid])
    assert row and time.time() < row["fire_at"] <= time.time() + 86400


@pytest.mark.parametrize("body, error", [
    ({"kind": "start", "time": "25:00"}, "HH:MM"),
    ({"kind": "start", "time": "07:00", "days": []}, "at least one day"),
    ({"kind": "start", "days": [1]}, "time of day"),
    ({"kind": "start", "time": "07:00", "tz": "Mars/Base"}, "time zone"),
])
def test_invalid_repeating_timers_are_refused(tv, body, error):
    r = tv.c.post("/api/timers", json={"tv_id": tv.tv_id, **body})
    assert r.status_code == 400 and error in r.json()["detail"], r.text


# -- saved timers ----------------------------------------------------------------------------------
def test_saved_timer_is_set_again_with_one_click(tv):
    t = tv
    pid = t.c.post("/api/playlists", json={"name": "Morning"}).json()["id"]
    body = {"name": "Weekday mornings", "timer": {"tv_id": t.tv_id, "kind": "start", "time": "07:00", "days": [0, 1, 2, 3, 4],
                                                  "tz": "Europe/Bratislava", "playlist_id": pid}}
    p = t.c.post("/api/timer-presets", json=body)
    assert p.status_code == 200, p.text
    p = p.json()
    assert p["spec"]["label"] == "Playlist: Morning" and timers(t) == []
    listed = t.c.get(f"/api/timer-presets?tv_id={t.tv_id}").json()
    assert [x["name"] for x in listed] == ["Weekday mornings"]
    assert t.c.post(f"/api/timer-presets/{p['id']}/use").status_code == 200
    assert t.c.post(f"/api/timer-presets/{p['id']}/use").status_code == 200   # can be set more than once
    got = timers(t)
    assert len(got) == 2 and all(x["repeat_days"] == "01234" and x["playlist_id"] == pid for x in got)
    # "in N min" presets start counting when used
    q = t.c.post("/api/timer-presets", json={"name": "Sleep", "timer": {"tv_id": t.tv_id, "kind": "stop", "in_minutes": 45, "power_off": True}}).json()
    before = time.time()
    s = t.c.post(f"/api/timer-presets/{q['id']}/use").json()
    assert before + 45 * 60 - 5 < s["fire_at"] < time.time() + 45 * 60 + 5 and s["power_off"]
    assert t.c.delete(f"/api/timer-presets/{q['id']}").status_code == 200
    assert t.c.post(f"/api/timer-presets/{q['id']}/use").status_code == 404


def test_saved_timer_checks(tv):
    t = tv
    bad = t.c.post("/api/timer-presets", json={"name": "x", "timer": {"tv_id": t.tv_id, "kind": "start", "at": time.time() + 600}})
    assert bad.status_code == 400 and "time of day" in bad.json()["detail"]
    assert t.c.post("/api/timer-presets", json={"name": " ", "timer": {"tv_id": t.tv_id, "kind": "stop", "in_minutes": 5}}).status_code == 400
    assert t.c.post("/api/timer-presets", json={"name": "y", "timer": {"tv_id": t.tv_id, "kind": "stop"}}).status_code == 400


def test_a_timer_waiting_for_playback_does_not_hold_up_the_others(tmp_path):
    db = DB(tmp_path / "t.db")
    a, b = db.insert("tvs", {"name": "A"}), db.insert("tvs", {"name": "B"})
    for tv_id in (a, b):
        db.insert("timers", {"tv_id": tv_id, "kind": "stop", "fire_at": time.time() - 1, "created_at": now()})
    stopped = []

    async def control(tv_id, action):
        if tv_id == a:
            await asyncio.sleep(30)          # e.g. a TV that doesn't answer
        stopped.append(tv_id)
    player = SimpleNamespace(tv=lambda i: {"id": i, "name": "TV"}, control=control)
    tm = TimerManager(db, SimpleNamespace(publish=lambda *a, **k: None), player)

    async def go():
        tasks = await tm.fire_due()
        await asyncio.sleep(0.1)
        for t in tasks:
            t.cancel()
    asyncio.run(go())
    assert stopped == [b]
