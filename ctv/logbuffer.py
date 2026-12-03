"""CTV's log, viewable in the web UI.

Records go to an in-memory ring buffer (served by /api/logs) and to a rotating file
data/logs/ctv.log (downloadable; survives restarts). At startup the buffer is pre-filled from
the end of that file, so the UI also shows what happened before a restart or rollback.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import re
import threading
import time
from collections import deque
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LINE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d{3}) (DEBUG|INFO|WARNING|ERROR|CRITICAL) (\S+?): (.*)$")
LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
MAX_RECORDS = 5000
PRELOAD_BYTES = 512 * 1024
LOG_FILE_BYTES = 2 * 1024 * 1024
LOG_FILE_BACKUPS = 3
# requests made by the log viewer itself would drown everything else
_SELF_POLL = re.compile(r'"(GET|HEAD) /api/(logs|events|player/\d+|updates|scan|system|jobs)[ ?]')


_TOKEN = re.compile(r"([?&]token=)[^&\s\"]+")


class RedactTokens(logging.Filter):
    """Hide API tokens in request URLs (/api/tv/on?token=...) from every log handler."""
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN.sub(r"\1…", a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.msg, str):
            record.msg = _TOKEN.sub(r"\1…", record.msg)
        return True


class LogBuffer(logging.Handler):
    def __init__(self, maxlen: int = MAX_RECORDS):
        super().__init__(logging.NOTSET)
        self.records: deque[dict] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._next = 1

    def add(self, ts: float, level: str, logger: str, message: str, previous: bool = False) -> None:
        with self._lock:
            self.records.append({"id": self._next, "time": ts, "level": level, "logger": logger,
                                 "message": message, "previous": previous})
            self._next += 1

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.name == "uvicorn.access" and _SELF_POLL.search(msg):
                return
            if record.exc_info:
                msg += "\n" + logging.Formatter().formatException(record.exc_info)
            self.add(record.created, record.levelname, record.name, msg)
        except Exception:
            self.handleError(record)

    def query(self, after: int = 0, level: str = "INFO", q: str = "", areas: list[str] | None = None,
              access: bool = False, limit: int = 1000) -> list[dict]:
        threshold = LEVELS.get(level.upper(), 20)
        q = q.lower().strip()
        with self._lock:
            items = [r for r in self.records if r["id"] > after]
        out = []
        for r in items:
            if LEVELS.get(r["level"], 20) < threshold:
                continue
            if r["logger"] == "uvicorn.access" and not access:
                continue
            if areas and not any(r["logger"] == a or r["logger"].startswith(a + ".") for a in areas):
                continue
            if q and q not in r["message"].lower() and q not in r["logger"].lower():
                continue
            out.append(r)
        return out[-limit:]

    @property
    def last_id(self) -> int:
        return self._next - 1

    def preload(self, path: Path) -> None:
        """Parse the tail of the log file (multi-line records such as tracebacks are kept together)."""
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - PRELOAD_BYTES))
                text = f.read().decode(errors="replace")
        except OSError:
            return
        lines = text.splitlines()[1:] if len(text) >= PRELOAD_BYTES else text.splitlines()
        cur: list | None = None
        for line in lines:
            m = LINE_RE.match(line)
            if m:
                if cur:
                    self.add(*cur, previous=True)
                ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) + int(m.group(2)) / 1000
                cur = [ts, m.group(3), m.group(4), m.group(5)]
            elif cur and line.strip():
                cur[3] += "\n" + line
        if cur:
            self.add(*cur, previous=True)


buffer = LogBuffer()
_file_handler: logging.Handler | None = None


def log_path(data_dir: Path) -> Path:
    return Path(data_dir) / "logs" / "ctv.log"


def install(data_dir: Path) -> None:
    """Attach the buffer and the rotating file to the root and uvicorn loggers (idempotent)."""
    global _file_handler
    path = log_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    targets = [logging.getLogger(), logging.getLogger("uvicorn"), logging.getLogger("uvicorn.access")]
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactTokens) for f in access.filters):
        access.addFilter(RedactTokens())
    if _file_handler is not None and getattr(_file_handler, "baseFilename", None) == str(path.resolve()):
        return
    if _file_handler is not None:          # data dir changed (tests): re-point the file
        for lg in targets:
            lg.removeHandler(_file_handler)
        _file_handler.close()
    else:
        buffer.preload(path)
    fh = logging.handlers.RotatingFileHandler(path, maxBytes=LOG_FILE_BYTES, backupCount=LOG_FILE_BACKUPS, encoding="utf-8")
    fh.setFormatter(logging.Formatter(FORMAT))
    _file_handler = fh
    for lg in targets:
        if buffer not in lg.handlers:
            lg.addHandler(buffer)
        lg.addHandler(fh)
    if logging.getLogger().level > logging.INFO or logging.getLogger().level == logging.NOTSET:
        logging.getLogger().setLevel(logging.INFO)


def set_debug(on: bool) -> None:
    """Temporarily (until restart) log debug details from CTV's own modules."""
    logging.getLogger("ctv").setLevel(logging.DEBUG if on else logging.NOTSET)


def debug_enabled() -> bool:
    return logging.getLogger("ctv").level == logging.DEBUG


def log_files(data_dir: Path) -> list[Path]:
    """Oldest first: ctv.log.3 … ctv.log.1, ctv.log"""
    p = log_path(data_dir)
    files = [p.with_name(f"ctv.log.{i}") for i in range(LOG_FILE_BACKUPS, 0, -1)] + [p]
    return [f for f in files if f.exists()]
