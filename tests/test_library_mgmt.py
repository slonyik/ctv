"""Library management: bulk owner/privacy, per-user watched state, saved views, playlists, storage."""
import json
import sqlite3

from conftest import ADMIN  # noqa: F401
from test_private import clip, env  # noqa: F401  (fixtures: one app with users admin, kid and bob)

from ctv.db import DB, SCHEMA


def bulk(env, who, action, ids, **kw):
    r = env.req(who, "post", "/api/videos/bulk", json={"action": action, "ids": ids, **kw})
    return r.json() if r.status_code == 200 else r


def items(env, who, **params):
    return env.req(who, "get", "/api/videos", params=params).json()["items"]


def ids(env, who, **params):
    return [v["id"] for v in items(env, who, **params)]


# -- 1. bulk owner & privacy ------------------------------------------------------------------------
def test_bulk_private_share_and_owner(env):
    a, b = env.submit("kid", 1)["id"], env.submit("kid", 2)["id"]
    c = env.submit("bob", 3)["id"]
    r = bulk(env, "kid", "private", [a, b, c])
    assert (r["count"], r["skipped"]) == (2, 1)                      # bob's video is not kid's to change
    assert {a, b} <= set(ids(env, "kid", visibility="private")) and a not in ids(env, "bob")
    assert bulk(env, "kid", "share", [a])["count"] == 1 and a in ids(env, "bob")
    # owners: admin only; "none" filter finds videos without an owner
    assert bulk(env, "kid", "owner", [a], owner_id=env.ids["bob"]).status_code == 403
    assert bulk(env, "admin", "owner", [a, c], owner_id=0)["count"] == 2
    assert set(ids(env, "admin", owner="none")) == {a, c}
    assert ids(env, "kid", owner="none") != []                       # members can't use it: ignored, not an error
    assert set(ids(env, "kid", owner="me")) == {b}
    # a private video needs an owner: the reason is reported
    r = bulk(env, "admin", "owner", [b], owner_id=0)
    assert r["count"] == 0 and r["skipped"] == 1 and "share it first" in r["errors"][0]
    assert bulk(env, "admin", "owner", [a], owner_id=env.ids["bob"])["count"] == 1
    assert set(ids(env, "bob", owner="me")) == {a}
    # private space full: skipped with the reason
    env.req("admin", "patch", f"/api/users/{env.ids['bob']}", json={"private_quota_mb": 0})
    r = bulk(env, "bob", "private", [a])
    assert r["count"] == 0 and "Not enough private space" in r["errors"][0]
    owners = {o["username"]: o["n"] for o in env.req("admin", "get", "/api/facets").json()["owners"]}
    assert owners["bob"] == 1 and "owners" not in env.req("kid", "get", "/api/facets").json()


# -- 2. per-user watched state ----------------------------------------------------------------------
class FakeTarget:
    capabilities = frozenset()

    def __init__(self):
        self.seeks = []

    async def play(self, req): pass
    async def seek(self, s): self.seeks.append(s)
    async def notify(self, m): pass
    async def stop(self): pass
    async def status(self): return {"state": "STOPPED"}
    async def close(self): pass


def tv(env):
    pm = env.app.state.svc.player
    tv_id = env.app.state.svc.db.insert("tvs", {"name": "Test TV"})
    pm._targets[tv_id] = FakeTarget()
    return pm, tv_id


