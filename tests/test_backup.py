"""Full backup (database snapshot) and restore on the next start."""
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from conftest import sign_in_admin
from ctv import backup, system
from ctv.config import Config
from ctv.db import SCHEMA
from ctv.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    restarts = []
    monkeypatch.setattr(system.control, "request", lambda *a: restarts.append(1))
    app = create_app(Config(data_dir=tmp_path / "data", discovery_on_start=False))
    with TestClient(app) as c:
        sign_in_admin(c)
        c.restarts = restarts
        c.data = tmp_path / "data"
        c.db = app.state.svc.db
        yield c


def restore(c, content, dry_run=True, confirm="RESTORE"):
    return c.post(f"/api/backup/restore?dry_run={'true' if dry_run else 'false'}",
                  files={"file": ("b.db", content)}, data={"confirm": confirm})


def test_backup_and_restore(client, tmp_path):
    c = client
    c.db.insert("videos", {"url": "https://x/1", "title": "Before", "created_at": "2026-01-01T00:00:00+00:00"})
    r = c.get("/api/backup/download")
    assert r.status_code == 200 and "ctv-backup-" in r.headers["content-disposition"]
    saved = r.content
    assert not list(c.data.glob("*.tmp"))                                   # temporary snapshot removed
    c.db.insert("videos", {"url": "https://x/2", "title": "After", "created_at": "2026-02-01T00:00:00+00:00"})

    s = restore(c, saved).json()
    assert (s["videos"], s["users"], s["admins"], s["version"]) == (1, 1, ["admin"], len(SCHEMA))
    assert not (c.data / backup.PENDING).exists() and not c.restarts       # dry run changes nothing
    assert restore(c, saved, dry_run=False, confirm="nope").status_code == 400
    assert restore(c, saved, dry_run=False).json()["restarting"]
    assert (c.data / backup.PENDING).exists()
    time.sleep(0.7)
    assert c.restarts == [1]

    # what the next start does, before the database is opened
    c.db.conn.close()
    assert "previous one is kept" in backup.apply_pending(c.data)
    assert not (c.data / backup.PENDING).exists()
    con = sqlite3.connect(c.data / "ctv.db")
    assert [r[0] for r in con.execute("SELECT title FROM videos")] == ["Before"]
    kept = list(c.data.glob("ctv-before-restore-*.db"))
    assert len(kept) == 1
    assert {r[0] for r in sqlite3.connect(kept[0]).execute("SELECT title FROM videos")} == {"Before", "After"}


def test_restore_refuses_bad_files(client, tmp_path):
    c = client
    assert "not a CTV backup" in restore(c, b"hello, not a database" * 100).json()["detail"]
    other = tmp_path / "other.db"
    sqlite3.connect(other).execute("CREATE TABLE t (x)")
    assert "tables are missing" in restore(c, other.read_bytes()).json()["detail"]
    newer = tmp_path / "newer.db"
    c.db.conn.backup(sqlite3.connect(newer))
    con = sqlite3.connect(newer)
    con.execute("PRAGMA journal_mode=DELETE")     # everything in the one file we upload
    con.execute(f"PRAGMA user_version={len(SCHEMA) + 1}")
    con.close()
    assert "newer CTV" in restore(c, newer.read_bytes()).json()["detail"]
    assert not c.restarts


def test_bad_pending_file_is_set_aside(tmp_path):
    (tmp_path / backup.PENDING).write_bytes(b"junk")
    (tmp_path / "ctv.db").write_bytes(b"")
    assert backup.apply_pending(tmp_path) is None
    assert list(tmp_path.glob("restore-rejected-*.db")) and (tmp_path / "ctv.db").exists()
