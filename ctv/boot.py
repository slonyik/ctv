"""Process entry point with an update safety net: `python -m ctv.boot`.

Deliberately uses the standard library only, so it still works when a dependency update broke
the imports of the app itself. After a component update CTV writes a "pending" record (the exact
package versions from before the update). If the app then fails to import or start, or keeps
crashing (MAX_ATTEMPTS starts without reaching "healthy"), the previous versions are reinstalled
and the app is started again. The app clears the record once it has run healthily for a while.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from importlib import metadata
from pathlib import Path

MAX_ATTEMPTS = 3
PIP = [sys.executable, "-m", "pip", "--disable-pip-version-check"]


def data_dir() -> Path:
    return Path(os.environ.get("CTV_DATA_DIR") or Path(__file__).resolve().parent.parent / "data")


def state_path() -> Path:
    return data_dir() / "update-state.json"


def load_state() -> dict:
    try:
        return json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, default=str))
    tmp.replace(p)


def env_fingerprint() -> str:
    """Identifies the installed package set (changes when anything is installed/upgraded)."""
    import importlib
    importlib.invalidate_caches()
    items = sorted(f"{(d.metadata['Name'] or '').lower()}=={d.version}" for d in metadata.distributions())
    return hashlib.sha1("\n".join(items).encode()).hexdigest()


def log_line(msg: str, level: str = "WARNING") -> None:
    """Print, and append to the CTV log file (same format as ctv.logbuffer) so the web UI shows it."""
    print(f"[ctv.boot] {msg}", flush=True)
    try:
        p = data_dir() / "logs" / "ctv.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},000 {level} ctv.boot: {msg}\n")
    except OSError:
        pass


def add_history(st: dict, entry: dict) -> None:
    st.setdefault("history", []).insert(0, {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry})
    del st["history"][30:]


def install_freeze(lines: list[str], log=print) -> bool:
    """Reinstall exact versions (pip freeze format). Returns True on success."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("\n".join(lines) + "\n")
        req = f.name
    try:
        r = subprocess.run([*PIP, "install", "--no-cache-dir", "--no-deps", "--quiet", "-r", req],
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            log((r.stderr or r.stdout).strip()[-2000:])
        return r.returncode == 0
    finally:
        os.unlink(req)


def rollback_pending(st: dict, reason: str) -> bool:
    pend = st.get("pending") or {}
    log_line(f"{reason}: rolling back to the versions from before the update…", "ERROR")
    ok = install_freeze(pend.get("freeze", []))
    add_history(st, {"action": "rollback", "auto": True, "result": "ok" if ok else "failed",
                     "packages": pend.get("packages", {}), "detail": reason})
    block_versions(st, pend.get("packages", {}))
    st["pending"] = None
    st["undo"] = None
    st["restart_needed"] = None
    save_state(st)
    log_line(f"rollback {'succeeded' if ok else 'FAILED'}", "WARNING" if ok else "CRITICAL")
    return ok


def block_versions(st: dict, packages: dict) -> None:
    """Remember versions that had to be rolled back: automatic updates skip them."""
    blocked = st.setdefault("blocked", {})
    for name, (_, new) in packages.items():
        if new:
            blocked[name] = new


def reexec() -> None:
    os.execv(sys.executable, [sys.executable, "-m", "ctv.boot", *sys.argv[1:]])


def main() -> None:
    st = load_state()
    pend = st.get("pending")
    if pend and pend.get("fingerprint") != env_fingerprint():
        # packages changed outside CTV (new Docker image, manual pip): the record no longer applies
        st["pending"] = None
        save_state(st)
        pend = None
    if pend:
        pend["attempts"] = int(pend.get("attempts", 0)) + 1
        save_state(st)
        if pend["attempts"] > MAX_ATTEMPTS:
            rollback_pending(st, f"CTV did not start successfully {MAX_ATTEMPTS} times after the update")
            reexec()
    try:
        from ctv.main import run
        run()
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:
        import traceback
        log_line("CTV crashed during startup:\n" + traceback.format_exc().rstrip(), "CRITICAL")
        if pend:
            rollback_pending(load_state(), f"CTV failed to start after the update ({type(e).__name__}: {e})")
            reexec()
        raise


if __name__ == "__main__":
    main()
