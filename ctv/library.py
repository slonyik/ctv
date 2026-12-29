"""Library query building: filter / search / sort / group → SQL. Pure and unit-tested."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields, replace

from . import access, tagging
from .db import DB, decode_video, fold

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
    folder_tree: str | None = None     # this folder and everything below it ("/" = the whole library)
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
    resumable: bool = False
    later: bool = False
    watched: str | None = None         # true/false = played by the viewer (at least once / never); anyone/nobody = by anyone
    visibility: str | None = None      # private | shared
    owner: str | None = None           # me | none | <user id>  (none and ids: admins only)
    playlist: int | None = None
    streams: str | None = None         # hide = leave out videos played without saving (not in a playlist's view)
    tags: list[str] = field(default_factory=list)       # has all of these tags
    tags_any: list[str] = field(default_factory=list)   # has at least one of these
    tags_not: list[str] = field(default_factory=list)   # has none of these
    rule_any: list[str] = field(default_factory=list)   # a smart playlist's "any of" (kept apart from tags_any)
    # "is not": the same filters, leaving out what they match (videos without a value stay in)
    not_folder: str | None = None
    not_folder_tree: str | None = None
    not_channel: str | None = None
    not_source: str | None = None
    not_submitted_by: str | None = None
    not_status: str | None = None
    not_length: str | None = None      # seconds: "300-1200", "0-300", "3600-"
    not_owner: str | None = None
    not_playlist: int | None = None
    rule_not: dict | None = None       # not_playlist's rule when it is a smart playlist (set by resolve)
    rule_is: dict | None = None        # the same for an alternative's playlist (in any_of)
    any_of: list[list[Filter]] = field(default_factory=list)   # each group: a video matches at least one of its filters
    match: str = "words"               # search: words (each word starts a word) | contains | phrase
    field: str = "any"                 # search in: any | title | channel | tags

    @classmethod
    def from_dict(cls, d: dict) -> "Filter":
        names = {f.name for f in fields(cls)}
        clean = {k: v for k, v in (d or {}).items() if k in names and v not in (None, "")}
        for k in ("folder", "not_folder"):
            if clean.get(k) == "/":   # UI sends "/" for the library root
                clean[k] = ""
        if "not_length" in clean and _length(clean["not_length"]) is None:
            del clean["not_length"]
        for k in ("min_dur", "max_dur"):
            if k in clean:
                clean[k] = float(clean[k])
        for k in ("min_height", "playlist", "not_playlist"):
            if k in clean:
                clean[k] = int(clean[k])
        for k in ("pinned", "external", "resumable", "later"):
            if k in clean and not isinstance(clean[k], bool):
                clean[k] = str(clean[k]).lower() in ("1", "true", "yes")
        for k in ("tags", "tags_any", "tags_not"):
            if k in clean:
                v = clean[k]
                clean[k] = [t for t in (v.split(",") if isinstance(v, str) else list(v)) if tagging.clean_name(t)]
        for k in ("rule_any", "rule_not", "rule_is"):
            clean.pop(k, None)
        if "any_of" in clean:
            clean["any_of"] = _any_of(clean["any_of"])
        if clean.get("match") not in MATCHES:
            clean.pop("match", None)
        if clean.get("field") not in FIELDS:
            clean.pop("field", None)
        if "watched" in clean:
            w = str(clean["watched"]).lower()
            clean["watched"] = w if w in ("anyone", "nobody") else "true" if w in ("1", "true", "yes") else "false"
        return cls(**clean)


# what an alternative in any_of may hold
_ALT_KEYS = {"folder", "folder_tree", "channel", "source", "status", "submitted_by", "min_dur", "max_dur", "date_field", "date_from",
             "date_to", "min_height", "pinned", "external", "resumable", "later", "watched", "visibility", "owner", "playlist",
             "tags", "tags_any", "tags_not", "not_folder", "not_folder_tree", "not_channel", "not_source", "not_submitted_by",
             "not_status", "not_length", "not_owner", "not_playlist"}
MAX_GROUPS, MAX_ALTERNATIVES = 20, 10


def _any_of(value: object) -> list[list[Filter]]:
    """[[{…}, {…}], …], or that as JSON (query string). Anything wrong in it is an error, never ignored: leaving out a
    condition would make "everything matching" (a bulk delete, say) match more than was asked for."""
    try:
        groups = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        raise ValueError("any_of is not valid JSON") from None
    if not isinstance(groups, list) or len(groups) > MAX_GROUPS:
        raise ValueError(f"any_of must be a list of at most {MAX_GROUPS} groups")
    out = []
    for group in groups:
        if not isinstance(group, list) or not 0 < len(group) <= MAX_ALTERNATIVES:
            raise ValueError(f"Each group in any_of must be a list of 1 to {MAX_ALTERNATIVES} filters")
        for alt in group:
            if not isinstance(alt, dict) or not alt or any(v in (None, "") for v in alt.values()):
                raise ValueError("Each filter in any_of must be an object with values")
            if unknown := set(alt) - _ALT_KEYS:
                raise ValueError(f"Unknown filter in any_of: {', '.join(sorted(map(str, unknown)))}")
            if "not_length" in alt and _length(alt["not_length"]) is None:
                raise ValueError("Bad length in any_of")
        out.append([Filter.from_dict(alt) for alt in group])
    return out


def _length(text: object) -> tuple[float | None, float | None] | None:
    """'300-1200' → (300, 1200); either side may be missing, not both."""
    m = re.fullmatch(r"(\d*)-(\d*)", str(text))
    if not m or not (m[1] or m[2]):
        return None
    return float(m[1]) if m[1] else None, float(m[2]) if m[2] else None


def fts_query(q: str) -> str:
    """User text → safe FTS5 query: every word must match as a prefix."""
    tokens = re.findall(r"\w+", q, flags=re.UNICODE)
    return " ".join(f'"{t}"*' for t in tokens)


_HASH = re.compile(r'((?<!\S)-)?#(?:"([^"]+)"|([^\s#"]+))')


def split_query(q: str) -> tuple[str, list[str], list[str]]:
    """'pasta #"julia child" -#cake' → ('pasta', ['julia child'], ['cake']): #words are tags, -#words tags to leave out."""
    tags, without = [], []
    for neg, quoted, word in _HASH.findall(q or ""):
        if t := tagging.clean_name(quoted or word):
            (without if neg else tags).append(t)
    return _HASH.sub(" ", q or "").strip(), tags, without


