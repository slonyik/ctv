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
