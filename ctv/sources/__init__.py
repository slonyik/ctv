"""Source registry. Add new sources to SOURCES (first match wins; yt-dlp is the catch-all)."""
from .base import Input, Quality, Resolved, Source, SourceError
from .direct import DirectSource
from .ytdlp import YtDlpSource

SOURCES: list[Source] = [DirectSource(), YtDlpSource()]


def source_for(url: str) -> Source:
    for s in SOURCES:
        if s.can_handle(url):
            return s
    raise SourceError("Unsupported link (must start with http:// or https://)")


__all__ = ["Input", "Quality", "Resolved", "Source", "SourceError", "SOURCES", "source_for"]