_TAGGED = ("SELECT vt.video_id FROM video_tags vt WHERE vt.source <> 'hidden' AND vt.tag_id IN "
           "(SELECT COALESCE(alias_of, id) FROM tags WHERE {cond})")
_BY_NAME = "name IN ({qs})"   # tags.name is COLLATE NOCASE
_WORD = "(name LIKE ? || '%' ESCAPE '\\' OR name LIKE '% ' || ? || '%' ESCAPE '\\')"
_PREFIX = "(name = ? OR name LIKE ? || '%' ESCAPE '\\')"
_CONTAINS = "name LIKE ? ESCAPE '\\'"
_FOLDED = "fold(name) LIKE ? ESCAPE '\\'"


def _tag_names_sql(names: list[str]) -> tuple[str, list]:
    return _TAGGED.format(cond=_BY_NAME.format(qs=",".join("?" * len(names)))), list(names)


def _like(text: str) -> str:
    """Text taken literally in a LIKE pattern (ESCAPE '\\')."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


MATCHES = ("words", "begins", "contains", "phrase")
FIELDS = ("any", "title", "channel", "tags")
_FTS_COLS = {"any": "{title channel description tags}", "title": "{title}", "channel": "{channel}", "tags": "{tags}"}
_LIKE_COLS = {"any": ("title", "channel", "description", "tags"), "title": ("title",), "channel": ("channel",), "tags": ("tags",)}


@dataclass(frozen=True)
class Term:
    text: str
    phrase: bool = False
    neg: bool = False


_TERM = re.compile(r'(-?)"([^"]*)"|(-?)(\S+)')


def parse_search(text: str, match: str = "words") -> list[Term]:
    """'pasta "julia child" -cake' → pasta, the phrase "julia child", and cake left out.
    match=phrase: all the words that aren't left out form one phrase."""
    terms = []
    for m in _TERM.finditer(text or ""):
        if m.group(2) is not None:
            body, neg, phrase = m.group(2), bool(m.group(1)), True
        else:
            body, neg, phrase = m.group(4).strip('"'), bool(m.group(3)), False
        if body.strip().strip("-"):   # a lone - is no term
            terms.append(Term(body.strip(), phrase, neg))
    if match in ("phrase", "begins"):   # one text: the phrase, or what the title/channel/tag starts with
        pos = [t.text for t in terms if not t.neg]
        terms = ([Term(" ".join(pos), True)] if pos else []) + [t for t in terms if t.neg]
    return terms


