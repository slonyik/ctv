"""TV target registry. To add a TV kind: implement targets.base.Target and register it in KINDS."""
from __future__ import annotations

from .base import PAUSED, PLAYING, STOPPED, TRANSITIONING, UNKNOWN, PlayRequest, Target, TargetError
from .dlna import DlnaTarget
from .lg_webos import LgWebOsTarget

KINDS: dict[str, type[Target]] = {
    "dlna": DlnaTarget,
    "lg_webos": LgWebOsTarget,
}

__all__ = ["KINDS", "PlayRequest", "Target", "TargetError", "PLAYING", "PAUSED", "STOPPED", "TRANSITIONING", "UNKNOWN"]
