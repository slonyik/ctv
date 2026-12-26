"""Site sign-ins for downloads: parsing, matching, the API (secrets stay write-only) and use by the sources."""
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ctv import pipeline as pipeline_mod
from ctv import sitelogins
from ctv.config import Config
from ctv.main import create_app
from ctv.sitelogins import SiteLogin, SiteLoginError, normalize_domains, parse_cookies
from ctv.sources import direct, ytdlp
from ctv.sources.base import Quality
from test_private import Env, FakeSource
from test_stream import clip  # noqa: F401  (fixture)

TXT = "\n".join([
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tabc",
    ".google.com\tTRUE\t/\tTRUE\t1999999999\tHSID\tdef",
    "www.example.com\tFALSE\t/private\tFALSE\t0\tsess\tx1",
])


def test_normalize_domains():
    assert normalize_domains("https://www.YouTube.com/watch?v=1, youtu.be  youtube.com") == ["youtube.com", "youtu.be"]
    with pytest.raises(SiteLoginError):
        normalize_domains("not a domain")
    with pytest.raises(SiteLoginError):
        normalize_domains("  ")


def test_parse_cookies_txt_with_and_without_header():
    body, n = parse_cookies(TXT, ["youtube.com"])
    assert n == 3 and body.startswith("# Netscape HTTP Cookie File")
    body2, n2 = parse_cookies("# Netscape HTTP Cookie File\n" + TXT, ["youtube.com"])
    assert n2 == 3 and body2.count("# Netscape") == 1


def test_parse_cookie_header_for_each_domain():
    body, n = parse_cookies("Cookie: SID=abc; HSID=d=ef;  bad name=1", ["youtube.com", "youtu.be"])
    assert n == 2
    lines = [ln.split("\t") for ln in body.splitlines()[1:]]
    assert {(ln[0], ln[5], ln[6]) for ln in lines} == {(".youtube.com", "SID", "abc"), (".youtube.com", "HSID", "d=ef"),
                                                     (".youtu.be", "SID", "abc"), (".youtu.be", "HSID", "d=ef")}
    with pytest.raises(SiteLoginError):
        parse_cookies("just some text", ["youtube.com"])


def test_cookie_header_and_basic_auth():
    a = SiteLogin("x", ["example.com"], cookies=parse_cookies(TXT, ["example.com"])[0], username="u", password="p:w")
    assert a.cookie_header("https://www.youtube.com/watch") == "SID=abc"
    assert a.cookie_header("http://www.example.com/private/f.mp4") == "sess=x1"
    assert a.cookie_header("http://www.example.com/other") == ""
    assert a.basic_auth() == "Basic dTpwOnc="
    assert a.http_headers("http://www.example.com/private/a")["Cookie"] == "sess=x1"


def test_cookie_file_is_private_and_cleaned_up(tmp_path):
    a = SiteLogin("x", ["example.com"], cookies=parse_cookies(TXT, ["example.com"])[0])
    p = a.cookie_file(tmp_path)
    assert p.read_text().startswith("# Netscape") and (p.stat().st_mode & 0o777) == 0o600
    a.cleanup()
    assert not p.exists()
    assert SiteLogin("y", ["a.com"]).cookie_file(tmp_path) is None


@pytest.fixture
def env(tmp_path, clip, monkeypatch):  # noqa: F811
    seen = []

    class Recording(FakeSource):
        def resolve(self, url, quality, work_dir, auth=None):
            seen.append(auth)
            if auth:
                auth.cookie_file(work_dir)   # like yt-dlp: a temp file the pipeline must delete
            return super().resolve(url, quality, work_dir)
    monkeypatch.setattr(pipeline_mod, "source_for", lambda url: Recording(clip))
    FakeSource.est_size = None
    with TestClient(create_app(Config(data_dir=tmp_path / "data"))) as c:
        e = Env(c)
        e.seen = seen
        yield e


def add(e, who, **kw):
    body = {"name": "Site", "domains": "example.test", "cookies": "SID=1", **kw}
    return e.req(who, "post", "/api/site-logins", json=body)


def test_api_secrets_stay_write_only_and_permissions(env):
    e = env
    r = add(e, "kid", name="Mine", username="kid", password="secret-pw", cookies="SID=sss; X=y")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["cookies_count"] == 2 and j["has_password"] and j["username"] == "kid" and j["mine"]
    assert "secret-pw" not in r.text and "sss" not in r.text
    lid = j["id"]
    listed = e.req("kid", "get", "/api/site-logins")
    assert [x["name"] for x in listed.json()] == ["Mine"] and "secret-pw" not in listed.text
    # others can't see or change it
    assert e.req("bob", "get", "/api/site-logins").json() == []
    assert e.req("bob", "patch", f"/api/site-logins/{lid}", json={"name": "x"}).status_code == 404
    assert e.req("bob", "delete", f"/api/site-logins/{lid}").status_code == 404
    # only admins share
    assert add(e, "kid", shared=True).status_code == 403
    s = add(e, "admin", name="Everyone", shared=True).json()
    assert [x["name"] for x in e.req("bob", "get", "/api/site-logins").json()] == ["Everyone"]
    assert e.req("bob", "patch", f"/api/site-logins/{s['id']}", json={"name": "x"}).status_code == 404
    # patch: leaving secrets out keeps them, clear_* removes
    p = e.req("kid", "patch", f"/api/site-logins/{lid}", json={"name": "Renamed", "username": "k2"}).json()
    assert p["name"] == "Renamed" and p["has_password"] and p["cookies_count"] == 2
    p = e.req("kid", "patch", f"/api/site-logins/{lid}", json={"clear_password": True, "cookies": "A=1"}).json()
    assert not p["has_password"] and p["cookies_count"] == 1
    assert add(e, "kid", cookies="garbage").status_code == 400
    assert add(e, "kid", cookies="", username="").status_code == 400
    assert add(e, "kid", domains="nope").status_code == 400
    assert e.req("kid", "delete", f"/api/site-logins/{lid}").json() == {"ok": True}


