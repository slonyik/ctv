"""Folder tree filter: a folder with everything below it."""
from conftest import ADMIN  # noqa: F401
from test_library_mgmt import bulk, ids
from test_private import clip, env  # noqa: F401  (fixtures: one app with users admin, kid and bob)


def test_folder_tree_filter(env):
    v = {n: env.submit("kid", n)["id"] for n in range(1, 7)}
    folders = {1: "cook", 2: "cook/RaymondBlanc", 3: "cook/RaymondBlanc/Kitchen_Secrets", 4: "cookies", 5: "Cook/x", 6: ""}
    for n, f in folders.items():
        assert env.req("kid", "patch", f"/api/videos/{v[n]}", json={"folder": f}).status_code == 200
    assert set(ids(env, "bob", folder_tree="cook")) == {v[1], v[2], v[3]}             # not "cookies", not "Cook/x"
    assert set(ids(env, "bob", folder_tree="cook/RaymondBlanc/")) == {v[2], v[3]}
    assert set(ids(env, "bob", folder_tree="cook/RaymondBlanc/Kitchen_Secrets")) == {v[3]}
    assert set(ids(env, "bob", folder_tree="cook/Raymond")) == set()                   # whole names only
    assert set(ids(env, "bob", folder_tree="/")) == set(v.values())                    # the whole library
    # combines with other filters, also tags and playlists
    bulk(env, "bob", "tag", [v[2], v[4]], tags=["Soup"])
    assert ids(env, "bob", folder_tree="cook", tags="Soup") == [v[2]]
    pl = env.req("bob", "post", "/api/playlists", json={"name": "P"}).json()
    bulk(env, "bob", "playlist", [v[3], v[4]], playlist_id=pl["id"])
    assert ids(env, "bob", folder_tree="cook", playlist=pl["id"], sort="position") == [v[3]]
    # a private video below the folder stays private
    p = env.submit("kid", 9, private=True)["id"]
    env.app.state.svc.db.update("videos", p, {"folder": "cook/secret"})
    assert p not in ids(env, "bob", folder_tree="cook") and p in ids(env, "kid", folder_tree="cook")


def test_paging_covers_everything_once(env):
    """The UI loads the library page by page (limit/offset): pages must not skip or repeat a video, also with ties."""
    v = [env.submit("kid", n)["id"] for n in range(1, 12)]
    for i, vid in enumerate(v):   # three channels: sorting by channel has many ties, broken by id
        env.app.state.svc.db.update("videos", vid, {"channel": "abc"[i % 3]})
    for sort, order in (("channel", "asc"), ("added", "desc"), ("title", "asc")):
        whole = env.req("bob", "get", "/api/videos", params={"sort": sort, "order": order}).json()
        paged = []
        for off in range(0, 12, 4):
            r = env.req("bob", "get", "/api/videos", params={"sort": sort, "order": order, "limit": 4, "offset": off}).json()
            assert r["total"] == whole["total"] == 11
            paged += [x["id"] for x in r["items"]]
        assert paged == [x["id"] for x in whole["items"]] and sorted(paged) == sorted(v)
