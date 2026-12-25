"""LG webOS TV: playback over DLNA (most robust for arbitrary files) + webOS extras.

Extras via the webOS second-screen API (aiowebostv): pairing, toast notifications,
volume, power-on, model/resolution detection. Wake-on-LAN for a fully-off TV.
"""
from __future__ import annotations

import asyncio
import logging
import re

from aiowebostv import WebOsClient
from wakeonlan import send_magic_packet

from .base import TargetError
from .discovery import wol_route
from .dlna import DlnaTarget

log = logging.getLogger(__name__)

# Model-name hints for UHD panels (OLED, NanoCell, QNED, UHD "UN/UP/UQ/UR/US/UT" series).
_UHD_MODEL = re.compile(r"(OLED|NANO|QNED|^\d{2}(UN|UP|UQ|UR|US|UT|UM|UK|UJ|SM|SK|NANO))", re.I)


def send_wol(mac: str, tv_ip: str) -> None:
    """Magic packet bound to the interface that routes to the TV: subnet broadcast, global broadcast, unicast."""
    local, bcast, ifname = wol_route(tv_ip)
    dests = list(dict.fromkeys([bcast, "255.255.255.255", tv_ip]))
    bind = None if local.startswith("127.") else local   # no route found: let the OS choose
    for dest in dests:
        try:
            send_magic_packet(mac, ip_address=dest, interface=bind)
        except OSError as e:
            log.debug("Wake-on-LAN to %s failed: %s", dest, e)
    log.info("Wake-on-LAN for %s sent via %s%s to %s", mac, local, f" ({ifname})" if ifname else "", ", ".join(dests))


class LgWebOsTarget(DlnaTarget):
    capabilities = frozenset({"pause", "seek", "volume", "wake", "power_off", "notify", "pair", "mute", "screen"})

    def __init__(self, tv: dict, on_location_change=None, on_paired=None):
        super().__init__(tv, on_location_change)
        self._client: WebOsClient | None = None
        self._on_paired = on_paired

    async def _webos(self, allow_pairing: bool = False) -> WebOsClient:
        if self._client and self._client.is_connected():
            return self._client
        key = self.tv.get("webos_client_key") or None
        if not key and not allow_pairing:
            raise TargetError("TV not paired yet (TVs page → Pair)")
        client = WebOsClient(self.tv["ip"], key)
        try:
            await asyncio.wait_for(client.connect(), 60 if allow_pairing else 5)
        except Exception as e:  # aiowebostv raises a variety of websocket/OS errors
            raise TargetError(f"webOS connection to {self.tv['ip']} failed: {e}") from None
        if client.client_key and client.client_key != key:
            self.tv["webos_client_key"] = client.client_key
            if self._on_paired:
                self._on_paired(self.tv["id"], client.client_key)
        self._client = client
        return client

    async def pair(self) -> dict:
        """Connect without a key: the TV shows an 'Allow?' prompt (accept it within 60 s)."""
        client = await self._webos(allow_pairing=True)
        info = {}
        try:
            info = await client.get_system_info()
        except Exception:
            pass
        log.info("Paired with LG TV %s (%s)", self.tv.get("name"), info.get("modelName", "?"))
        return {"paired": bool(client.client_key), "model": info.get("modelName", "")}

    async def wake(self) -> None:
        if self.tv.get("mac"):
            send_wol(self.tv["mac"], self.tv["ip"])
        try:  # TV in "quick start" standby: webOS can turn the screen on
            await (await self._webos()).power_on()
        except Exception:
            if not self.tv.get("mac"):
                raise TargetError("No MAC address known for wake-on-LAN (re-discover while the TV is on)")

    async def power_off(self) -> None:
        """Standby via webOS (needs pairing). An unreachable TV is treated as already off."""
        try:
            client = await self._webos()
        except TargetError:
            if not self.tv.get("webos_client_key"):
                raise
            raise TargetError(f"TV '{self.tv.get('name')}' is not answering (already off?)") from None
        await client.power_off()
        await self.close()   # the connection dies with the TV; reconnect fresh next time
        log.info("Turned off LG TV %s", self.tv.get("name"))

    async def is_on(self) -> bool | None:
        """Paired LG: on = webOS answers and the screen is on. Unpaired: unknown."""
        if not self.tv.get("webos_client_key"):
            return None
        try:
            client = await self._webos()
            state = (await client.get_power_state()).get("state")
        except Exception:   # webOS not answering: the TV is off (or in deep standby)
            return False
        log.debug("LG %s power state: %s", self.tv.get("name"), state)
        # "Screen Off": on, only dark (sound only, e.g. CTV's screen-off): not something to wake
        return state not in ("Power Off", "Suspend", "Active Standby")

    async def set_screen(self, on: bool) -> None:
        try:
            await asyncio.wait_for((await self._webos()).set_screen_state(on), 5)
        except TargetError:
            raise
        except Exception as e:
            raise TargetError(f"Could not turn the screen {'on' if on else 'off'}: {e}") from None
        log.info("LG TV %s: screen %s", self.tv.get("name"), "on" if on else "off")

    async def notify(self, message: str) -> None:
        try:
            await (await self._webos()).send_message(message)
        except Exception as e:
            log.debug("webOS notify failed: %s", e)

    async def set_volume(self, level: int) -> None:
        try:
            await (await self._webos()).set_volume(max(0, min(100, level)))
        except TargetError:
            await super().set_volume(level)

    async def get_muted(self) -> bool | None:
        async def get():
            return await (await self._webos()).get_muted()
        try:
            return await asyncio.wait_for(get(), 2)
        except Exception as e:
            log.debug("webOS get_muted failed: %s", e)
            return None

    async def set_muted(self, on: bool) -> None:
        async def put():
            await (await self._webos()).set_mute(on)
        try:
            await asyncio.wait_for(put(), 2)
        except Exception as e:
            log.info("webOS mute=%s failed: %s", on, e)

    async def detect_max_height(self) -> int | None:
        try:
            info = await (await self._webos()).get_system_info()
        except Exception:
            return None
        if info.get("UHD") or _UHD_MODEL.search(info.get("modelName", "")):
            return 2160
        return 1080

    async def close(self) -> None:
        if self._client:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None
