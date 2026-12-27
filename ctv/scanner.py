"""Index videos that already exist in folders on the server ("index in place").

Files are never modified, moved or deleted: CTV only stores metadata, a screenshot and a
preview. Rescans pick up new/changed files and unlist files that disappeared. A folder that
is temporarily unavailable (unmounted disk, NAS offline) is skipped, never purged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from . import media, tagging
from .config import Config
from .db import DB, now
from .events import EventBus
from .pipeline import JobManager, safe_folder

log = logging.getLogger(__name__)

VIDEO_EXT = {".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m2ts", ".mpg", ".mpeg", ".wmv", ".flv", ".3gp"}
SETTLE_SECONDS = 30     # ignore files modified this recently (probably still being copied)
PARALLEL = 2            # ffmpeg jobs for thumbnails/previews


def normalize_root(p: str) -> str:
    return os.path.abspath(os.path.expanduser(p.strip())).rstrip("/") or "/"


def root_of(path: str, roots: list[str]) -> str | None:
    for r in sorted(roots, key=len, reverse=True):
        if path == r or path.startswith(r.rstrip("/") + "/"):
            return r
    return None


def folder_label(path: str, root: str) -> str:
    """Library folder shown in the UI: <root name>/<sub folders>."""
    rel_dir = os.path.relpath(os.path.dirname(path), root)
    parts = [os.path.basename(root) or "files"] + ([] if rel_dir == "." else rel_dir.split(os.sep))
    return safe_folder("/".join(parts))


def title_from_filename(path: str) -> str:
    stem = Path(path).stem
    if " " not in stem:  # Some_File.Name.2019 -> "Some File Name 2019"
        stem = re.sub(r"[._]+", " ", stem)
    return re.sub(r"\s+", " ", stem).strip() or Path(path).name


def walk(roots: list[str], exclude: str) -> tuple[dict[str, tuple[int, float, str]], dict[str, str], dict[str, list[str]]]:
    """Blocking. Returns ({path: (size, mtime, root)}, {root: error}, {root: [skipped names]}).

    Names that are not valid UTF-8 (e.g. Latin-1 names from a Windows share) are skipped: they
    cannot be stored or served, so they are reported for the user to rename.
    """
    found: dict[str, tuple[int, float, str]] = {}
    errors: dict[str, str] = {}
    bad: dict[str, list[str]] = {}
    cutoff = time.time() - SETTLE_SECONDS
    for root in roots:
        if not os.path.isdir(root):
            errors[root] = "folder not found (not mounted?)"
            continue
        if not os.access(root, os.R_OK | os.X_OK):
            errors[root] = "no permission to read folder"
            continue
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and not os.path.join(dirpath, d).startswith(exclude)]
            for name in filenames:
                if name.startswith(".") or os.path.splitext(name)[1].lower() not in VIDEO_EXT:
                    continue
                full = os.path.join(dirpath, name)
                try:
                    full.encode("utf-8")
                except UnicodeEncodeError:
                    shown = os.fsencode(os.path.relpath(full, root)).decode("utf-8", "replace")
                    log.warning("Scan: skipping %s (file name is not UTF-8; rename it)", shown)
                    bad.setdefault(root, []).append(shown)
                    continue
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                if st.st_size > 0 and st.st_mtime < cutoff:
                    found[full] = (st.st_size, st.st_mtime, root)
    return found, errors, bad


class Scanner:
    def __init__(self, cfg: Config, db: DB, bus: EventBus, jobs: JobManager):
        self.cfg, self.db, self.bus, self.jobs = cfg, db, bus, jobs
        self._lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(PARALLEL)
        self.state: dict = {"running": False, "last_scan": None, "roots": [], "added": 0, "updated": 0,
                            "removed": 0, "pending": 0, "processed": 0}

    def status(self) -> dict:
        return dict(self.state)

    def _roots(self) -> list[str]:
        return [normalize_root(p) for p in self.db.settings()["scan_folders"]]

    def start(self) -> bool:
        """Kick off a scan in the background; False if one is already running."""
        if self._lock.locked():
            return False
        asyncio.create_task(self.scan())
        return True

    async def run_forever(self) -> None:
        """Scan at startup, then every `scan_interval_minutes` (0 = only on demand)."""
        await asyncio.sleep(5)
        last: float | None = None
        while True:
            minutes = int(self.db.settings()["scan_interval_minutes"] or 0)
            if last is None or (minutes and time.monotonic() - last >= minutes * 60):
                last = time.monotonic()
                if self._roots():
                    try:
                        await self.scan()
                    except Exception:
                        log.exception("folder scan failed")
            await asyncio.sleep(30)

    async def scan(self) -> dict:
        if self._lock.locked():
            return self.status()
        async with self._lock:
            try:
                roots = self._roots()
                self.state.update(running=True, added=0, updated=0, removed=0, pending=0, processed=0)
                self._emit()
                found, errors, bad = await asyncio.to_thread(walk, roots, str(self.cfg.data_dir.resolve()))
                known = {r["path"]: r for r in self.db.all(
                    "SELECT id, path, filesize, file_mtime, status FROM videos WHERE external=1")}
                todo: list[tuple[int, str]] = []
                # A folder that is there but holds no video while the library has some from it: most likely a mount
                # point whose disk or share is gone (an empty directory is left behind). Keep its entries.
                for root in roots:
                    if root not in errors and not any(v[2] == root for v in found.values()):
                        held = sum(1 for p in known if root_of(p, roots) == root)
                        if held:
                            errors[root] = (f"folder is empty (not mounted?): its {held} video"
                                            f"{'' if held == 1 else 's'} stay in the library")
                            log.warning("Scan: %s is empty but %s videos came from it: keeping them (not mounted?)",
                                        root, held)

                for path, row in known.items():
                    root = root_of(path, roots)
                    if root is None:                       # folder removed from settings
                        self.jobs.delete_video(row["id"]); self.state["removed"] += 1
                    elif root in errors:                   # folder unavailable: keep entries
                        continue
                    elif path not in found:
                        if not os.path.exists(path):      # file deleted/moved on disk
                            self.jobs.delete_video(row["id"]); self.state["removed"] += 1
                    else:
                        size, mtime, _ = found[path]
                        if row["filesize"] != size or (row["file_mtime"] or 0) != mtime:
                            todo.append((row["id"], path)); self.state["updated"] += 1
                        elif row["status"] in ("queued", "finalizing"):  # interrupted earlier
                            todo.append((row["id"], path))

                for path, (size, mtime, root) in found.items():
                    if path in known:
                        continue
                    vid = self.db.insert("videos", {
                        "source": "local", "source_id": path, "url": Path(path).as_uri(), "path": path,
                        "external": 1, "title": title_from_filename(path), "folder": folder_label(path, root),
                        "filesize": size, "file_mtime": mtime, "status": "queued", "submitted_by": "folder scan",
                        "created_at": datetime.fromtimestamp(mtime, timezone.utc).isoformat(timespec="seconds"),
                    })
                    todo.append((vid, path)); self.state["added"] += 1

                self.state["roots"] = [{"path": r, "ok": r not in errors, "error": errors.get(r, ""),
                                        "files": sum(1 for v in found.values() if v[2] == r),
                                        "skipped": bad.get(r, [])} for r in roots]
                self.state["pending"] = len(todo)
                self._emit()
                if self.state["added"] or self.state["removed"]:
                    self.bus.publish("video_updated", {"video_id": None})
                await asyncio.gather(*(self._process(vid, path) for vid, path in todo))
            finally:
                self.state.update(running=False, last_scan=now())
                self._emit()
            log.info("folder scan: %s", {k: self.state[k] for k in ("added", "updated", "removed", "pending")})
            return self.status()

    async def reprocess(self, vid: int) -> None:
        row = self.db.video(vid)
        if row and row.get("external"):
            await self._process(vid, row["path"])

    async def _process(self, vid: int, path: str) -> None:
        async with self._sem:
            if not self.db.one("SELECT 1 FROM videos WHERE id=?", [vid]):
                return
            self.db.update("videos", vid, {"status": "finalizing", "error": ""})
            src = Path(path)
            try:
                info = await media.probe(src, with_tags=True)
                tags = info.pop("_tags", {})
                if not info or not info.get("width"):
                    raise ValueError("no video stream found (not a playable video file)")
                st = src.stat()
                settings = self.db.settings()
                pfmt = settings["preview_format"] if settings["preview_format"] in ("gif", "webp") else "webp"
                thumb = self.cfg.thumbs_dir / f"{vid}.jpg"
                prev = self.cfg.previews_dir / f"{vid}.{pfmt}"
                ok_t = await media.screenshot(src, thumb, info.get("duration"))
                ok_p = await media.preview(src, prev, info.get("duration"), int(settings["preview_seconds"]), pfmt)
                fields = {**{k: v for k, v in info.items() if v not in (None, "")},
                          "file_mtime": st.st_mtime, "thumb": thumb.name if ok_t else "",
                          "preview": prev.name if ok_p else "", "status": "done", "error": ""}
                if tags.get("title"):
                    fields["title"] = tags["title"][:300]
                if tags.get("artist") or tags.get("album_artist"):
                    fields["channel"] = (tags.get("artist") or tags.get("album_artist"))[:200]
                if tags.get("comment") or tags.get("description"):
                    fields["description"] = (tags.get("description") or tags.get("comment"))[:5000]
                if tags.get("date", "")[:4].isdigit():
                    fields["upload_date"] = re.sub(r"\D", "", tags["date"])[:8].ljust(8, "0")[:8]
                if tags.get("genre"):
                    fields["tags"] = json.dumps([t.strip() for t in re.split(r"[;,/]", tags["genre"]) if t.strip()])
                self.db.update("videos", vid, fields)
                tagging.retag(self.db, vid)
            except Exception as e:
                log.warning("Scan: cannot read %s: %s", path, e)
                self.db.update("videos", vid, {"status": "failed", "error": f"Cannot read file: {e}"})
            self.state["processed"] += 1
            self._emit()
            self.bus.publish("video_updated", {"video_id": vid})

    def _emit(self) -> None:
        self.bus.publish("scan", self.status())
