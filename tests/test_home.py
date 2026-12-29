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


def test_mobile_and_desktop(home, monkeypatch, browser_page):
    monkeypatch.setattr(captions, "languages", lambda url: [{"code": "hu", "name": "Hungarian"}])

    async def retrieve(url, language):
        return "WEBVTT", "1"

    monkeypatch.setattr(captions, "retrieve", retrieve)
    h = home
    watch.started(h.db, h.uid, h.ids[0])
    watch.save_position(h.db, h.uid, h.ids[0], 95)
    h.s.player.session(h.tid).queue = h.ids[1:]
    page = browser_page
    page.goto("http://testserver/")
    page.locator("[data-resume]").wait_for()
    assert page.is_visible("#send-sum") and "Room" in page.inner_text("#send-sum")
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


@pytest.fixture
def browser_page(home):
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("CTV_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, reduced_motion="reduce")
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def route(r):
            req = r.request
            if req.url.endswith("/api/events"):
                return r.fulfill(status=204)
            response = home.c.request(req.method, req.url, content=req.post_data_buffer,
                                      headers={"content-type": "application/json"})
            r.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))

        page.route("**/*", route)
        yield page
        browser.close()
        assert not errors, errors


def test_responsive_navigation(home, browser_page):
    h, page = home, browser_page
    vid = h.ids[0]
    h.db.update("videos", vid, {"title": "Long" * 100, "thumb": "missing.jpg"})
    watch.started(h.db, h.uid, vid)
    watch.save_position(h.db, h.uid, vid, 95)
    h.s.player.session(h.tid).queue = [vid, h.ids[1]]
    page.goto("http://testserver/")
    page.wait_for_selector(".feature")
    page.tap("#send-more")
    page.wait_for_selector("#send-tv")
    page.tap("#send-more")
    page.tap(".feature .card-menu")
    page.tap("#video-actions [value=later]")
    page.wait_for_selector("[data-removebtn]")
    page.tap("#nav-more")
    page.tap("[data-tab=later]")
    page.wait_for_selector("#tab-later article")
    page.tap("#nav-more")
    page.tap("[data-tab=history]")
    page.wait_for_selector("#tab-history article")
    page.tap("#nav-more")
    page.tap("[data-tab=subscriptions]")
    page.wait_for_selector("#follow")
    page.tap("#np-title")
    page.wait_for_selector("body.remote .qi")
    page.tap("[data-qclear]")
    page.keyboard.press("Escape")
    assert page.locator(".qi").count() == 2

    overflow = []

    def check(view):
        if page.evaluate("document.documentElement.scrollWidth > innerWidth"):
            overflow.append((width, view, page.evaluate("""Array.from(document.querySelectorAll('body *'))
                .filter(e => e.getBoundingClientRect().right > innerWidth + 1)
                .slice(0,5).map(e => e.id || e.className || e.tagName)""")))

    for width in (320, 390, 768, 1024, 1440, 1920):
        page.set_viewport_size({"width": width, "height": 850})
        for tab in ("remote", "home", "library", "settings"):
            page.evaluate("name => location.hash = name", tab)
            page.wait_for_selector("body.remote" if tab == "remote" else "#tab-" + tab)
            if tab == "home":
                page.wait_for_selector(".feature")
            if tab == "library":
                if page.is_visible("#tb-more") and page.get_attribute("#tb-more", "aria-expanded") == "false":
                    page.tap("#tb-more")
                if not page.is_visible("#filters"):
                    page.tap("#filters-toggle")
                page.wait_for_selector("#filters")
            if tab == "settings":
                for section in ("Playback", "Library", "Storage", "TVs", "Users", "Updates", "Backup", "Advanced"):
                    page.click(f'[data-section="{section}"]')
                    check(section)
            check(tab)
            if tab == "remote":
                assert page.locator(".queue-title").first.bounding_box()["height"] < 50
    assert not overflow, overflow
    page.click("#collapse")
    page.reload()
    page.wait_for_selector("body.compact #sections")
    page.keyboard.press("/")
    assert page.evaluate("document.activeElement.id") == "q"
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.matches(':focus-visible')")
    assert page.locator(".card").first.evaluate("e => getComputedStyle(e).transitionDuration") == "0s"
    page.locator(".card-menu:visible").first.press("Enter")
    page.wait_for_selector("#video-actions")
    page.keyboard.press("Escape")
    page.click("#view-list")
    page.locator("tr.item .item-title").first.press("Enter")
    page.wait_for_selector("#drawer")
    page.click("#drawer summary:text('More playback options')")
    assert page.is_visible("[data-d=next]")
    page.keyboard.press("Escape")
    page.click("#view-tree")
    page.locator(".tnode .item-title").first.press("Enter")
    page.wait_for_selector(".tnode [aria-expanded=false]")


