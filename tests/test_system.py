import time

from fastapi.testclient import TestClient

from ctv import system
from ctv.config import Config
from ctv.main import create_app


def test_restart_requires_confirmation(tmp_path, monkeypatch, signin):
    calls = []
    monkeypatch.setattr(system.control, "request", lambda *a: calls.append("restart"))
    with TestClient(create_app(Config(data_dir=tmp_path))) as c:
        signin(c)
        info = c.get("/api/system").json()
        assert info["mode"] in ("docker", "systemd", "manual") and info["confirm_word"] == "RESTART"
        assert info["active_downloads"] == 0 and info["boot_id"] == system.BOOT_ID

        assert c.post("/api/system/restart", json={"confirm": "restart"}).status_code == 400
        assert c.post("/api/system/restart", json={"confirm": ""}).status_code == 400
        time.sleep(0.8)
        assert calls == []

        r = c.post("/api/system/restart", json={"confirm": "RESTART"})
        assert r.status_code == 200 and r.json()["restarting"] is True
        time.sleep(0.8)   # the restart is scheduled after the response
        assert calls == ["restart"]


def test_runtime_mode(monkeypatch):
    monkeypatch.setattr(system.os.path, "exists", lambda p: False)
    monkeypatch.delenv("container", raising=False)
    monkeypatch.setenv("INVOCATION_ID", "abc")
    assert system.runtime_mode() == "systemd"
    monkeypatch.delenv("INVOCATION_ID")
    assert system.runtime_mode() == "manual"
