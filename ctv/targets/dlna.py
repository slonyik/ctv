"""Generic DLNA/UPnP MediaRenderer target (LG, Samsung, Sony, Kodi, gmediarender, ...)."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from async_upnp_client.aiohttp import AiohttpRequester
from async_upnp_client.client_factory import UpnpFactory
from async_upnp_client.exceptions import UpnpError
from async_upnp_client.profiles.dlna import DmrDevice, TransportState

from . import discovery
from .base import PAUSED, PLAYING, STOPPED, TRANSITIONING, UNKNOWN, PlayRequest, Target, TargetError

log = logging.getLogger(__name__)


async def _raw_seek(dmr: DmrDevice, seconds: float) -> None:
    """Call the AVTransport Seek action directly. DmrDevice.async_seek_rel_time silently does nothing while the TV
    doesn't list Seek among its current actions (usual while it is stopped or loading), even when it would accept it."""
    action = dmr._action("AVT", "Seek")
    if not action:
        raise UpnpError("The TV has no Seek action")
    h, rem = divmod(max(0, int(seconds)), 3600)
    await action.async_call(InstanceID=0, Unit="REL_TIME", Target=f"{h}:{rem // 60:02d}:{rem % 60:02d}")

# DLNA.ORG_OP: 01 = byte-range seek supported, 00 = none (growing stream).
# FLAGS: streaming transfer mode + background transfer + DLNA 1.5.
_FLAGS = "DLNA.ORG_FLAGS=01700000000000000000000000000000"
FEATURES_SEEKABLE = f"DLNA.ORG_OP=01;DLNA.ORG_CI=0;{_FLAGS}"
FEATURES_STREAM = f"DLNA.ORG_OP=00;DLNA.ORG_CI=0;{_FLAGS}"

_STATE = {
    TransportState.PLAYING: PLAYING,
    TransportState.PAUSED_PLAYBACK: PAUSED,
    TransportState.PAUSED_RECORDING: PAUSED,
    TransportState.STOPPED: STOPPED,
    TransportState.NO_MEDIA_PRESENT: STOPPED,
    TransportState.TRANSITIONING: TRANSITIONING,
}
# Vendor states (TransportState.VENDOR_DEFINED) by their raw value. LG reports LG_TRANSITIONING while it is stuck
# loading a video; it then accepts only Stop.
_VENDOR_STATE = {"LG_TRANSITIONING": TRANSITIONING}


def _state(dmr: DmrDevice) -> str:
    st = dmr.transport_state
    if st == TransportState.VENDOR_DEFINED:
        var = dmr._state_variable("AVT", "TransportState")
        return _VENDOR_STATE.get(((var.value if var else "") or "").strip().upper(), UNKNOWN)
    return _STATE.get(st, UNKNOWN)


