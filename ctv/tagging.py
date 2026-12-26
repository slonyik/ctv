"""Tags: shared labels on videos, set by people, from folders and metadata ("auto"), and by rules.

* ``video_tags.source`` is ``user`` (someone added it), ``auto`` (folder names, source categories, a file's
  genre), ``rule`` (an auto-tag rule matched) or ``hidden`` (someone removed an auto/rule tag from this video:
  it is not generated for it again).
* A tag deleted everywhere while CTV still generates it is kept as ``ignored`` and never generated again.
* A renamed or merged tag leaves its old name behind as an alias (``alias_of``), so what was generated under
  the old name lands on the new tag. A video that had both merged tags keeps the stronger assignment:
  ``user`` > ``rule`` > ``auto`` > ``hidden``, so a merge never takes a visible tag off a video.
* ``videos.tags`` is something else: the keywords a video came with (YouTube keywords). They stay searchable.
"""
from __future__ import annotations

import json
import logging
import re

from .db import DB, now

log = logging.getLogger(__name__)

MAX_LEN = 40
RULE_FIELDS = ("any", "title", "channel", "folder", "keywords", "description")
# folder names that say nothing about the videos in them
_GENERIC = {"data", "media", "video", "videos", "movies", "downloads", "download", "files", "new", "misc",
            "other", "others", "tmp", "temp", "private", "stuff", "various"}
# which of two assignments of one tag to a video wins in a merge: added by hand, then generated, then removed
_RANK = "CASE {r}.source WHEN 'user' THEN 3 WHEN 'rule' THEN 2 WHEN 'auto' THEN 1 ELSE 0 END"
_EPISODE = re.compile(r"^(s\d{1,2}(e\d{1,3})?|e\d{1,3}|season\s*\d+|\d{1,2}x\d{1,3})$", re.I)


def clean_name(s: str) -> str:
    """User text → tag name: no leading '#', no commas (lists of tags are comma separated), single spaces,
    at most MAX_LEN characters (case is kept)."""
    return " ".join(str(s or "").replace(",", " ").strip().lstrip("#").split())[:MAX_LEN].strip()


def humanize(segment: str) -> str:
    """'GordonRamsey.UltimateCookeryCouse.S01' → 'Gordon Ramsey Ultimate Cookery Couse'."""
    words = []
    for w in re.split(r"[._\s]+", segment):
        w = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", w).strip()
        if w and not _EPISODE.match(w):
            words.append(w)
    text = " ".join(words).strip(" -")
    if text and text == text.lower():
        text = " ".join(x[:1].upper() + x[1:] for x in text.split())
    return text


def folder_tags(folder: str) -> list[str]:
    out = []
    for seg in (folder or "").split("/"):
        if not seg or seg.startswith("."):
            continue
        name = clean_name(humanize(seg))
        if len(name) >= 3 and name.lower() not in _GENERIC and not name.isdigit():
            out.append(name)
    return out


def auto_tags(v: dict) -> list[str]:
    """Tag names CTV derives from a video by itself."""
    names = [] if v.get("private") else folder_tags(v.get("folder") or "")
    names += [clean_name(c) for c in _list(v.get("categories"))]
    if v.get("source") == "local":      # for scanned files the keywords are the file's genre tag
        names += [clean_name(g) for g in _list(v.get("tags"))]
    seen, out = set(), []
    for n in names:
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def _list(x) -> list[str]:
    if isinstance(x, str):
        try:
            x = json.loads(x or "[]")
        except ValueError:
            return []
    return [str(i) for i in (x or [])]


def field_text(v: dict, field: str) -> str:
    parts = {
        "title": v.get("title") or "",
        "channel": v.get("channel") or "",
        "folder": (v.get("folder") or "").replace("/", " / "),
        "keywords": " | ".join(_list(v.get("tags"))),
        "description": v.get("description") or "",
    }
    return "\n".join(parts.values()) if field == "any" else parts.get(field, "")


def rule_matches(v: dict, rule: dict) -> bool:
    """The rule's text appears in the field, starting a word, case ignored ('pho' matches 'Pho soup', not 'Typhoon')."""
    text = (rule.get("contains") or "").strip()
    return bool(text) and re.search(r"(?<!\w)" + re.escape(text), field_text(v, rule["field"]), re.I) is not None


# -- database ------------------------------------------------------------------------------------------
def find_tag(db: DB, name: str) -> dict | None:
    """The tag with this name (an old name leads to the tag it became)."""
    t = db.one("SELECT * FROM tags WHERE name=?", [name])   # the column is COLLATE NOCASE
    if t and t["alias_of"]:
        t = db.one("SELECT * FROM tags WHERE id=?", [t["alias_of"]])
    return t


