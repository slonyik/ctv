"""Saving the cut: the smart cut itself, replacing the file (original kept as __remove__), undo, and space rules."""
import asyncio
import subprocess
import time
from pathlib import Path

import pytest

from test_private import env  # noqa: F401  (fixture: one app with users admin, kid and bob)

from ctv import media

FPS = 25


def make_clip(path: Path, vcodec: str, acodec: str, seconds: int = 8) -> Path:
    """testsrc2 (every frame differs) with a keyframe every 2 s."""
    enc = {"h264": ["-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
                    "-pix_fmt", "yuv420p"],
           "vp9": ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-g", "50", "-keyint_min", "50"],
           "av1": ["-c:v", "libsvtav1", "-preset", "12", "-g", "50"]}[vcodec]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={FPS}:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", *enc, "-c:a", acodec, str(path)],
                   check=True, capture_output=True)
    return path


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    """Replaces test_private's clip for the env fixture: 8 s, keyframes at 0, 2, 4, 6 s."""
    return make_clip(tmp_path_factory.mktemp("src") / "clip.mp4", "h264", "aac")


def frame_psnr(a: Path, at_a: float, b: Path, at_b: float, tmp: Path) -> float:
    """PSNR between the frame of `a` at at_a seconds and the frame of `b` at at_b (frames picked by number: input
    seeking in WebM is not frame-exact)."""
    log = tmp / "psnr.log"
    na, nb = round(at_a * FPS), round(at_b * FPS)
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(a), "-i", str(b), "-lavfi",
                    f"[0:v]select=eq(n\\,{na}),setpts=0[x];[1:v]select=eq(n\\,{nb}),setpts=0[y];[x][y]psnr=stats_file={log}",
                    "-frames:v", "1", "-f", "null", "-"], check=True)
    v = log.read_text().split("psnr_avg:")[1].split()[0]
    return 99.0 if v == "inf" else float(v)


@pytest.mark.parametrize("vcodec,acodec,ext", [("h264", "aac", "mp4"), ("vp9", "libopus", "webm"), ("av1", "libopus", "webm")])
def test_smart_cut_is_exact(tmp_path, vcodec, acodec, ext):
    src = make_clip(tmp_path / f"src.{ext}", vcodec, acodec)
    out, work = tmp_path / f"out.{ext}", tmp_path / "work"
    work.mkdir()
    res = asyncio.run(media.smart_cut(src, out, 1.3, 5.7, work))
    assert res["exact"] and res["lead_in"] == 0
    assert res["offset"] == pytest.approx(1.32)                     # first frame at/after 1.3 s
    assert res["reencoded"] == pytest.approx(0.68)                  # only up to the keyframe at 2 s
    assert res["duration"] == pytest.approx(4.4, abs=0.15)
    # the cut starts on the right picture (re-encoded head) and continues on the right one (copied tail)
    assert frame_psnr(out, 0, src, 1.32, tmp_path) > 30
    assert frame_psnr(out, 0, src, 2.0, tmp_path) < 25              # not the keyframe's picture
    assert frame_psnr(out, 0, src, 0, tmp_path) < 25                # nor the beginning
    assert frame_psnr(out, 2.0, src, 3.32, tmp_path) > 30
    info = asyncio.run(media.probe(out))
    assert (info["vcodec"], info["width"]) == (vcodec, 320) and info["acodec"]


def test_keyframe_fallback(tmp_path, monkeypatch):
    src = make_clip(tmp_path / "src.webm", "vp9", "libopus")
    monkeypatch.setattr(media, "_HEAD_ENC", {})                     # "no encoder for this codec"
    work = tmp_path / "work"
    work.mkdir()
    res = asyncio.run(media.smart_cut(src, tmp_path / "out.webm", 3.3, 7.0, work))
    assert not res["exact"]
    assert (res["offset"], res["lead_in"]) == (pytest.approx(2.0), pytest.approx(1.3))   # from the keyframe at 2 s
    assert res["duration"] == pytest.approx(5.0, abs=0.15)


# -- in the library ---------------------------------------------------------------------------------------------------
def patch(env, who, vid, **body):
    return env.req(who, "patch", f"/api/videos/{vid}", json=body)


def cut(env, who, vid):
    r = env.req(who, "post", f"/api/videos/{vid}/cut")
    assert r.status_code == 202, r.text
    for _ in range(300):
        v = env.req(who, "get", f"/api/videos/{vid}").json()
        if not v["cutting"]:
            return v
        time.sleep(0.1)
    raise AssertionError("cut did not finish")


def media_dir(env) -> Path:
    return env.app.state.svc.cfg.media_dir


