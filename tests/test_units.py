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


def test_sort_and_group(db):
    res = library.query(db, library.Filter(), sort="duration", order="asc", group="duration")
    assert [(v["group_key"], v["title"]) for v in res["items"]] == [
        ("Short (< 5 min)", "Sintel trailer"), ("Medium (5–20 min)", "Big Buck Bunny"), ("Very long (> 1 h)", "Cooking pasta")]
    res = library.query(db, library.Filter(), sort="title", order="asc", group="channel")
    assert [v["group_key"] for v in res["items"]] == ["Blender", "Blender", "Chef"]
    assert res["total"] == 3 and res["total_bytes"] == 300


def test_filter_from_query_params():
    f = library.Filter.from_dict({"q": "x", "min_dur": "60", "pinned": "true", "bogus": "1", "folder": ""})
    assert f.q == "x" and f.min_dur == 60.0 and f.pinned is True and f.folder is None


def test_settings_roundtrip(db):
    assert db.settings()["max_height"] == 1080
    assert db.set_settings({"max_height": "2160", "notify_on_tv": "false"})["max_height"] == 2160
    assert db.settings()["notify_on_tv"] is False
    with pytest.raises(KeyError):
        db.set_settings({"nope": 1})
