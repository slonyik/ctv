"""Direct media links (.mp4/.mkv/.m3u8/...) handed straight to ffmpeg."""
from __future__ import annotations

import hashlib
import json
import subprocess
from urllib.parse import urlparse

from ..sitelogins import SiteLogin
from .base import Input, Quality, Resolved, SourceError

MEDIA_EXT = (".mp4", ".m4v", ".mkv", ".webm", ".mov", ".ts", ".m3u8", ".avi")


class DirectSource:
    name = "direct"

    def can_handle(self, url: str) -> bool:
        return urlparse(url).path.lower().endswith(MEDIA_EXT)

    def resolve(self, url: str, quality: Quality, work_dir: str, auth: SiteLogin | None = None) -> Resolved:
        headers = auth.http_headers(url) if auth else {}
        hdr_args = ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())] if headers else []
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", *hdr_args, url],
                capture_output=True, text=True, timeout=30, check=True).stdout
            probe = json.loads(out)
        except subprocess.CalledProcessError as e:   # not str(e): the command line carries the sign-in headers
            detail = (e.stderr or "").strip().splitlines()[-1:] or [f"ffprobe exit {e.returncode}"]
            raise SourceError(f"Cannot open media URL: {detail[0]}" + (f" (using sign-in '{auth.name}')" if auth else "")) from None
        except (subprocess.SubprocessError, ValueError) as e:
            raise SourceError(f"Cannot open media URL: {type(e).__name__}" + (f" (using sign-in '{auth.name}')" if auth else "")) from None
        v = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
        a = next((s for s in probe.get("streams", []) if s.get("codec_type") == "audio"), {})
        name = urlparse(url).path.rsplit("/", 1)[-1]
        return Resolved(
            source="direct", source_id=hashlib.sha1(url.encode()).hexdigest()[:16], url=url,
            title=name, duration=float(probe.get("format", {}).get("duration") or 0) or None,
            height=v.get("height"), vcodec=_map_codec(v.get("codec_name", "")), acodec=_map_codec(a.get("codec_name", "")),
            inputs=[Input(url=url, headers=headers)],
        )


def _map_codec(name: str) -> str:
    return {"h264": "avc1", "hevc": "hev1", "aac": "mp4a"}.get(name, name)
