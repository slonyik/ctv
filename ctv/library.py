"""Library query building: filter / search / sort / group → SQL. Pure and unit-tested."""
from __future__ import annotations

import re
from dataclasses import dataclass, fields

from . import access
from .db import DB, decode_video

SORTS = {
    "added": "v.created_at",
    "watched": "@last",
    "uploaded": "v.upload_date",
    "duration": "v.duration",
    "title": "v.title COLLATE NOCASE",
    "size": "v.filesize",
    "plays": "@plays",
    "position": "pi.position",          # only with a playlist filter
    "channel": "v.channel COLLATE NOCASE",
    "resolution": "v.height",
}

_DUR_IDX = ("CASE WHEN v.duration IS NULL THEN 9 WHEN v.duration < 300 THEN 1 WHEN v.duration < 1200 THEN 2 "
            "WHEN v.duration < 3600 THEN 3 ELSE 4 END")
_DUR_LABEL = ("CASE WHEN v.duration IS NULL THEN 'Unknown length' WHEN v.duration < 300 THEN 'Short (< 5 min)' "
              "WHEN v.duration < 1200 THEN 'Medium (5–20 min)' WHEN v.duration < 3600 THEN 'Long (20–60 min)' "
              "ELSE 'Very long (> 1 h)' END")

# group name -> (label expression, ordering expression)
GROUPS = {
    "added": ("date(v.created_at, 'localtime')", "date(v.created_at, 'localtime')"),
    "watched": ("COALESCE(date(@last, 'localtime'), 'Never watched')", "COALESCE(@last, '')"),
    "uploaded": ("CASE WHEN v.upload_date = '' THEN 'Unknown' ELSE substr(v.upload_date,1,4) || '-' || substr(v.upload_date,5,2) END",
                 "v.upload_date"),
    "duration": (_DUR_LABEL, _DUR_IDX),
    "channel": ("COALESCE(NULLIF(v.channel, ''), 'Unknown channel')", "v.channel COLLATE NOCASE"),
    "folder": ("COALESCE(NULLIF(v.folder, ''), '(root)')", "v.folder COLLATE NOCASE"),
    "source": ("v.source", "v.source"),
    "submitter": ("COALESCE(NULLIF(v.submitted_by, ''), 'Unknown')", "v.submitted_by"),
}
# Groups whose natural order is "newest first" when no explicit order is requested.
_DESC_GROUPS = {"added", "watched", "uploaded"}

DATE_FIELDS = {"added": "v.created_at", "watched": "@last", "watched_any": "v.last_played_at", "uploaded": "v.upload_date"}


def _per_viewer(sql: str, user: dict | None) -> str:
    """Watched state is per user (table user_videos, joined as uv); guests see the totals of everyone."""
    if user is None:
        return sql.replace("@last", "v.last_played_at").replace("@plays", "v.play_count")
    return sql.replace("@last", "uv.last_played_at").replace("@plays", "IFNULL(uv.play_count,0)")


@dataclass
class Filter:
    q: str = ""
    folder: str | None = None
    channel: str | None = None
    source: str | None = None
    status: str | None = None          # done | failed | active | linked (played without saving) | any
    submitted_by: str | None = None
    min_dur: float | None = None       # seconds
    max_dur: float | None = None
    date_field: str = "added"
    date_from: str | None = None       # YYYY-MM-DD
    date_to: str | None = None
    min_height: int | None = None
    pinned: bool | None = None
    external: bool | None = None       # True = files from server folders, False = downloaded by CTV
    watched: str | None = None         # true/false = played by the viewer (at least once / never); anyone/nobody = by anyone
    visibility: str | None = None      # private | shared
    owner: str | None = None           # me | none | <user id>  (none and ids: admins only)
    playlist: int | None = None
    streams: str | None = None         # hide = leave out videos played without saving (not in a playlist's view)

    @classmethod
    def from_dict(cls, d: dict) -> "Filter":
        names = {f.name for f in fields(cls)}
        clean = {k: v for k, v in (d or {}).items() if k in names and v not in (None, "")}
        if clean.get("folder") == "/":   # UI sends "/" for the library root
            clean["folder"] = ""
        for k in ("min_dur", "max_dur"):
            if k in clean:
                clean[k] = float(clean[k])
        for k in ("min_height", "playlist"):
            if k in clean:
                clean[k] = int(clean[k])
        for k in ("pinned", "external"):
            if k in clean and not isinstance(clean[k], bool):
                clean[k] = str(clean[k]).lower() in ("1", "true", "yes")
        if "watched" in clean:
            w = str(clean["watched"]).lower()
            clean["watched"] = w if w in ("anyone", "nobody") else "true" if w in ("1", "true", "yes") else "false"
        return cls(**clean)


