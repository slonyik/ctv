"""Site sign-ins for downloads: cookies and/or a username and password, matched to a link by its domain.

Each user keeps their own; an admin's entry marked *shared* is the fallback for everyone (guests included).
Every download source gets the matching `SiteLogin` (see `Source.resolve(..., auth=)`) and uses whatever it
supports: yt-dlp takes a cookies.txt file and the username/password, plain HTTP sources the Cookie and
Authorization headers. The secrets never leave the server through the API.
"""
from __future__ import annotations

import base64
import http.cookiejar
import os
import re
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

HEADER = "# Netscape HTTP Cookie File"
HEADER_COOKIE_DAYS = 365   # a pasted Cookie header has no expiry: keep its cookies this long


class SiteLoginError(ValueError):
    """User-facing: cookies or domains that can't be used."""


@dataclass
class SiteLogin:
    name: str
    domains: list[str]
    cookies: str = ""          # Netscape cookies.txt
    username: str = ""
    password: str = ""
    id: int | None = None
    temp_files: list[Path] = field(default_factory=list)

    def cookie_file(self, directory: str | Path) -> Path | None:
        """The cookies as a private temporary cookies.txt (for yt-dlp and other command-line tools); the caller
        deletes it (it is also listed in temp_files)."""
        if not self.cookies:
            return None
        Path(directory).mkdir(parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="cookies-", suffix=".txt", dir=directory)
        with os.fdopen(fd, "w") as f:   # mkstemp: mode 0600
            f.write(self.cookies)
        p = Path(path)
        self.temp_files.append(p)
        return p

    def cookie_header(self, url: str) -> str:
        """The `name=value; …` cookies that apply to this URL (host, path, https), for HTTP requests."""
        if not self.cookies:
            return ""
        jar = _jar(self.cookies)
        req = urllib.request.Request(url)
        jar.add_cookie_header(req)
        return req.get_header("Cookie") or ""

    def basic_auth(self) -> str | None:
        if not (self.username or self.password):
            return None
        return "Basic " + base64.b64encode(f"{self.username}:{self.password}".encode()).decode()

    def http_headers(self, url: str) -> dict[str, str]:
        """Cookie and Authorization headers for a plain HTTP download of `url`."""
        h = {}
        if c := self.cookie_header(url):
            h["Cookie"] = c
        if a := self.basic_auth():
            h["Authorization"] = a
        return h

    def matches(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return any(_matches(host, d) for d in self.domains)

    def cleanup(self) -> None:
        for p in self.temp_files:
            p.unlink(missing_ok=True)
        self.temp_files.clear()


def _jar(text: str) -> http.cookiejar.MozillaCookieJar:
    """Load cookies.txt text (session cookies and expired ones included: the site decides)."""
    jar = http.cookiejar.MozillaCookieJar()
    if not text.lstrip().startswith(("# Netscape", "# HTTP Cookie File")):
        text = HEADER + "\n" + text
    # MozillaCookieJar only reads files
    fd, path = tempfile.mkstemp(suffix=".txt")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        jar.load(path, ignore_discard=True, ignore_expires=True)
    finally:
        os.unlink(path)
    for c in jar:   # browsers export session cookies with expiry 0: send them like the browser does
        if c.expires == 0:
            c.expires = None
    return jar


def normalize_domains(text: str) -> list[str]:
    """'https://www.youtube.com/watch…, youtu.be' → ['youtube.com', 'youtu.be']."""
    out: list[str] = []
    for part in re.split(r"[\s,;]+", text.strip().lower()):
        if not part:
            continue
        host = urlparse(part if "://" in part else "//" + part).hostname or ""
        host = host.removeprefix("www.").strip(".")
        if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
            raise SiteLoginError(f"Not a site domain: {part}")
        if host not in out:
            out.append(host)
    if not out:
        raise SiteLoginError("Give at least one site domain, e.g. youtube.com")
    return out


def parse_cookies(text: str, domains: list[str]) -> tuple[str, int]:
    """cookies.txt, or a `Cookie:` header line (converted for each domain) → (cookies.txt text, number of cookies)."""
    text = text.strip()
    if not text:
        return "", 0
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if lines and all("\t" in ln for ln in lines):   # cookies.txt
        try:
            jar = _jar(text)
        except (http.cookiejar.LoadError, OSError) as e:
            raise SiteLoginError(f"Can't read the cookies.txt: {e}") from None
        n = len(jar)
        if not n:
            raise SiteLoginError("No cookies found in the cookies.txt")
        body = text if text.startswith(("# Netscape", "# HTTP Cookie File")) else HEADER + "\n" + text
        return body.rstrip() + "\n", n
    line = " ".join(text.splitlines())
    line = re.sub(r"^\s*cookie\s*:\s*", "", line, flags=re.I)
    pairs = []
    for part in line.split(";"):
        name, eq, value = part.strip().partition("=")
        if eq and name and re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            pairs.append((name, value.strip()))
    if not pairs:
        raise SiteLoginError("No cookies found: paste a cookies.txt or a 'name=value; name2=value2' Cookie line")
    expires = int(time.time()) + HEADER_COOKIE_DAYS * 86400
    out = [HEADER]
    for d in domains:
        for name, value in pairs:
            out.append("\t".join([f".{d}", "TRUE", "/", "TRUE", str(expires), name, value]))
    return "\n".join(out) + "\n", len(pairs)


def count_cookies(text: str) -> int:
    """How many different cookies (by name; a pasted Cookie line is stored once per domain)."""
    if not text:
        return 0
    try:
        return len({c.name for c in _jar(text)})
    except (http.cookiejar.LoadError, OSError):
        return 0


def _matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def for_url(db, url: str, user_id: int | None) -> SiteLogin | None:
    """The sign-in to use for `url`: the user's own entries first, then shared ones; the longest matching domain wins."""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return None
    rows = db.all("SELECT * FROM site_logins WHERE (user_id=? AND ? IS NOT NULL) OR shared=1", [user_id, user_id])
    best, best_key = None, None
    for r in rows:
        doms = [d for d in r["domains"].split() if _matches(host, d)]
        if not doms:
            continue
        key = (r["user_id"] == user_id and user_id is not None, max(len(d) for d in doms), -r["id"])
        if best_key is None or key > best_key:
            best, best_key = r, key
    if best is None:
        return None
    return SiteLogin(name=best["name"], domains=best["domains"].split(), cookies=best["cookies"],
                     username=best["username"], password=best["password"], id=best["id"])


__all__ = ["SiteLogin", "SiteLoginError", "count_cookies", "for_url", "normalize_domains", "parse_cookies"]
