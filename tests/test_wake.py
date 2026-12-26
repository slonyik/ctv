from ctv.targets import discovery, lg_webos

ADDRS = [{"ifname": "lo", "local": "127.0.0.1", "prefixlen": 8},
         {"ifname": "eth0", "local": "10.97.0.18", "prefixlen": 24, "broadcast": "10.97.0.255"},
         {"ifname": "eth1", "local": "192.168.50.226", "prefixlen": 24, "broadcast": "192.168.50.255"},
         {"ifname": "wlan0", "local": "192.168.7.5", "prefixlen": 23}]


def _route(monkeypatch, local):
    monkeypatch.setattr(discovery, "_ipv4_addrs", lambda: ADDRS)
    monkeypatch.setattr("ctv.config.local_ip_for", lambda ip: local)


def test_wol_uses_interface_of_the_tv(monkeypatch):
    _route(monkeypatch, "192.168.50.226")
    calls = []
    monkeypatch.setattr(lg_webos, "send_magic_packet", lambda mac, **kw: calls.append((mac, kw)))
    lg_webos.send_wol("00:a1:59:b8:62:e8", "192.168.50.220")
    assert {kw["interface"] for _, kw in calls} == {"192.168.50.226"}
    assert [kw["ip_address"] for _, kw in calls] == ["192.168.50.255", "255.255.255.255", "192.168.50.220"]


def test_broadcast_computed_when_missing(monkeypatch):
    _route(monkeypatch, "192.168.7.5")
    assert discovery.wol_route("192.168.6.10") == ("192.168.7.5", "192.168.7.255", "wlan0")


def test_no_route_falls_back_to_os_choice(monkeypatch):
    _route(monkeypatch, "127.0.0.1")
    calls = []
    monkeypatch.setattr(lg_webos, "send_magic_packet", lambda mac, **kw: calls.append(kw))
    lg_webos.send_wol("02:00:00:00:00:01", "10.1.1.1")
    assert all(kw["interface"] is None for kw in calls)


# -- turning the TV on automatically when playback starts ------------------------------------------
import asyncio
from types import SimpleNamespace

import pytest

from ctv import player as player_mod
from ctv.player import PlayerManager
from ctv.targets import PlayRequest, TargetError


class FakeTv:
    capabilities = frozenset({"wake"})

    def __init__(self, on, fail_first=0, stuck=False):
        self.on, self.fail_first, self.plays, self.wakes = on, fail_first, 0, 0
        self.stuck, self.uri = stuck, ""   # stuck: takes the address, then Play fails (an LG loading a growing stream)

    async def status(self):
        if not self.on:
            raise TargetError("not reachable")
        return {"state": "TRANSITIONING", "uri": self.uri}

    async def is_on(self):
        return self.on

    async def wake(self):
        self.wakes += 1

    async def play(self, req):
        self.plays += 1
        if self.stuck:
            self.uri = req.url
            raise TargetError("501 Action Failed")
        if self.plays <= self.fail_first:
            raise TargetError("not reachable")


def run(target, auto_wake=True):
    toasts = []
    pm = SimpleNamespace(db=SimpleNamespace(settings=lambda: {"auto_wake": auto_wake}),
                         bus=SimpleNamespace(publish=lambda kind, data: toasts.append(data["message"])))
    pm._wake = lambda tv, t: PlayerManager._wake(pm, tv, t)
    pm._holds = lambda t, url: PlayerManager._holds(pm, t, url)
    tv = {"id": 1, "name": "LG"}
    asyncio.run(PlayerManager._play_waking(pm, tv, target, PlayRequest(url="http://x/1.mp4", title="t", mime="video/mp4", seekable=True)))
    return toasts


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(player_mod, "WAKE_RETRY", 0)
    monkeypatch.setattr(player_mod, "WAKE_TIMEOUT", 0.2)


def test_tv_on_plays_without_waking():
    t = FakeTv(on=True)
    assert run(t) == [] and (t.wakes, t.plays) == (0, 1)


def test_tv_reported_off_is_woken_first_and_retried_while_booting():
    t = FakeTv(on=False, fail_first=2)
    assert run(t) == ["Turning on LG…"] and (t.wakes, t.plays) == (1, 3)