def test_watched_state_is_per_user(env):
    v1, v2 = env.submit("kid", 1)["id"], env.submit("kid", 2)["id"]
    pm, tv_id = tv(env)
    assert env.req("kid", "post", f"/api/player/{tv_id}/play/{v1}").status_code == 200
    pm._save_position(pm.session(tv_id), 100.0)
    assert ids(env, "kid", watched="true") == [v1] and ids(env, "bob", watched="true") == []
    assert set(ids(env, "bob", watched="false")) == {v1, v2}
    me = env.req("kid", "get", f"/api/videos/{v1}").json()
    assert (me["my_play_count"], me["my_resume_position"]) == (1, 100.0)
    bob = env.req("bob", "get", f"/api/videos/{v1}").json()
    assert (bob["my_play_count"], bob["my_resume_position"], bob["play_count"]) == (0, 0, 1)   # totals stay
    assert bob["plays"][0]["user"] == "kid"
    # sorting and "watched by anyone"
    assert ids(env, "bob", sort="plays")[0] in (v1, v2)
    assert ids(env, "bob", watched="anyone") == [v1] and ids(env, "bob", watched="nobody") == [v2]
    # the queue keeps its viewer when it advances; adding to it while it plays doesn't take it over
    pm.session(tv_id).status = {"state": "PLAYING"}
    assert bulk(env, "bob", "queue", [v2], tv_id=tv_id)["count"] == 1
    assert pm.session(tv_id).user_id == env.ids["kid"]
    # marking
    assert bulk(env, "bob", "watched", [v1, v2])["count"] == 2
    assert set(ids(env, "bob", watched="true")) == {v1, v2}
    assert bulk(env, "kid", "unwatched", [v1])["count"] == 1
    me = env.req("kid", "get", f"/api/videos/{v1}").json()
    assert (me["my_play_count"], me["my_resume_position"]) == (0, 0)
    # guests see the totals
    env.req("admin", "put", "/api/settings", json={"guest_access": True})
    assert items(env, None, sort="plays")[0]["my_play_count"] == 1
    assert bulk(env, None, "watched", [v1]).status_code == 401


