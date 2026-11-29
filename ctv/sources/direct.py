"""Direct media links (.mp4/.mkv/.m3u8/...) handed straight to ffmpeg."""
from __future__ import annotations

import hashlib
import json
import subprocess
from urllib.parse import urlparse

from .base import Input, Quality, Resolved, SourceError

MEDIA_EXT = (".mp4", ".m4v", ".mkv", ".webm", ".mov", ".ts", ".m3u8", ".avi")


class DirectSource:
    name = "direct"

    def can_handle(self, url: str) -> bool:
        return urlparse(url).path.lower().endswith(MEDIA_EXT)

    def resolve(self, url: str, quality: Quality, work_dir: str) -> Resolved:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", url],
                capture_output=True, text=True, timeout=30, check=True).stdout
            probe = json.loads(out)
        except (subprocess.SubprocessError, ValueError) as e:
            raise SourceError(f"Cannot open media URL: {e}") from None
        v = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
        a = next((s for s in probe.get("streams", []) if s.get("codec_type") == "audio"), {})
        name = urlparse(url).path.rsplit("/", 1)[-1]
        return Resolved(
            source="direct", source_id=hashlib.sha1(url.encode()).hexdigest()[:16], url=url,
            title=name, duration=float(probe.get("format", {}).get("duration") or 0) or None,
            height=v.get("height"), vcodec=_map_codec(v.get("codec_name", "")), acodec=_map_codec(a.get("codec_name", "")),
            inputs=[Input(url=url)],
        )


def _map_codec(name: str) -> str:
    return {"h264": "avc1", "hevc": "hev1", "aac": "mp4a"}.get(name, name)