class DlnaTarget(Target):
    capabilities = frozenset({"pause", "seek", "volume"})

    def __init__(self, tv: dict, on_location_change=None):
        super().__init__(tv)
        self._dmr: DmrDevice | None = None
        self._lock = asyncio.Lock()
        self._on_location_change = on_location_change

    async def _device(self, refresh: bool = False) -> DmrDevice:
        async with self._lock:
            if self._dmr is not None and not refresh:
                return self._dmr
            location = self.tv.get("dlna_location")
            if refresh or not location:
                # TVs (LG especially) change their DLNA port after a restart: look it up again.
                found = await discovery.locate(self.tv)
                if not found:
                    raise TargetError(f"TV '{self.tv['name']}' not found on the network as a DLNA renderer "
                                      "(is it on? On LG enable 'LG Connect Apps' / DLNA).")
                location = found["dlna_location"]
                if location != self.tv.get("dlna_location"):
                    self.tv["dlna_location"] = location
                    if self._on_location_change:
                        self._on_location_change(self.tv["id"], found)
            try:
                factory = UpnpFactory(AiohttpRequester(timeout=8), non_strict=True)
                device = await factory.async_create_device(location)
            except (UpnpError, OSError, asyncio.TimeoutError) as e:
                self._dmr = None
                raise TargetError(f"Cannot reach TV '{self.tv['name']}': {e}") from None
            self._dmr = DmrDevice(device, None)
            return self._dmr

    async def _call(self, fn):
        """Run fn(dmr); on connection failure re-discover the renderer once and retry."""
        try:
            return await fn(await self._device())
        except (UpnpError, OSError, asyncio.TimeoutError, TargetError) as e:
            log.info("DLNA call failed (%s); re-discovering %s", e, self.tv.get("name"))
            try:
                return await fn(await self._device(refresh=True))
            except (UpnpError, OSError, asyncio.TimeoutError) as e2:
                raise TargetError(f"TV '{self.tv['name']}': {e2}") from None

    async def play(self, req: PlayRequest) -> None:
        async def go(dmr: DmrDevice):
            await dmr.async_update(do_ping=False)
            # Anything but stopped (also vendor states such as LG_TRANSITIONING) refuses a new video with 701: stop it
            if dmr.transport_state not in (TransportState.STOPPED, TransportState.NO_MEDIA_PRESENT):
                try:
                    await dmr.async_stop()
                except UpnpError:
                    pass
            meta = await dmr.construct_play_media_metadata(
                req.url, req.title,
                override_mime_type=req.mime,
                override_upnp_class="object.item.videoItem",
                override_dlna_features=FEATURES_SEEKABLE if req.seekable else FEATURES_STREAM,
            )
            if req.caption_url:
                from xml.sax.saxutils import escape
                track = (f'<sec:CaptionInfoEx xmlns:sec="http://www.sec.co.kr/" sec:type="srt">'
                         f'{escape(req.caption_url)}</sec:CaptionInfoEx>')
                meta = meta.replace("</item>", track + "</item>")
            await dmr.async_set_transport_uri(req.url, req.title, meta)
            try:
                await dmr.async_wait_for_can_play(10)
            except asyncio.TimeoutError:
                pass
            if req.start_at and req.seekable:
                # Seek before Play, so the TV starts right there instead of showing the beginning first.
                # Not every renderer accepts it while stopped; the player then seeks once it plays.
                try:
                    await _raw_seek(dmr, req.start_at)
                except (UpnpError, asyncio.TimeoutError) as e:
                    log.info("TV did not accept a seek before play (%s): seeking once it plays", e)
            await dmr.async_play()
        await self._call(go)

    async def try_seek(self, seconds: float) -> bool:
        """One Seek attempt; False if the TV refuses (e.g. 711 while it is still loading). Not through _call():
        a refusal is expected here and must not make us re-discover the TV."""
        try:
            await _raw_seek(await self._device(), seconds)
            return True
        except (UpnpError, OSError, asyncio.TimeoutError, TargetError) as e:
            log.debug("seek to %.0f s refused: %s", seconds, e)
            return False

    async def pause(self) -> None:
        await self._call(lambda d: d.async_pause())

    async def resume(self) -> None:
        await self._call(lambda d: d.async_play())

    async def stop(self) -> None:
        await self._call(lambda d: d.async_stop())

    async def seek(self, seconds: float) -> None:
        await self._call(lambda d: d.async_seek_rel_time(timedelta(seconds=max(0, int(seconds)))))

    async def set_volume(self, level: int) -> None:
        await self._call(lambda d: d.async_set_volume_level(max(0, min(100, level)) / 100))

    async def status(self) -> dict:
        async def get(dmr: DmrDevice):
            await dmr.async_update(do_ping=False)
            return {
                "state": _state(dmr),
                "position": dmr.media_position,
                "duration": dmr.media_duration,
                "volume": round(dmr.volume_level * 100) if dmr.volume_level is not None else None,
                "uri": dmr.current_track_uri or dmr.av_transport_uri,
            }
        return await self._call(get)
