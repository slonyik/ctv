"""Video source abstraction.

A Source turns a user-supplied link into metadata plus one or more *inputs* that the
pipeline feeds into ffmpeg. An input is either a command that writes the stream to
stdout (fast, e.g. yt-dlp's chunked downloader) or a plain URL ffmpeg can open itself.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..sitelogins import SiteLogin


class SourceError(Exception):
    """User-facing resolve failure (bad link, no format within quality limits, ...)."""


@dataclass
class Quality:
    min_height: int = 360
    max_height: int = 1080
    audio_only: bool = False      # only the sound (the pipeline adds a black picture)


@dataclass
class Input:
    cmd: list[str] | None = None          # command writing the stream to stdout
    url: str | None = None                # or a URL ffmpeg opens directly
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Resolved:
    source: str
    source_id: str
    url: str
    title: str = ""
    channel: str = ""
    channel_url: str = ""
    upload_date: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)          # the source's keywords
    categories: list[str] = field(default_factory=list)    # e.g. YouTube's "Howto & Style": become tags
    duration: float | None = None
    height: int | None = None
    vcodec: str = ""
    acodec: str = ""
    inputs: list[Input] = field(default_factory=list)
    est_size: int | None = None          # bytes, if known
    thumbnail_url: str = ""
    temp_files: list[Path] = field(default_factory=list)   # e.g. a cookies file: deleted after the download
    playlist: list[str] | None = None    # set instead of inputs when the link is a playlist

    @property
    def container(self) -> str:
        """Container for the growing file: MPEG-TS for H.264/HEVC + AAC (best TV support), else Matroska."""
        v, a = self.vcodec.lower(), self.acodec.lower()
        ts_video = v.startswith(("avc", "h264", "hev", "hvc", "h265"))
        ts_audio = a in ("", "none") or a.startswith(("mp4a", "aac", "ac-3", "ac3", "mp3"))
        return "ts" if ts_video and ts_audio else "mkv"


class Source(Protocol):
    name: str

    def can_handle(self, url: str) -> bool: ...

    def resolve(self, url: str, quality: Quality, work_dir: str, auth: SiteLogin | None = None) -> Resolved:
        """Blocking; runs in a worker thread. `auth`: the user's sign-in for this site (cookies, username and
        password, see ctv/sitelogins.py); use what the source supports and list temporary files (a cookies file)
        in Resolved.temp_files."""
        ...
