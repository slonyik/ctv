"""Playback target (TV) abstraction. New TV kinds (Chromecast, Kodi, ...) implement Target."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


class TargetError(Exception):
    """User-facing TV control failure."""


@dataclass
class PlayRequest:
    url: str
    title: str
    mime: str                 # video/mp2t, video/x-matroska, video/mp4
    seekable: bool            # False while the file is still growing
    duration: float | None = None
    thumb_url: str | None = None


# Status states normalised across targets.
PLAYING, PAUSED, STOPPED, TRANSITIONING, UNKNOWN = "PLAYING", "PAUSED", "STOPPED", "TRANSITIONING", "UNKNOWN"


class Target(ABC):
    #: optional extras the UI can offer
    capabilities: frozenset[str] = frozenset()

    def __init__(self, tv: dict):
        self.tv = tv

    @property
    def ip(self) -> str:
        return self.tv.get("ip", "")

    @abstractmethod
    async def play(self, req: PlayRequest) -> None: ...
    @abstractmethod
    async def pause(self) -> None: ...
    @abstractmethod
    async def resume(self) -> None: ...
    @abstractmethod
    async def stop(self) -> None: ...
    @abstractmethod
    async def seek(self, seconds: float) -> None: ...
    @abstractmethod
    async def set_volume(self, level: int) -> None: ...

    @abstractmethod
    async def status(self) -> dict:
        """{state, position, duration, volume, uri}"""

    # optional extras --------------------------------------------------------
    async def wake(self) -> None:
        raise TargetError("Wake is not supported for this TV")

    async def notify(self, message: str) -> None:
        pass

    async def power_off(self) -> None:
        raise TargetError("Turning off is not supported for this TV")

    async def is_on(self) -> bool | None:
        """True/False if the TV can tell whether it is on (screen on); None if unknown."""
        return None

    async def pair(self) -> dict:
        raise TargetError("Pairing is not needed for this TV")

    async def detect_max_height(self) -> int | None:
        return None

    async def close(self) -> None:
        pass
