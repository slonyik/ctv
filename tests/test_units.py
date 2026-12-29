import json

import pytest

from ctv import library
from ctv.db import DB, now
from ctv.pipeline import pick_retention_victims, safe_filename, safe_folder
from ctv.sources.base import Quality, Resolved
from ctv.sources.ytdlp import build_format


# -- sources ------------------------------------------------------------------
def test_format_prefers_h264_up_to_1080():
    f = build_format(Quality(360, 1080))
    first = f.split("/")[0]
    assert "[height<=1080][height>=360]" in first and "avc" in first


def test_format_4k_prefers_best_resolution_first():
    f = build_format(Quality(720, 2160))
    assert f.split("/")[0] == "bv*[height<=2160][height>=720]+ba"


@pytest.mark.parametrize("v,a,expected", [
    ("avc1.64002A", "mp4a.40.2", "ts"),
    ("avc1.4d401f", "none", "ts"),
    ("vp9", "opus", "mkv"),
    ("avc1", "opus", "mkv"),
    ("av01.0.08M.08", "mp4a.40.2", "mkv"),
])
def test_container_choice(v, a, expected):
    assert Resolved(source="x", source_id="1", url="u", vcodec=v, acodec=a).container == expected


# -- helpers ------------------------------------------------------------------
def test_safe_names():
    assert safe_filename('a/b:c*?"<>|d') == "a b c d"
    assert safe_filename("   ") == "video"
    assert safe_folder("../../etc/passwd") == "etc/passwd"
    assert safe_folder("Music//Live/") == "Music/Live"
    assert safe_folder("") == ""


def test_retention_victims():
    cands = [{"id": 1, "filesize": 5}, {"id": 2, "filesize": 5}, {"id": 3, "filesize": 5}]
    assert pick_retention_victims(15, 100, cands) == []
    assert pick_retention_victims(15, 10, cands) == [1]
    assert pick_retention_victims(15, 4, cands) == [1, 2, 3]


# -- library queries (real SQLite + FTS5) ----------------------------------------
@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "t.db")
    rows = [
        dict(title="Big Buck Bunny", channel="Blender", duration=600, folder="", upload_date="20140101", height=1080, tags=json.dumps(["animation"])),
        dict(title="Sintel trailer", channel="Blender", duration=52, folder="Films", upload_date="20100927", height=720),
        dict(title="Cooking pasta", channel="Chef", duration=4000, folder="Food", upload_date="20230505", height=1080, last_played_at=now(), play_count=2),
    ]
    for r in rows:
        d.insert("videos", {"url": "https://x/" + r["title"], "status": "done", "created_at": now(), "filesize": 100, **r})
    return d


def titles(res):
    return [v["title"] for v in res["items"]]


def test_fts_prefix_search(db):
    assert titles(library.query(db, library.Filter(q="bun"))) == ["Big Buck Bunny"]
    assert titles(library.query(db, library.Filter(q="animation"))) == ["Big Buck Bunny"]  # tags indexed
    assert titles(library.query(db, library.Filter(q='"; DROP TABLE videos; --'))) == []   # sanitised


def test_fts_follows_updates(db):
    vid = db.one("SELECT id FROM videos WHERE title='Sintel trailer'")["id"]
    db.update("videos", vid, {"title": "Renamed clip"})
    assert titles(library.query(db, library.Filter(q="renamed"))) == ["Renamed clip"]
    assert titles(library.query(db, library.Filter(q="sintel"))) == []


def test_filters(db):
    assert titles(library.query(db, library.Filter(channel="Blender", max_dur=100))) == ["Sintel trailer"]
    assert titles(library.query(db, library.Filter(folder="Food"))) == ["Cooking pasta"]
    assert titles(library.query(db, library.Filter(watched=False), sort="title", order="asc")) == ["Big Buck Bunny", "Sintel trailer"]
    assert titles(library.query(db, library.Filter(date_field="uploaded", date_from="2012-01-01"), sort="uploaded")) == ["Cooking pasta", "Big Buck Bunny"]
    assert titles(library.query(db, library.Filter(min_height=1000), sort="title", order="asc")) == ["Big Buck Bunny", "Cooking pasta"]


def test_is_not_filters(db):
    db.insert("videos", {"url": "u", "title": "Bare", "status": "failed", "created_at": now(), "folder": "Food/Soups",
                         "source": "direct", "submitted_by": "kid", "owner_id": None, "channel": ""})
    every = {"Big Buck Bunny", "Sintel trailer", "Cooking pasta", "Bare"}
    admin = {"id": 1, "is_admin": 1}

    def got(**d):
        return set(titles(library.query(db, library.Filter.from_dict(d), user=admin)))
    for key, val in dict(folder="Food", folder_tree="Food", channel="Blender", source="direct", submitted_by="kid",
                         status="done", owner="none").items():
        yes, no = got(**{key: val}), got(**{"not_" + key: val})
        assert yes and yes | no == every and not yes & no, key
    assert got(not_folder="/") == every - {"Big Buck Bunny"}
    assert got(not_folder="Food") == every - {"Cooking pasta"}               # that folder only
    assert got(not_folder_tree="Food") == {"Big Buck Bunny", "Sintel trailer"}
    assert got(not_length="0-300") == every - {"Sintel trailer"}             # an unknown length is not < 5 min
    assert got(not_length="3600-") == every - {"Cooking pasta"}
    assert got(not_status="active") == every and got(not_status="any") == every
    assert got(not_owner="me") == every                                      # no owner: not mine
    assert got(channel="Blender", not_folder="Films") == {"Big Buck Bunny"}
    assert got(q="-pasta", not_channel="Blender") == {"Bare"}
    for bad in ("x", "-", "", "1-2-3"):
        assert got(not_length=bad) == every
    assert got(rule_not={"any": ["x"]}) == every and library.Filter.from_dict({"rule_not": {"any": ["x"]}}).rule_not is None


