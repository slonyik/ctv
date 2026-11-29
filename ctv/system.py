"""Runtime info and the "full restart" of the CTV process.

A restart is the same in every deployment: uvicorn shuts down gracefully (downloads are
cancelled, TV connections closed), optionally yt-dlp is upgraded, then the process replaces
itself with a fresh one via exec. The PID stays the same, so:

* Docker: the container keeps running (tini stays PID 1, no restart policy needed);
* systemd: the service stays "active", no unit restart involved;
* manual run: it restarts in the same terminal.

If the fresh process cannot start (e.g. a broken update), Docker's restart policy or
systemd's Restart=on-failure takes over; a manual run simply stops.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
import uuid
from importlib import metadata

log = logging.getLogger(__name__)

BOOT_ID = uuid.uuid4().hex        # changes on every (re)start: lets the UI detect "back up"
STARTED = time.time()
CONFIRM_WORD = "RESTART"


class RestartControl:
    """Bridge between the API (asks for a restart) and run() (performs it after shutdown)."""

    def __init__(self) -> None:
        self.server = None                # uvicorn.Server when started via run()
        self.requested: dict | None = None

    def request(self, update_ytdlp: bool) -> None:
        self.requested = {"update_ytdlp": update_ytdlp}
        if self.server is not None:
            self.server.should_exit = True    # graceful shutdown, then run() execs
        else:                                 # launched some other way (e.g. `uvicorn ctv.main:app`)
            log.warning("restart requested but no managed server: restarting immediately")
            perform_restart(update_ytdlp)


control = RestartControl()


def runtime_mode() -> str:
    if os.path.exists("/.dockerenv") or os.environ.get("container"):
        return "docker"
    if os.environ.get("INVOCATION_ID"):   # set by systemd for services
        return "systemd"
    return "manual"


def info() -> dict:
    def ver(pkg: str) -> str:
        try:
            return metadata.version(pkg)
        except metadata.PackageNotFoundError:
            return "?"
    return {
        "mode": runtime_mode(), "pid": os.getpid(), "boot_id": BOOT_ID,
        "uptime_seconds": round(time.time() - STARTED), "python": sys.version.split()[0],
        "ctv_version": ver("ctv"), "ytdlp_version": ver("yt-dlp"),
    }


def perform_restart(update_ytdlp: bool) -> None:
    """Never returns: optionally upgrade yt-dlp, then exec a fresh interpreter."""
    if update_ytdlp:
        try:
            log.info("restart: upgrading yt-dlp…")
            subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "yt-dlp"],
                           timeout=180, check=False)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("yt-dlp upgrade failed (%s); restarting anyway", e)
    log.info("restart: exec %s -m ctv.main", sys.executable)
    for h in logging.getLogger().handlers:
        h.flush()
    os.execv(sys.executable, [sys.executable, "-m", "ctv.main", *sys.argv[1:]])