def _term_sql(t: Term, match: str, fld: str) -> tuple[str, list] | None:
    """One search term as `(v.id IN …)`: in the chosen columns, or (in = any or tags) in a tag name."""
    tags = fld in ("any", "tags")
    if match == "begins":   # the whole title / channel / tag name starts with the text (case, accents ignored)
        pat = _like(fold(t.text)) + "%"
        cols = {"any": ("title", "channel"), "title": ("title",), "channel": ("channel",), "tags": ()}[fld]
        parts = [f"fold(v.{c}) LIKE ? ESCAPE '\\'" for c in cols]
        args = [pat] * len(cols)
        if tags:
            parts.append(f"v.id IN ({_TAGGED.format(cond=_FOLDED)})")
            args.append(pat)
        return "(" + " OR ".join(parts) + ")", args
    if match == "contains":
        s = t.text
        if len(s) >= 3:   # the trigram index needs 3 characters
            quoted = '"' + s.replace('"', '""') + '"'   # taken literally, never FTS syntax
            parts, args = ["v.id IN (SELECT rowid FROM videos_tri WHERE videos_tri MATCH ?)"], [f"{_FTS_COLS[fld]} : {quoted}"]
        else:
            parts = [" OR ".join(f"IFNULL(v.{c},'') LIKE ? ESCAPE '\\'" for c in _LIKE_COLS[fld])]
            args = [f"%{_like(s)}%"] * len(_LIKE_COLS[fld])
        if tags:
            parts.append(f"v.id IN ({_TAGGED.format(cond=_CONTAINS)})")
            args.append(f"%{_like(s)}%")
        return "(" + " OR ".join(parts) + ")", args
    words = re.findall(r"\w+", t.text, flags=re.UNICODE)
    if not words:
        return None
    phrase = " ".join(words)
    expr = f'{_FTS_COLS[fld]} : "{phrase}"*' if t.phrase or len(words) > 1 else f'{_FTS_COLS[fld]} : "{words[0]}"*'
    parts, args = ["v.id IN (SELECT rowid FROM videos_fts WHERE videos_fts MATCH ?)"], [expr]
    if tags:   # starts a word of a tag's name
        parts.append(f"v.id IN ({_TAGGED.format(cond=_WORD)})")
        args += [_like(phrase)] * 2
    return "(" + " OR ".join(parts) + ")", args


def search_terms(f: Filter) -> list[Term]:
    text = split_query(f.q)[0]
    return parse_search(text, f.match)


def relevance_sql(f: Filter) -> tuple[str, list] | None:
    """Best match: every term in the title first, then the channel, then tags/keywords, then the rest."""
    pos = [t for t in search_terms(f) if not t.neg]
    if not pos:
        return None
    whens, args = [], []
    for rank, fld in enumerate(("title", "channel", "tags")):
        conds = [c for c in (_term_sql(t, f.match, fld) for t in pos) if c]
        if conds:
            whens.append(f"WHEN {' AND '.join(c for c, _ in conds)} THEN {rank}")
            args += [a for _, cargs in conds for a in cargs]
    return (f"CASE {' '.join(whens)} ELSE 3 END", args) if whens else None


