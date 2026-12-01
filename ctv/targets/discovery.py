"""Find TVs: SSDP multicast on every local interface, or a unicast probe of a given IP."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
import subprocess
from urllib.parse import urlparse

from async_upnp_client.aiohttp import AiohttpRequester
from async_upnp_client.client_factory import UpnpFactory
from async_upnp_client.search import async_search

log = logging.getLogger(__name__)

ST_RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:1"
ST_WEBOS = "urn:lge-com:service:webos-second-screen:1"


def _ipv4_addrs() -> list[dict]:
    """[{ifname, local, prefixlen, broadcast?}] from `ip -j -4 addr`."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True, timeout=5).stdout
        return [{"ifname": i.get("ifname", ""), **a} for i in json.loads(out) for a in i.get("addr_info", []) if "local" in a]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def local_ipv4s() -> list[str]:
    ips = [a["local"] for a in _ipv4_addrs() if not a["local"].startswith("127.")]
    return ips or ["0.0.0.0"]


def wol_route(tv_ip: str) -> tuple[str, str, str]:
    """(local_ip, broadcast, ifname) of the interface the TV is reached through.

    Wake-on-LAN must leave through that interface: a plain 255.255.255.255 broadcast follows the
    default route, which on a server with several network cards may be a different network.
    """
    from ..config import local_ip_for
    local = local_ip_for(tv_ip)
    for a in _ipv4_addrs():
        if a["local"] == local and not local.startswith("127."):
            bcast = a.get("broadcast") or ""
            if not bcast and a.get("prefixlen") is not None:
                bcast = str(ipaddress.ip_interface(f"{local}/{a['prefixlen']}").network.broadcast_address)
            return local, bcast or "255.255.255.255", a.get("ifname", "")
    return local, "255.255.255.255", ""


def mac_for(ip: str) -> str:
    try:
        with open("/proc/net/arp") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if parts[0] == ip and parts[3] != "00:00:00:00:00:00":
                    return parts[3]
    except OSError:
        pass
    return ""


async def _search(st: str, timeout: int) -> dict[str, dict]:
    """location -> headers"""
    found: dict[str, dict] = {}

    async def cb(headers):
        loc = headers.get("LOCATION") or headers.get("location")
        if loc:
            found[loc] = dict(headers)

    sources = local_ipv4s()
    tasks = []
    for src in sources:
        kw = {"source": (src, 0)} if src != "0.0.0.0" else {}
        tasks.append(async_search(cb, timeout=timeout, search_target=st, **kw))
    for r in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(r, Exception):
            log.debug("SSDP search error: %s", r)
    return found


async def describe(location: str) -> dict | None:
    try:
        factory = UpnpFactory(AiohttpRequester(timeout=5), non_strict=True)
        dev = await factory.async_create_device(location)
    except Exception as e:
        log.debug("describe %s failed: %s", location, e)
        return None
    ip = urlparse(location).hostname or ""
    manufacturer = dev.manufacturer or ""
    return {
        "name": dev.friendly_name or ip,
        "udn": dev.udn,
        "manufacturer": manufacturer,
        "model": dev.model_name or "",
        "ip": ip,
        "mac": mac_for(ip),
        "dlna_location": location,
        "kind": "lg_webos" if "lg" in manufacturer.lower() else "dlna",
    }


async def discover(timeout: int = 4) -> list[dict]:
    renderers, webos = await asyncio.gather(_search(ST_RENDERER, timeout), _search(ST_WEBOS, timeout))
    described = await asyncio.gather(*(describe(loc) for loc in renderers))
    out = {d["udn"]: d for d in described if d}
    # LG TVs answering webOS but not DLNA (DLNA disabled): still list them so the user sees why.
    dlna_ips = {d["ip"] for d in out.values()}
    for loc, h in webos.items():
        ip = urlparse(loc).hostname or ""
        if ip and ip not in dlna_ips:
            out[f"webos:{ip}"] = {"name": f"LG TV {ip}", "udn": "", "manufacturer": "LG Electronics", "model": "",
                                  "ip": ip, "mac": mac_for(ip), "dlna_location": "", "kind": "lg_webos"}
            dlna_ips.add(ip)
    return sorted(out.values(), key=lambda d: d["name"].lower())


async def unicast_search(ip: str, st: str = ST_RENDERER, timeout: float = 3) -> list[str]:
    """Unicast M-SEARCH straight to ip:1900 (works across subnets / when multicast is blocked)."""
    msg = (f"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 1\r\nST: {st}\r\n\r\n").encode()
    locations: list[str] = []

    class Proto(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            for line in data.decode(errors="replace").split("\r\n"):
                k, _, v = line.partition(":")
                if k.strip().lower() == "location" and v.strip() not in locations:
                    locations.append(v.strip())

    loop = asyncio.get_running_loop()
    try:  # datagram endpoint: works on both asyncio and uvloop
        transport, _ = await loop.create_datagram_endpoint(Proto, family=socket.AF_INET)
    except OSError as e:
        log.debug("unicast search %s failed: %s", ip, e)
        return locations
    try:
        transport.sendto(msg, (ip, 1900))
        end = loop.time() + timeout
        while loop.time() < end and not locations:
            await asyncio.sleep(0.1)
        if locations:
            await asyncio.sleep(0.3)  # devices often send several answers
    finally:
        transport.close()
    return locations


async def probe_ip(ip: str) -> dict | None:
    """Identify the device at a given IP: DLNA renderer first, else an LG webOS TV without DLNA."""
    for loc in await unicast_search(ip):
        d = await describe(loc)
        if d:
            return d
    if await _port_open(ip, 3000) or await _port_open(ip, 3001):
        return {"name": f"LG TV {ip}", "udn": "", "manufacturer": "LG Electronics", "model": "", "ip": ip,
                "mac": mac_for(ip), "dlna_location": "", "kind": "lg_webos"}
    return None


async def locate(tv: dict) -> dict | None:
    """Re-find a known TV (its DLNA port may have changed): by UDN, else by IP."""
    found = []
    if tv.get("ip"):
        d = await probe_ip(tv["ip"])
        if d and d["dlna_location"] and (not tv.get("udn") or d["udn"] == tv["udn"]):
            return d
    found = await discover(timeout=3)
    for d in found:
        if tv.get("udn") and d["udn"] == tv["udn"] and d["dlna_location"]:
            return d
    for d in found:
        if d["ip"] == tv.get("ip") and d["dlna_location"]:
            return d
    return None


async def _port_open(ip: str, port: int) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), 1.5)
        w.close()
        return True
    except (OSError, asyncio.TimeoutError):
        return False
