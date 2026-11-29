"""Fail-safe update logic (pip and network are stubbed; a real run is done manually)."""
import asyncio

import pytest

from ctv import boot, updater as updater_mod
from ctv.config import Config
from ctv.db import DB
from ctv.events import EventBus


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CTV_DATA_DIR", str(tmp_path))
    cfg = Config(data_dir=tmp_path)
    return updater_mod.Updater(cfg, DB(tmp_path / "t.db"), EventBus()), tmp_path


# -- boot guard ----------------------------------------------------------------------------
def test_boot_discards_pending_when_packages_changed_elsewhere(env, monkeypatch):
    boot.save_state({"pending": {"freeze": ["x==1"], "fingerprint": "other", "attempts": 0}})
    ran = []
    monkeypatch.setattr("ctv.main.run", lambda: ran.append(1))
    boot.main()
    assert ran == [1] and boot.load_state()["pending"] is None


def test_boot_rolls_back_when_app_fails_to_start(env, monkeypatch):
    boot.save_state({"pending": {"freeze": ["yt-dlp==1.0"], "fingerprint": boot.env_fingerprint(), "attempts": 0,
                                 "packages": {"yt-dlp": ["1.0", "2.0"]}}})
    installed, execs = [], []
    monkeypatch.setattr(boot, "install_freeze", lambda lines, log=print: installed.append(lines) or True)
    def fake_reexec():   # the real one replaces the process and never returns
        execs.append(1)
        raise SystemExit(0)
    monkeypatch.setattr(boot, "reexec", fake_reexec)

    def broken():
        raise ImportError("boom")
    monkeypatch.setattr("ctv.main.run", broken)
    with pytest.raises(SystemExit):
        boot.main()
    st = boot.load_state()
    assert installed == [["yt-dlp==1.0"]] and execs == [1]
    assert st["pending"] is None and st["history"][0]["action"] == "rollback" and st["history"][0]["result"] == "ok"


def test_boot_rolls_back_after_repeated_crashes(env, monkeypatch):
    boot.save_state({"pending": {"freeze": ["a==1"], "fingerprint": boot.env_fingerprint(), "attempts": boot.MAX_ATTEMPTS}})
    installed = []
    monkeypatch.setattr(boot, "install_freeze", lambda lines, log=print: installed.append(lines) or True)
    monkeypatch.setattr(boot, "reexec", lambda: (_ for _ in ()).throw(SystemExit(0)))
    with pytest.raises(SystemExit):
        boot.main()
    assert installed == [["a==1"]]


# -- updater -------------------------------------------------------------------------------
def stub(u, monkeypatch, *, versions, self_test=None, pip_rc=0):
    """versions: dict pkg -> [before, after]; pip calls are faked."""
    state = {"phase": "before"}
    monkeypatch.setattr(updater_mod, "installed_version", lambda p: versions.get(p, ["0", "0"])[0])
    monkeypatch.setattr(updater_mod, "installed_version_fresh", lambda p: versions.get(p, ["0", "0"])[1 if pip_rc == 0 else 0])
    restored = []

    async def run(*cmd, timeout=600, env=None, quiet=False):
        if "freeze" in cmd:
            return 0, "yt-dlp==1.0\nctv==0.1.0\nfastapi==0.1"
        if "install" in cmd:
            state["phase"] = "after"
            return pip_rc, "ok" if pip_rc == 0 else "ERROR: resolution impossible"
        return 0, ""
    monkeypatch.setattr(u, "_run", run)

    async def ytdlp_test():
        return True
    monkeypatch.setattr(u, "_ytdlp_online_test", ytdlp_test)

    async def st_(ytdlp, baseline):
        return self_test
    monkeypatch.setattr(u, "_self_test", st_)

    async def restore(lines):
        restored.append(lines)
        return True
    monkeypatch.setattr(u, "_restore", restore)
    monkeypatch.setattr(boot, "env_fingerprint", lambda: "fp-after")
    return restored


def test_successful_update_needs_restart_and_is_guarded(env, monkeypatch):
    u, _ = env
    restored = stub(u, monkeypatch, versions={"yt-dlp": ["1.0", "2.0"]})
    res = asyncio.run(u.update(["yt-dlp"]))
    st = boot.load_state()
    assert res["ok"] and not restored
    assert st["restart_needed"]["reason"] == "update"
    assert st["pending"]["freeze"] == ["yt-dlp==1.0", "fastapi==0.1"]   # ctv itself excluded
    assert st["pending"]["fingerprint"] == "fp-after"
    assert st["history"][0]["packages"] == {"yt-dlp": ["1.0", "2.0"]} and st["history"][0]["result"] == "ok"
    # after the restart: healthy → pending cleared and verified
    u.mark_boot_ok()
    st = boot.load_state()
    assert st["pending"] is None and st["history"][0]["action"] == "verify"


def test_failed_self_test_rolls_back(env, monkeypatch):
    u, _ = env
    restored = stub(u, monkeypatch, versions={"yt-dlp": ["1.0", "2.0"]}, self_test="yt-dlp can no longer read videos")
    res = asyncio.run(u.update(["yt-dlp"]))
    st = boot.load_state()
    assert not res["ok"] and res["rolled_back"] and restored == [["yt-dlp==1.0", "fastapi==0.1"]]
    assert not st.get("pending") and not st.get("restart_needed")
    assert st["history"][0]["result"] == "rolled_back"


def test_failed_pip_install_rolls_back(env, monkeypatch):
    u, _ = env
    restored = stub(u, monkeypatch, versions={"fastapi": ["0.1", "0.2"]}, pip_rc=1)
    res = asyncio.run(u.update(["fastapi"]))
    assert not res["ok"] and restored and "pip install failed" in res["message"]


def test_unknown_packages_are_ignored(env):
    u, _ = env
    assert asyncio.run(u.update(["evil-package"]))["message"] == "Nothing to update"


def test_rolled_back_version_is_blocked_for_auto_updates(env, monkeypatch):
    u, _ = env
    stub(u, monkeypatch, versions={"yt-dlp": ["1.0", "2.0"]}, self_test="broken")
    asyncio.run(u.update(["yt-dlp"]))
    assert boot.load_state()["blocked"] == {"yt-dlp": "2.0"}
