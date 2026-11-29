"""Runtime info and the "full restart" of the CTV process.

A restart is the same in every deployment: uvicorn shuts down gracefully (downloads are
cancelled, TV connections closed), then the process replaces itself with a fresh one via exec
(through ctv.boot, which rolls back a component update that prevents CTV from starting). The PID stays the same, so:

* Docker: the container keeps running (tini stays PID 1, no restart policy needed);
* systemd: the service stays "active", no unit restart involved;
* manual run: it restarts in the same terminal.

If the fresh process cannot start (e.g. a broken update), Docker's restart policy or
systemd's Restart=on-failure takes over; a manual run simply stops.
"""
from __future__ import annotations

import logging
import os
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

    def request(self, *_ignored) -> None:
        self.requested = {}
        if self.server is not None:
            self.server.should_exit = True    # graceful shutdown, then run() execs
        else:                                 # launched some other way (e.g. `uvicorn ctv.main:app`)
            log.warning("restart requested but no managed server: restarting immediately")
            perform_restart()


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
        "ctv_version": ver("ctv"),
        # the version this process has loaded (an update on disk only takes effect after a restart)
        "ytdlp_version": getattr(sys.modules.get("yt_dlp.version"), "__version__", None) or ver("yt-dlp"),
    }


def perform_restart() -> None:
    """Never returns: exec a fresh interpreter through ctv.boot (which guards component updates)."""
    log.info("restart: exec %s -m ctv.boot", sys.executable)
    for h in logging.getLogger().handlers:
        h.flush()
    os.execv(sys.executable, [sys.executable, "-m", "ctv.boot", *sys.argv[1:]])