def test_matching_own_first_then_shared_longest_domain(env):
    e = env
    db = e.c.app.state.svc.db
    add(e, "admin", name="Shared", domains="example.test", shared=True)
    add(e, "kid", name="Kid broad", domains="example.test")
    add(e, "kid", name="Kid video", domains="video.example.test")
    add(e, "bob", name="Bob", domains="other.test")
    kid, bob = e.ids["kid"], e.ids["bob"]
    assert sitelogins.for_url(db, "https://www.video.example.test/x", kid).name == "Kid video"
    assert sitelogins.for_url(db, "https://example.test/x", kid).name == "Kid broad"
    assert sitelogins.for_url(db, "https://example.test/x", bob).name == "Shared"
    assert sitelogins.for_url(db, "https://example.test/x", None).name == "Shared"   # guest
    assert sitelogins.for_url(db, "https://other.test/x", kid) is None                 # bob's is never used for kid
    assert sitelogins.for_url(db, "https://notexample.test/x", kid) is None


def test_download_uses_the_senders_sign_in_and_deletes_the_cookie_file(env):
    e = env
    add(e, "kid", name="Kid", domains="example.test")
    v = e.submit("kid", 1)
    assert v["status"] == "done"
    auth = e.seen[-1]
    assert auth and auth.name == "Kid" and auth.temp_files == []
    cache = e.c.app.state.svc.cfg.cache_dir
    assert not list(Path(cache).glob("cookies-*"))
    e.submit("bob", 2)
    assert e.seen[-1] is None


def test_ytdlp_gets_cookies_and_password(monkeypatch, tmp_path):
    seen = {}

    class FakeYDL:
        def __init__(self, opts):
            seen.update(opts)
            seen["cookie_text"] = Path(opts["cookiefile"]).read_text()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            return {"id": "v1", "title": "T", "extractor_key": "Youtube", "webpage_url": url,
                    "requested_formats": [{"format_id": "18", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a"}]}

        def sanitize_info(self, info):
            return info
    monkeypatch.setattr(ytdlp.yt_dlp, "YoutubeDL", FakeYDL)
    a = SiteLogin("YT", ["youtube.com"], cookies=parse_cookies(TXT, ["youtube.com"])[0], username="me", password="pw")
    r = ytdlp.YtDlpSource().resolve("https://www.youtube.com/watch?v=v1", Quality(), str(tmp_path), auth=a)
    assert seen["username"] == "me" and seen["password"] == "pw" and "SID\tabc" in seen["cookie_text"]
    cmd = r.inputs[0].cmd
    assert cmd[cmd.index("--cookies") + 1] == seen["cookiefile"] and r.temp_files
    a.cleanup()
    assert not Path(seen["cookiefile"]).exists()


def test_ytdlp_error_names_the_sign_in(monkeypatch, tmp_path):
    class Failing:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False):
            raise ytdlp.yt_dlp.utils.DownloadError("ERROR: Sign in to confirm your age")
    monkeypatch.setattr(ytdlp.yt_dlp, "YoutubeDL", Failing)
    with pytest.raises(ytdlp.SourceError, match="using sign-in 'YT'"):
        ytdlp.YtDlpSource().resolve("https://youtube.com/watch?v=1", Quality(), str(tmp_path),
                                    auth=SiteLogin("YT", ["youtube.com"], cookies=parse_cookies("A=1", ["youtube.com"])[0]))


def test_direct_source_sends_cookie_and_authorization(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        class R: stdout = '{"streams": [], "format": {"duration": "5"}}'
        return R()
    monkeypatch.setattr(direct.subprocess, "run", fake_run)
    a = SiteLogin("Files", ["files.test"], cookies=parse_cookies("tok=9", ["files.test"])[0], username="u", password="p")
    r = direct.DirectSource().resolve("https://files.test/a.mp4", Quality(), str(tmp_path), auth=a)
    assert r.inputs[0].headers == {"Cookie": "tok=9", "Authorization": "Basic dTpw"}
    hdr = calls[0][calls[0].index("-headers") + 1]
    assert "Cookie: tok=9\r\n" in hdr and "Authorization: Basic dTpw\r\n" in hdr


def test_direct_source_error_does_not_reveal_the_sign_in(tmp_path):
    a = SiteLogin("Files", ["files.invalid"], cookies=parse_cookies("tok=TOPSECRET", ["files.invalid"])[0],
                  username="u", password="PASSWORD1")
    with pytest.raises(direct.SourceError) as e:
        direct.DirectSource().resolve("https://files.invalid/a.mp4", Quality(), str(tmp_path), auth=a)
    msg = str(e.value)
    assert "using sign-in 'Files'" in msg and "TOPSECRET" not in msg and a.basic_auth().split()[1] not in msg


def test_cookie_count_is_per_cookie_not_per_domain():
    body, n = parse_cookies("a=1; b=2", ["one.test", "two.test"])
    assert n == 2 and sitelogins.count_cookies(body) == 2


def test_testing_a_sign_in_never_sends_it_to_another_site(env, monkeypatch):
    from ctv.api import sitelogins as api_mod
    called = []
    monkeypatch.setattr(api_mod, "source_for", lambda url: called.append(url))
    s = add(env, "admin", name="Everyone", shared=True, username="admin", password="admin-site-pw").json()
    r = env.req("bob", "post", f"/api/site-logins/{s['id']}/test", params={"url": "https://elsewhere.test/x.mp4"})
    assert r.status_code == 400 and "not on the sign-in's sites" in r.json()["detail"] and called == []
