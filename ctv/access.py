"""Who may see and change which video, and how much private space a user has.

* A **private** video is visible only to its owner and to admins.
* Any video can be changed (renamed, moved, pinned, made private or shared, deleted, retried) only by its
  owner or an admin. Videos without an owner (older ones, scanned files) are admin-only.
"""
from __future__ import annotations

from .db import DB

PRIVATE_DIR = ".private"   # under media_dir; safe_folder() strips leading dots, so no normal folder can clash


def is_admin(user: dict | None) -> bool:
    return bool(user and user["is_admin"])


def can_see(user: dict | None, v: dict) -> bool:
    return not v.get("private") or is_admin(user) or (user is not None and v.get("owner_id") == user["id"])


def can_change(user: dict | None, v: dict) -> bool:
    return user is not None and (is_admin(user) or v.get("owner_id") == user["id"])


def visible_sql(user: dict | None, alias: str = "v") -> tuple[str, list]:
    """SQL condition (without WHERE/AND) limiting rows to what the user may see; '' = everything."""
    if is_admin(user):
        return "", []
    if user is None:
        return f"{alias}.private = 0", []
    return f"({alias}.private = 0 OR {alias}.owner_id = ?)", [user["id"]]


def annotate(user: dict | None, v: dict) -> dict:
    """Add the per-viewer flags the UI uses."""
    v["can_change"] = can_change(user, v)
    v["mine"] = user is not None and v.get("owner_id") == user["id"]
    return v


def private_dir(user_id: int) -> str:
    """Folder (relative to media_dir) holding a user's private videos."""
    return f"{PRIVATE_DIR}/{int(user_id)}"


def quota(db: DB, user_id: int) -> dict:
    """Private space of a user in bytes: {'used', 'limit'}. Videos still downloading count as 0."""
    u = db.one("SELECT private_quota_mb FROM users WHERE id=?", [user_id]) or {}
    limit = (u.get("private_quota_mb") * 1024**2 if u.get("private_quota_mb") is not None
             else int(float(db.settings()["private_quota_gb"]) * 1024**3))
    used = db.one("SELECT COALESCE(SUM(filesize), 0) n FROM videos WHERE owner_id=? AND private=1 AND status='done'",
                  [user_id])["n"]
    # kept originals of cut videos count too, but they are removed first when the space is needed
    originals = db.one("SELECT COALESCE(SUM(c.filesize), 0) n FROM cut_originals c JOIN videos v ON v.id=c.video_id "
                       "WHERE v.owner_id=? AND v.private=1", [user_id])["n"]
    return {"used": used + originals, "limit": limit, "originals": originals}


def check_room(db: DB, user_id: int, size: int = 0) -> str | None:
    """None if `size` more bytes fit in the user's private space, else a user-facing message."""
    q = quota(db, user_id)
    q["used"] -= q["originals"]   # reclaimable
    if q["used"] >= q["limit"] or (size and q["used"] + size > q["limit"]):
        mb = lambda b: f"{b / 1024**2:,.0f} MB"   # noqa: E731
        need = f" (this video is about {mb(size)})" if size else ""
        return f"Not enough private space: {mb(q['used'])} of {mb(q['limit'])} used{need}"
    return None