def test_library_sizes_and_roles(home, browser_page):
    h, page = home, browser_page
    h.c.put("/api/settings", json={"guest_access": True})
    creds = {"username": "member", "password": "password"}
    assert h.c.post("/api/users", json=creds).is_success
    h.c.cookies.clear()
    h.db.run("DELETE FROM videos")
    page.goto("http://testserver/#settings")
    page.wait_for_selector("body[data-role=guest] #empty")
    page.tap("#nav-more")
    for selector in ("#send", "[data-tab=later]", "[data-tab=settings]"):
        assert not page.is_visible(selector)
    page.tap("#nav-more")
    page.route(f"**/api/player/{h.tid}", lambda r: r.fulfill(json={"tv_id": h.tid, "online": False}))
    page.tap("#mobile-nav [data-goto=remote]")
    page.wait_for_selector("body.remote #np-play:disabled")
    page.wait_for_selector("#np-state:text('Offline')")
    assert not page.is_visible("#np-off")
    assert h.c.post("/api/auth/login", json=creds).is_success
    for i in range(215):
        h.db.insert("videos", dict(url=f"https://example.org/{i}", title=f"Video {i}",
                                   status="done", duration=300, created_at=now()))
    page.goto("http://testserver/?member#library")
    page.wait_for_selector("body[data-role=user] .card")
    page.tap("#nav-more")
    assert page.is_visible("[data-tab=later]")
    assert not page.is_visible("[data-tab=settings]")
    page.tap("#nav-more")
    page.evaluate("scrollTo(0, document.body.scrollHeight)")
    page.wait_for_function("document.querySelectorAll('.card').length === 215")
    page.fill("#q", "Video 214")
    page.wait_for_function("document.querySelectorAll('.card').length === 1")
    page.once("dialog", lambda dialog: dialog.accept("A saved search"))
    page.select_option("#view-pick", "save")
    page.wait_for_selector("#view-pick option:text('A saved search')", state="attached")
    page.tap("#nav-more")
    page.tap("[data-tab=history]")
    page.wait_for_selector("#tab-history .empty")
    page.tap("#mobile-nav [data-goto=library]")
    assert page.input_value("#q") == "Video 214"
    assert page.inner_text("#view-pick option:checked") == "A saved search"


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


def test_tap_near_the_checkbox_selects(home, browser_page):
    page = browser_page
    page.goto("http://testserver/")
    page.click("#mobile-nav [data-goto=library]")
    card = page.locator("#library .card").first
    media = card.locator(".media")
    selected = page.locator("#library .card.sel")
    media.wait_for()

    def tap(x, y):
        media.tap(position={"x": x, "y": y})

    tap(45, 45)   # beside the 24 px checkbox
    assert selected.count() == 1 and page.locator("#bulk-count").inner_text() == "1 selected"
    assert not page.locator("#drawer").is_visible()
    tap(45, 45)
    assert selected.count() == 0
    tap(20, 20)   # the checkbox itself toggles once
    assert selected.count() == 1
    tap(20, 20)
    assert selected.count() == 0
    tap(100, 75)  # elsewhere: the details
    page.locator("#drawer").wait_for(state="visible")
    assert selected.count() == 0


def test_is_not_switches(home, browser_page):
    h, page = home, browser_page
    for vid, ch in zip(h.ids, ("Ann", "Ann", "Bob", "")):
        h.db.update("videos", vid, {"channel": ch})
    pl = h.c.post("/api/playlists", json={"name": "List"}).json()["id"]
    h.c.post("/api/videos/bulk", json={"action": "playlist", "ids": h.ids[:1], "playlist_id": pl})
    page.set_viewport_size({"width": 1300, "height": 800})
    page.goto("http://testserver/#library")
    page.click("#filters-toggle")
    page.wait_for_selector("#f-playlist option:nth-child(2)", state="attached")

    def shows(n):
        page.wait_for_function("n => document.querySelectorAll('#library .card').length === n", arg=n)

    shows(4)
    switch = page.locator("[data-not=channel]")
    switch.click()                              # nothing chosen yet: only the switch changes
    assert switch.inner_text() == "is not" and not page.is_visible("#filter-count")
    page.select_option("#f-channel", "Ann")
    shows(2)
    assert page.inner_text("#filter-count") == "1"
    page.reload()
    shows(2)
    page.click("#filters-toggle")
    page.wait_for_function("document.querySelector('#f-channel').value === 'Ann'")
    assert switch.inner_text() == "is not" and switch.get_attribute("aria-pressed") == "true"
    switch.click()
    page.wait_for_function("!JSON.parse(localStorage['ctv.view']).filters.not_channel")
    assert switch.inner_text() == "is" and page.input_value("#f-channel") == "Ann"
    page.click("#filters-clear")
    shows(4)
    page.select_option("#f-playlist", str(pl))
    shows(1)
    assert page.is_visible("#pl-bar") and page.input_value("#sort") == "position"
    page.click("[data-not=playlist]")
    shows(3)
    assert not page.is_visible("#pl-bar") and page.input_value("#sort") == "added"
    page.click("#filters-clear")
    shows(4)
    assert page.inner_text("[data-not=playlist]") == "is"


def test_folder_chip_switches_to_not(home, browser_page):
    h, page = home, browser_page
    for vid, folder in zip(h.ids, ("cook", "cook/gr", "cooking", "")):
        h.db.update("videos", vid, {"folder": folder})
    page.set_viewport_size({"width": 1300, "height": 800})
    page.goto("http://testserver/#library")

    def shows(n):
        page.wait_for_function("n => document.querySelectorAll('#library .card').length === n", arg=n)

    shows(4)
    if not page.is_visible("#tree"):
        page.click("#tree-toggle")
    page.click("#tree [data-side=folder][data-v=cook] .tname")
    shows(2)
    page.click("#filters-toggle")
    chip = page.locator("#folder-tree-chip")
    chip.click(position={"x": 20, "y": 8})
    shows(2)
    page.wait_for_function("JSON.parse(localStorage['ctv.view']).filters.not_folder_tree === 'cook'")
    assert chip.inner_text().startswith("not") and page.locator("#tree .active").count() == 0
    page.click("#tree [data-side=folder][data-v=cooking] .tname")   # a click in the tree shows that place
    shows(1)
    chip.click(position={"x": 20, "y": 8})
    shows(3)
    page.click("[data-ft-rm]")
    shows(4)
    assert not chip.is_visible()
