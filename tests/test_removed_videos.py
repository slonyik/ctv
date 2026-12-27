"""Deleted videos: ids are never reused, TV queues drop them, playback survives it, and the library size limit
never removes what a TV is playing, has queued or waits for."""
import asyncio
import sqlite3
import time

from fastapi.testclient import TestClient

from ctv import player as player_mod
from ctv.config import Config
from ctv.db import DB, SCHEMA, now
from ctv.events import EventBus
from ctv.main import create_app
from ctv.pipeline import JobManager
from ctv.player import PlayerManager
from ctv.targets import PAUSED, PLAYING, STOPPED
from test_timers import OffTv, end_current, tv, until  # noqa: F401  (tv is a fixture)

GIB = 1024**3


def video(db, title, **kw):
    return db.insert("videos", {"url": f"https://example.com/{title}", "title": title, "status": "done",
                                "created_at": now(), **kw})


# -- ids ---------------------------------------------------------------------------------------------------------
def test_ids_of_deleted_videos_are_not_reused(tmp_path):
    db = DB(tmp_path / "t.db")
    a = video(db, "A")
    db.run("DELETE FROM videos WHERE id=?", [a])
    assert video(db, "B") != a


def test_upgrade_keeps_ids_links_and_search(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys=ON")
    for i, script in enumerate(SCHEMA[:14], start=1):
        conn.executescript("BEGIN;" + script + f"PRAGMA user_version={i}; COMMIT;")
    conn.execute("PRAGMA foreign_keys=ON")
    t = "2026-01-01"
    conn.execute("INSERT INTO users (id, username, password_hash, api_token, created_at) VALUES (1, 'bob', 'x', 'tok', ?)", [t])
    for vid, title in [(3, "Pho soup"), (7, "Ramen night"), (9, "Last one")]:
        conn.execute("INSERT INTO videos (id, url, title, status, created_at, owner_id) VALUES (?, ?, ?, 'done', ?, 1)",
                     [vid, f"https://x/{vid}", title, t])
    conn.execute("INSERT INTO playlists (id, name, created_at) VALUES (1, 'P', ?)", [t])
    conn.execute("INSERT INTO playlist_items (playlist_id, video_id, position) VALUES (1, 7, 0), (1, 3, 1)")
    conn.execute("INSERT INTO tags (id, name, created_at) VALUES (1, 'food', ?)", [t])
    conn.execute("INSERT INTO video_tags (video_id, tag_id, source, added_at) VALUES (3, 1, 'user', ?)", [t])
    conn.execute("INSERT INTO user_videos (user_id, video_id, play_count, resume_position) VALUES (1, 7, 2, 42)")
    conn.execute("INSERT INTO tvs (id, name) VALUES (1, 'TV')")
    conn.execute("INSERT INTO plays (video_id, tv_id, started_at) VALUES (9, 1, ?)", [t])
    conn.commit()
    conn.close()

    db = DB(path)
    assert db.one("PRAGMA user_version")["user_version"] == len(SCHEMA)
    assert db.all("PRAGMA foreign_key_check") == [] and db.one("PRAGMA integrity_check")["integrity_check"] == "ok"
    assert [r["id"] for r in db.all("SELECT id FROM videos ORDER BY id")] == [3, 7, 9]
    assert [r["video_id"] for r in db.all("SELECT video_id FROM playlist_items ORDER BY position")] == [7, 3]
    assert db.one("SELECT video_id FROM video_tags")["video_id"] == 3
    assert db.one("SELECT resume_position FROM user_videos")["resume_position"] == 42
    assert db.one("SELECT COUNT(*) n FROM plays")["n"] == 1
    assert [r["rowid"] for r in db.all("SELECT rowid FROM videos_fts WHERE videos_fts MATCH 'ramen'")] == [7]
    assert [r["rowid"] for r in db.all("SELECT rowid FROM videos_tri WHERE videos_tri MATCH 'men ni'")] == [7]   # contains index
    db.update("videos", 3, {"title": "Beef stew"})                       # the triggers came back
    assert db.all("SELECT rowid FROM videos_fts WHERE videos_fts MATCH 'pho'") == []
    # the links still cascade, and the highest id is not handed out again
    db.run("DELETE FROM videos WHERE id=9")
    assert db.one("SELECT COUNT(*) n FROM plays")["n"] == 0
    assert video(db, "New") == 10


# -- TV queues ---------------------------------------------------------------------------------------------------
def test_deleted_video_leaves_the_queue_and_its_id_plays_nothing_else(tv):
    t = tv
    s = t.svc.player.session(t.tv_id)
    s.queue[:] = [t.ids[2], t.ids[0]]
    assert t.c.delete(f"/api/videos/{t.ids[2]}").status_code == 200
    assert s.queue == [t.ids[0]]
    s.queue.insert(0, t.ids[2])                        # a stale reference anyway (e.g. from an old client)
    new = video(t.svc.db, "Replacement", path="new.mp4", filesize=1)
    assert new != t.ids[2]
    assert t.c.post(f"/api/player/{t.tv_id}/next").status_code == 200
    until(lambda: t.fake.played)
    assert t.fake.played[0].endswith(f"/media/{t.ids[0]}.mp4")
    assert not any(f"/media/{new}." in u for u in t.fake.played)


def test_deleting_the_playing_video_keeps_the_tv_monitored_and_the_queue_goes_on(tv, caplog):
    t = tv
    assert t.c.post(f"/api/player/{t.tv_id}/play/{t.ids[0]}").status_code == 200
    s = t.svc.player.session(t.tv_id)
    s.queue[:] = [t.ids[1]]
    until(lambda: s.seen_playing)
    assert s.current == t.ids[0] and s.user_id is not None     # positions are saved for a signed-in viewer
    assert t.c.delete(f"/api/videos/{t.ids[0]}").status_code == 200
    time.sleep(0.5)                                              # several polls while it still plays
    assert not s.monitor.done()
    assert "status handling failed" not in caplog.text
    end_current(t)
    until(lambda: len(t.fake.played) == 2)
    assert t.fake.played[1].endswith(f"/media/{t.ids[1]}.mp4")
    assert not s.monitor.done()


def test_explicit_timer_survives_a_restart_without_its_deleted_video(tmp_path, monkeypatch, signin):
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 0.1)
    cfg = Config(data_dir=tmp_path / "data")
    with TestClient(create_app(cfg)) as c:
        signin(c)
        db = c.app.state.svc.db
        tv_id = db.insert("tvs", {"name": "Test TV"})
        a, b, keep = (video(db, n, path=f"{n}.mp4", filesize=1, duration=10) for n in ("A", "B", "Keep"))
        r = c.post("/api/timers", json={"tv_id": tv_id, "kind": "start", "at": time.time() + 3600,
                                        "video_ids": [b, a, keep]})
        assert r.status_code == 200, r.text
        assert c.delete(f"/api/videos/{a}").status_code == 200
        assert c.delete(f"/api/videos/{keep}").status_code == 200   # the highest id
        new = video(db, "Replacement", path="new.mp4", filesize=1, duration=10)
        assert new not in (a, keep)
        db.run("UPDATE timers SET fire_at=?", [time.time() + 1.5])
    with TestClient(create_app(cfg)) as c:
        svc = c.app.state.svc
        fake = OffTv()
        svc.player._targets[tv_id] = fake
        until(lambda: fake.played)
        assert fake.played[0].endswith(f"/media/{b}.mp4")
        assert svc.player.session(tv_id).queue == []


