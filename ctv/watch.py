"""Per-user watched state: play count, last played and resume position (table user_videos).

The totals on `videos` (play_count, last_played_at, resume_position) are still kept up to date: guests see
them, retention uses them, and the drawer shows how often a video was played by anyone.
"""
from __future__ import annotations

from .db import DB, now

_UPSERT = ("INSERT INTO user_videos (user_id, video_id, play_count, last_played_at, resume_position) VALUES (?, ?, ?, ?, ?) "
           "ON CONFLICT (user_id, video_id) DO UPDATE SET ")


def started(db: DB, user_id: int, vid: int) -> None:
    """A play started."""
    t = now()
    db.run(_UPSERT + "dismissed = 0, play_count = play_count + 1, last_played_at = excluded.last_played_at", [user_id, vid, 1, t, 0])


def position(db: DB, user_id: int, vid: int) -> float:
    r = db.one("SELECT resume_position FROM user_videos WHERE user_id=? AND video_id=?", [user_id, vid])
    return (r or {}).get("resume_position") or 0


def save_position(db: DB, user_id: int, vid: int, pos: float) -> None:
    db.run(_UPSERT + "resume_position = excluded.resume_position", [user_id, vid, 0, None, pos])


def mark(db: DB, user_id: int, vid: int, watched: bool) -> None:
    """Mark watched (counts as one play if never played; resume position cleared) or unwatched (forgotten)."""
    if watched:
        db.run(_UPSERT + "play_count = MAX(play_count, 1), last_played_at = COALESCE(last_played_at, excluded.last_played_at), "
               "resume_position = 0", [user_id, vid, 1, now(), 0])
    else:
        db.run("DELETE FROM user_videos WHERE user_id=? AND video_id=?", [user_id, vid])