def fts_query(q: str) -> str:
    """User text → safe FTS5 query: every word must match as a prefix."""
    tokens = re.findall(r"\w+", q, flags=re.UNICODE)
    return " ".join(f'"{t}"*' for t in tokens)


def build_where(f: Filter, scope: tuple[str, list] = ("", []), user: dict | None = None) -> tuple[str, list]:
    """scope: access.visible_sql(user), so nobody gets videos they may not see."""
    where, args = ([scope[0]], list(scope[1])) if scope[0] else ([], [])
    if f.owner == "me":
        where.append("v.owner_id = ?")
        args.append(user["id"] if user else -1)
    elif f.owner and access.is_admin(user):
        if f.owner == "none":
            where.append("v.owner_id IS NULL")
        elif f.owner.isdigit():
            where.append("v.owner_id = ?")
            args.append(int(f.owner))
    if f.q and fts_query(f.q):
        where.append("v.id IN (SELECT rowid FROM videos_fts WHERE videos_fts MATCH ?)")
        args.append(fts_query(f.q))
    if f.folder is not None:
        where.append("v.folder = ?")
        args.append(f.folder)
    for col in ("channel", "source", "submitted_by"):
        val = getattr(f, col)
        if val is not None:
            where.append(f"v.{col} = ?")
            args.append(val)
    status = f.status or "any"
    if status == "active":
        where.append("v.status IN ('queued','resolving','downloading','finalizing')")
    elif status != "any":
        where.append("v.status = ?")
        args.append(status)
    if f.min_dur is not None:
        where.append("v.duration >= ?")
        args.append(f.min_dur)
    if f.max_dur is not None:
        where.append("v.duration <= ?")
        args.append(f.max_dur)
    col = DATE_FIELDS.get(f.date_field, "v.created_at")
    if f.date_field == "uploaded":
        if f.date_from:
            where.append(f"{col} >= ?")
            args.append(f.date_from.replace("-", ""))
        if f.date_to:
            where.append(f"{col} <= ? AND {col} <> ''")
            args.append(f.date_to.replace("-", ""))
    else:
        if f.date_from:
            where.append(f"date({col}, 'localtime') >= ?")
            args.append(f.date_from)
        if f.date_to:
            where.append(f"date({col}, 'localtime') <= ?")
            args.append(f.date_to)
    if f.min_height is not None:
        where.append("v.height >= ?")
        args.append(f.min_height)
    if f.pinned is not None:
        where.append("v.pinned = ?")
        args.append(1 if f.pinned else 0)
    w = {True: "true", False: "false"}.get(f.watched, f.watched)   # type: ignore[arg-type]
    if w in ("true", "false"):
        where.append("@plays > 0" if w == "true" else "@plays = 0")
    elif w in ("anyone", "nobody"):
        where.append("v.play_count > 0" if w == "anyone" else "v.play_count = 0")
    if f.external is not None:
        where.append(f"v.external = {1 if f.external else 0}")
    if f.visibility in ("private", "shared"):
        where.append(f"v.private = {1 if f.visibility == 'private' else 0}")
    if f.streams == "hide" and f.playlist is None:
        where.append("v.stream_only = 0")
    return _per_viewer((" WHERE " + " AND ".join(where)) if where else "", user), args


def _from(f: Filter, user: dict | None) -> tuple[str, list]:
    """FROM clause: videos, plus the viewer's watched state and the playlist being filtered on."""
    sql, args = "FROM videos v", []
    if user is not None:
        sql += " LEFT JOIN user_videos uv ON uv.video_id = v.id AND uv.user_id = ?"
        args.append(user["id"])
    if f.playlist is not None:
        sql += " JOIN playlist_items pi ON pi.video_id = v.id AND pi.playlist_id = ?"
        args.append(f.playlist)
    return sql, args


def build_query(f: Filter, sort: str = "added", order: str = "desc", group: str | None = None,
                limit: int = 500, offset: int = 0, user: dict | None = None) -> tuple[str, list, str, list]:
    """Returns (select_sql, args, count_sql, count_args) for the library as `user` sees it (None = guest)."""
    frm, fargs = _from(f, user)
    where, wargs = build_where(f, access.visible_sql(user), user)
    args = [*fargs, *wargs]
    order = "ASC" if str(order).lower() == "asc" else "DESC"
    if sort == "position" and f.playlist is None:
        sort = "added"
    sort_expr = _per_viewer(SORTS.get(sort, SORTS["added"]), user)
    nulls = f"({sort_expr.split(' ')[0]} IS NULL)"     # NULLs always last
    group_sel, group_order = "NULL", ""
    if group in GROUPS:
        label, gorder = GROUPS[group]
        gdir = "DESC" if group in _DESC_GROUPS else "ASC"
        if group == sort.split(" ")[0]:
            gdir = order
        group_sel, group_order = _per_viewer(label, user), _per_viewer(f"{gorder} {gdir}, ", user)
    mine = _per_viewer("@plays AS my_play_count, @last AS my_last_played_at, ", user) + (
        "IFNULL(uv.resume_position, 0)" if user is not None else "v.resume_position") + " AS my_resume_position"
    sql = (f"SELECT v.*, {mine}, {group_sel} AS group_key {frm}{where} "
           f"ORDER BY {group_order}{nulls}, {sort_expr} {order}, v.id DESC LIMIT ? OFFSET ?")
    csql = f"SELECT COUNT(*) AS n, COALESCE(SUM(v.filesize),0) AS bytes, COALESCE(SUM(v.duration),0) AS seconds {frm}{where}"
    return sql, [*args, int(limit), int(offset)], csql, args


def query(db: DB, f: Filter, sort: str = "added", order: str = "desc", group: str | None = None,
          limit: int = 500, offset: int = 0, user: dict | None = None) -> dict:
    """The library as `user` sees it (None = guest)."""
    sql, args, csql, cargs = build_query(f, sort, order, group, limit, offset, user)
    items = [access.annotate(user, decode_video(r)) for r in db.all(sql, args)]
    totals = db.one(csql, cargs) or {"n": 0, "bytes": 0, "seconds": 0}
    return {"items": items, "total": totals["n"], "total_bytes": totals["bytes"], "total_seconds": totals["seconds"]}


def matching_ids(db: DB, f: Filter, sort: str = "added", order: str = "desc", user: dict | None = None) -> list[int]:
    sql, args, _, _ = build_query(f, sort, order, None, limit=100000, user=user)
    return [r["id"] for r in db.all(sql, args)]


def facets(db: DB, user: dict | None = None) -> dict:
    cond, args = access.visible_sql(user, alias="videos")
    w = f" AND {cond}" if cond else ""
    out = {
        "playlists": db.all("SELECT p.id, p.name, (SELECT COUNT(*) FROM playlist_items i WHERE i.playlist_id=p.id) AS n "
                            "FROM playlists p ORDER BY p.name COLLATE NOCASE") if user else [],
        "channels": db.all(f"SELECT channel AS value, COUNT(*) AS n FROM videos WHERE channel<>''{w} GROUP BY channel ORDER BY n DESC, channel LIMIT 300", args),
        "sources": db.all(f"SELECT source AS value, COUNT(*) AS n FROM videos WHERE source<>''{w} GROUP BY source ORDER BY n DESC", args),
        "submitters": db.all(f"SELECT submitted_by AS value, COUNT(*) AS n FROM videos WHERE submitted_by<>''{w} GROUP BY submitted_by ORDER BY n DESC", args),
        "folders": db.all(f"SELECT folder AS value, COUNT(*) AS n FROM videos WHERE private=0{w} GROUP BY folder ORDER BY folder", args),
    }
    if access.is_admin(user):
        out["owners"] = db.all("SELECT u.id, u.username, COUNT(v.id) AS n FROM users u LEFT JOIN videos v ON v.owner_id = u.id "
                               "GROUP BY u.id ORDER BY u.username COLLATE NOCASE")
    return out
