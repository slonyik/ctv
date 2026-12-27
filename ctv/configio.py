"""Export / import of CTV's configuration (settings, TVs, library folder names) as one JSON file.

Not included: videos, play history, the update history, and environment settings (CTV_PORT, …),
which belong to the deployment. Import is all-or-nothing: the whole file is checked first, and
`dry_run` returns the same summary without changing anything (the UI shows it before applying).

TVs are matched to existing ones by UDN, then by IP. A matched TV is updated; its LG pairing key is
kept unless the file brings one. With `replace_tvs`, saved TVs that are not in the file are removed.
"""
from __future__ import annotations

import os
from datetime import datetime

from .config import DEFAULT_SETTINGS, coerce_setting
from .db import DB, now
from .pipeline import safe_folder
from .system import info

FORMAT = "ctv-config"
FORMAT_VERSION = 1
UPDATE_POLICIES = ("manual", "notify", "auto_ytdlp")
TV_EXPORT_FIELDS = ("name", "kind", "ip", "mac", "udn", "dlna_location", "max_height", "stream_mode", "is_default")


class ConfigError(ValueError):
    pass


def validate_settings(values: dict) -> dict:
    """Coerce known settings; raise ConfigError on a bad value. Unknown keys raise KeyError."""
    out = {}
    for k, v in values.items():
        if k not in DEFAULT_SETTINGS:
            raise KeyError(k)
        try:
            out[k] = coerce_setting(k, v)
        except (TypeError, ValueError):
            raise ConfigError(f"{k}: invalid value {v!r}") from None
    if out.get("completed_days", 0) < 0:
        raise ConfigError("completed_days must be non-negative")
    if out.get("update_policy") not in (None, *UPDATE_POLICIES):
        raise ConfigError("update_policy must be manual, notify or auto_ytdlp")
    if out.get("preview_format") not in (None, "webp", "gif"):
        raise ConfigError("preview_format must be webp or gif")
    return out


def export_config(db: DB, include_keys: bool = True) -> dict:
    tvs = []
    for t in db.all("SELECT * FROM tvs ORDER BY is_default DESC, name"):
        row = {k: t[k] for k in TV_EXPORT_FIELDS}
        row["is_default"] = bool(row["is_default"])
        if include_keys and t["webos_client_key"]:
            row["webos_client_key"] = t["webos_client_key"]
        tvs.append(row)
    return {
        "format": FORMAT, "version": FORMAT_VERSION,
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ctv_version": info()["ctv_version"],
        "settings": db.settings(),
        "tvs": tvs,
        "folders": [r["name"] for r in db.all("SELECT name FROM folders ORDER BY name")],
    }


def _check_file(data: object) -> tuple[dict, list[dict], list[str], list[str]]:
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ConfigError("This is not a CTV configuration file")
    if not isinstance(data.get("version"), int) or data["version"] > FORMAT_VERSION:
        raise ConfigError(f"Configuration file version {data.get('version')} is newer than this CTV understands; update CTV first")
    warnings: list[str] = []
    raw = data.get("settings") or {}
    if not isinstance(raw, dict):
        raise ConfigError("settings must be an object")
    unknown = sorted(k for k in raw if k not in DEFAULT_SETTINGS)
    if unknown:
        warnings.append("Ignored unknown settings: " + ", ".join(unknown))
    settings = validate_settings({k: v for k, v in raw.items() if k in DEFAULT_SETTINGS})
    for folder in settings.get("scan_folders", []):
        if not os.path.isdir(folder):
            warnings.append(f"Server folder {folder} does not exist on this server (with Docker: mount it first)")

    tvs = data.get("tvs") or []
    if not isinstance(tvs, list):
        raise ConfigError("tvs must be a list")
    clean_tvs = []
    for i, t in enumerate(tvs, 1):
        if not isinstance(t, dict) or not str(t.get("ip") or "").strip():
            raise ConfigError(f"TV #{i} has no IP address")
        row = {k: t[k] for k in (*TV_EXPORT_FIELDS, "webos_client_key") if t.get(k) is not None}
        row["ip"] = str(row["ip"]).strip()
        row.setdefault("name", f"TV {row['ip']}")
        if row.get("kind") not in ("dlna", "lg_webos"):
            row["kind"] = "dlna"
        if row.get("stream_mode", "stream") not in ("stream", "wait"):
            raise ConfigError(f"TV {row['name']}: stream_mode must be stream or wait")
        try:
            row["max_height"] = int(row.get("max_height", 1080))
        except (TypeError, ValueError):
            raise ConfigError(f"TV {row['name']}: invalid max_height") from None
        row["is_default"] = 1 if row.get("is_default") else 0
        for k in ("name", "mac", "udn", "dlna_location", "webos_client_key"):
            if k in row:
                row[k] = str(row[k])
        clean_tvs.append(row)
    if sum(t["is_default"] for t in clean_tvs) > 1:
        warnings.append("Several TVs are marked as default; the first one is used")
        first = next(t for t in clean_tvs if t["is_default"])
        for t in clean_tvs:
            t["is_default"] = int(t is first)

    folders = data.get("folders") or []
    if not isinstance(folders, list):
        raise ConfigError("folders must be a list")
    clean = []
    for f in folders:
        name = safe_folder(str(f))
        if name:
            clean.append(name)
        elif str(f).strip():
            warnings.append(f"Ignored invalid folder name {f!r}")
    folders = list(dict.fromkeys(clean))
    return settings, clean_tvs, folders, warnings


