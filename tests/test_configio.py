import json

import pytest
from fastapi.testclient import TestClient

from ctv import configio
from ctv.config import Config
from ctv.db import DB
from ctv.main import create_app


def _db(tmp_path, name="a.db"):
    return DB(tmp_path / name)


def _seed(db):
    db.set_settings({"max_height": 720, "update_policy": "manual", "scan_folders": ["/nonexistent/videos"]})
    db.insert("tvs", {"name": "Living room", "kind": "lg_webos", "ip": "192.168.1.20", "udn": "uuid:lg",
                      "webos_client_key": "SECRET", "max_height": 2160, "is_default": 1})
    db.insert("tvs", {"name": "Bedroom", "kind": "dlna", "ip": "192.168.1.30"})
    db.run("INSERT INTO folders(name) VALUES('Music')")


def test_round_trip_to_empty_server(tmp_path):
    src, dst = _db(tmp_path), _db(tmp_path, "b.db")
    _seed(src)
    data = json.loads(json.dumps(configio.export_config(src)))
    assert data["tvs"][0]["webos_client_key"] == "SECRET"
    preview = configio.import_config(dst, data, dry_run=True)
    assert preview["tvs_added"] == ["Living room", "Bedroom"] and dst.all("SELECT * FROM tvs") == []
    assert any("does not exist" in w for w in preview["warnings"])
    res = configio.import_config(dst, data)
    assert set(res["settings_changed"]) == {"max_height", "update_policy", "scan_folders"}
    assert dst.settings()["max_height"] == 720
    tvs = {t["name"]: t for t in dst.all("SELECT * FROM tvs")}
    assert tvs["Living room"]["webos_client_key"] == "SECRET" and tvs["Living room"]["is_default"] == 1
    assert tvs["Bedroom"]["is_default"] == 0
    assert [r["name"] for r in dst.all("SELECT name FROM folders")] == ["Music"]
    again = configio.import_config(dst, data)   # idempotent
    assert again["tvs_added"] == [] and again["tvs_unchanged"] == ["Living room", "Bedroom"] and not again["settings_changed"]


def test_without_keys_existing_pairing_is_kept(tmp_path):
    db = _db(tmp_path)
    _seed(db)
    data = configio.export_config(db, include_keys=False)
    assert "webos_client_key" not in data["tvs"][0]
    data["tvs"][0]["name"] = "Lounge"
    data["tvs"][0]["ip"] = "192.168.1.99"      # matched by UDN although the IP changed
    res = configio.import_config(db, data, replace_tvs=True)
    assert res["tvs_updated"] == ["Living room"] and res["tvs_removed"] == []
    tv = db.one("SELECT * FROM tvs WHERE udn='uuid:lg'")
    assert tv["name"] == "Lounge" and tv["ip"] == "192.168.1.99" and tv["webos_client_key"] == "SECRET"


def test_replace_tvs_removes_missing(tmp_path):
    db = _db(tmp_path)
    _seed(db)
    data = configio.export_config(db)
    data["tvs"] = [t for t in data["tvs"] if t["name"] == "Bedroom"]
    res = configio.import_config(db, data, replace_tvs=True)
    assert res["tvs_removed"] == ["Living room"]
    assert [(t["name"], t["is_default"]) for t in db.all("SELECT * FROM tvs")] == [("Bedroom", 1)]


@pytest.mark.parametrize("bad, msg", [
    ({"format": "other"}, "not a CTV"),
    ({"format": "ctv-config", "version": 99}, "newer"),
    ({"format": "ctv-config", "version": 1, "settings": {"max_height": "lots"}}, "max_height"),
    ({"format": "ctv-config", "version": 1, "settings": {"update_policy": "always"}}, "update_policy"),
    ({"format": "ctv-config", "version": 1, "tvs": [{"name": "x"}]}, "no IP"),
])
def test_invalid_files_change_nothing(tmp_path, bad, msg):
    db = _db(tmp_path)
    _seed(db)
    before = (db.settings(), db.all("SELECT * FROM tvs"))
    with pytest.raises(configio.ConfigError, match=msg):
        configio.import_config(db, bad)
    assert (db.settings(), db.all("SELECT * FROM tvs")) == before


def test_failure_mid_import_rolls_back(tmp_path, monkeypatch):
    src, dst = _db(tmp_path), _db(tmp_path, "b.db")
    _seed(src)
    data = configio.export_config(src)
    real_insert, calls = dst.insert, []

    def failing_insert(table, row):
        calls.append(table)
        if len(calls) == 2:
            raise RuntimeError("disk full")
        return real_insert(table, row)
    monkeypatch.setattr(dst, "insert", failing_insert)
    with pytest.raises(RuntimeError):
        configio.import_config(dst, data)
    assert dst.all("SELECT * FROM tvs") == [] and dst.settings()["max_height"] == 1080


def test_api(tmp_path, signin):
    with TestClient(create_app(Config(data_dir=tmp_path))) as c:
        signin(c)
        c.put("/api/settings", json={"max_height": 720})
        r = c.get("/api/config/export", params={"keys": "false"})
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
        data = r.json()
        data["settings"]["max_height"] = 480
        data["settings"]["future_setting"] = 1
        data["folders"] = ["Concerts/2026"]
        p = c.post("/api/config/import", params={"dry_run": "true"}, json=data).json()
        assert p["settings_changed"] == {"max_height": {"from": 720, "to": 480}} and "future_setting" in p["warnings"][0]
        assert c.get("/api/settings").json()["max_height"] == 720
        assert c.post("/api/config/import", json=data).status_code == 200
        assert c.get("/api/settings").json()["max_height"] == 480
        assert (tmp_path / "media" / "Concerts" / "2026").is_dir()
        assert c.post("/api/config/import", json={"format": "nope"}).status_code == 400
        assert c.put("/api/settings", json={"preview_format": "avi"}).status_code == 400
