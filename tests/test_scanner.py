"""Server-folder scanning: index in place, never touch the files."""
import os
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from ctv import scanner as scanner_mod
from ctv.config import Config
from ctv.main import create_app
from ctv.scanner import folder_label, root_of, title_from_filename, walk


def test_helpers():
    assert title_from_filename("/x/Some_Movie.Name.2019.mkv") == "Some Movie Name 2019"
    assert title_from_filename("/x/My holiday video.mp4") == "My holiday video"
    assert folder_label("/srv/videos/Concerts/2020/a.mkv", "/srv/videos") == "videos/Concerts/2020"
    assert folder_label("/srv/videos/a.mkv", "/srv/videos") == "videos"
    assert root_of("/srv/videos2/a.mp4", ["/srv/videos"]) is None
    assert root_of("/srv/videos/sub/a.mp4", ["/srv", "/srv/videos"]) == "/srv/videos"


def make_clip(path, seconds=6, title=None):
    meta = ["-metadata", f"title={title}"] if title else []
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=duration={seconds}", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-shortest", *meta, str(path)], check=True)
    old = time.time() - 3600  # older than the "still being copied" window
    os.utime(path, (old, old))


def wait_scan(c, timeout=60):
    end = time.time() + timeout
    time.sleep(0.2)
    while time.time() < end:
        st = c.get("/api/scan").json()
        if not st["running"] and st["last_scan"]:
            return st
        time.sleep(0.2)
    raise AssertionError("scan timeout")


@pytest.fixture
def setup(tmp_path, monkeypatch, signin):
    monkeypatch.setattr(scanner_mod.Scanner, "run_forever", lambda self: _noop())
    lib = tmp_path / "videos"
    (lib / "Concerts").mkdir(parents=True)
    make_clip(lib / "first_clip.mp4")
    make_clip(lib / "Concerts" / "live.mkv", title="Live at the Arena")
    (lib / "notes.txt").write_text("not a video")
    (lib / "broken.mp4").write_bytes(b"garbage" * 100)
    os.utime(lib / "broken.mp4", (time.time() - 3600,) * 2)
    cfg = Config(data_dir=tmp_path / "data")
    with TestClient(create_app(cfg)) as c:
        signin(c)
        yield c, lib


async def _noop():
    return None


def test_scan_indexes_in_place(setup):
    c, lib = setup
    before = {p: p.stat().st_mtime for p in lib.rglob("*")}
    assert c.post("/api/scan").status_code == 400          # no folders yet
    c.put("/api/settings", json={"scan_folders": f"{lib}\n/does/not/exist"})
    st = wait_scan(c)
    assert st["added"] == 3
    assert [r["ok"] for r in st["roots"]] == [True, False]

    items = {v["title"]: v for v in c.get("/api/videos").json()["items"]}
    assert set(items) == {"first clip", "Live at the Arena", "broken"}
    live = items["Live at the Arena"]                     # title from file metadata
    assert live["status"] == "done" and live["folder"] == "videos/Concerts" and live["width"] == 320
    assert live["thumb"] and live["preview"] and live["source"] == "local"
    assert items["broken"]["status"] == "failed"
    r = c.get(f"/media/{live['id']}.mkv", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.headers["content-type"] == "video/x-matroska"

    # library actions never touch the files
    c.patch(f"/api/videos/{live['id']}", json={"folder": "Favourites"})
    assert c.get(f"/api/videos/{live['id']}").json()["path"] == str(lib / "Concerts" / "live.mkv")
    c.delete(f"/api/videos/{items['first clip']['id']}")
    assert before == {p: p.stat().st_mtime for p in lib.rglob("*")}

    # rescan: deleted entry comes back, removed file disappears, unchanged files are not reprocessed
    (lib / "Concerts" / "live.mkv").unlink()
    c.post("/api/scan")
    st = wait_scan(c)
    assert (st["added"], st["removed"], st["pending"]) == (1, 1, 1)
    assert {v["title"] for v in c.get("/api/videos").json()["items"]} == {"first clip", "broken"}

    # an unavailable folder is skipped, not purged
    shutil.move(str(lib), str(lib) + "_offline")
    c.post("/api/scan")
    assert wait_scan(c)["removed"] == 0
    assert c.get("/api/videos").json()["total"] == 2

    # an empty mount point left behind (the disk or share is gone) is unavailable too, not "every file deleted"
    lib.mkdir()
    c.post("/api/scan")
    st = wait_scan(c)
    assert st["removed"] == 0 and "not mounted" in next(r for r in st["roots"] if r["path"] == str(lib))["error"]
    assert c.get("/api/videos").json()["total"] == 2
    lib.rmdir()
    shutil.move(str(lib) + "_offline", str(lib))   # back: the scan finds its files where they were
    c.post("/api/scan")
    assert wait_scan(c)["removed"] == 0 and c.get("/api/videos").json()["total"] == 2

    # removing the folder from settings unlists its videos
    c.put("/api/settings", json={"scan_folders": ""})
    time.sleep(0.3)
    wait_scan(c)
    assert c.get("/api/videos").json()["total"] == 0


def test_walk_skips_non_utf8_names(tmp_path):
    # Windows shares (sshfs/smb) can hand over Latin-1 names; they must not crash the scan.
    root = os.fsencode(str(tmp_path))
    for name in (b"ok.mp4", b"Saut\xe9ed.flv"):
        p = os.path.join(root, name)
        with open(p, "wb") as f:
            f.write(b"x")
        os.utime(p, (0, 0))
    found, errors, bad = walk([str(tmp_path)], "/nonexistent")
    assert list(found) == [str(tmp_path / "ok.mp4")]
    assert not errors
    assert bad == {str(tmp_path): ["Saut\ufffded.flv"]}