def test_sort_and_group(db):
    res = library.query(db, library.Filter(), sort="duration", order="asc", group="duration")
    assert [(v["group_key"], v["title"]) for v in res["items"]] == [
        ("Short (< 5 min)", "Sintel trailer"), ("Medium (5–20 min)", "Big Buck Bunny"), ("Very long (> 1 h)", "Cooking pasta")]
    res = library.query(db, library.Filter(), sort="title", order="asc", group="channel")
    assert [v["group_key"] for v in res["items"]] == ["Blender", "Blender", "Chef"]
    assert res["total"] == 3 and res["total_bytes"] == 300


def test_or_alternatives(db):
    db.insert("videos", {"url": "u", "title": "Bare", "status": "failed", "created_at": "2020-01-02T10:00:00+00:00",
                         "folder": "Food/Soups", "channel": ""})
    tag = db.insert("tags", {"name": "Bunny", "created_at": now()})
    vid = db.one("SELECT id FROM videos WHERE title='Big Buck Bunny'")["id"]
    db.insert("video_tags", {"video_id": vid, "tag_id": tag, "source": "user", "added_at": now()})
    bunny, sintel, pasta, bare = "Big Buck Bunny", "Sintel trailer", "Cooking pasta", "Bare"
    kid = {"id": 5, "is_admin": 0}

    def got(any_of, user=None, **d):
        res = [set(titles(library.query(db, library.Filter.from_dict({**d, "any_of": form}), user=user)))
               for form in (any_of, json.dumps(any_of))]    # a list (bulk actions) or JSON (query string)
        assert res[0] == res[1]
        return res[0]
    assert got([[{"channel": "Chef"}, {"folder": "Films"}]]) == {pasta, sintel}
    assert got([[{"channel": "Chef"}, {"channel": "Blender"}]]) == {pasta, sintel, bunny}
    assert got([[{"not_channel": "Chef"}], [{"not_channel": "Blender"}]]) == {bare}
    assert got([[{"channel": "Chef"}, {"folder": "Films"}], [{"min_height": 1080}, {"folder": "/"}]]) == {pasta}
    assert got([[{"channel": "Chef"}, {"folder": "Films"}]], channel="Blender") == {sintel}      # ANDed with the rest
    assert got([[{"channel": "Chef"}, {"folder": "Films"}]], q="cooking") == {pasta}
    assert got([[{"tags": "bunny"}, {"max_dur": "300"}]]) == {bunny, sintel}
    assert got([[{"tags_not": "bunny"}, {"folder": "/"}]]) == {bunny, sintel, pasta, bare}
    assert got([[{"not_length": "0-300"}]]) == {bunny, pasta, bare}
    assert got([[{"date_field": "added", "date_to": "2020-12-31"}, {"date_field": "uploaded", "date_from": "2023-01-01"}]]) == {bare, pasta}
    assert got([[{"folder_tree": "Food"}, {"pinned": "true"}]]) == {pasta, bare}
    assert got([[{"watched": "anyone"}, {"status": "failed"}]]) == {pasta, bare}
    # an alternative this viewer can't use (another owner) doesn't make the row match everything
    assert got([[{"owner": "9"}, {"channel": "Chef"}]], user=kid) == {pasta}
    assert got([]) == {bunny, sintel, pasta, bare}


@pytest.mark.parametrize("bad", [
    "nope", "{", {}, [{}], [[]], [[{}]], [["x"]], [[{"channel": ""}]], [[{"bogus": "1"}]], [[{"q": "x"}]], [[{"streams": "hide"}]],
    [[{"any_of": []}]], [[{"rule_is": {}}]], [[{"not_length": "x"}]], [[{"playlist": "x"}]],
    [[{"channel": "a"}]] * 21, [[{"channel": "a"}] * 11],
])
def test_bad_alternatives_are_refused_not_ignored(bad):
    with pytest.raises(ValueError):
        library.Filter.from_dict({"any_of": bad})


def test_filter_from_query_params():
    f = library.Filter.from_dict({"q": "x", "min_dur": "60", "pinned": "true", "bogus": "1", "folder": ""})
    assert f.q == "x" and f.min_dur == 60.0 and f.pinned is True and f.folder is None


