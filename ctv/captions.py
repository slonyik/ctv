"""One optional, owner-selected subtitle track for a finished download."""
import asyncio
import re
import sys
import tempfile
from pathlib import Path

import yt_dlp
from fastapi import APIRouter, HTTPException, Query, Request

from . import media
from .api.core import changeable_video
from .api.deps import svc
from .auth import MEMBER
from .sources.ytdlp import _SilentLogger

router = APIRouter(prefix="/api/videos", dependencies=[MEMBER])


LANGUAGE = r"^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*$"


def languages(url):
    opts = dict(quiet=True, logger=_SilentLogger(), noplaylist=True, socket_timeout=15, retries=1)
    with yt_dlp.YoutubeDL(opts) as ydl:
        data = ydl.extract_info(url, download=False)
    tracks = {}
    for key in ("subtitles", "automatic_captions"):
        for code, formats in (data.get(key) or {}).items():
            if formats and code.lower() != "all" and len(code) <= 24 and re.fullmatch(LANGUAGE, code):
                tracks.setdefault(code, {"code": code, "name": formats[0].get("name") or code,
                                         "automatic": key == "automatic_captions"})
    return list(tracks.values())


def downloadable(request, vid):
    video = changeable_video(request, vid)
    if video["status"] != "done" or video["external"] or not video["url"].startswith(("http://", "https://")):
        raise HTTPException(409, "Requires a finished download")
    return video


@router.get("/{vid}/captions")
async def available(request: Request, vid: int):
    video = downloadable(request, vid)
    try:
        return await asyncio.to_thread(languages, video["url"])
    except yt_dlp.utils.DownloadError:
        raise HTTPException(422, "Could not check the source for subtitles") from None


async def retrieve(url, language):
    with tempfile.TemporaryDirectory() as folder:
        prefix = Path(folder) / "track"
        rc, _, _ = await media.run(
            sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--skip-download",
            "--write-subs", "--write-auto-subs", "--sub-langs", language, "--sub-format", "vtt/best",
            "--convert-subs", "vtt", "-o", str(prefix) + ".%(ext)s", "--", url, timeout=90)
        path = prefix.with_suffix(f".{language}.vtt")
        if rc or not path.is_file() or path.stat().st_size > 2_000_000:
            raise HTTPException(422, "Could not retrieve this language. Try another language code.")
        rc, srt, _ = await media.run("ffmpeg", "-v", "error", "-f", "webvtt", "-i", str(path),
                                     "-f", "srt", "-", timeout=15)
        if rc or not srt.strip():
            raise HTTPException(422, "No readable captions in this track")
        return path.read_text(encoding="utf-8-sig"), srt


@router.put("/{vid}/captions")
async def fetch(request: Request, vid: int, language: str = Query(pattern=LANGUAGE, max_length=24)):
    s = svc(request)
    video = downloadable(request, vid)
    if language.lower() == "all":
        raise HTTPException(422, "Choose a single language")
    vtt, srt = await retrieve(video["url"], language)
    latest = changeable_video(request, vid)
    if latest["duration"] != video["duration"] or vid in s.jobs.cutting:
        raise HTTPException(409, "Video changed during retrieval")
    s.db.run("INSERT OR REPLACE INTO captions VALUES(?,?,?,?)", [vid, language, vtt, srt])
    s.bus.publish("video_updated", {"video_id": vid})
    return {"language": language}


@router.delete("/{vid}/captions")
async def remove(request: Request, vid: int):
    changeable_video(request, vid)
    svc(request).db.run("DELETE FROM captions WHERE video_id=?", [vid])
    svc(request).bus.publish("video_updated", {"video_id": vid})
    return {"ok": True}