def test_migration_gives_every_user_the_old_shared_state(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    for script in SCHEMA[:4]:
        con.executescript(script)
    con.execute("PRAGMA user_version=4")
    for i, name in enumerate(("a", "b"), 1):
        con.execute("INSERT INTO users (id, username, password_hash, api_token, created_at) VALUES (?, ?, '', ?, '')", [i, name, name])
    con.execute("INSERT INTO videos (id, url, created_at, play_count, last_played_at, resume_position) VALUES (1, 'u', '', 3, '2026-01-01', 50)")
    con.execute("INSERT INTO videos (id, url, created_at) VALUES (2, 'u2', '')")
    con.commit()
    con.close()
    db = DB(path)
    rows = db.all("SELECT * FROM user_videos ORDER BY user_id")
    assert [(r["user_id"], r["video_id"], r["play_count"], r["resume_position"]) for r in rows] == [(1, 1, 3, 50), (2, 1, 3, 50)]


# -- 3. saved views ---------------------------------------------------------------------------------
def test_saved_views(env):
    params = {"q": "clip", "filters": {"watched": "false"}, "sort": "title", "order": "asc", "group": "", "view": "list"}
    r = env.req("kid", "post", "/api/views", json={"name": "  Kids  unwatched ", "params": params}).json()
    assert r["name"] == "Kids unwatched"
    again = env.req("kid", "post", "/api/views", json={"name": "Kids unwatched", "params": {**params, "sort": "added"}}).json()
    assert again["id"] == r["id"]                                    # same name: replaced
    views = env.req("kid", "get", "/api/views").json()
    assert len(views) == 1 and views[0]["params"]["sort"] == "added"
    assert env.req("bob", "get", "/api/views").json() == []          # personal
    assert env.req("bob", "delete", f"/api/views/{r['id']}").status_code == 404
    assert env.req("kid", "post", "/api/views", json={"name": " ", "params": {}}).status_code == 400
    assert env.req("kid", "delete", f"/api/views/{r['id']}").status_code == 200
    assert env.req(None, "get", "/api/views").status_code == 401


# -- 4. playlists -----------------------------------------------------------------------------------
def test_playlists(env):
    v = [env.submit("kid", n)["id"] for n in (1, 2, 3)]
    secret = env.submit("kid", 4, private=True)["id"]
    pl = env.req("kid", "post", "/api/playlists", json={"name": "Evening"}).json()
    r = bulk(env, "kid", "playlist", [v[2], v[0], secret, v[1]], playlist_id=pl["id"])
    assert (r["count"], r["skipped"]) == (4, 0)
    assert bulk(env, "kid", "playlist", [v[0]], playlist_id=pl["id"])["count"] == 0          # already in it
    order = lambda who: ids(env, who, playlist=pl["id"], sort="position", order="asc")      # noqa: E731
    assert order("kid") == [v[2], v[0], secret, v[1]]
    assert order("bob") == [v[2], v[0], v[1]]                        # private video: only for kid and admins
    # reorder: v[1] to the front, v[2] to the end
    env.req("kid", "post", f"/api/playlists/{pl['id']}/move", json={"video_id": v[1], "before_id": v[2]})
    env.req("kid", "post", f"/api/playlists/{pl['id']}/move", json={"video_id": v[2], "before_id": None})
    assert order("kid") == [v[1], v[0], secret, v[2]]
    # playing "everything matching" follows the playlist order
    pm, tv_id = tv(env)
    body = {"action": "browser", "filter": {"playlist": pl["id"]}, "sort": "position", "order": "asc"}
    assert env.req("bob", "post", "/api/videos/bulk", json=body).json()["ids"] == [v[1], v[0], v[2]]
    # only the owner (or an admin) changes it; everyone sees it
    lists = {p["id"]: p for p in env.req("bob", "get", "/api/playlists").json()}
    assert lists[pl["id"]]["n"] == 3 and not lists[pl["id"]]["can_change"]
    assert env.req("kid", "get", "/api/playlists").json()[0]["n"] == 4
    assert bulk(env, "bob", "playlist", [v[0]], playlist_id=pl["id"]).status_code == 403
    assert env.req("bob", "patch", f"/api/playlists/{pl['id']}", json={"name": "x"}).status_code == 403
    assert env.req("admin", "patch", f"/api/playlists/{pl['id']}", json={"name": "Late"}).status_code == 200
    assert env.req("kid", "post", f"/api/playlists/{pl['id']}/remove", json={"ids": [v[0]]}).json()["count"] == 1
    # deleting a video removes it from playlists; deleting the playlist keeps the videos
    env.req("kid", "delete", f"/api/videos/{v[1]}")
    assert order("kid") == [secret, v[2]]
    assert env.req("kid", "delete", f"/api/playlists/{pl['id']}").status_code == 200
    assert v[2] in ids(env, "kid")
    assert env.req("kid", "get", "/api/facets").json()["playlists"] == []


def test_is_not_filters_keep_private_videos_private(env):
    a, b = env.submit("kid", 1)["id"], env.submit("bob", 2)["id"]
    secret = env.submit("kid", 3, private=True)["id"]
    pl = env.req("kid", "post", "/api/playlists", json={"name": "P"}).json()["id"]
    bulk(env, "kid", "playlist", [a], playlist_id=pl)
    assert set(ids(env, "kid", not_playlist=pl)) == {b, secret} and ids(env, "bob", not_playlist=pl) == [b]
    assert set(ids(env, "kid", not_playlist=pl, sort="position")) == {b, secret}      # no playlist order to use
    assert ids(env, "kid", not_owner="me") == [b] and ids(env, "bob", not_owner="me") == [a]
    # an owner's id is for admins only: ignored for the others
    kid = str(env.ids["kid"])
    assert ids(env, "admin", not_owner=kid) == [b] and set(ids(env, "bob", not_owner=kid)) == {a, b}
    env.req("admin", "put", "/api/settings", json={"guest_access": True})
    for f in (dict(folder="x"), dict(folder_tree="x"), dict(channel="x"), dict(source="x"), dict(submitted_by="x"),
              dict(status="failed"), dict(length="0-1"), dict(owner="me"), dict(owner="none"), dict(playlist=99999)):
        params = {"not_" + k: v for k, v in f.items()}
        assert secret not in ids(env, "bob", **params), f
        assert secret not in [v["id"] for v in env.c.get("/api/videos", params=params).json()["items"]], f
    # everything matching: only what the filter shows
    body = {"action": "browser", "filter": {"not_playlist": str(pl)}}
    assert env.req("bob", "post", "/api/videos/bulk", json=body).json()["ids"] == [b]


def test_or_filters_keep_private_videos_private(env):
    a, b = env.submit("kid", 1)["id"], env.submit("bob", 2)["id"]
    secret = env.submit("kid", 3, private=True)["id"]
    pl = env.req("kid", "post", "/api/playlists", json={"name": "P"}).json()["id"]
    bulk(env, "kid", "playlist", [a, secret], playlist_id=pl)
    wide = [[{"visibility": "private"}, {"status": "done"}, {"not_channel": "x"}, {"playlist": pl}]]
    assert set(ids(env, "kid", any_of=json.dumps(wide))) == {a, b, secret}
    assert set(ids(env, "bob", any_of=json.dumps(wide))) == {a, b}
    env.req("admin", "put", "/api/settings", json={"guest_access": True})
    guest = env.c.get("/api/videos", params={"any_of": json.dumps(wide)}).json()["items"]
    assert {v["id"] for v in guest} == {a, b}
    # everything matching: only what the alternatives match, in both forms; a bad filter does nothing
    flt = [[{"playlist": str(pl)}, {"visibility": "private"}]]
    for form in (flt, json.dumps(flt)):
        body = {"action": "browser", "filter": {"any_of": form}}
        assert env.req("bob", "post", "/api/videos/bulk", json=body).json()["ids"] == [a]
    for bad in ("{", [[{"bogus": 1}]], [[{"playlist": [1]}]]):
        assert env.req("kid", "post", "/api/videos/bulk", json={"action": "delete", "filter": {"any_of": bad}}).status_code == 400
        assert env.req("kid", "get", "/api/videos", params={"any_of": json.dumps(bad)}).status_code == 400
    assert set(ids(env, "kid")) == {a, b, secret}
    view = {"filters": {"channel": "x", "any_of": flt}}
    env.req("kid", "post", "/api/views", json={"name": "Or", "params": view})
    assert [v["params"] for v in env.req("kid", "get", "/api/views").json() if v["name"] == "Or"] == [view]


# -- 5. storage -------------------------------------------------------------------------------------
def test_storage_overview_and_cleanup_filters(env):
    a, b, c = (env.submit("kid", n)["id"] for n in (1, 2, 3))
    p = env.submit("kid", 4, private=True)["id"]
    db = env.app.state.svc.db
    db.run("UPDATE videos SET created_at='2020-01-01T00:00:00+00:00'")
    db.run("UPDATE videos SET play_count=1, last_played_at='2020-02-01T00:00:00+00:00' WHERE id IN (?, ?)", [a, p])
    db.run("UPDATE videos SET pinned=1 WHERE id=?", [c])
    assert env.req("kid", "get", "/api/storage").status_code == 403
    st = env.req("admin", "get", "/api/storage", params={"days": 30}).json()
    assert st["library"]["n"] == 4 and st["disk_total"] > 0
    assert st["stale_watched"]["n"] == 1 and st["never_watched"]["n"] == 1      # pinned and private left out
    assert {r["name"] for r in st["by_folder"]} >= {"🔒 private"}
    assert st["by_owner"][0]["name"] == "kid" and st["by_owner"][0]["private_n"] == 1
    # the library filters the "Show in library" buttons use give the same videos
    common = {"status": "done", "pinned": "false", "visibility": "shared", "external": "false", "date_to": st["cutoff"]}
    assert ids(env, "admin", watched="anyone", date_field="watched_any", **common) == [a]
    assert ids(env, "admin", watched="nobody", date_field="added", **common) == [b]
    assert env.req("admin", "get", "/api/storage", params={"days": 100000}).json()["stale_watched"]["n"] == 0
