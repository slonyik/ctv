"""Periodic shared-library cleanup and personal subscriptions to public feeds."""
import asyncio
import json
import logging
import sqlite3

import yt_dlp
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, HttpUrl

from . import library
from .api.deps import current_user, svc
from .auth import ADMIN, MEMBER
from .db import now
from .sources.ytdlp import _SilentLogger

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)


def timer_held(db) -> set[int]:
    """Videos a pending start timer will play: its own list, or its playlist (a smart one as its tags match now)."""
    held = set()
    for t in db.all("SELECT video_ids, playlist_id FROM timers WHERE kind='start'"):
        if t["video_ids"]:
            held.update(int(i) for i in json.loads(t["video_ids"]))
        if t["playlist_id"] is not None:
            held.update(library.matching_ids(db, library.Filter(playlist=t["playlist_id"]), "position", "asc"))
    return held


def cleanup(jobs):
    db = jobs.db
    days = db.settings()["completed_days"]
    if days <= 0:
        return
    held = timer_held(db)
    rows = db.all("""SELECT id FROM videos WHERE status='done' AND external=0 AND private=0
        AND pinned=0 AND julianday(completed_at) <= julianday('now') - ?
        AND NOT EXISTS (SELECT 1 FROM user_videos WHERE video_id=videos.id AND resume_position>0)
        AND id NOT IN (SELECT video_id FROM watch_later)""", [days])
    for row in rows:
        vid = row["id"]
        if vid not in jobs.cutting and vid not in held and not jobs.busy(vid):
            try:
                jobs.delete_video(vid)
                log.info("Removed completed video %s after %s days", vid, days)
            except OSError:
                log.exception("Could not remove completed video %s", vid)


def discover(url):
    opts = dict(quiet=True, logger=_SilentLogger(), extract_flat="in_playlist",
                playlistend=30, socket_timeout=15, retries=1)
    with yt_dlp.YoutubeDL(opts) as ydl:
        data = ydl.extract_info(url, download=False)
        if not data or "entries" not in data:
            raise ValueError("Use a public channel or playlist link")
        entries = []
        for item in data["entries"]:
            link = (item or {}).get("url") or (item or {}).get("webpage_url") or ""
            if link.startswith(("https://", "http://")) and item.get("_type") != "playlist":
                entries.append({"url": link, "title": item.get("title") or link})
        if not entries:
            raise ValueError("No videos found. Try the channel’s Videos page or a playlist URL.")
        return data.get("title") or url, entries


async def refresh(s, row):
    sid = row["id"]
    try:
        title, entries = await asyncio.to_thread(discover, row["url"])
        # The account or subscription may have been removed during extraction.
        live = s.db.one("""SELECT u.username, s.* FROM subscriptions s JOIN users u ON u.id=s.user_id
                           WHERE s.id=?""", [sid])
        if not live:
            return
        failed = None
        for item in reversed(entries):
            try:   # claim it first: a refresh running at the same time (hourly + Follow) skips it
                s.db.run("INSERT INTO subscription_seen VALUES(?,?)", [sid, item["url"]])
            except sqlite3.IntegrityError:
                continue
            if live["auto"] and live["checked"]:
                try:   # one entry that can't be downloaded must not hold back the newer ones
                    s.jobs.submit(item["url"], action="download", submitted_by=live["username"], owner_id=live["user_id"])
                except Exception as e:
                    log.warning("Subscription %s: could not download %s: %s", sid, item["url"], e)
                    failed = f"Could not download {item['title']}: {e}"[:400]
        s.db.update("subscriptions", sid, dict(title=title, entries=json.dumps(entries), checked=now(), error=failed))
    except Exception as e:
        s.db.update("subscriptions", sid, {"error": str(e)[:400]})


async def run(s):
    while True:
        try:
            cleanup(s.jobs)
            for row in s.db.all("SELECT * FROM subscriptions"):
                await refresh(s, row)
        except Exception:
            log.exception("Library maintenance failed")
        await asyncio.sleep(3600)


@router.get("/subscriptions", dependencies=[MEMBER])
async def subscriptions(request: Request):
    rows = svc(request).db.all("SELECT * FROM subscriptions WHERE user_id=? ORDER BY id DESC",
                               [current_user(request)["id"]])
    return [{**r, "entries": json.loads(r["entries"])} for r in rows]


class Feed(BaseModel):
    url: HttpUrl
    auto: bool = False


@router.post("/subscriptions", dependencies=[MEMBER])
async def follow(request: Request, feed: Feed):
    s = svc(request)
    try:
        sid = s.db.insert("subscriptions", dict(user_id=current_user(request)["id"], url=str(feed.url), auto=feed.auto))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Already following this link") from None
    await refresh(s, s.db.one("SELECT * FROM subscriptions WHERE id=?", [sid]))
    return {"id": sid}


@router.delete("/subscriptions/{sid}", dependencies=[MEMBER])
async def unfollow(request: Request, sid: int):
    svc(request).db.run("DELETE FROM subscriptions WHERE id=? AND user_id=?", [sid, current_user(request)["id"]])
    return {"ok": True}


@router.get("/diagnostics", dependencies=[ADMIN])
async def diagnostics(request: Request):
    s = svc(request)
    return {"components": await asyncio.to_thread(s.updater.components),
            "failures": s.db.all("SELECT id,title,error FROM videos WHERE status='failed' ORDER BY id DESC LIMIT 10")}
