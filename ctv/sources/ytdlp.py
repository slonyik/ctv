"""yt-dlp source: YouTube first, but works for the ~1800 sites yt-dlp supports."""
from __future__ import annotations

import json
import os
import re
import sys

import yt_dlp

from ..sitelogins import SiteLogin
from .base import Input, Quality, Resolved, SourceError

TS_VIDEO = "[vcodec~='^(avc|h264)']"
TS_AUDIO = "[acodec~='^(mp4a|aac)']"


def build_format(q: Quality) -> str:
    """yt-dlp format selector honouring min/max height.

    Up to 1080p we prefer H.264 + AAC (fits MPEG-TS, plays on every TV). Above 1080p
    YouTube only has VP9/AV1, so when the cap allows it we take the best resolution
    first and the pipeline switches to Matroska.
    """
    if q.audio_only:
        return f"ba{TS_AUDIO}/ba/b"
    h = f"[height<={q.max_height}][height>={q.min_height}]"
    compat = [f"bv*{h}{TS_VIDEO}+ba{TS_AUDIO}", f"bv*{h}{TS_VIDEO}+ba", f"b{h}{TS_VIDEO}"]
    generic = [f"bv*{h}+ba", f"b{h}"]
    order = generic + compat if q.max_height > 1080 else compat + generic
    return "/".join(order)


def _stream_cmd(info_path: str, format_id: str, cookies: str | None = None) -> list[str]:
    return [sys.executable, "-m", "yt_dlp", "--quiet", "--no-warnings", "--no-progress",
            *(["--cookies", cookies] if cookies else []),
            "--load-info-json", info_path, "-f", format_id, "-o", "-"]


class YtDlpSource:
    name = "ytdlp"

    def can_handle(self, url: str) -> bool:
        return url.startswith(("http://", "https://"))

    def resolve(self, url: str, quality: Quality, work_dir: str, auth: SiteLogin | None = None) -> Resolved:
        try:
            return self._resolve(url, quality, work_dir, auth)
        except SourceError as e:
            if auth:
                raise SourceError(f"{e} (using sign-in '{auth.name}')") from None
            raise
        except BaseException:
            if auth:
                auth.cleanup()
            raise

    def _resolve(self, url: str, quality: Quality, work_dir: str, auth: SiteLogin | None) -> Resolved:
        cookies = auth.cookie_file(work_dir) if auth else None
        opts = {
            "quiet": True, "no_warnings": True, "noprogress": True,
            "format": build_format(quality),
            "extract_flat": "in_playlist",   # playlists: list entries only, don't resolve each
            "noplaylist": True,              # watch?v=X&list=Y -> just the video
            "logger": _SilentLogger(),
        }
        if cookies:
            opts["cookiefile"] = str(cookies)
        if auth and auth.username:
            opts["username"], opts["password"] = auth.username, auth.password
        if quality.max_height > 1080 and not quality.audio_only:
            # 4K is VP9/AV1 only; VP9 decodes on far more TVs (LG: AV1 only on 2020+ models).
            opts["format_sort"] = ["res", "fps", "vcodec:vp9", "acodec:aac"]
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                info = ydl.sanitize_info(info)
        except yt_dlp.utils.DownloadError as e:
            msg = re.sub(r"^ERROR:\s*", "", str(e))
            if "Requested format is not available" in msg:
                msg = (f"No format between {quality.min_height}p and {quality.max_height}p is available "
                       f"(adjust min/max quality in Settings).")
            raise SourceError(msg) from None

        if info.get("_type") == "playlist":
            entries = [e.get("url") or e.get("webpage_url") for e in info.get("entries") or []]
            return Resolved(source=_source_name(info), source_id=str(info.get("id", "")), url=url,
                            title=info.get("title") or "", playlist=[e for e in entries if e],
                            temp_files=list(auth.temp_files) if auth else [])

        fmts = info.get("requested_formats") or [info]
        os.makedirs(work_dir, exist_ok=True)
        info_path = os.path.join(work_dir, f"{_safe(info.get('extractor_key', 'x'))}-{_safe(str(info['id']))}.info.json")
        with open(info_path, "w") as f:
            json.dump(info, f)

        inputs = []
        for f in fmts:
            if f.get("protocol", "https").startswith(("http", "m3u8")) and f.get("format_id"):
                inputs.append(Input(cmd=_stream_cmd(info_path, f["format_id"], str(cookies) if cookies else None)))
            else:  # exotic protocol: let ffmpeg try the URL directly
                inputs.append(Input(url=f["url"], headers=f.get("http_headers") or {}))

        vf = next((f for f in fmts if f.get("vcodec") not in (None, "none")), fmts[0])
        af = next((f for f in fmts if f.get("acodec") not in (None, "none")), fmts[-1])
        sizes = [f.get("filesize") or f.get("filesize_approx") for f in fmts]
        return Resolved(
            source=_source_name(info),
            source_id=str(info.get("id", "")),
            url=info.get("webpage_url") or url,
            title=info.get("title") or "",
            channel=info.get("channel") or info.get("uploader") or "",
            channel_url=info.get("channel_url") or info.get("uploader_url") or "",
            upload_date=info.get("upload_date") or "",
            description=info.get("description") or "",
            tags=list(info.get("tags") or []),
            categories=[str(c) for c in (info.get("categories") or []) if c],
            duration=info.get("duration"),
            height=vf.get("height"),
            vcodec=vf.get("vcodec") or "",
            acodec=af.get("acodec") or "",
            inputs=inputs,
            est_size=sum(sizes) if all(sizes) else None,
            thumbnail_url=info.get("thumbnail") or "",
            temp_files=list(auth.temp_files) if auth else [],
        )


def _source_name(info: dict) -> str:
    return (info.get("extractor_key") or info.get("extractor") or "web").lower()


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", s)[:80]


class _SilentLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass
