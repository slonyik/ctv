import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ctv import automation, captions, watch
from ctv.config import Config
from ctv.db import now
from ctv.main import create_app
from test_trim import FakeTv


@pytest.fixture
def home(tmp_path, signin):
    with TestClient(create_app(Config(data_dir=tmp_path))) as c:
        uid = signin(c)["id"]
        s = c.app.state.svc
        db = s.db
        tid = db.insert("tvs", {"name": "Room"})
        tv = FakeTv()
        tv.reqs = []
        async def record(req):
            tv.reqs.append(req)
            await FakeTv.play(tv, req)
        tv.play = record
        s.player._targets[tid] = tv
        ids = []
        for i in range(4):
            path = f"{i}.mp4"
            (tmp_path / "media" / path).write_bytes(b"test")
            ids.append(db.insert("videos", dict(url=f"https://example.org/{i}", title=f"Test {i}",
                                               status="done", duration=300, created_at=now(), path=path)))
        yield SimpleNamespace(c=c, uid=uid, s=s, db=db, ids=ids, tv=tv, tid=tid)


def test_lists(home):
    h = home
    a, b, c, d = h.ids
    for vid, pos in zip(h.ids, [31, 30, 270, 40]):
        watch.started(h.db, h.uid, vid)
        watch.save_position(h.db, h.uid, vid, pos)
    h.db.update("videos", d, {"play_start": 42})
    url = "/api/videos?resumable=true"
    assert [v["id"] for v in h.c.get(url).json()["items"]] == [a]
    assert h.c.post(f"/api/videos/{a}/dismiss").is_success
    assert h.c.get(url).json()["total"] == 0
    assert watch.position(h.db, h.uid, a) == 31
    watch.started(h.db, h.uid, a)
    assert h.c.get(url).json()["total"] == 1
    later = f"/api/videos/{b}/later"
    assert h.c.put(later).is_success
    assert h.c.get("/api/videos?later=true").json()["total"] == 1
    assert h.c.delete(later).is_success
    assert h.c.get("/api/videos?later=true").json()["total"] == 0


def test_queue_snapshot(home):
    h = home
    a, b, c, d = h.ids
    player = f"/api/player/{h.tid}"
    assert h.c.post(f"{player}/play/{a}").is_success
    session = h.s.player.session(h.tid)
    session.queue = [b, c, d]
    assert h.c.post(f"{player}/queue/next/{d}").json()["queue"] == [d, b, c]
    url = player + "/queue/order"
    change = {"expected": [d, b, c], "order": [c, b, d]}
    assert h.c.put(url, json=dict(change, order=[a, b, c])).status_code == 400
    assert h.c.put(url, json=change).is_success
    assert h.c.put(url, json=change).status_code == 409
    assert session.current == a and session.queue == [c, b, d]


def test_cleanup(home):
    h = home
    a, b, c, d = h.ids
    h.db.run("UPDATE videos SET completed_at='2024-01-01'")
    automation.cleanup(h.s.jobs)
    assert h.db.video(a)
    h.db.set_settings({"completed_days": 10})
    h.db.update("videos", b, {"pinned": 1})
    h.s.player.session(h.tid).queue = [c]
    h.c.put(f"/api/videos/{d}/later")
    automation.cleanup(h.s.jobs)
    assert not h.db.video(a)
    assert all(h.db.video(v) for v in (b, c, d))


def test_feeds(home, monkeypatch):
    h = home
    items = [{"url": "https://example.org/old", "title": "Old"}]
    monkeypatch.setattr(automation, "discover", lambda url: ("Feed", items))
    sent = []
    monkeypatch.setattr(h.s.jobs, "submit", lambda url, **kw: sent.append(url))
    sid = h.c.post("/api/subscriptions", json={"url": "https://example.org/videos", "auto": True}).json()["id"]
    row = h.c.get("/api/subscriptions").json()[0]
    assert row["id"] == sid and row["entries"] == items and not sent
    items.append({"url": "https://example.org/new", "title": "New"})
    for _ in range(2):
        h.c.portal.call(automation.refresh, h.s, row)
    assert sent == ["https://example.org/new"]
    assert h.c.delete(f"/api/subscriptions/{sid}").is_success
    assert h.c.get("/api/subscriptions").json() == []


def test_captions(home, monkeypatch):
    async def retrieve(url, language):
        return "WEBVTT", "1"
    monkeypatch.setattr(captions, "retrieve", retrieve)
    monkeypatch.setattr(captions, "languages", lambda url: [{"code": "en"}])
    h = home
    vid = h.ids[0]
    url = f"/api/videos/{vid}/captions"
    assert h.c.get(url).json() == [{"code": "en"}]
    assert h.c.put(url + "?language=en").is_success
    assert h.c.get(f"/captions/{vid}.vtt").text == "WEBVTT"
    assert h.c.post(f"/api/player/{h.tid}/play/{vid}").is_success
    assert h.tv.reqs[-1].caption_url.endswith(f"/captions/{vid}.srt")
    h.db.update("videos", vid, {"private": 1, "media_key": "test-key", "owner_id": h.uid})
    h.c.cookies.clear()
    assert h.c.get(f"/captions/{vid}.vtt").status_code == 404
    assert h.c.get(f"/captions/p/test-key/{vid}.srt").text == "1"


def test_mobile_and_desktop(home, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(captions, "languages", lambda url: [{"code": "hu", "name": "Hungarian"}])

    async def retrieve(url, language):
        return "WEBVTT", "1"

    monkeypatch.setattr(captions, "retrieve", retrieve)
    h = home
    watch.started(h.db, h.uid, h.ids[0])
    watch.save_position(h.db, h.uid, h.ids[0], 95)
    h.s.player.session(h.tid).queue = h.ids[1:]
    with pw.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("CTV_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def route(r):
            req = r.request
            if req.url.endswith("/api/events"):
                return r.fulfill(status=204)
            response = h.c.request(req.method, req.url, content=req.post_data_buffer,
                                   headers={"content-type": "application/json"})
            r.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))

        page.route("**/*", route)
        page.goto("http://testserver/")
        page.locator("[data-resume]").wait_for()
        assert "Room" in page.inner_text("#send-sum")
        page.locator("[data-addbtn]").first.click()
        page.locator("[data-removebtn]").wait_for()
        page.click("[data-resumebtn]")
        page.locator("[data-resume]").wait_for(state="hidden")
        page.click("#mobile-nav [data-goto=remote]")
        page.locator(".skip").first.wait_for()
        page.locator("[data-move='1']").first.click()
        page.wait_for_selector(".qi:first-of-type [data-qplay='3']")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.click("#remote-head [data-goto=home]")
        page.click("#nav-more")
        page.click("[data-tab=settings]")
        page.click("#diagnostics summary")
        page.locator("#health-result h3").first.wait_for()
        page.set_viewport_size({"width": 1300, "height": 800})
        page.click("[data-tab=library]")
        page.locator(".card").first.wait_for()
        page.locator(".card .info").first.click()
        page.click("[data-d=captions]")
        page.click("#caption-picker button[value=save]")
        page.locator("#drawer video track[srclang=hu]").wait_for(state="attached")
        assert not errors, errors
        browser.close()


def test_personal_lists_and_private_queue(home):
    h = home
    a, b, *_ = h.ids
    watch.started(h.db, h.uid, a)
    watch.save_position(h.db, h.uid, a, 95)
    assert h.c.put(f"/api/videos/{a}/later").is_success
    h.db.update("videos", b, {"private": 1, "media_key": "test-key", "owner_id": h.uid})
    account = {"username": "viewer", "password": "other-pass"}
    assert h.c.post("/api/users", json=account).is_success
    h.c.cookies.clear()
    assert h.c.post("/api/auth/login", json=account).is_success
    for key in ["later", "resumable"]:
        assert h.c.get(f"/api/videos?{key}=true").json()["total"] == 0
    assert h.c.put(f"/api/videos/{b}/later").status_code == 404
    assert h.c.post(f"/api/player/{h.tid}/queue/next/{b}").status_code == 404
    assert h.c.get(f"/api/videos/{b}/captions").status_code == 404
    assert h.c.get("/api/diagnostics").status_code == 403


