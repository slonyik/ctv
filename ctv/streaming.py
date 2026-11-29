"""HTTP endpoints the TV reads from.

/stream/<id>.<ts|mkv>  the cache file *while it is still being written* (follows the file
                       like `tail -f`, no Content-Length, not seekable). Once complete it is
                       served as a normal seekable file.
/media/<id>.<ext>      the finished library file (Range/seek support, also used by browsers).
"""
from __future__ import annotations

import asyncio
import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from .config import video_file
from .player import MIME
from .targets.dlna import FEATURES_SEEKABLE, FEATURES_STREAM

router = APIRouter()
CHUNK = 256 * 1024


def _dlna_headers(seekable: bool) -> dict:
    return {"transferMode.dlna.org": "Streaming",
            "contentFeatures.dlna.org": FEATURES_SEEKABLE if seekable else FEATURES_STREAM}


def _final_file(request: Request, vid: int) -> FileResponse:
    svc = request.app.state.svc
    v = svc.db.video(vid)
    if not v or v["status"] != "done" or not v["path"]:
        raise HTTPException(404, "Not available")
    path = video_file(svc.cfg, v)
    if not path.exists():
        raise HTTPException(404, "File missing")
    ext = path.suffix.lstrip(".").lower()
    return FileResponse(path, media_type=MIME.get(ext, "video/mp4"), headers=_dlna_headers(True))


@router.api_route("/media/{vid:int}.{ext}", methods=["GET", "HEAD"])
@router.api_route("/media/{vid:int}", methods=["GET", "HEAD"])
async def media_file(request: Request, vid: int, ext: str = ""):
    return _final_file(request, vid)


@router.api_route("/stream/{vid:int}.{ext}", methods=["GET", "HEAD"])
async def stream(request: Request, vid: int, ext: str):
    svc = request.app.state.svc
    job = svc.jobs.jobs.get(vid)
    if not job or not job.cache_path or not job.cache_path.exists():
        return _final_file(request, vid)   # cache gone (finished): serve the library file instead
    mime = MIME.get(job.container, "application/octet-stream")
    if job.finished.is_set():
        return FileResponse(job.cache_path, media_type=mime, headers=_dlna_headers(True))
    if request.method == "HEAD":
        return Response(media_type=mime, headers=_dlna_headers(False))

    path = job.cache_path

    async def follow():
        job.readers += 1
        try:
            try:
                fd = await asyncio.to_thread(os.open, path, os.O_RDONLY)
            except FileNotFoundError:
                return
            try:
                while True:
                    chunk = await asyncio.to_thread(os.read, fd, CHUNK)
                    if chunk:
                        yield chunk
                        continue
                    if job.finished.is_set() or job.failed:
                        # drain anything written between the last read and the finish flag
                        while chunk := await asyncio.to_thread(os.read, fd, CHUNK):
                            yield chunk
                        return
                    await asyncio.sleep(0.25)
            finally:
                os.close(fd)
        finally:
            svc.jobs.release_reader(job)

    return StreamingResponse(follow(), media_type=mime,
                             headers={**_dlna_headers(False), "Accept-Ranges": "none", "Cache-Control": "no-store"})
