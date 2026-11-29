"""Library query building: filter / search / sort / group → SQL. Pure and unit-tested."""
from __future__ import annotations

import re
from dataclasses import dataclass, fields

from .db import DB, decode_video

SORTS = {
    "added": "v.created_at",
    "watched": "v.last_played_at",
    "uploaded": "v.upload_date",
    "duration": "v.duration",
    "title": "v.title COLLATE NOCASE",
    "size": "v.filesize",
    "plays": "v.play_count",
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
    "watched": ("COALESCE(date(v.last_played_at, 'localtime'), 'Never watched')", "COALESCE(v.last_played_at, '')"),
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

DATE_FIELDS = {"added": "v.created_at", "watched": "v.last_played_at", "uploaded": "v.upload_date"}


@dataclass
class Filter:
    q: str = ""
    folder: str | None = None
    channel: str | None = None
    source: str | None = None
    status: str | None = None          # done | failed | active | any
    submitted_by: str | None = None
    min_dur: float | None = None       # seconds
    max_dur: float | None = None
    date_field: str = "added"
    date_from: str | None = None       # YYYY-MM-DD
    date_to: str | None = None
    min_height: int | None = None
    pinned: bool | None = None
    watched: bool | None = None        # True = played at least once

    @classmethod
    def from_dict(cls, d: dict) -> "Filter":
        names = {f.name for f in fields(cls)}
        clean = {k: v for k, v in (d or {}).items() if k in names and v not in (None, "")}
        if clean.get("folder") == "/":   # UI sends "/" for the library root
            clean["folder"] = ""
        for k in ("min_dur", "max_dur"):
            if k in clean:
                clean[k] = float(clean[k])
        if "min_height" in clean:
            clean["min_height"] = int(clean["min_height"])
        for k in ("pinned", "watched"):
            if k in clean and not isinstance(clean[k], bool):
                clean[k] = str(clean[k]).lower() in ("1", "true", "yes")
        return cls(**clean)


def fts_query(q: str) -> str:
    """User text → safe FTS5 query: every word must match as a prefix."""
    tokens = re.findall(r"\w+", q, flags=re.UNICODE)
    return " ".join(f'"{t}"*' for t in tokens)


def build_where(f: Filter) -> tuple[str, list]:
    where, args = [], []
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
    if f.watched is not None:
        where.append("v.play_count > 0" if f.watched else "v.play_count = 0")
    return (" WHERE " + " AND ".join(where)) if where else "", args


def build_query(f: Filter, sort: str = "added", order: str = "desc", group: str | None = None,
                limit: int = 500, offset: int = 0) -> tuple[str, list, str, list]:
    """Returns (select_sql, args, count_sql, count_args)."""
    where, args = build_where(f)
    order = "ASC" if str(order).lower() == "asc" else "DESC"
    sort_expr = SORTS.get(sort, SORTS["added"])
    nulls = f"({sort_expr.split(' ')[0]} IS NULL)"     # NULLs always last
    group_sel, group_order = "NULL", ""
    if group in GROUPS:
        label, gorder = GROUPS[group]
        gdir = "DESC" if group in _DESC_GROUPS else "ASC"
        if group == sort.split(" ")[0]:
            gdir = order
        group_sel, group_order = label, f"{gorder} {gdir}, "
    sql = (f"SELECT v.*, {group_sel} AS group_key FROM videos v{where} "
           f"ORDER BY {group_order}{nulls}, {sort_expr} {order}, v.id DESC LIMIT ? OFFSET ?")
    return sql, [*args, int(limit), int(offset)], f"SELECT COUNT(*) AS n, COALESCE(SUM(v.filesize),0) AS bytes, COALESCE(SUM(v.duration),0) AS seconds FROM videos v{where}", args


def query(db: DB, f: Filter, sort: str = "added", order: str = "desc", group: str | None = None,
          limit: int = 500, offset: int = 0) -> dict:
    sql, args, csql, cargs = build_query(f, sort, order, group, limit, offset)
    items = [decode_video(r) for r in db.all(sql, args)]
    totals = db.one(csql, cargs) or {"n": 0, "bytes": 0, "seconds": 0}
    return {"items": items, "total": totals["n"], "total_bytes": totals["bytes"], "total_seconds": totals["seconds"]}


def matching_ids(db: DB, f: Filter, sort: str = "added", order: str = "desc") -> list[int]:
    sql, args, _, _ = build_query(f, sort, order, None, limit=100000)
    return [r["id"] for r in db.all(sql, args)]


def facets(db: DB) -> dict:
    return {
        "channels": db.all("SELECT channel AS value, COUNT(*) AS n FROM videos WHERE channel<>'' GROUP BY channel ORDER BY n DESC, channel LIMIT 300"),
        "sources": db.all("SELECT source AS value, COUNT(*) AS n FROM videos WHERE source<>'' GROUP BY source ORDER BY n DESC"),
        "submitters": db.all("SELECT submitted_by AS value, COUNT(*) AS n FROM videos WHERE submitted_by<>'' GROUP BY submitted_by ORDER BY n DESC"),
        "folders": db.all("SELECT folder AS value, COUNT(*) AS n FROM videos GROUP BY folder ORDER BY folder"),
    }