def test_settings_roundtrip(db):
    assert db.settings()["max_height"] == 1080
    assert db.set_settings({"max_height": "2160", "notify_on_tv": "false"})["max_height"] == 2160
    assert db.settings()["notify_on_tv"] is False
    with pytest.raises(KeyError):
        db.set_settings({"nope": 1})


# -- search: match modes, fields, phrases, exclusions, best match ------------------
@pytest.fixture
def sdb(tmp_path):
    d = DB(tmp_path / "s.db")
    t = now()
    for title, channel, desc in [
        ("Gordon Ramsay steak", "Kitchen", ""),
        ("GordonRamsey.UltimateCookeryCourse S01E02", "", ""),
        ("Program notes", "", ""),
        ("Pomaly pečené kurá", "Kuchyňa Lidla", ""),
        ("Holiday trip", "Travel", "we cooked pasta on the beach"),
        ("Pasta night", "Food", ""),
        ("Nene Royal live", "", ""),
        ("Rock Bottom by NeneRoyal", "", ""),
        ("[4K] Nene in Bangkok", "", ""),
    ]:
        d.insert("videos", {"url": "https://x/" + title, "title": title, "channel": channel, "description": desc,
                            "status": "done", "created_at": t, "filesize": 1})
    tag = d.insert("tags", {"name": "Julia Child", "created_at": t})
    vid = d.one("SELECT id FROM videos WHERE title='Pasta night'")["id"]
    d.run("INSERT INTO video_tags (video_id, tag_id, source, added_at) VALUES (?, ?, 'user', ?)", [vid, tag, t])
    return d


def search(db, q, **kw):
    sort = kw.pop("sort", "title")
    return titles(library.query(db, library.Filter(q=q, **kw), sort=sort, order="asc"))


def test_parse_search():
    P, T = library.parse_search, library.Term
    assert P('pasta "julia child" -cake -"red wine"') == [T("pasta"), T("julia child", True), T("cake", False, True),
                                                       T("red wine", True, True)]
    assert P("a b -c", "phrase") == [T("a b", True), T("c", False, True)]
    assert P('"unclosed') == [T("unclosed")] and P("  - ") == []


def test_search_starts_with_and_contains(sdb):
    assert search(sdb, "ram") == ["Gordon Ramsay steak"]                     # starts a word only
    assert search(sdb, "ramsey", match="contains") == ["GordonRamsey.UltimateCookeryCourse S01E02"]
    assert search(sdb, "ram", match="contains") == ["Gordon Ramsay steak", "GordonRamsey.UltimateCookeryCourse S01E02",
                                                    "Program notes"]
    assert search(sdb, "S0", match="contains") == ["GordonRamsey.UltimateCookeryCourse S01E02"]   # < 3 characters: LIKE
    assert search(sdb, "kura", match="contains") == ["Pomaly pečené kurá"]   # accents ignored
    assert search(sdb, "kura") == ["Pomaly pečené kurá"]
    assert search(sdb, '"; DROP TABLE videos; --', match="contains") == []   # taken literally


def test_search_phrase_exclude_and_fields(sdb):
    assert search(sdb, "gordon steak", match="phrase") == []
    assert search(sdb, '"gordon ram"') == ["Gordon Ramsay steak"]
    assert search(sdb, "pasta") == ["Holiday trip", "Pasta night"]
    assert search(sdb, "pasta -holiday") == ["Pasta night"]
    assert search(sdb, "pasta", field="title") == ["Pasta night"]           # not the description
    assert search(sdb, "kitchen", field="channel") == ["Gordon Ramsay steak"]
    assert search(sdb, "julia", field="tags") == ["Pasta night"]
    assert search(sdb, "pasta julia") == ["Pasta night"]                     # one word in the title, one in a tag
    assert library.Filter.from_dict({"match": "bogus", "field": "nope"}).match == "words"


def test_search_string_starts_with(sdb):
    assert set(search(sdb, "nene", field="title")) == {"Nene Royal live", "Rock Bottom by NeneRoyal", "[4K] Nene in Bangkok"}
    assert search(sdb, "nene", match="begins", field="title") == ["Nene Royal live"]   # "[4K]" doesn't count
    assert search(sdb, "nene royal", match="begins") == ["Nene Royal live"]
    assert search(sdb, "[4k] nene", match="begins") == ["[4K] Nene in Bangkok"]          # unless typed
    assert search(sdb, "pomaly pecene", match="begins") == ["Pomaly pečené kurá"]        # accents ignored
    assert search(sdb, "kuch", match="begins", field="channel") == ["Pomaly pečené kurá"]
    assert search(sdb, "jul", match="begins", field="tags") == ["Pasta night"]
    assert search(sdb, "nene -live", match="begins") == []
    assert search(sdb, "100%", match="begins") == []                                      # taken literally
    assert library.parse_search("a b -c", "begins") == [library.Term("a b", True), library.Term("c", False, True)]


def test_search_best_match(sdb):
    assert search(sdb, "pasta", sort="relevance") == ["Pasta night", "Holiday trip"]   # title before description
    assert len(search(sdb, "", sort="relevance")) == 9                              # no search: newest first
