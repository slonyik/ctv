"""Timers: start or stop playback on a TV later, once or repeating on chosen weekdays.

A timer fires at a time (fire_at), or, for stop timers, when the current video or the queue ends
(after = video | queue). A repeating timer (repeat_days + time_of_day in the browser's time zone) moves on to its
next day after firing instead of being removed. Start timers play a list of videos (replacing the TV queue) or, with no list, what is
queued on the TV then. Stop timers stop playback, and with power_off also turn the TV off.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import access, library
from .auth import get_user
from .db import DB, now
from .events import EventBus
from .targets import TargetError

log = logging.getLogger(__name__)

OVERDUE_DROP_SECONDS = 600   # CTV was off longer than this past a timer's time: it is dropped, not fired late
MAX_AHEAD_SECONDS = 30 * 86400


def zone(tz: str | None):
    """The browser's time zone, or this server's local zone."""
    try:
        return ZoneInfo(tz) if tz else None
    except (ZoneInfoNotFoundError, ValueError):
        return None


def parse_time_of_day(text: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in text.split(":"))
    except ValueError:
        raise ValueError("Write the time as HH:MM") from None
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError("Write the time as HH:MM")
    return h, m


def next_occurrence(time_of_day: str, days: str | None, tz: str | None, after: float) -> float:
    """The first time_of_day after `after` on one of `days` (0=Mon..6=Sun; None = any day)."""
    h, m = parse_time_of_day(time_of_day)
    z = zone(tz)
    base = datetime.fromtimestamp(after, z).astimezone(z)
    for d in range(8):
        day = (base + timedelta(days=d)).date()
        if days and str(day.weekday()) not in days:
            continue
        cand = datetime.combine(day, dtime(h, m), z)
        ts = cand.timestamp() if z else cand.astimezone().timestamp()
        if ts > after:
            return ts
    raise ValueError("Choose at least one day")


class TimerManager:
    def __init__(self, db: DB, bus: EventBus, player):
        self.db, self.bus, self.player = db, bus, player
        self._changed = asyncio.Event()
        self._firing: set[asyncio.Task] = set()
        player.after_end = self._after_end
        player.stopped_by_hand = self._stopped_by_hand

    # -- list / create / delete ----------------------------------------------------------------
    def list(self, tv_id: int | None = None) -> list[dict]:
        where, args = ("WHERE t.tv_id=?", [tv_id]) if tv_id is not None else ("", [])
        rows = self.db.all(
            "SELECT t.*, u.username AS user, p.name AS playlist FROM timers t LEFT JOIN users u ON u.id = t.user_id "
            "LEFT JOIN playlists p ON p.id = t.playlist_id "
            f"{where} ORDER BY t.fire_at IS NULL, t.fire_at, t.id", args)
        for r in rows:
            r["video_ids"] = json.loads(r["video_ids"]) if r["video_ids"] else None
            r["power_off"] = bool(r["power_off"])
            r["screen_off"] = bool(r["screen_off"])
            r["repeat_days"] = r["repeat_days"] or None
            if r["playlist_id"]:
                r["label"] = f"Playlist: {r['playlist']}"   # follows a rename
        return rows

    def create(self, tv_id: int, kind: str, *, fire_at: float | None = None, after: str | None = None,
               video_ids: list[int] | None = None, playlist_id: int | None = None, label: str = "", power_off: bool = False,
               screen_off: bool = False, user_id: int | None = None, repeat_days: str | None = None, time_of_day: str | None = None,
               tz: str | None = None) -> dict:
        if kind not in ("start", "stop"):
            raise ValueError("A timer starts or stops playback")
        if (fire_at is None) == (after is None):
            raise ValueError("Give a time, or (for stopping) when the video or the queue ends")
        if after is not None:
            if kind != "stop" or after not in ("video", "queue"):
                raise ValueError("Only stop timers can wait for the end of the video or the queue")
            s = self.player.sessions.get(tv_id)
            if not s or s.current is None:
                raise ValueError("Nothing is playing on this TV")
        else:
            if fire_at <= time.time():
                raise ValueError("That time has already passed")
            if fire_at > time.time() + MAX_AHEAD_SECONDS:
                raise ValueError("Timers can be set up to 30 days ahead")
        if repeat_days and not time_of_day:
            raise ValueError("A repeating timer needs a time of day")
        if kind == "stop":
            video_ids = playlist_id = None
        if playlist_id is not None:
            video_ids = None   # the playlist as it is when the timer fires
        tid = self.db.insert("timers", {
            "tv_id": tv_id, "kind": kind, "fire_at": fire_at, "after": after,
            "video_ids": json.dumps(video_ids) if video_ids else None, "playlist_id": playlist_id, "label": label[:200],
            "power_off": 1 if power_off else 0, "screen_off": 1 if screen_off and kind == "start" else 0, "user_id": user_id, "created_at": now(),
            "repeat_days": repeat_days or None, "time_of_day": time_of_day if repeat_days else None, "tz": tz if repeat_days else None})
        log.info("timer %s set on TV %s: %s%s%s%s", tid, tv_id, kind, f" {label}" if label else "",
                 f" at {time.strftime('%Y-%m-%d %H:%M', time.localtime(fire_at))}" if fire_at else f" when the {after} ends",
                 f", repeating on days {repeat_days}" if repeat_days else "")
        self._changed_now(tv_id)
        return next(t for t in self.list(tv_id) if t["id"] == tid)

    def delete(self, tid: int) -> bool:
        row = self.db.one("SELECT tv_id FROM timers WHERE id=?", [tid])
        if not row:
            return False
        self.db.run("DELETE FROM timers WHERE id=?", [tid])
        self._changed_now(row["tv_id"])
        return True

    def _changed_now(self, tv_id: int) -> None:
        self._changed.set()
        self.bus.publish("timers", {"tv_id": tv_id})

    # -- the clock -------------------------------------------------------------------------------
    def drop_overdue(self) -> None:
        """At startup: timers whose time passed long ago (CTV was off) are dropped, not fired late.
        A repeating one skips to its next day."""
        for r in self.db.all("SELECT * FROM timers WHERE fire_at < ?", [time.time() - OVERDUE_DROP_SECONDS]):
            if r["repeat_days"]:
                self.db.run("UPDATE timers SET fire_at=? WHERE id=?", [self._next(r, time.time()), r["id"]])
                log.info("timer %s (%s %s) was due while CTV was off: skipped to its next day", r["id"], r["kind"], r["label"])
            else:
                log.info("timer %s (%s %s) was due while CTV was off: dropped", r["id"], r["kind"], r["label"])
                self.db.run("DELETE FROM timers WHERE id=?", [r["id"]])
            self._changed_now(r["tv_id"])
        # "when it ends" timers belonged to playback that is gone after a restart
        for r in self.db.all("SELECT id, tv_id FROM timers WHERE after IS NOT NULL"):
            self.db.run("DELETE FROM timers WHERE id=?", [r["id"]])
            self._changed_now(r["tv_id"])

    async def run_forever(self) -> None:
        self.drop_overdue()
        while True:
            self._changed.clear()
            nxt = (self.db.one("SELECT MIN(fire_at) AS m FROM timers") or {}).get("m")
            delay = None if nxt is None else max(0.0, nxt - time.time())
            try:
                await asyncio.wait_for(self._changed.wait(), delay)
            except TimeoutError:
                pass
            await self.fire_due()

    async def fire_due(self) -> list[asyncio.Task]:
        """Start every due timer; returns their tasks."""
        started = []
        for r in self.db.all("SELECT * FROM timers WHERE fire_at <= ? ORDER BY fire_at, id", [time.time()]):
            if r["repeat_days"]:   # on to its next day (from now: a late firing doesn't fire twice)
                done = self.db.run("UPDATE timers SET fire_at=? WHERE id=?", [self._next(r, max(time.time(), r["fire_at"])), r["id"]])
            else:
                done = self.db.run("DELETE FROM timers WHERE id=?", [r["id"]])
            if not done:
                continue   # cancelled meanwhile
            self.bus.publish("timers", {"tv_id": r["tv_id"]})
            # each on its own: one waiting for its video's download (or a slow TV) must not hold up the others
            task = asyncio.create_task(self._fire_logged(r))
            self._firing.add(task)
            task.add_done_callback(self._firing.discard)
            started.append(task)
        return started

    async def _fire_logged(self, r: dict) -> None:
        try:
            await self._fire(r)
        except Exception as e:   # noqa: BLE001 - a broken timer must not stop the others
            log.warning("timer %s failed: %s", r["id"], e)
            self.bus.publish("toast", {"level": "error", "message": f"Timer: {e}"}, only_for=self._audience(r))

    @staticmethod
    def _next(r: dict, after: float) -> float:
        return next_occurrence(r["time_of_day"], r["repeat_days"], r["tz"], after)

    async def _fire(self, r: dict) -> None:
        tv_id = r["tv_id"]
        tv = self.player.tv(tv_id)
        log.info("timer %s fires on %s: %s %s", r["id"], tv["name"], r["kind"], r["label"])
        if r["kind"] == "stop":
            await self.player.control(tv_id, "power_off" if r["power_off"] else "stop")
            self.bus.publish("toast", {"level": "info", "message":
                                       f"Timer: {'turned ' + tv['name'] + ' off' if r['power_off'] else 'stopped ' + tv['name']}"})
            return
        ids = json.loads(r["video_ids"]) if r["video_ids"] else None
        if r.get("playlist_id"):
            ids = self.playlist_videos(r["playlist_id"], r["user_id"])
            if not ids:
                raise TargetError(f"{r['label'] or 'the playlist'} has nothing to play")
        if ids:
            ok = {x["id"] for x in self.db.all(
                f"SELECT id FROM videos WHERE id IN ({','.join('?' * len(ids))}) AND status NOT IN ('failed','cancelled')", ids)}
            ids = [i for i in ids if i in ok]
            if not ids:
                raise TargetError(f"{r['label'] or 'the videos'}: nothing left to play (deleted or failed)")
            await self.player.enqueue(tv_id, ids, play_now=True, replace=True, user_id=r["user_id"],
                                      screen_off=bool(r.get("screen_off")) or None)
        else:
            if not self.player.session(tv_id).queue:
                raise TargetError(f"the queue of {tv['name']} is empty, nothing to start")
            if r.get("screen_off") and "screen" in self.player.target(tv_id).capabilities:
                self.player.session(tv_id).screen_off = True
            await self.player.play_next(tv_id)
        s = self.player.session(tv_id)
        if s.current is None and s.waiting is None:
            raise TargetError(f"could not start {r['label'] or 'playback'} on {tv['name']}")
        self.bus.publish("toast", {"level": "info", "message": f"Timer: playing {r['label'] or 'the queue'} on {tv['name']}"},
                         only_for=self._audience(r))

    def _audience(self, r: dict) -> int | None:
        """A start timer's label can be a private video's title: then only its owner (and admins) see messages."""
        ids = json.loads(r["video_ids"]) if r.get("video_ids") else []
        if not ids or self.player.audience(ids) is None:
            return None
        return r["user_id"] if r["user_id"] is not None else -1

    def playlist_videos(self, pid: int, user_id: int | None) -> list[int]:
        """The playlist's videos in its order, as the timer's owner may see them now."""
        user = get_user(self.db, user_id) if user_id is not None else None
        if library.smart_rule(self.db, pid) is not None:   # what has its tags right now, in its order
            return library.matching_ids(self.db, library.Filter(playlist=pid), "position", "asc", user)
        cond, args = access.visible_sql(user)
        return [r["video_id"] for r in self.db.all(
            "SELECT i.video_id FROM playlist_items i JOIN videos v ON v.id = i.video_id WHERE i.playlist_id=? "
            f"{'AND ' + cond if cond else ''} ORDER BY i.position", [pid, *args])]

    def playlist_deleted(self, tv_ids: list[int]) -> None:
        for tv_id in set(tv_ids):
            self._changed_now(tv_id)

    # -- "when it ends" (called by the player) -----------------------------------------------------
    def _after_end(self, tv_id: int, continues: bool) -> bool:
        """The current video ended; continues = the queue would play the next one.
        Returns True when a timer says to stop here (the queue is then not advanced)."""
        rows = self.db.all("SELECT * FROM timers WHERE tv_id=? AND after IS NOT NULL", [tv_id])
        due = [r for r in rows if r["after"] == "video" or not continues]
        if not due:
            return False
        self.db.run(f"DELETE FROM timers WHERE id IN ({','.join('?' * len(due))})", [r["id"] for r in due])
        self._changed_now(tv_id)
        power_off = any(r["power_off"] for r in due)
        name = self.player.tv(tv_id)["name"]
        log.info("TV %s: stop timer (when the %s ends)%s", tv_id, due[0]["after"], ", turning it off" if power_off else "")
        if power_off:
            asyncio.create_task(self._power_off(tv_id))
        self.bus.publish("toast", {"level": "info", "message": f"Timer: {'turning ' + name + ' off' if power_off else 'stopped ' + name}"})
        return continues

    async def _power_off(self, tv_id: int) -> None:
        try:
            await self.player.control(tv_id, "power_off")
        except TargetError as e:
            log.warning("timer: turning TV %s off failed: %s", tv_id, e)
            self.bus.publish("toast", {"level": "error", "message": f"Timer: couldn't turn the TV off: {e}"})

    def _stopped_by_hand(self, tv_id: int) -> None:
        """Stop / power off pressed: a pending "when it ends" timer belonged to that playback."""
        if self.db.run("DELETE FROM timers WHERE tv_id=? AND after IS NOT NULL", [tv_id]):
            self._changed_now(tv_id)