# -- library size limit ------------------------------------------------------------------------------------------
def _limited(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    db = DB(cfg.db_path)
    db.set_settings({"retention_gb": 1})
    jm = JobManager(cfg, db, EventBus())
    pm = PlayerManager(cfg, db, jm.bus, jm)
    s = pm.session(db.insert("tvs", {"name": "TV"}))
    old = video(db, "Old", filesize=GIB, last_played_at="2026-01-01T00:00:00+00:00")
    new = video(db, "New", filesize=GIB)
    return db, jm, s, old, new


def test_the_size_limit_does_not_remove_a_playing_or_queued_video(tmp_path):
    db, jm, s, old, new = _limited(tmp_path)
    for state in (PLAYING, PAUSED):
        s.current, s.status = old, {"state": state}
        assert asyncio.run(jm.enforce_retention(keep_id=new)) == []
    s.current, s.status, s.queue = None, {"state": STOPPED}, [old]
    assert asyncio.run(jm.enforce_retention(keep_id=new)) == []
    s.queue, s.waiting = [], old
    assert asyncio.run(jm.enforce_retention(keep_id=new)) == []
    s.waiting = None                                     # released: the next check removes it
    assert asyncio.run(jm.enforce_retention(keep_id=new)) == [old]
    assert db.video(old) is None


def test_the_size_limit_removes_an_idle_video_first(tmp_path):
    db, jm, s, old, new = _limited(tmp_path)
    idle = video(db, "Idle", filesize=GIB, last_played_at="2026-02-01T00:00:00+00:00")
    s.current, s.status = old, {"state": PLAYING}
    assert asyncio.run(jm.enforce_retention(keep_id=new)) == [idle]
    assert db.video(old) is not None
