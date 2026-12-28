"""Fail-safe, semi-automatic updates of CTV's Python components (yt-dlp first).

Update procedure (one at a time):
  1. remember the exact installed versions (pip freeze)
  2. yt-dlp only: baseline test — can the *current* yt-dlp read a short public video?
  3. pip install --upgrade <packages>
  4. self-test with the new versions, in separate processes: `yt-dlp --version`, the online
     test (only counts as a regression if the baseline passed), and a throwaway CTV instance
     started on a spare port with an empty data dir must answer HTTP requests
  5. any failure → reinstall the remembered versions (rollback)
  6. success → "restart needed"; ctv.boot rolls back automatically if CTV then can't start
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from importlib import metadata

from . import boot, system
from .config import Config
from .db import DB, now
from .events import EventBus

log = logging.getLogger(__name__)

PIP = boot.PIP
# (pip name, what it does, critical)
COMPONENTS = [
    ("yt-dlp", "Fetches videos from YouTube and other sites. Sites change often, so keep it current.", True),
    ("fastapi", "Web server framework", False),
    ("uvicorn", "Web server", False),
    ("async-upnp-client", "DLNA: finding and controlling TVs", False),
    ("aiowebostv", "LG webOS: pairing, wake, notifications", False),
    ("wakeonlan", "Turning TVs on over the network", False),
    ("python-multipart", "Form uploads (phone shortcuts)", False),
]
NAMES = [c[0] for c in COMPONENTS]
TEST_VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"   # 19 s, the first YouTube video: stable
POLICIES = ("manual", "notify", "auto_ytdlp")
CHECK_EVERY = 24 * 3600


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def installed_version(pkg: str) -> str | None:
    """Version installed on disk (may be newer than what the running process has loaded)."""
    import importlib
    importlib.invalidate_caches()
    try:
        return metadata.version(pkg)
    except metadata.PackageNotFoundError:
        return None


class Updater:
    def __init__(self, cfg: Config, db: DB, bus: EventBus):
        self.cfg, self.db, self.bus = cfg, db, bus
        self.busy: str | None = None          # "check" | "update" | "rollback"
        self.log_lines: list[str] = []
        self.is_idle = lambda: True           # set by main: no downloads, nothing playing, no scan
        self._lock = asyncio.Lock()

    # -- state -------------------------------------------------------------------
    def _state(self) -> dict:
        return boot.load_state()

    def _save(self, st: dict) -> None:
        boot.save_state(st)

    def policy(self) -> str:
        p = self.db.settings().get("update_policy", "auto_ytdlp")
        return p if p in POLICIES else "notify"

    # -- info ----------------------------------------------------------------------
    def components(self) -> list[dict]:
        st = self._state()
        avail = st.get("available", {})
        out = []
        for name, desc, critical in COMPONENTS:
            cur = installed_version(name)
            latest = avail.get(name)
            out.append({"name": name, "kind": "python", "description": desc, "critical": critical,
                        "installed": cur, "latest": latest or cur if st.get("last_check") else None,
                        "update_available": bool(latest and latest != cur), "updatable": True,
                        "blocked": st.get("blocked", {}).get(name) == latest if latest else False})
        sysinfo = system.info()
        out += [
            {"name": "ffmpeg", "kind": "system", "description": "Merging, remuxing, thumbnails and previews",
             "installed": ffmpeg_version(), "updatable": False,
             "hint": "Updated with the Docker image (docker compose build --pull) or the OS (apt upgrade)"},
            {"name": "Python", "kind": "system", "description": "Runtime", "installed": sysinfo["python"],
             "updatable": False, "hint": "Updated with the Docker image or the OS"},
            {"name": "CTV", "kind": "app", "description": "This application", "installed": sysinfo["ctv_version"],
             "updatable": False, "hint": "Update the code: deploy/deploy.sh (systemd) or git pull and docker compose up --build"},
        ]
        return out

    def status(self) -> dict:
        st = self._state()
        return {
            "busy": self.busy, "policy": self.policy(), "last_check": st.get("last_check"),
            "check_error": st.get("check_error"), "restart_needed": st.get("restart_needed"),
            "pending_verification": bool(st.get("pending")), "can_undo": bool(st.get("undo")),
            "history": st.get("history", [])[:10], "log": self.log_lines[-200:],
            "components": self.components(),
        }

    def _log(self, line: str) -> None:
        line = line.rstrip()
        if not line:
            return
        self.log_lines.append(f"{time.strftime('%H:%M:%S')} {line}")
        del self.log_lines[:-500]
        log.info("update: %s", line)
        self.bus.publish("update_log", {"line": self.log_lines[-1]})

    def _emit(self) -> None:
        self.bus.publish("update", {k: v for k, v in self.status().items() if k != "log"})

    async def _run(self, *cmd: str, timeout: float = 600, env: dict | None = None, quiet: bool = False) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT, env=env)
        out: list[str] = []

        async def pump():
            assert proc.stdout
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                out.append(line)
                if line and not quiet and not line.startswith(("Requirement already satisfied", "  Using cached")):
                    self._log("  " + line[:300])
        try:
            await asyncio.wait_for(pump(), timeout)
            rc = await proc.wait()
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return -1, "\n".join(out) + "\n(timeout)"
        return rc, "\n".join(out)

    # -- check -------------------------------------------------------------------------
    async def check(self) -> dict:
        async with self._lock:
            self.busy = "check"
            self._emit()
            try:
                self._log("Checking for updates…")
                with tempfile.TemporaryDirectory() as td:
                    report = os.path.join(td, "report.json")
                    rc, out = await self._run(*PIP, "install", "--dry-run", "--upgrade", "--quiet", "--no-cache-dir",
                                              "--report", report, *NAMES, timeout=180)
                    st = self._state()
                    if rc != 0 or not os.path.exists(report):
                        st["check_error"] = (out.strip().splitlines() or ["pip failed"])[-1][:300]
                        self._log("Check failed: " + st["check_error"])
                    else:
                        data = json.load(open(report))
                        upgrades = {norm(i["metadata"]["name"]): i["metadata"]["version"] for i in data.get("install", [])}
                        st["available"] = {n: upgrades[norm(n)] for n in NAMES if norm(n) in upgrades}
                        st["check_error"] = None
                        found = ", ".join(f"{n} {v}" for n, v in st["available"].items()) or "everything is up to date"
                        self._log("Check finished: " + found)
                    st["last_check"] = now()
                    st["last_check_epoch"] = time.time()
                    self._save(st)
            finally:
                self.busy = None
                self._emit()
            return self.status()

    # -- update ----------------------------------------------------------------------
    async def update(self, packages: list[str] | None = None, auto: bool = False) -> dict:
        packages = [p for p in (packages or list(self._state().get("available", {}))) if p in NAMES]
        if not packages:
            return {"ok": True, "message": "Nothing to update"}
        async with self._lock:
            self.busy = "update"
            self.log_lines.clear()
            self._emit()
            try:
                return await self._update(packages, auto)
            finally:
                self.busy = None
                self._emit()

    async def _update(self, packages: list[str], auto: bool) -> dict:
        self._log(f"{'Automatic' if auto else 'Manual'} update of: {', '.join(packages)}")
        before = {p: installed_version(p) for p in packages}
        self._log("Recording the currently installed versions (for rollback)…")
        rc, freeze = await self._run(*PIP, "freeze", "--exclude-editable", timeout=120, quiet=True)
        if rc != 0:
            return self._finish(False, "Could not record current versions; nothing changed", packages, before, auto)
        freeze_lines = [l for l in freeze.splitlines() if l and not l.startswith("#") and norm(re.split(r"[=@ ]", l)[0]) != "ctv"]

        baseline_ok = None
        if "yt-dlp" in packages:
            self._log("Baseline: testing the current yt-dlp on a short public video…")
            baseline_ok = await self._ytdlp_online_test()
            self._log(f"Baseline {'passed' if baseline_ok else 'FAILED (current yt-dlp may be broken, or no internet)'}")

        self._log("Installing…")
        rc, out = await self._run(*PIP, "install", "--upgrade", "--no-cache-dir", *packages, timeout=600)
        after = {p: installed_version_fresh(p) for p in packages}
        if rc != 0:
            await self._restore(freeze_lines)
            return self._finish(False, "pip install failed: " + _last(out), packages, before, auto, rolled_back=True)
        if after == before:
            return self._finish(True, "Already up to date", packages, before, auto, after=after, changed=False)

        problem = await self._self_test("yt-dlp" in packages, baseline_ok)
        if problem:
            await self._restore(freeze_lines)
            st = self._state()
            boot.block_versions(st, {p: [before[p], after[p]] for p in packages})
            self._save(st)
            return self._finish(False, f"Self-test failed: {problem}", packages, before, auto, after=after, rolled_back=True)

        st = self._state()
        st["pending"] = {"freeze": freeze_lines, "fingerprint": boot.env_fingerprint(), "attempts": 0,
                         "packages": {p: [before[p], after[p]] for p in packages}, "time": now()}
        st["undo"] = {"freeze": freeze_lines, "packages": {p: [before[p], after[p]] for p in packages}}
        st["restart_needed"] = {"reason": "update", "auto": auto, "since": now()}
        st["available"] = {k: v for k, v in st.get("available", {}).items() if k not in packages}
        self._save(st)
        return self._finish(True, "Updated and self-tested. Restart CTV to start using the new versions.",
                            packages, before, auto, after=after)

    async def undo(self) -> dict:
        """Reinstall the versions from before the last successful update."""
        async with self._lock:
            st = self._state()
            if not st.get("undo"):
                return {"ok": False, "message": "Nothing to undo"}
            self.busy = "rollback"
            self.log_lines.clear()
            self._emit()
            try:
                self._log("Rolling back the last update…")
                ok = await self._restore(st["undo"]["freeze"])
                st = self._state()
                boot.add_history(st, {"action": "rollback", "auto": False, "result": "ok" if ok else "failed",
                                      "packages": st["undo"]["packages"], "detail": "undo requested"})
                if ok:
                    st["undo"] = None
                    st["pending"] = None
                    st["restart_needed"] = {"reason": "rollback", "auto": False, "since": now()}
                self._save(st)
                return {"ok": ok, "message": "Rolled back. Restart CTV to use the previous versions." if ok else "Rollback failed (see log)"}
            finally:
                self.busy = None
                self._emit()

    async def _restore(self, freeze_lines: list[str]) -> bool:
        self._log("Rolling back to the previous versions…")
        ok = await asyncio.to_thread(boot.install_freeze, freeze_lines, self._log)
        self._log("Rollback " + ("succeeded" if ok else "FAILED: run `pip install -r` manually, see log"))
        return ok

    def _finish(self, ok: bool, message: str, packages: list[str], before: dict, auto: bool,
                after: dict | None = None, rolled_back: bool = False, changed: bool = True) -> dict:
        self._log(message)
        st = self._state()
        if changed or not ok:
            boot.add_history(st, {"action": "update", "auto": auto,
                                  "result": "ok" if ok else ("rolled_back" if rolled_back else "failed"),
                                  "packages": {p: [before.get(p), (after or {}).get(p)] for p in packages},
                                  "detail": message})
            self._save(st)
        if not ok:
            self.bus.publish("toast", {"level": "error", "message": f"Update failed — {message}"})
        return {"ok": ok, "message": message, "rolled_back": rolled_back}

    # -- self tests (fresh processes, so they see the newly installed versions) ----------
    async def _self_test(self, ytdlp: bool, baseline_ok: bool | None) -> str | None:
        if ytdlp:
            self._log("Test: yt-dlp starts…")
            rc, out = await self._run(sys.executable, "-m", "yt_dlp", "--version", timeout=60)
            if rc != 0:
                return "yt-dlp does not start: " + _last(out)
            self._log("Test: yt-dlp reads a short public video…")
            online = await self._ytdlp_online_test()
            if not online and baseline_ok:
                return "yt-dlp can no longer read videos (the previous version could)"
            self._log("  " + ("passed" if online else "skipped: failed before the update as well"))
        self._log("Test: CTV starts with the new versions (temporary instance)…")
        err = await self._app_smoke_test()
        if err:
            return "CTV does not start: " + err
        self._log("  passed")
        return None

    async def _ytdlp_online_test(self) -> bool:
        rc, _ = await self._run(sys.executable, "-m", "yt_dlp", "--simulate", "--quiet", "--no-warnings",
                                "--no-playlist", "-f", "b[height<=360]/bv*[height<=360]+ba/b", TEST_VIDEO, timeout=120)
        return rc == 0

    async def _app_smoke_test(self) -> str | None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        tmp = tempfile.mkdtemp(prefix="ctv-selftest-")
        env = {**os.environ, "CTV_HOST": "127.0.0.1", "CTV_PORT": str(port), "CTV_DATA_DIR": tmp}
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "ctv.main", env=env,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    out = (await proc.stdout.read()).decode(errors="replace") if proc.stdout else ""
                    return f"exited with code {proc.returncode}: {_last(out)}"
                try:
                    body = await asyncio.to_thread(_http_get, f"http://127.0.0.1:{port}/api/health")
                    if json.loads(body).get("boot_id"):
                        return None
                except Exception:
                    pass
                await asyncio.sleep(0.5)
            return "no answer within 45 s"
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 10)
                except asyncio.TimeoutError:
                    proc.kill()
            shutil.rmtree(tmp, ignore_errors=True)

    # -- boot verification & semi-automatic loop ------------------------------------------
    def mark_boot_ok(self) -> None:
        """Called once CTV has been running healthily for a while after a start."""
        st = self._state()
        pend = st.get("pending")
        if pend and pend.get("fingerprint") == boot.env_fingerprint():
            boot.add_history(st, {"action": "verify", "auto": True, "result": "ok", "packages": pend.get("packages", {}),
                                  "detail": "CTV started and ran fine with the new versions"})
            st["pending"] = None
            self._save(st)
            self._emit()

    def clear_restart_flag_on_boot(self) -> None:
        """A fresh process runs whatever is installed: nothing to restart for."""
        st = self._state()
        if st.get("restart_needed"):
            st["restart_needed"] = None
            self._save(st)

    async def run_forever(self) -> None:
        await asyncio.sleep(60)
        while True:
            try:
                st = self._state()
                last = st.get("last_check_epoch", 0)
                if self.policy() != "manual" and time.time() - last > CHECK_EVERY:
                    await self.check()
                    st = self._state()
                    new = st.get("available", {}).get("yt-dlp")
                    if self.policy() == "auto_ytdlp" and new:
                        if st.get("blocked", {}).get("yt-dlp") == new:
                            self._log(f"Skipping automatic update to yt-dlp {new}: it was rolled back before (install it manually to retry)")
                        else:
                            await self.update(["yt-dlp"], auto=True)
                rn = self._state().get("restart_needed")
                if rn and rn.get("auto") and self.policy() == "auto_ytdlp" and self.is_idle():
                    self._log("Restarting CTV to load the updated yt-dlp (nothing is playing or downloading)")
                    self.bus.publish("restarting", {})
                    system.control.request(False)
                    return
            except Exception:
                log.exception("update loop")
            await asyncio.sleep(300)


def installed_version_fresh(pkg: str) -> str | None:
    """Version on disk right now (importlib.metadata may cache distributions)."""
    try:
        out = subprocess.run([sys.executable, "-c", f"import importlib.metadata as m; print(m.version({pkg!r}))"],
                             capture_output=True, text=True, timeout=30)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def ffmpeg_version() -> str | None:
    try:
        out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10).stdout
        m = re.match(r"ffmpeg version (\S+)", out)
        return m.group(1) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def _http_get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=3) as r:
        return r.read().decode()


def _last(text: str) -> str:
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return lines[-1][:300] if lines else "no output"