def test_completion_requires_known_end_and_replay_clears_it(home):
    h = home
    session = h.s.player.session(h.tid)
    vid = h.ids[0]
    for pos, expected in [(10, False), (285, True)]:
        session.current = vid
        session.user_id = h.uid
        watch.save_position(h.db, h.uid, vid, pos)
        h.s.player._finish_current(session)
        assert bool(h.db.video(vid)["completed_at"]) == expected
    assert h.c.post(f"/api/player/{h.tid}/play/{vid}").is_success
    assert h.db.video(vid)["completed_at"] is None


def test_cleanup_spares_what_a_start_timer_will_play(home):
    import json, time
    h = home
    a, b, c, d = h.ids
    h.db.run("UPDATE videos SET completed_at='2024-01-01'")
    h.db.set_settings({"completed_days": 10})
    pl = h.db.insert("playlists", {"name": "Tonight", "created_at": now()})
    h.db.insert("playlist_items", {"playlist_id": pl, "video_id": c, "position": 1})
    for row in ({"video_ids": json.dumps([b])}, {"playlist_id": pl}):
        h.db.insert("timers", {"tv_id": h.tid, "kind": "start", "fire_at": time.time() + 3600, "created_at": now(), **row})
    automation.cleanup(h.s.jobs)
    assert not h.db.video(a) and not h.db.video(d)
    assert h.db.video(b) and h.db.video(c)


def test_feed_entry_that_fails_does_not_block_newer_ones(home, monkeypatch):
    h = home
    items = [{"url": "https://example.org/old", "title": "Old"}]
    monkeypatch.setattr(automation, "discover", lambda url: ("Feed", items))
    sent = []
    def submit(url, **kw):
        if url.endswith("bad"):
            raise RuntimeError("unsupported")
        sent.append(url)
    monkeypatch.setattr(h.s.jobs, "submit", submit)
    h.c.post("/api/subscriptions", json={"url": "https://example.org/videos", "auto": True})
    row = h.c.get("/api/subscriptions").json()[0]
    items[:0] = [{"url": "https://example.org/new", "title": "New"}, {"url": "https://example.org/bad", "title": "Bad"}]
    h.c.portal.call(automation.refresh, h.s, row)          # newest first: "bad" is older than "new"
    assert sent == ["https://example.org/new"]
    assert "Bad" in h.c.get("/api/subscriptions").json()[0]["error"]
    h.c.portal.call(automation.refresh, h.s, row)          # not tried again, nothing sent twice
    assert sent == ["https://example.org/new"]


def test_video_the_tv_never_starts_stops_being_current(home, monkeypatch):
    import time
    from ctv import player as player_mod
    monkeypatch.setattr(player_mod, "POLL_SECONDS", 0.1)
    monkeypatch.setattr(player_mod, "NEVER_STARTED_SECONDS", 0.5)
    h = home
    a, b, c, d = h.ids
    async def take_but_never_play(req):   # accepts the URL, stays STOPPED (a format it can't play)
        h.tv.reqs.append(req)
    h.tv.play = take_but_never_play
    player = f"/api/player/{h.tid}"
    assert h.c.post(f"{player}/play/{a}").is_success
    session = h.s.player.session(h.tid)
    assert session.current == a and h.s.player._busy(a)
    time.sleep(1.2)
    assert session.current is None and not h.s.player._busy(a)
    assert h.c.post(f"{player}/queue/next/{b}").is_success   # an idle TV starts it at once
    assert session.current == b and h.tv.reqs[-1].url.endswith(f"/{b}.mp4")


def test_page_modules_are_revalidated(home):
    # app.js has a ?v= stamp but imports home.js/queue.js without one: browsers must check them for a newer copy
    for name in ("app.js", "home.js", "queue.js"):
        r = home.c.get(f"/static/{name}")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
