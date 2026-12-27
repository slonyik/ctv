"""Tiny SQLite layer (no ORM). One shared connection guarded by a lock; WAL mode."""
from __future__ import annotations

import json
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import DEFAULT_SETTINGS, coerce_setting

SCHEMA = [
    # v1
    """
    CREATE TABLE videos (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL DEFAULT '',
        source_id TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        channel TEXT NOT NULL DEFAULT '',
        channel_url TEXT NOT NULL DEFAULT '',
        upload_date TEXT NOT NULL DEFAULT '',      -- YYYYMMDD
        description TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '[]',
        duration REAL,
        width INTEGER, height INTEGER,
        vcodec TEXT NOT NULL DEFAULT '', acodec TEXT NOT NULL DEFAULT '',
        fps REAL, bitrate INTEGER,
        filesize INTEGER,
        path TEXT NOT NULL DEFAULT '',             -- relative to media dir
        folder TEXT NOT NULL DEFAULT '',
        thumb TEXT NOT NULL DEFAULT '', preview TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'queued',     -- queued|resolving|downloading|finalizing|done|failed|cancelled|linked (played without saving: no file)
        error TEXT NOT NULL DEFAULT '',
        submitted_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        last_played_at TEXT,
        play_count INTEGER NOT NULL DEFAULT 0,
        resume_position REAL NOT NULL DEFAULT 0,
        pinned INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX videos_source ON videos(source, source_id);
    CREATE INDEX videos_created ON videos(created_at);
    CREATE VIRTUAL TABLE videos_fts USING fts5(title, channel, description, tags, content='videos', content_rowid='id');
    CREATE TRIGGER videos_ai AFTER INSERT ON videos BEGIN
        INSERT INTO videos_fts(rowid, title, channel, description, tags) VALUES (new.id, new.title, new.channel, new.description, new.tags);
    END;
    CREATE TRIGGER videos_ad AFTER DELETE ON videos BEGIN
        INSERT INTO videos_fts(videos_fts, rowid, title, channel, description, tags) VALUES ('delete', old.id, old.title, old.channel, old.description, old.tags);
    END;
    CREATE TRIGGER videos_au AFTER UPDATE OF title, channel, description, tags ON videos BEGIN
        INSERT INTO videos_fts(videos_fts, rowid, title, channel, description, tags) VALUES ('delete', old.id, old.title, old.channel, old.description, old.tags);
        INSERT INTO videos_fts(rowid, title, channel, description, tags) VALUES (new.id, new.title, new.channel, new.description, new.tags);
    END;
    CREATE TABLE plays (
        id INTEGER PRIMARY KEY,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        tv_id INTEGER,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        position REAL NOT NULL DEFAULT 0
    );
    CREATE INDEX plays_video ON plays(video_id);
    CREATE TABLE tvs (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'dlna',         -- dlna | lg_webos
        ip TEXT NOT NULL DEFAULT '',
        mac TEXT NOT NULL DEFAULT '',
        udn TEXT NOT NULL DEFAULT '',
        dlna_location TEXT NOT NULL DEFAULT '',
        webos_client_key TEXT NOT NULL DEFAULT '',
        max_height INTEGER NOT NULL DEFAULT 1080,
        stream_mode TEXT NOT NULL DEFAULT 'stream', -- stream | wait (play only after download)
        is_default INTEGER NOT NULL DEFAULT 0,
        last_seen TEXT
    );
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE folders (name TEXT PRIMARY KEY);
    """,
    # v2: videos indexed in place from server folders (path is absolute, file is never modified)
    """
    ALTER TABLE videos ADD COLUMN external INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE videos ADD COLUMN file_mtime REAL;
    CREATE INDEX videos_external_path ON videos(external, path);
    """,
    # v3: users, sessions (sign-in) and per-user API tokens for shortcuts
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 0,
        api_token TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        last_login TEXT
    );
    CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY,               -- sha256 of the cookie value
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        last_seen TEXT NOT NULL
    );
    CREATE INDEX sessions_user ON sessions(user_id);
    """,
    # v4: video owners, private videos (stored in media/.private/<user id>/) and per-user private quota
    """
    ALTER TABLE videos ADD COLUMN owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
    ALTER TABLE videos ADD COLUMN private INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE videos ADD COLUMN media_key TEXT NOT NULL DEFAULT '';  -- secret in the TV's URL and file names
    CREATE INDEX videos_owner ON videos(owner_id, private);
    ALTER TABLE users ADD COLUMN private_quota_mb INTEGER;              -- NULL = the private_quota_gb setting
    """,
    # v5: per-user watched state, saved views, playlists
    """
    CREATE TABLE user_videos (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        play_count INTEGER NOT NULL DEFAULT 0,
        last_played_at TEXT,
        resume_position REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, video_id)
    ) WITHOUT ROWID;
    CREATE INDEX user_videos_video ON user_videos(video_id);
    -- until now everyone shared one watched state: everybody starts with it
    INSERT INTO user_videos (user_id, video_id, play_count, last_played_at, resume_position)
        SELECT u.id, v.id, v.play_count, v.last_played_at, v.resume_position FROM users u, videos v
        WHERE v.play_count > 0 OR v.resume_position > 0;
    ALTER TABLE plays ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
    CREATE TABLE saved_views (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        params TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        UNIQUE (user_id, name)
    );
    CREATE TABLE playlists (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE playlist_items (
        playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        position REAL NOT NULL,
        PRIMARY KEY (playlist_id, video_id)
    ) WITHOUT ROWID;
    CREATE INDEX playlist_items_video ON playlist_items(video_id);
    """,
    # v6: per-video start and end points (seconds; NULL = beginning / end of the file)
    """
    ALTER TABLE videos ADD COLUMN play_start REAL;
    ALTER TABLE videos ADD COLUMN play_end REAL;
    """,
    # v7: the original file of a cut video, kept (as __remove__<name>) until space runs low
    """
    CREATE TABLE cut_originals (
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        path TEXT NOT NULL,             -- relative to the media folder
        filesize INTEGER NOT NULL DEFAULT 0,
        offset REAL NOT NULL DEFAULT 0, -- where the cut begins in the original (seconds)
        lead_in REAL NOT NULL DEFAULT 0,-- keyframe cut: seconds before the start point still in the cut file
        saved TEXT NOT NULL DEFAULT '{}', -- the original's metadata and start/end points (JSON)
        created_at TEXT NOT NULL
    );
    """,
    # v8: played without saving (status 'linked' = placeholder with no file), per-user preferences
    """
    ALTER TABLE videos ADD COLUMN stream_only INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN prefs TEXT NOT NULL DEFAULT '{}';
    """,
    # v9: timers: start or stop playback on a TV later (one-time)
    """
    CREATE TABLE timers (
        id INTEGER PRIMARY KEY,
        tv_id INTEGER NOT NULL REFERENCES tvs(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,             -- start | stop
        fire_at REAL,                   -- unix time; NULL for "when it ends" stop timers
        after TEXT,                     -- stop only: video | queue (instead of fire_at)
        video_ids TEXT,                 -- start: JSON list of video ids; NULL = what is queued on the TV then
        label TEXT NOT NULL DEFAULT '', -- what it plays, for the list
        power_off INTEGER NOT NULL DEFAULT 0,
        user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    );
    """,
    # v10: a start timer can play a playlist as it is when the timer fires (deleted with the playlist)
    """
    ALTER TABLE timers ADD COLUMN playlist_id INTEGER REFERENCES playlists(id) ON DELETE CASCADE;
    """,
    # v11: repeating timers (a time of day on chosen weekdays) and saved timers to set again with one click
    """
    ALTER TABLE timers ADD COLUMN repeat_days TEXT;   -- weekdays 0=Mon..6=Sun, e.g. '01234'; NULL = once
    ALTER TABLE timers ADD COLUMN time_of_day TEXT;   -- 'HH:MM' of a repeating timer
    ALTER TABLE timers ADD COLUMN tz TEXT;            -- the browser's time zone for time_of_day (IANA name)
    CREATE TABLE timer_presets (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        tv_id INTEGER NOT NULL REFERENCES tvs(id) ON DELETE CASCADE,
        spec TEXT NOT NULL,             -- the timer to set (JSON, as POST /api/timers takes it)
        user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    );
    """,
    # v12: sound only — LG screen off while a timer's playback runs; videos downloaded as audio + black picture
    """
    ALTER TABLE timers ADD COLUMN screen_off INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE videos ADD COLUMN audio_only INTEGER NOT NULL DEFAULT 0;
    """,
    # v13: site sign-ins (cookies, username/password) for downloads, per user; admins can share one with everyone
    """
    CREATE TABLE site_logins (
        id INTEGER PRIMARY KEY,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        shared INTEGER NOT NULL DEFAULT 0,      -- an admin's entry used for everyone (fallback)
        name TEXT NOT NULL,
        domains TEXT NOT NULL,                  -- space separated, e.g. 'youtube.com youtu.be'
        cookies TEXT NOT NULL DEFAULT '',       -- Netscape cookies.txt
        username TEXT NOT NULL DEFAULT '',
        password TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    # v14: tags (shared; by users, from folders/metadata, from rules), smart playlists, source categories.
    # videos.tags stays: the keywords a video came with (shown as "Keywords").
    """
    CREATE TABLE tags (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        ignored INTEGER NOT NULL DEFAULT 0,     -- deleted while CTV generates it: never generated again
        alias_of INTEGER REFERENCES tags(id) ON DELETE CASCADE,  -- old name of a renamed/merged tag
        created_at TEXT NOT NULL
    );
    CREATE TABLE video_tags (
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
        source TEXT NOT NULL,                   -- user | auto | rule | hidden (a user removed an auto/rule tag)
        added_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        added_at TEXT NOT NULL,
        PRIMARY KEY (video_id, tag_id)
    ) WITHOUT ROWID;
    CREATE INDEX video_tags_tag ON video_tags(tag_id);
    CREATE TABLE tag_rules (
        id INTEGER PRIMARY KEY,
        tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
        field TEXT NOT NULL,                    -- title | channel | folder | keywords | description | any
        contains TEXT NOT NULL,
        created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    );
    ALTER TABLE playlists ADD COLUMN rule TEXT; -- NULL = normal playlist; JSON {all, any, none, sort, order} = smart
    ALTER TABLE videos ADD COLUMN categories TEXT NOT NULL DEFAULT '[]';
    """,
    # v15: video ids are never reused (AUTOINCREMENT), so a queue, a waiting TV or a timer holding the id of a
    # deleted video can't play a different one later. Same columns and ids; rebuilt with foreign keys off (_migrate).
    """
    CREATE TABLE videos_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL DEFAULT '',
        source_id TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        channel TEXT NOT NULL DEFAULT '',
        channel_url TEXT NOT NULL DEFAULT '',
        upload_date TEXT NOT NULL DEFAULT '',      -- YYYYMMDD
        description TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '[]',
        duration REAL,
        width INTEGER, height INTEGER,
        vcodec TEXT NOT NULL DEFAULT '', acodec TEXT NOT NULL DEFAULT '',
        fps REAL, bitrate INTEGER,
        filesize INTEGER,
        path TEXT NOT NULL DEFAULT '',             -- relative to media dir
        folder TEXT NOT NULL DEFAULT '',
        thumb TEXT NOT NULL DEFAULT '', preview TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'queued',     -- queued|resolving|downloading|finalizing|done|failed|cancelled|linked (played without saving: no file)
        error TEXT NOT NULL DEFAULT '',
        submitted_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        last_played_at TEXT,
        play_count INTEGER NOT NULL DEFAULT 0,
        resume_position REAL NOT NULL DEFAULT 0,
        pinned INTEGER NOT NULL DEFAULT 0,
        external INTEGER NOT NULL DEFAULT 0,
        file_mtime REAL,
        owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        private INTEGER NOT NULL DEFAULT 0,
        media_key TEXT NOT NULL DEFAULT '',
        play_start REAL, play_end REAL,
        stream_only INTEGER NOT NULL DEFAULT 0,
        audio_only INTEGER NOT NULL DEFAULT 0,
        categories TEXT NOT NULL DEFAULT '[]'
    );
    INSERT INTO videos_new (id, source, source_id, url, title, channel, channel_url, upload_date, description, tags,
        duration, width, height, vcodec, acodec, fps, bitrate, filesize, path, folder, thumb, preview, status, error,
        submitted_by, created_at, last_played_at, play_count, resume_position, pinned, external, file_mtime, owner_id,
        private, media_key, play_start, play_end, stream_only, audio_only, categories)
    SELECT id, source, source_id, url, title, channel, channel_url, upload_date, description, tags,
        duration, width, height, vcodec, acodec, fps, bitrate, filesize, path, folder, thumb, preview, status, error,
        submitted_by, created_at, last_played_at, play_count, resume_position, pinned, external, file_mtime, owner_id,
        private, media_key, play_start, play_end, stream_only, audio_only, categories FROM videos;
    DROP TABLE videos;
    ALTER TABLE videos_new RENAME TO videos;
    CREATE INDEX videos_source ON videos(source, source_id);
    CREATE INDEX videos_created ON videos(created_at);
    CREATE INDEX videos_external_path ON videos(external, path);
    CREATE INDEX videos_owner ON videos(owner_id, private);
    CREATE TRIGGER videos_ai AFTER INSERT ON videos BEGIN
        INSERT INTO videos_fts(rowid, title, channel, description, tags) VALUES (new.id, new.title, new.channel, new.description, new.tags);
    END;
    CREATE TRIGGER videos_ad AFTER DELETE ON videos BEGIN
        INSERT INTO videos_fts(videos_fts, rowid, title, channel, description, tags) VALUES ('delete', old.id, old.title, old.channel, old.description, old.tags);
    END;
    CREATE TRIGGER videos_au AFTER UPDATE OF title, channel, description, tags ON videos BEGIN
        INSERT INTO videos_fts(videos_fts, rowid, title, channel, description, tags) VALUES ('delete', old.id, old.title, old.channel, old.description, old.tags);
        INSERT INTO videos_fts(rowid, title, channel, description, tags) VALUES (new.id, new.title, new.channel, new.description, new.tags);
    END;
    INSERT INTO videos_fts(videos_fts) VALUES ('rebuild');
    """,
    """
    CREATE TABLE watch_later (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        UNIQUE(user_id, video_id)
    );
    ALTER TABLE user_videos ADD COLUMN dismissed INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE videos ADD COLUMN completed_at TEXT;
    CREATE TABLE captions (
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        language TEXT NOT NULL, vtt TEXT NOT NULL, srt TEXT NOT NULL
    );
    CREATE TABLE subscriptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        url TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', auto INTEGER NOT NULL,
        checked TEXT, error TEXT, entries TEXT NOT NULL DEFAULT '[]',
        UNIQUE(user_id, url)
    );
    CREATE TABLE subscription_seen (
        subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
        url TEXT NOT NULL, PRIMARY KEY(subscription_id, url)
    );
    """,
    # v17: a trigram index for "contains" search (any part of a word, case and accents ignored)
    """
    CREATE VIRTUAL TABLE videos_tri USING fts5(title, channel, description, tags, content='videos', content_rowid='id',
        tokenize='trigram remove_diacritics 1');
    CREATE TRIGGER videos_tri_ai AFTER INSERT ON videos BEGIN
        INSERT INTO videos_tri(rowid, title, channel, description, tags) VALUES (new.id, new.title, new.channel, new.description, new.tags);
    END;
    CREATE TRIGGER videos_tri_ad AFTER DELETE ON videos BEGIN
        INSERT INTO videos_tri(videos_tri, rowid, title, channel, description, tags) VALUES ('delete', old.id, old.title, old.channel, old.description, old.tags);
    END;
    CREATE TRIGGER videos_tri_au AFTER UPDATE OF title, channel, description, tags ON videos BEGIN
        INSERT INTO videos_tri(videos_tri, rowid, title, channel, description, tags) VALUES ('delete', old.id, old.title, old.channel, old.description, old.tags);
        INSERT INTO videos_tri(rowid, title, channel, description, tags) VALUES (new.id, new.title, new.channel, new.description, new.tags);
    END;
    INSERT INTO videos_tri(videos_tri) VALUES ('rebuild');
    """,
]


_OPENERS = " \t[({<\"'„“‘«‹¿¡-–—|#*"


def fold(text: str | None) -> str:
    """For "starts with" search: lower case, no accents, no leading spaces or opening brackets/quotes."""
    s = unicodedata.normalize("NFKD", (text or "").casefold())
    return "".join(c for c in s if not unicodedata.combining(c)).lstrip(_OPENERS)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("fold", 1, fold, deterministic=True)
        self.lock = threading.RLock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self) -> None:
        ver = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if ver >= len(SCHEMA):
            return
        # Foreign keys off while migrating (SQLite's way to rebuild a table: dropping `videos` must not cascade);
        # checked before each commit, so a migration that broke a reference is rolled back.
        with self.lock:
            self.conn.execute("PRAGMA foreign_keys=OFF")
            try:
                for i, script in enumerate(SCHEMA[ver:], start=ver + 1):
                    self.conn.executescript("BEGIN;" + script + f"PRAGMA user_version={i};")   # no COMMIT yet
                    if bad := self.conn.execute("PRAGMA foreign_key_check").fetchall():
                        self.conn.execute("ROLLBACK")
                        raise RuntimeError(f"Database upgrade to version {i} broke {len(bad)} references, e.g. {tuple(bad[0])}")
                    self.conn.execute("COMMIT")
            finally:
                self.conn.execute("PRAGMA foreign_keys=ON")

    # -- generic helpers -------------------------------------------------
    @contextmanager
    def tx(self):
        """One transaction (many writes, one commit); nested calls join the outer one."""
        with self.lock:
            if self.conn.in_transaction:
                yield
                return
            self.conn.execute("BEGIN")
            try:
                yield
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    def all(self, sql: str, args: Iterable[Any] = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def one(self, sql: str, args: Iterable[Any] = ()) -> dict | None:
        with self.lock:
            r = self.conn.execute(sql, tuple(args)).fetchone()
            return dict(r) if r else None

    def run(self, sql: str, args: Iterable[Any] = ()) -> int:
        """Execute; returns lastrowid (INSERT) or rowcount."""
        with self.lock:
            cur = self.conn.execute(sql, tuple(args))
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

    def insert(self, table: str, row: dict) -> int:
        cols = ", ".join(row)
        qs = ", ".join("?" for _ in row)
        return self.run(f"INSERT INTO {table} ({cols}) VALUES ({qs})", row.values())

    def update(self, table: str, id_: int, fields: dict) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self.run(f"UPDATE {table} SET {sets} WHERE id=?", [*fields.values(), id_])

    # -- videos ------------------------------------------------------------
    def video(self, vid: int) -> dict | None:
        return decode_video(self.one("SELECT * FROM videos WHERE id=?", [vid]))

    # -- settings ------------------------------------------------------------
    def settings(self) -> dict:
        out = dict(DEFAULT_SETTINGS)
        for r in self.all("SELECT key, value FROM settings"):
            if r["key"] in out:
                out[r["key"]] = json.loads(r["value"])
        return out

    def set_settings(self, values: dict) -> dict:
        for k, v in values.items():
            if k not in DEFAULT_SETTINGS:
                raise KeyError(k)
            v = coerce_setting(k, v)
            self.run("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     [k, json.dumps(v)])
        return self.settings()


def decode_video(row: dict | None) -> dict | None:
    if row is None:
        return None
    try:
        row["tags"] = json.loads(row.get("tags") or "[]")
    except ValueError:
        row["tags"] = []
    try:
        row["categories"] = json.loads(row.get("categories") or "[]")
    except ValueError:
        row["categories"] = []
    row["pinned"] = bool(row.get("pinned"))
    row["private"] = bool(row.get("private"))
    return row