def _place_sql(key: str, val: str, user: dict | None) -> tuple[str, list] | None:
    """The condition of one "is" / "is not" filter; None = it doesn't restrict anything (for this viewer)."""
    if key == "owner":
        if val == "me":
            return "v.owner_id = ?", [user["id"] if user else -1]
        if access.is_admin(user) and val == "none":
            return "v.owner_id IS NULL", []
        if access.is_admin(user) and str(val).isdigit():
            return "v.owner_id = ?", [int(val)]
        return None
    if key == "folder_tree":
        tree = val.strip("/")   # exact, case and all
        return ("(v.folder = ? OR substr(v.folder, 1, ?) = ?)", [tree, len(tree) + 1, tree + "/"]) if tree else None
    if key == "status":
        if val in ("", "any"):
            return None
        if val == "active":
            return "v.status IN ('queued','resolving','downloading','finalizing')", []
    return f"v.{key} = ?", [val]   # folder, channel, source, submitted_by, status


def _length_sql(low: float | None, high: float | None) -> tuple[str, list]:
    conds = [(c, x) for c, x in (("v.duration >= ?", low), ("v.duration <= ?", high)) if x is not None]
    return " AND ".join(c for c, _ in conds), [x for _, x in conds]


def _rule_sql(rule: dict) -> tuple[str, list] | None:
    """The videos in a smart playlist (None = it is empty: a rule needs tags to look for)."""
    if not rule.get("all") and not rule.get("any"):
        return None
    conds, args = [], []
    for op, names in [*(("IN", [t]) for t in rule.get("all") or []), ("IN", rule.get("any")), ("NOT IN", rule.get("none"))]:
        if names:
            sql, a = _tag_names_sql(names)
            conds.append(f"v.id {op} ({sql})")
            args += a
    return " AND ".join(conds), args


def build_where(f: Filter, scope: tuple[str, list] = ("", []), user: dict | None = None) -> tuple[str, list]:
    """scope: access.visible_sql(user), so nobody gets videos they may not see."""
    where, args = ([scope[0]], list(scope[1])) if scope[0] else ([], [])
    text, hashtags, without = split_query(f.q)
    # each term (word or "phrase") is in the chosen columns or a tag; -terms are left out
    for t in parse_search(text, f.match):
        mode = "words" if t.neg and f.match == "begins" else f.match   # -word leaves out a word anywhere in it
        if c := _term_sql(t, mode, f.field):
            where.append(("NOT " if t.neg else "") + c[0])
            args += c[1]
    for op, names in (("IN", hashtags), ("NOT IN", without)):
        for t in names:    # #tag: a tag with that name, or one starting with it
            where.append(f"v.id {op} ({_TAGGED.format(cond=_PREFIX)})")
            args += [t, _like(t)]
    conds, cargs = _conditions(f, user)
    where += conds
    args += cargs
    for group in f.any_of:
        alts = []
        for alt in group:
            conds, cargs = _conditions(alt, user, alternative=True)
            if conds:    # one that doesn't restrict anything for this viewer is left out, or the group would match everything
                alts.append("(" + " AND ".join(conds) + ")")
                args += cargs
        if alts:
            where.append("(" + " OR ".join(alts) + ")")
    if f.streams == "hide" and f.playlist is None:
        where.append("v.stream_only = 0")
    return _per_viewer((" WHERE " + " AND ".join(where)) if where else "", user), args


