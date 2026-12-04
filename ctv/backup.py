"""Full backup and restore of the database (data/ctv.db): videos, users, watched state, playlists, settings, TVs, ….

Video files, thumbnails and previews are not included (they stay in data/media, data/thumbs, data/previews).

A backup is a consistent SQLite snapshot taken while CTV runs. A restore can't swap the open database, so the
checked file is stored as data/restore-pending.db and put in place on the next start, before the database is
opened; the database it replaces is kept as data/ctv-before-restore-<time>.db.
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from .db import DB, SCHEMA

log = logging.getLogger(__name__)

PENDING = "restore-pending.db"
REQUIRED_TABLES = {"videos", "tvs", "settings", "folders"}


class BackupError(ValueError):
    pass


def snapshot(db: DB, dest: Path) -> None:
    """Write a consistent copy of the live database to `dest`."""
    dest.unlink(missing_ok=True)
    out = sqlite3.connect(str(dest))
    try:
        with db.lock:
            db.conn.backup(out)
        out.execute("PRAGMA journal_mode=DELETE")   # one self-contained file, no -wal/-shm next to it
    finally:
        out.close()


def check(path: Path) -> dict:
    """Is `path` a CTV database this version can use? Returns a summary; raises BackupError if not."""
    try:
        # immutable: only read, never create -wal/-shm files next to the upload
        con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error as e:
        raise BackupError(f"Not a database file: {e}") from None
    try:
        try:
            ok = con.execute("PRAGMA quick_check").fetchone()[0]
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.DatabaseError:
            raise BackupError("This is not a CTV backup (not an SQLite database)") from None
        if ok != "ok":
            raise BackupError(f"The backup is damaged: {ok}")
        if not REQUIRED_TABLES <= tables:
            raise BackupError("This is not a CTV backup (tables are missing)")
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version > len(SCHEMA):
            raise BackupError(f"The backup is from a newer CTV (database version {version}; this one knows {len(SCHEMA)}): "
                              "update CTV first")
        count = lambda t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] if t in tables else 0  # noqa: E731
        users = [r[0] for r in con.execute("SELECT username FROM users WHERE is_admin=1 ORDER BY username")] if "users" in tables else []
        return {
            "version": version, "current_version": len(SCHEMA),
            "videos": count("videos"), "users": count("users"), "admins": users, "tvs": count("tvs"),
            "playlists": count("playlists"), "plays": count("plays"),
            "newest_video": (con.execute("SELECT MAX(created_at) FROM videos").fetchone()[0] or "")[:19],
        }
    finally:
        con.close()


def apply_pending(data_dir: Path) -> str | None:
    """On start, before the database is opened: put a pending restore in place. Returns what was done."""
    pending, live = data_dir / PENDING, data_dir / "ctv.db"
    if not pending.exists():
        return None
    try:
        check(pending)
    except BackupError as e:
        bad = pending.with_name(f"restore-rejected-{datetime.now():%Y%m%d-%H%M%S}.db")
        pending.rename(bad)
        log.error("Pending restore rejected (%s); kept as %s, the current database stays", e, bad.name)
        return None
    keep = None
    if live.exists():
        con = sqlite3.connect(str(live))          # fold the WAL into the file so the kept copy is complete
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        keep = data_dir / f"ctv-before-restore-{datetime.now():%Y%m%d-%H%M%S}.db"
        shutil.move(live, keep)
    for suffix in ("-wal", "-shm"):
        (data_dir / f"ctv.db{suffix}").unlink(missing_ok=True)
    shutil.move(pending, live)
    msg = f"Database restored from backup; the previous one is kept as {keep.name}" if keep else "Database restored from backup"
    log.warning(msg)
    return msg