def test_cut_replaces_file_and_undo_restores(env):
    v = env.submit("kid", 1)
    vid, path = v["id"], media_dir(env) / v["path"]
    full = v["filesize"]
    db = env.app.state.svc.db
    patch(env, "kid", vid, play_start=2.3, play_end=6.1)
    db.run("INSERT OR REPLACE INTO user_videos (user_id, video_id, play_count, resume_position) VALUES (?, ?, 1, 4.5)",
           [env.ids["kid"], vid])
    db.run("INSERT OR REPLACE INTO user_videos (user_id, video_id, play_count, resume_position) VALUES (?, ?, 1, 1.0)",
           [env.ids["bob"], vid])                                   # before the new start: dropped

    v = cut(env, "kid", vid)
    keep = path.with_name("__remove__" + path.name)
    assert v["path"] == str(path.relative_to(media_dir(env))) and path.exists() and keep.exists()
    assert v["duration"] == pytest.approx(3.8, abs=0.15) and v["filesize"] < full
    assert (v["play_start"], v["play_end"]) == (None, None)
    assert v["original"]["filesize"] == keep.stat().st_size == full
    assert keep.name == v["original"]["name"]
    resume = {r["user_id"]: r["resume_position"] for r in db.all("SELECT * FROM user_videos WHERE video_id=?", [vid])}
    assert resume[env.ids["kid"]] == pytest.approx(4.5 - 2.3, abs=0.05) and resume[env.ids["bob"]] == 0
    assert (env.app.state.svc.cfg.thumbs_dir / v["thumb"]).exists()

    # cutting the cut: the full original stays, offsets add up
    patch(env, "kid", vid, play_start=1.0)
    v = cut(env, "kid", vid)
    assert v["duration"] == pytest.approx(2.8, abs=0.15)
    assert keep.stat().st_size == full and db.one("SELECT offset FROM cut_originals WHERE video_id=?", [vid])["offset"] == pytest.approx(3.3, abs=0.05)

    r = env.req("kid", "post", f"/api/videos/{vid}/uncut")
    assert r.status_code == 200, r.text
    v = env.req("kid", "get", f"/api/videos/{vid}").json()
    assert v["original"] is None and not keep.exists() and path.stat().st_size == full
    assert v["duration"] == pytest.approx(8, abs=0.15)
    assert (v["play_start"], v["play_end"]) == (2.3, 6.1)           # the points from before the first cut
    assert db.one("SELECT resume_position FROM user_videos WHERE video_id=? AND user_id=?",
                  [vid, env.ids["kid"]])["resume_position"] == pytest.approx(4.5, abs=0.01)
    assert env.req("kid", "post", f"/api/videos/{vid}/uncut").status_code == 400   # nothing to undo


def test_cut_refusals(env):
    vid = env.submit("kid", 1)["id"]
    assert env.req("kid", "post", f"/api/videos/{vid}/cut").status_code == 400     # no points yet
    patch(env, "kid", vid, play_start=2)
    assert env.req("bob", "post", f"/api/videos/{vid}/cut").status_code == 403
    s = env.app.state.svc
    sess = s.player.session(s.db.insert("tvs", {"name": "Living room"}))
    sess.current, sess.status = vid, {"state": "PLAYING"}
    r = env.req("kid", "post", f"/api/videos/{vid}/cut")
    assert r.status_code == 409 and "Living room" in r.json()["detail"]
    sess.current = None
    ext = s.db.insert("videos", {"url": "file:///x.mp4", "title": "x", "status": "done", "path": "/srv/x.mp4", "external": 1,
                                 "play_start": 2.0, "created_at": "2026-01-01", "owner_id": env.ids["kid"]})
    r = env.req("admin", "post", f"/api/videos/{ext}/cut")
    assert r.status_code == 400 and "server folders" in r.json()["detail"]


def test_original_follows_its_video(env):
    v = env.submit("kid", 1)
    vid = v["id"]
    patch(env, "kid", vid, play_start=2.3)
    cut(env, "kid", vid)
    s = env.app.state.svc

    def keep():
        return media_dir(env) / s.jobs.original(vid)["path"]

    assert patch(env, "kid", vid, folder="Music").status_code == 200
    assert keep().parent == media_dir(env) / "Music" and keep().exists()
    assert patch(env, "kid", vid, private=True).status_code == 200
    assert keep().parent == media_dir(env) / ".private" / str(env.ids["kid"]) and keep().exists()
    k = keep()
    assert env.req("kid", "delete", f"/api/videos/{vid}").status_code == 200
    assert not k.exists() and s.jobs.original(vid) is None


def test_space_rules_remove_originals_first(env, monkeypatch):
    s = env.app.state.svc
    a, b = env.submit("kid", 1)["id"], env.submit("kid", 2)["id"]
    for vid in (a, b):
        patch(env, "kid", vid, play_start=2.3)
        cut(env, "kid", vid)
    s.db.run("UPDATE cut_originals SET created_at='2026-01-01' WHERE video_id=?", [a])   # a's is the oldest
    videos = s.db.one("SELECT SUM(filesize) n FROM videos")["n"]
    ob = s.jobs.original(b)["filesize"]
    # library limit: room for the videos and one original → the oldest original goes, no video does
    real = s.db.settings
    monkeypatch.setattr(s.db, "settings", lambda: {**real(), "retention_gb": (videos + ob + 1000) / 1024**3})
    res = asyncio.run(s.jobs.enforce_space())
    assert res == {"originals": [a], "videos": []}
    monkeypatch.setattr(s.db, "settings", real)
    # private space: originals of private videos count, and go before anything else
    assert patch(env, "kid", b, private=True).status_code == 200
    assert s.jobs.original(b)
    assert env.req("admin", "patch", f"/api/users/{env.ids['kid']}", json={"private_quota_mb": 0}).status_code == 200
    assert s.jobs.original(b) is None and s.db.video(b)
    # low disk: every original goes, never a video
    c = env.submit("kid", 3)["id"]
    patch(env, "kid", c, play_start=2.3)
    cut(env, "kid", c)
    assert env.req("admin", "put", "/api/settings", json={"min_free_gb": 10**6}).status_code == 200
    assert s.jobs.original(c) is None and s.db.video(c)
    assert not list(media_dir(env).rglob("__remove__*"))
    st = env.req("admin", "get", "/api/storage").json()
    assert st["originals"] == {"n": 0, "bytes": 0} and st["min_free_gb"] == 10**6