def import_config(db: DB, data: object, replace_tvs: bool = False, dry_run: bool = False) -> dict:
    """Returns a summary: what changes (or changed), and warnings. Raises ConfigError if the file is unusable."""
    settings, tvs, folders, warnings = _check_file(data)
    current = db.settings()
    changed = {k: {"from": current[k], "to": v} for k, v in settings.items() if current[k] != v}

    known = db.all("SELECT * FROM tvs")
    plan: list[tuple[str, dict, dict | None]] = []   # (added|updated|unchanged, row, existing)
    matched: set[int] = set()
    for t in tvs:
        m = next((k for k in known if k["id"] not in matched and t.get("udn") and k["udn"] == t["udn"]), None) \
            or next((k for k in known if k["id"] not in matched and k["ip"] == t["ip"] and not (t.get("udn") and k["udn"])), None)
        if m:
            matched.add(m["id"])
            diff = {k: v for k, v in t.items() if k != "webos_client_key" and m[k] != v}
            if t.get("webos_client_key") and t["webos_client_key"] != m["webos_client_key"]:
                diff["webos_client_key"] = t["webos_client_key"]
            plan.append(("updated" if diff else "unchanged", diff, m))
        else:
            plan.append(("added", t, None))
    removed = [k for k in known if k["id"] not in matched] if replace_tvs else []
    existing_folders = {r["name"] for r in db.all("SELECT name FROM folders")}
    new_folders = [f for f in folders if f not in existing_folders]

    summary = {
        "dry_run": dry_run,
        "exported_at": data.get("exported_at"), "ctv_version": data.get("ctv_version"),  # type: ignore[union-attr]
        "settings_changed": changed,
        "tvs_added": [t["name"] for a, t, _ in plan if a == "added"],
        "tvs_updated": [m["name"] for a, _, m in plan if a == "updated"],
        "tvs_unchanged": [m["name"] for a, _, m in plan if a == "unchanged"],
        "tvs_removed": [k["name"] for k in removed],
        "folders_added": new_folders,
        "pairing_keys": sum(1 for t in tvs if t.get("webos_client_key")),
        "warnings": warnings,
    }
    if dry_run:
        return summary

    with db.lock:   # one transaction, all or nothing (the connection itself is in autocommit mode)
        db.run("BEGIN IMMEDIATE")
        try:
            if settings:
                db.set_settings(settings)
            if any(t["is_default"] for t in tvs):
                db.run("UPDATE tvs SET is_default=0")
            for action, row, m in plan:
                if action == "added":
                    db.insert("tvs", {**row, "last_seen": now()})
                elif action == "updated" and m:
                    db.update("tvs", m["id"], row)
            for k in removed:
                db.run("DELETE FROM tvs WHERE id=?", [k["id"]])
            for f in new_folders:
                db.run("INSERT OR IGNORE INTO folders(name) VALUES(?)", [f])
            if not db.one("SELECT 1 FROM tvs WHERE is_default=1") and (first := db.one("SELECT id FROM tvs ORDER BY id")):
                db.update("tvs", first["id"], {"is_default": 1})
            db.run("COMMIT")
        except BaseException:
            db.run("ROLLBACK")
            raise
    summary["removed_tv_ids"] = [k["id"] for k in removed]
    summary["touched_tv_ids"] = [m["id"] for a, _, m in plan if a == "updated" and m]
    return summary
