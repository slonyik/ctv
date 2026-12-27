"""Static (process) configuration from environment + runtime settings stored in the DB."""
from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("CTV_DATA_DIR", Path(__file__).resolve().parent.parent / "data")))
    host: str = os.environ.get("CTV_HOST", "0.0.0.0")
    port: int = int(os.environ.get("CTV_PORT", "8000"))
    # Address the TV uses to reach this server. Empty = auto-detect per TV (route lookup).
    public_host: str = os.environ.get("CTV_PUBLIC_HOST", "")
    max_parallel_downloads: int = int(os.environ.get("CTV_MAX_DOWNLOADS", "2"))
    discovery_on_start: bool = os.environ.get("CTV_DISCOVER_ON_START", "1") == "1"

    @property
    def db_path(self) -> Path: return self.data_dir / "ctv.db"
    @property
    def media_dir(self) -> Path: return self.data_dir / "media"
    @property
    def thumbs_dir(self) -> Path: return self.data_dir / "thumbs"
    @property
    def previews_dir(self) -> Path: return self.data_dir / "previews"
    @property
    def cache_dir(self) -> Path: return self.data_dir / "cache"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.media_dir, self.thumbs_dir, self.previews_dir, self.cache_dir):
            d.mkdir(parents=True, exist_ok=True)

    def base_url_for(self, target_ip: str | None) -> str:
        """URL prefix reachable from the given TV IP."""
        return f"http://{self.public_host or local_ip_for(target_ip)}:{self.port}"


# Runtime settings editable from the UI (stored in the `settings` table).
DEFAULT_SETTINGS: dict[str, object] = {
    "min_height": 360,          # refuse anything worse
    "max_height": 1080,         # cap; additionally capped by the TV's own max_height
    "buffer_seconds": 8,        # seconds of video buffered before the TV is told to play
    "preview_format": "webp",   # webp | gif
    "preview_seconds": 5,
    "completed_days": 0,      # disabled by default
    "retention_gb": 0,          # 0 = keep everything
    "min_free_gb": 3,           # kept originals of cut videos are removed (oldest first) below this much free disk
    "default_folder": "",       # "" = media root
    "resume_playback": True,
    "notify_on_tv": True,       # LG toast "Now playing ..."
    "auto_wake": True,          # turn the TV on (wake-on-LAN / webOS) when playback starts
    "scan_folders": [],         # server folders whose videos are indexed in place
    "scan_interval_minutes": 15,  # automatic rescan (0 = only on "Scan now")
    "update_policy": "auto_ytdlp",  # manual | notify | auto_ytdlp (see updater.py)
    "guest_access": False,      # visitors who are not signed in may browse and play (no changes)
    "private_quota_gb": 1,      # private space per user (users.private_quota_mb overrides it)
}


def coerce_setting(key: str, value: object) -> object:
    default = DEFAULT_SETTINGS[key]
    if isinstance(default, list):
        items = value.splitlines() if isinstance(value, str) else list(value)  # type: ignore[arg-type]
        return [str(x).strip() for x in items if str(x).strip()]
    if isinstance(default, bool):
        return value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(value)  # type: ignore[arg-type]
    return str(value)


def video_file(cfg: "Config", row: dict) -> Path:
    """Absolute path of a video's file: library files live under media_dir, scanned ones anywhere."""
    p = Path(row["path"])
    return p if row.get("external") else cfg.media_dir / p


def local_ip_for(target_ip: str | None) -> str:
    """Pick the local interface address that routes to target_ip (no packets are sent)."""
    probe = target_ip or "8.8.8.8"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((probe, 9))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


config = Config()