def ensure_tag(db: DB, name: str, user: dict | None = None) -> dict | None:
    """Find or create a tag. Someone asking for an ignored tag by name brings it back."""
    name = clean_name(name)
    if not name:
        return None
    t = find_tag(db, name)
    if t is None:
        db.insert("tags", {"name": name, "created_by": user["id"] if user else None, "created_at": now()})
        return find_tag(db, name)
    if user is not None and t["ignored"]:
        db.run("UPDATE tags SET ignored=0 WHERE id=?", [t["id"]])
        t["ignored"] = 0
    return t


def _rules(db: DB) -> list[dict]:
    return db.all("SELECT r.*, t.ignored FROM tag_rules r JOIN tags t ON t.id = r.tag_id")


def generated(db: DB, v: dict, rules: list[dict] | None = None) -> dict[int, str]:
    """{tag id: 'auto' | 'rule'} that CTV would put on this video now."""
    out: dict[int, str] = {}
    for r in (_rules(db) if rules is None else rules):
        if not r["ignored"] and rule_matches(v, r):
            out[r["tag_id"]] = "rule"
    for name in auto_tags(v):
        t = ensure_tag(db, name)
        if t and not t["ignored"]:
            out.setdefault(t["id"], "auto")
    return out


def retag(db: DB, vid: int, rules: list[dict] | None = None) -> None:
    """Recompute a video's auto and rule tags; tags people added or removed stay as they are."""
    with db.tx():
        v = db.one("SELECT * FROM videos WHERE id=?", [vid])
        if not v:
            return
        want = generated(db, v, rules)
        have = {r["tag_id"]: r["source"] for r in db.all("SELECT tag_id, source FROM video_tags WHERE video_id=?", [vid])}
        for tid, src in have.items():
            if src in ("auto", "rule", "hidden") and tid not in want:   # hidden: no longer generated anyway
                db.run("DELETE FROM video_tags WHERE video_id=? AND tag_id=?", [vid, tid])
        for tid, src in want.items():
            cur = have.get(tid)
            if cur is None or (cur in ("auto", "rule") and cur != src):
                db.run("INSERT OR REPLACE INTO video_tags (video_id, tag_id, source, added_at) VALUES (?, ?, ?, ?)",
                       [vid, tid, src, now()])


def retag_all(db: DB) -> int:
    rules = _rules(db)
    ids = [r["id"] for r in db.all("SELECT id FROM videos")]
    for vid in ids:
        retag(db, vid, rules)
    drop_unused(db)
    return len(ids)


def drop_unused(db: DB) -> None:
    """Generated tags that no video carries any more (e.g. its folder was renamed) are removed."""
    db.run("DELETE FROM tags WHERE created_by IS NULL AND ignored=0 AND alias_of IS NULL "
           "AND id NOT IN (SELECT tag_id FROM video_tags) AND id NOT IN (SELECT tag_id FROM tag_rules) "
           "AND id NOT IN (SELECT alias_of FROM tags WHERE alias_of IS NOT NULL)")


def seed_once(db: DB) -> None:
    """After the upgrade that brought tags: tag the existing library once."""
    if db.one("SELECT 1 FROM settings WHERE key='tags_seeded'"):
        return
    n = retag_all(db)
    db.run("INSERT OR REPLACE INTO settings (key, value) VALUES ('tags_seeded', 'true')")
    log.info("Tags: tagged %s existing videos from their folders and metadata", n)


def set_tags(db: DB, vid: int, add: list[str], remove: list[str], user: dict | None) -> None:
    with db.tx():
        uid = user["id"] if user else None
        for name in add:
            t = ensure_tag(db, name, user)
            if t:
                db.run("INSERT INTO video_tags (video_id, tag_id, source, added_by, added_at) VALUES (?, ?, 'user', ?, ?) "
                       "ON CONFLICT (video_id, tag_id) DO UPDATE SET source='user', added_by=excluded.added_by, "
                       "added_at=excluded.added_at", [vid, t["id"], uid, now()])
        if not remove:
            return
        v = db.one("SELECT * FROM videos WHERE id=?", [vid])
        want = generated(db, v) if v else {}
        for name in remove:
            t = find_tag(db, clean_name(name))
            if not t:
                continue
            if t["id"] in want:    # it would come back on the next retag: remember that it was removed
                db.run("INSERT OR REPLACE INTO video_tags (video_id, tag_id, source, added_by, added_at) "
                       "VALUES (?, ?, 'hidden', ?, ?)", [vid, t["id"], uid, now()])
            else:
                db.run("DELETE FROM video_tags WHERE video_id=? AND tag_id=?", [vid, t["id"]])


def labels(db: DB, ids: list[int]) -> dict[int, list[dict]]:
    """{video id: [{name, source}]} for many videos in one query (hidden ones left out)."""
    out: dict[int, list[dict]] = {i: [] for i in ids}
    for chunk in (ids[i:i + 900] for i in range(0, len(ids), 900)):
        for r in db.all("SELECT vt.video_id, t.name, vt.source FROM video_tags vt JOIN tags t ON t.id = vt.tag_id "
                        f"WHERE vt.source <> 'hidden' AND vt.video_id IN ({','.join('?' * len(chunk))}) "
                        "ORDER BY t.name COLLATE NOCASE", chunk):
            out[r["video_id"]].append({"name": r["name"], "source": r["source"]})
    return out


def _is_generated(db: DB, tid: int) -> bool:
    return bool(db.one("SELECT 1 FROM video_tags WHERE tag_id=? AND source IN ('auto','rule','hidden') LIMIT 1", [tid])
                or db.one("SELECT 1 FROM tags WHERE alias_of=? LIMIT 1", [tid]))


def delete_tag(db: DB, tid: int) -> None:
    """Remove a tag from every video. If CTV generates it, it stays known as ignored, so it isn't made again."""
    with db.tx():
        if _is_generated(db, tid):
            db.run("DELETE FROM video_tags WHERE tag_id=?", [tid])
            db.run("DELETE FROM tag_rules WHERE tag_id=?", [tid])
            db.run("UPDATE tags SET ignored=1 WHERE id=?", [tid])
        else:
            db.run("DELETE FROM tags WHERE id=?", [tid])   # smart playlists naming it then match nothing for it


def rename_tag(db: DB, tid: int, new_name: str) -> dict:
    """Rename; to the name of another tag = merge into it. The old name stays as an alias."""
    new_name = clean_name(new_name)
    if not new_name:
        raise ValueError("Give it a name")
    with db.tx():
        t = db.one("SELECT * FROM tags WHERE id=?", [tid])
        if not t:
            raise LookupError("No such tag")
        other = db.one("SELECT * FROM tags WHERE name=? AND id<>?", [new_name, tid])
        if other and other["alias_of"] == tid:   # back to one of its own old names
            db.run("DELETE FROM tags WHERE id=?", [other["id"]])
            other = None
        if other and other["alias_of"]:
            other = db.one("SELECT * FROM tags WHERE id=?", [other["alias_of"]])
        old = t["name"]
        if other is None or other["id"] == tid:
            keep_alias = _is_generated(db, tid) and old.lower() != new_name.lower()
            db.run("UPDATE tags SET name=? WHERE id=?", [new_name, tid])
            if keep_alias:
                db.insert("tags", {"name": old, "alias_of": tid, "created_at": now()})
            target = tid
        else:   # merge into `other`
            target = other["id"]
            # a video with both tags keeps the stronger assignment (_RANK); the target's on a tie
            db.run(f"UPDATE video_tags AS t SET source = m.source, added_by = m.added_by, added_at = m.added_at "
                   f"FROM video_tags AS m WHERE t.tag_id = ? AND m.tag_id = ? AND m.video_id = t.video_id "
                   f"AND {_RANK.format(r='m')} > {_RANK.format(r='t')}", [target, tid])
            db.run("UPDATE OR IGNORE video_tags SET tag_id=? WHERE tag_id=?", [target, tid])
            db.run("DELETE FROM video_tags WHERE tag_id=?", [tid])   # the ones the target already had (resolved above)
            db.run("UPDATE tag_rules SET tag_id=? WHERE tag_id=?", [target, tid])
            db.run("UPDATE tags SET alias_of=? WHERE alias_of=?", [target, tid])
            db.run("UPDATE tags SET alias_of=?, ignored=0, created_by=NULL WHERE id=?", [target, tid])
            db.run("UPDATE tags SET ignored=0 WHERE id=?", [target])
            new_name = other["name"]
        _rename_in_playlists(db, old, new_name)
        return db.one("SELECT * FROM tags WHERE id=?", [target])


def _rename_in_playlists(db: DB, old: str, new: str) -> None:
    for p in db.all("SELECT id, rule FROM playlists WHERE rule IS NOT NULL"):
        rule = json.loads(p["rule"])
        changed = False
        for k in ("all", "any", "none"):
            names = rule.get(k) or []
            fixed = [new if n.lower() == old.lower() else n for n in names]
            fixed = list(dict.fromkeys(fixed))
            if fixed != names:
                rule[k], changed = fixed, True
        if changed:
            db.run("UPDATE playlists SET rule=? WHERE id=?", [json.dumps(rule), p["id"]])