def _conditions(f: Filter, user: dict | None, alternative: bool = False) -> tuple[list[str], list]:
    """The conditions of the filter's fields (not the search text), to be joined with AND.
    alternative: one of any_of's filters; its playlist is a condition here instead of a join (see _from)."""
    where, args = [], []

    def add(cond: tuple[str, list] | None, negate: bool = False) -> None:
        if cond and cond[0]:
            where.append(f"NOT COALESCE(({cond[0]}), 0)" if negate else cond[0])   # no value (NULL) counts as "is not"
            args.extend(cond[1])

    for t in f.tags:
        sql, a = _tag_names_sql([t])
        where.append(f"v.id IN ({sql})")
        args += a
    for names in (f.tags_any, f.rule_any):
        if names:
            sql, a = _tag_names_sql(names)
            where.append(f"v.id IN ({sql})")
            args += a
    if f.tags_not:
        sql, a = _tag_names_sql(f.tags_not)
        where.append(f"v.id NOT IN ({sql})")
        args += a
    for key in ("owner", "folder", "folder_tree", "channel", "source", "submitted_by", "status"):
        for negate in (False, True):
            val = getattr(f, "not_" + key if negate else key)
            if val is not None:
                add(_place_sql(key, val, user), negate)
    add(_length_sql(f.min_dur, f.max_dur))
    if f.not_length:
        add(_length_sql(*(_length(f.not_length) or (None, None))), True)
    in_playlist = "v.id IN (SELECT video_id FROM playlist_items WHERE playlist_id = ?)"
    if alternative and f.playlist is not None:
        add((in_playlist, [f.playlist]))
    if f.not_playlist is not None:
        add((in_playlist, [f.not_playlist]), True)
    if f.rule_is is not None:
        add(_rule_sql(f.rule_is) or ("0", []))
    if f.rule_not is not None:
        add(_rule_sql(f.rule_not) or ("0", []), True)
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
    if f.resumable:
        if user is None:
            where.append("0")
        else:
            where.extend(["v.status='done'", "uv.dismissed=0",
                          "uv.resume_position > MAX(30, COALESCE(v.play_start,0)+1)",
                          "(COALESCE(v.play_end,v.duration,0)=0 OR uv.resume_position < COALESCE(v.play_end,v.duration)-30)"])
    if f.later:
        where.append("v.id IN (SELECT video_id FROM watch_later WHERE user_id=?)")
        args.append(user["id"] if user else None)
    if f.external is not None:
        where.append(f"v.external = {1 if f.external else 0}")
    if f.visibility in ("private", "shared"):
        where.append(f"v.private = {1 if f.visibility == 'private' else 0}")
    return where, args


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
    rel = relevance_sql(f) if sort == "relevance" else None
    if rel:    # best first whatever the direction; ties newest first
        sort_expr, order, rargs = f"{rel[0]} ASC, v.created_at", "DESC", rel[1]
        nulls = ""
    else:
        sort_expr, rargs = _per_viewer(SORTS.get(sort, SORTS["added"]), user), []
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
           f"ORDER BY {group_order}{nulls + ', ' if nulls else ''}{sort_expr} {order}, v.id DESC LIMIT ? OFFSET ?")
    csql = f"SELECT COUNT(*) AS n, COALESCE(SUM(v.filesize),0) AS bytes, COALESCE(SUM(v.duration),0) AS seconds {frm}{where}"
    return sql, [*args, *rargs, int(limit), int(offset)], csql, args


def smart_rule(db: DB, pid: int | None) -> dict | None:
    if pid is None:
        return None
    row = db.one("SELECT rule FROM playlists WHERE id=?", [pid])
    return json.loads(row["rule"]) if row and row["rule"] else None


def _resolve_alt(db: DB, f: Filter) -> Filter:
    """An alternative in any_of: its smart playlists become their tag rules."""
    if (left_out := smart_rule(db, f.not_playlist)) is not None:
        f = replace(f, not_playlist=None, rule_not=left_out)
    if (rule := smart_rule(db, f.playlist)) is not None:
        f = replace(f, playlist=None, rule_is=rule)
    return f


def resolve(db: DB, f: Filter, sort: str, order: str) -> tuple[Filter, str, str]:
    """A smart playlist is a tag filter, not a list of items: turn it into one (in the rule's order)."""
    if f.any_of:
        f = replace(f, any_of=[[_resolve_alt(db, alt) for alt in group] for group in f.any_of])
    if (left_out := smart_rule(db, f.not_playlist)) is not None:
        f = replace(f, not_playlist=None, rule_not=left_out)
    rule = smart_rule(db, f.playlist)
    if rule is None:
        return f, sort, order
    f = replace(f, playlist=None, tags=[*f.tags, *(rule.get("all") or [])], rule_any=list(rule.get("any") or []),
                tags_not=[*f.tags_not, *(rule.get("none") or [])])
    if not rule.get("all") and not rule.get("any"):
        f = replace(f, rule_any=["\x00nothing"])   # a rule without tags matches nothing, not everything
    if sort == "position":
        sort, order = rule.get("sort") or "added", rule.get("order") or "desc"
    return f, sort, order