def test_unknown_state_wakes_after_a_failed_attempt():
    t = FakeTv(on=None, fail_first=1)
    run(t)
    assert (t.wakes, t.plays) == (1, 2)


def test_setting_off_never_wakes():
    t = FakeTv(on=False, fail_first=1)
    with pytest.raises(TargetError, match="not reachable"):
        run(t, auto_wake=False)
    assert t.wakes == 0


def test_tv_on_but_unable_to_start_the_video_is_not_woken():
    # Before: an LG stuck loading a growing stream was taken for "off", and CTV retried for 60 s
    t = FakeTv(on=True, stuck=True)
    with pytest.raises(player_mod.NotStarted):
        run(t)
    assert (t.wakes, t.plays) == (0, 1)


def test_gives_up_when_the_tv_never_comes_on():
    t = FakeTv(on=False, fail_first=10**6)
    with pytest.raises(TargetError, match="did not come on"):
        run(t)
    assert t.wakes == 1


# -- turning the TV off ------------------------------------------------------------------------------
from ctv.player import Session
from ctv.targets.dlna import DlnaTarget


def control(target, current):
    calls = []
    s = Session(1)
    s.current = current
    target.stop = lambda: calls.append("stop") or asyncio.sleep(0)
    target.power_off = lambda: calls.append("off") or asyncio.sleep(0)
    pm = SimpleNamespace(target=lambda i: target, session=lambda i: s, _ensure_monitor=lambda s: None, stopped_by_hand=None, _publish=lambda s: None,
                         _left=lambda vid, but=None: calls.append(f"left {vid}"))
    pm._drop_waiting = lambda s: PlayerManager._drop_waiting(pm, s)
    asyncio.run(PlayerManager.control(pm, 1, "power_off"))
    return calls, s


def test_power_off_stops_playback_first_and_keeps_the_queue():
    calls, s = control(FakeTv(on=True), current=7)
    assert calls == ["stop", "left 7", "off"] and s.manual_stop


def test_power_off_when_idle_just_turns_off():
    calls, _ = control(FakeTv(on=True), current=None)
    assert calls == ["off"]


def test_plain_dlna_tv_cannot_be_turned_off():
    with pytest.raises(TargetError, match="not supported"):
        asyncio.run(DlnaTarget({"id": 1, "name": "x", "ip": "1.2.3.4"}).power_off())


# -- one-tap power URLs for phone shortcuts ----------------------------------------------------------
from fastapi.testclient import TestClient

from ctv.config import Config
from ctv.main import create_app


def test_power_shortcut_urls(tmp_path, monkeypatch, signin):
    with TestClient(create_app(Config(data_dir=tmp_path / "data"))) as c:
        signin(c)
        r = c.post("/api/tv/on")
        assert r.status_code == 409 and "No TV" in r.json()["detail"]
        page = c.get("/api/tv/on", headers={"accept": "text/html"})
        assert page.status_code == 409 and "No TV" in page.text and "<p" in page.text

        c.post("/api/config/import", json={"format": "ctv-config", "version": 1,
                                           "tvs": [{"name": "Den", "ip": "192.0.2.1", "is_default": True},
                                                   {"name": "Bed", "ip": "192.0.2.2"}]})
        calls = []

        async def control(tv_id, action, value=None):
            calls.append((tv_id, action))
        from ctv.player import PlayerManager
        monkeypatch.setattr(PlayerManager, "control", lambda self, tv_id, action, value=None: control(tv_id, action))
        tvs = {t["name"]: t["id"] for t in c.get("/api/tvs").json()}
        assert c.get("/api/tv/on").json() == {"ok": True, "message": "Turning on Den…"}
        assert c.post(f"/api/tv/off?tv_id={tvs['Bed']}").json()["message"] == "Bed turned off"
        assert "Turning on Den" in c.get("/api/tv/on", headers={"accept": "text/html"}).text
        assert calls == [(tvs["Den"], "wake"), (tvs["Bed"], "power_off"), (tvs["Den"], "wake")]