def query(db: DB, f: Filter, sort: str = "added", order: str = "desc", group: str | None = None,
          limit: int = 500, offset: int = 0, user: dict | None = None) -> dict:
    """The library as `user` sees it (None = guest)."""
    f, sort, order = resolve(db, f, sort, order)
    sql, args, csql, cargs = build_query(f, sort, order, group, limit, offset, user)
    items = [access.annotate(user, decode_video(r)) for r in db.all(sql, args)]
    lab = tagging.labels(db, [v["id"] for v in items])
    for v in items:
        v["labels"] = lab[v["id"]]
    totals = db.one(csql, cargs) or {"n": 0, "bytes": 0, "seconds": 0}
    return {"items": items, "total": totals["n"], "total_bytes": totals["bytes"], "total_seconds": totals["seconds"]}


def matching_ids(db: DB, f: Filter, sort: str = "added", order: str = "desc", user: dict | None = None) -> list[int]:
    f, sort, order = resolve(db, f, sort, order)
    sql, args, _, _ = build_query(f, sort, order, None, limit=100000, user=user)
    return [r["id"] for r in db.all(sql, args)]


def count(db: DB, f: Filter, user: dict | None = None) -> int:
    f, _, _ = resolve(db, f, "added", "desc")
    _, _, csql, cargs = build_query(f, user=user)
    return (db.one(csql, cargs) or {"n": 0})["n"]


def playlist_counts(db: DB, user: dict | None) -> dict[int, int]:
    """{playlist id: videos in it that `user` may see}; smart playlists count what their tags match now."""
    cond, args = access.visible_sql(user)
    out = {r["id"]: r["n"] for r in db.all(
        "SELECT p.id, (SELECT COUNT(*) FROM playlist_items i JOIN videos v ON v.id = i.video_id "
        f"WHERE i.playlist_id = p.id{' AND ' + cond if cond else ''}) AS n FROM playlists p WHERE p.rule IS NULL", args)}
    for r in db.all("SELECT id FROM playlists WHERE rule IS NOT NULL"):
        out[r["id"]] = count(db, Filter(playlist=r["id"]), user)
    return out


def _playlists(db: DB, user: dict | None) -> list[dict]:
    counts = playlist_counts(db, user)
    return [{**p, "n": counts.get(p["id"], 0), "smart": p["rule"] is not None,
             "rule": json.loads(p["rule"]) if p["rule"] else None}
            for p in db.all("SELECT id, name, rule FROM playlists ORDER BY name COLLATE NOCASE")]


def facets(db: DB, user: dict | None = None) -> dict:
    cond, args = access.visible_sql(user, alias="videos")
    w = f" AND {cond}" if cond else ""
    vcond, vargs = access.visible_sql(user)
    out = {
        "playlists": _playlists(db, user) if user else [],
        "tags": db.all("SELECT t.name AS value, COUNT(DISTINCT v.id) AS n FROM tags t "
                       "JOIN video_tags vt ON vt.tag_id = t.id AND vt.source <> 'hidden' "
                       f"JOIN videos v ON v.id = vt.video_id{' WHERE ' + vcond if vcond else ''} "
                       "GROUP BY t.id ORDER BY t.name COLLATE NOCASE", vargs),
        "channels": db.all(f"SELECT channel AS value, COUNT(*) AS n FROM videos WHERE channel<>''{w} GROUP BY channel ORDER BY n DESC, channel LIMIT 300", args),
        "sources": db.all(f"SELECT source AS value, COUNT(*) AS n FROM videos WHERE source<>''{w} GROUP BY source ORDER BY n DESC", args),
        "submitters": db.all(f"SELECT submitted_by AS value, COUNT(*) AS n FROM videos WHERE submitted_by<>''{w} GROUP BY submitted_by ORDER BY n DESC", args),
        "folders": db.all(f"SELECT folder AS value, COUNT(*) AS n FROM videos WHERE private=0{w} GROUP BY folder ORDER BY folder", args),
    }
    if access.is_admin(user):
        out["owners"] = db.all("SELECT u.id, u.username, COUNT(v.id) AS n FROM users u LEFT JOIN videos v ON v.owner_id = u.id "
                               "GROUP BY u.id ORDER BY u.username COLLATE NOCASE")
    return out
