"""Tags: from folders/metadata, rules, people; tag search; smart playlists (also for timers)."""
import json
import sqlite3
import time

from conftest import ADMIN  # noqa: F401
from test_library_mgmt import bulk, ids, items
from test_private import clip, env  # noqa: F401  (fixtures: one app with users admin, kid and bob)

from ctv import tagging
from ctv.db import DB, SCHEMA
from ctv.library import split_query


# -- pure helpers ----------------------------------------------------------------------------------
def test_folder_names_become_readable_tags():
    assert tagging.folder_tags("cook/GordonRamsey.UltimateCookeryCouse.S01") == ["Cook", "Gordon Ramsey Ultimate Cookery Couse"]
    assert tagging.folder_tags("cook/RaymondBlanc/KitchenSecrets") == ["Cook", "Raymond Blanc", "Kitchen Secrets"]
    assert tagging.folder_tags("cook/ramsey.master.class/other") == ["Cook", "Ramsey Master Class"]
    assert tagging.folder_tags("data/gr/2019") == []                       # generic, too short, just a number
    assert tagging.folder_tags(".private/3") == []
    v = {"folder": "Animation/Blender", "categories": '["Film & Animation"]', "source": "youtube", "tags": '["b3d"]'}
    assert tagging.auto_tags(v) == ["Animation", "Blender", "Film & Animation"]   # YouTube keywords are not tags
    assert tagging.auto_tags({"folder": "", "source": "local", "tags": '["Cooking"]'}) == ["Cooking"]   # file genre
    assert tagging.auto_tags({"folder": "Secret", "private": 1}) == []


def test_rules_and_query_parsing():
    v = {"title": "Beef Pho soup", "channel": "Chef John", "folder": "cook", "tags": '["noodles"]', "description": ""}
    assert tagging.rule_matches(v, {"field": "title", "contains": "pho"})
    assert not tagging.rule_matches({"title": "Typhoon"}, {"field": "title", "contains": "pho"})
    assert tagging.rule_matches(v, {"field": "any", "contains": "chef j"})
    assert not tagging.rule_matches(v, {"field": "channel", "contains": "soup"})
    assert tagging.rule_matches(v, {"field": "keywords", "contains": "noodle"})
    assert split_query('pasta #"julia child" #quick') == ("pasta", ["julia child", "quick"], [])
    assert split_query("#a#b") == ("", ["a", "b"], [])
    assert split_query('pasta -#cake  -#"two words"') == ("pasta", [], ["cake", "two words"])
    assert tagging.clean_name("  #Pasta   night ") == "Pasta night"


# -- through the API -------------------------------------------------------------------------------
def tags_of(env, who, vid):
    return {t["name"]: t["source"] for t in env.req(who, "get", f"/api/videos/{vid}").json()["labels"]}


def tag(env, who, vid, add=(), remove=()):
    return env.req(who, "post", f"/api/videos/{vid}/tags", json={"add": list(add), "remove": list(remove)})


def all_tags(env, who="admin"):
    return {t["name"]: t for t in env.req(who, "get", "/api/tags").json()}


def wait_tags(env, vid, name, present=True, who="admin"):
    end = time.time() + 10
    while time.time() < end:
        if (name in tags_of(env, who, vid)) == present:
            return
        time.sleep(0.05)
    raise AssertionError(f"{name} {'not ' if present else ''}on video {vid}: {tags_of(env, who, vid)}")


def test_auto_user_and_hidden_tags(env):
    v = env.submit("kid", 1)["id"]
    assert env.req("kid", "patch", f"/api/videos/{v}", json={"folder": "Cooking/JuliaChild"}).status_code == 200
    assert tags_of(env, "kid", v) == {"Cooking": "auto", "Julia Child": "auto"}
    # bob may tag kid's (shared) video; tags are shared
    assert tag(env, "bob", v, add=["#Dinner", "french"]).status_code == 200
    assert tags_of(env, "kid", v) == {"Cooking": "auto", "Julia Child": "auto", "Dinner": "user", "french": "user"}
    assert tag(env, None, v, add=["x"]).status_code == 401                # guests can't
    # removing an auto tag sticks, even when tags are recomputed
    tag(env, "kid", v, remove=["julia child", "dinner"])
    env.app.state.svc.db  # noqa: B018
    tagging.retag_all(env.app.state.svc.db)
    assert tags_of(env, "kid", v) == {"Cooking": "auto", "french": "user"}
    # a new folder: old folder tags go (no video has "Julia Child" any more: the tag is gone), new ones come
    env.req("kid", "patch", f"/api/videos/{v}", json={"folder": "Baking"})
    assert tags_of(env, "kid", v) == {"Baking": "auto", "french": "user"}
    tagging.drop_unused(env.app.state.svc.db)
    assert "Julia Child" not in all_tags(env) and "Cooking" not in all_tags(env)
    # a private video is not tagged from its (private) folder, and others can't tag it
    p = env.submit("kid", 2, private=True)["id"]
    assert tags_of(env, "kid", p) == {}
    assert tag(env, "bob", p, add=["x"]).status_code == 404


def test_bulk_tags_and_search(env):
    a, b, c = (env.submit("kid", n)["id"] for n in (1, 2, 3))
    assert bulk(env, "bob", "tag", [a, b], tags=["Pasta", "Quick dinner"])["count"] == 2
    assert bulk(env, "bob", "tag", [c], tags=["Soup"])["count"] == 1
    assert bulk(env, "bob", "untag", [b], tags=["pasta"])["count"] == 1
    assert bulk(env, "bob", "tag", [a], tags=[" "]).status_code == 400
    assert set(ids(env, "bob", tags="Quick dinner")) == {a, b}
    assert set(ids(env, "bob", tags="quick dinner,pasta")) == {a}                  # all of them, case ignored
    assert set(ids(env, "bob", tags_any="Pasta,Soup")) == {a, c}
    assert set(ids(env, "bob", tags_not="Pasta")) == {b, c}
    assert set(ids(env, "bob", q="#quick")) == {a, b}                               # #prefix of a tag
    assert set(ids(env, "bob", q='#"quick dinner" #pasta')) == {a}
    assert set(ids(env, "bob", q="-#quick")) == {c}                                 # -#tag leaves it out
    assert set(ids(env, "bob", q='#quick -#"pasta"')) == {b}
    assert set(ids(env, "bob", q="dinner")) == {a, b}                               # plain words match tag words
    assert set(ids(env, "bob", q="clip 3")) == {c}                                  # and titles, as before
    assert next(i for i in items(env, "bob") if i["id"] == a)["labels"] == [
        {"name": "Pasta", "source": "user"}, {"name": "Quick dinner", "source": "user"}]
    facets = {t["value"]: t["n"] for t in env.req("bob", "get", "/api/facets").json()["tags"]}
    assert facets == {"Pasta": 1, "Quick dinner": 2, "Soup": 1}
    # a private video's tags are not counted or found for others
    p = env.submit("kid", 4, private=True)["id"]
    tag(env, "kid", p, add=["Soup"])
    assert set(ids(env, "bob", tags="Soup")) == {c} and set(ids(env, "kid", tags="Soup")) == {c, p}
    assert all_tags(env, "bob")["Soup"]["n"] == 1 and all_tags(env, "kid")["Soup"]["n"] == 2


def test_rename_merge_delete(env):
    a, b = (env.submit("kid", n)["id"] for n in (1, 2))
    tag(env, "kid", a, add=["pasta"])
    tag(env, "bob", b, add=["Noodles"])
    t = all_tags(env)
    # only the creator or an admin renames/deletes for everyone
    assert env.req("bob", "patch", f"/api/tags/{t['pasta']['id']}", json={"name": "Pasta"}).status_code == 403
    assert env.req("kid", "patch", f"/api/tags/{t['pasta']['id']}", json={"name": "Pasta"}).json()["name"] == "Pasta"
    # renaming to an existing name merges
    r = env.req("admin", "patch", f"/api/tags/{t['Noodles']['id']}", json={"name": "pasta"}).json()
    assert r["merged"] and r["name"] == "Pasta"
    assert set(ids(env, "bob", tags="Pasta")) == {a, b} and set(ids(env, "bob", tags="noodles")) == {a, b}  # old name leads on
    assert "Noodles" not in all_tags(env)
    # deleting a tag people made removes it
    assert env.req("kid", "delete", f"/api/tags/{t['pasta']['id']}").status_code == 200
    assert "Pasta" not in all_tags(env) and tags_of(env, "kid", a) == {}


def test_merge_keeps_the_stronger_assignment(env):
    """A video with both tags keeps the stronger of the two: added by hand > rule > folder/metadata > removed."""
    merge = lambda src, into: env.req("admin", "patch", f"/api/tags/{all_tags(env)[src]['id']}",  # noqa: E731
                                      json={"name": into}).json()
    # the reported case: Cooking from the folder, removed by hand, Recipes added by hand, Recipes merged into Cooking
    a = env.submit("kid", 1)["id"]
    env.req("kid", "patch", f"/api/videos/{a}", json={"folder": "Cooking"})
    tag(env, "kid", a, remove=["Cooking"], add=["Recipes"])
    assert tags_of(env, "kid", a) == {"Recipes": "user"}
    assert merge("Recipes", "Cooking")["merged"]
    assert tags_of(env, "kid", a) == {"Cooking": "user"}
    tagging.retag_all(env.app.state.svc.db)
    assert tags_of(env, "kid", a) == {"Cooking": "user"}   # and it stays

    # added by hand beats generated: still there after the folder changes
    b = env.submit("kid", 2)["id"]
    env.req("kid", "patch", f"/api/videos/{b}", json={"folder": "Cooking"})
    tag(env, "kid", b, add=["Dishes"])
    merge("Dishes", "Cooking")
    assert tags_of(env, "kid", b) == {"Cooking": "user"}
    env.req("kid", "patch", f"/api/videos/{b}", json={"folder": ""})
    assert tags_of(env, "kid", b) == {"Cooking": "user"}

    # a merge never hides a visible tag, whichever side was removed
    c, d = env.submit("kid", 3)["id"], env.submit("kid", 4)["id"]
    for v in (c, d):
        env.req("kid", "patch", f"/api/videos/{v}", json={"folder": "Baking/Bread"})
    tag(env, "kid", c, remove=["Bread"])    # the merged tag was removed here
    tag(env, "kid", d, remove=["Baking"])   # the target was removed here
    merge("Bread", "Baking")
    tagging.retag_all(env.app.state.svc.db)
    assert tags_of(env, "kid", c) == {"Baking": "auto"}
    assert tags_of(env, "kid", d) == {"Baking": "auto"}


def test_deleted_auto_tag_is_not_made_again_and_rename_keeps_folder_tags(env):
    a, b = (env.submit("kid", n)["id"] for n in (1, 2))
    for v in (a, b):
        env.req("kid", "patch", f"/api/videos/{v}", json={"folder": "RaymondBlanc"})
    t = all_tags(env, "kid")["Raymond Blanc"]
    assert t["auto"] and not t["can_change"] and all_tags(env, "admin")["Raymond Blanc"]["can_change"]
    assert env.req("kid", "delete", f"/api/tags/{t['id']}").status_code == 403
    # renamed: videos found in that folder later still get it, under the new name
    env.req("admin", "patch", f"/api/tags/{t['id']}", json={"name": "Chef Blanc"})
    c = env.submit("kid", 3)["id"]
    env.req("kid", "patch", f"/api/videos/{c}", json={"folder": "RaymondBlanc"})
    assert tags_of(env, "kid", c) == {"Chef Blanc": "auto"}
    # deleted: gone from all and not generated again; asking for it by name brings it back
    env.req("admin", "delete", f"/api/tags/{t['id']}")
    tagging.retag_all(env.app.state.svc.db)
    assert tags_of(env, "kid", a) == {} and "Chef Blanc" not in all_tags(env)
    tag(env, "kid", a, add=["Chef Blanc"])
    assert tags_of(env, "kid", a) == {"Chef Blanc": "user"}


def test_rules(env):
    a, b = (env.submit("kid", n)["id"] for n in (1, 2))      # "Clip 1", "Clip 2"
    r = env.req("bob", "post", "/api/tag-rules", json={"tag": "First", "field": "title", "contains": "clip 1"}).json()
    wait_tags(env, a, "First")
    assert tags_of(env, "kid", a) == {"First": "rule"} and tags_of(env, "kid", b) == {}
    assert env.req("bob", "post", "/api/tag-rules", json={"tag": "x", "field": "nope", "contains": "a"}).status_code == 400
    # new videos get it too
    c = env.submit("kid", 1)["id"]
    assert tags_of(env, "kid", c) == {"First": "rule"}
    rules = env.req("kid", "get", "/api/tag-rules").json()
    assert rules[0]["tag"] == "First" and not rules[0]["can_change"]
    assert env.req("kid", "delete", f"/api/tag-rules/{r['id']}").status_code == 403
    assert env.req("bob", "delete", f"/api/tag-rules/{r['id']}").status_code == 200
    wait_tags(env, a, "First", present=False)


def test_smart_playlists(env):
    a, b, c = (env.submit("kid", n)["id"] for n in (1, 2, 3))
    p = env.submit("kid", 4, private=True)["id"]
    bulk(env, "kid", "tag", [a, b, p], tags=["Cooking"])
    bulk(env, "kid", "tag", [b], tags=["Julia"])
    bad = env.req("kid", "post", "/api/playlists", json={"name": "S", "rule": {"all": ["Nope"]}})
    assert bad.status_code == 400 and "No tag" in bad.text
    assert env.req("kid", "post", "/api/playlists", json={"name": "S", "rule": {"none": ["Julia"]}}).status_code == 400
    pl = env.req("kid", "post", "/api/playlists", json={
        "name": "Cooking, not Julia", "rule": {"all": ["cooking"], "none": ["Julia"], "sort": "title", "order": "asc"}}).json()
    assert pl["smart"] and pl["rule"]["all"] == ["Cooking"] and pl["n"] == 2          # a and kid's private p
    assert ids(env, "kid", playlist=pl["id"], sort="position") == [a, p]               # the rule's order: title
    assert ids(env, "bob", playlist=pl["id"], sort="position") == [a]                  # not kid's private video
    lists = {x["id"]: x for x in env.req("bob", "get", "/api/playlists").json()}
    assert lists[pl["id"]]["n"] == 1 and lists[pl["id"]]["smart"]
    # "is not" this playlist: everything else (b has Julia, c has no tag)
    assert set(ids(env, "kid", not_playlist=pl["id"])) == {b, c} and set(ids(env, "bob", not_playlist=pl["id"])) == {b, c}
    # as an OR alternative: the same videos, next to a normal playlist's
    plain = env.req("kid", "post", "/api/playlists", json={"name": "One"}).json()["id"]
    bulk(env, "kid", "playlist", [c], playlist_id=plain)
    either = json.dumps([[{"playlist": pl["id"]}, {"playlist": plain}]])
    assert set(ids(env, "kid", any_of=either)) == {a, p, c} and set(ids(env, "bob", any_of=either)) == {a, c}
    assert set(ids(env, "kid", any_of=json.dumps([[{"not_playlist": pl["id"]}, {"visibility": "private"}]]))) == {b, c, p}
    # it follows the tags
    bulk(env, "bob", "tag", [c], tags=["Cooking"])
    assert ids(env, "bob", playlist=pl["id"], sort="position") == [a, c]
    # extra filters still narrow it
    assert ids(env, "bob", playlist=pl["id"], sort="position", q="clip 3") == [c]
    # it isn't a list of items: adding, removing, moving are refused
    assert bulk(env, "kid", "playlist", [b], playlist_id=pl["id"]).status_code == 400
    assert env.req("kid", "post", f"/api/playlists/{pl['id']}/remove", json={"ids": [a]}).status_code == 400
    # its rule can be changed by its owner; renaming a tag updates it
    assert env.req("bob", "patch", f"/api/playlists/{pl['id']}", json={"rule": {"any": ["Julia"]}}).status_code == 403
    assert env.req("kid", "patch", f"/api/playlists/{pl['id']}", json={"rule": {"any": ["Julia", "Cooking"]}}).status_code == 200
    assert set(ids(env, "kid", playlist=pl["id"], sort="position")) == {a, b, c, p}
    assert ids(env, "kid", not_playlist=pl["id"]) == []
    jid = all_tags(env)["Julia"]["id"]
    env.req("kid", "patch", f"/api/tags/{jid}", json={"name": "Julia Child"})
    assert env.req("kid", "get", "/api/playlists").json()[0]["rule"]["any"] == ["Julia Child", "Cooking"]
    normal = env.req("kid", "post", "/api/playlists", json={"name": "Plain"}).json()
    assert env.req("kid", "patch", f"/api/playlists/{normal['id']}", json={"rule": {"all": ["Cooking"]}}).status_code == 400
    # a timer plays what has the tags then, as the timer's owner sees it
    timers = env.app.state.svc.timers
    assert set(timers.playlist_videos(pl["id"], env.ids["bob"])) == {a, b, c}
    assert set(timers.playlist_videos(pl["id"], env.ids["kid"])) == {a, b, c, p}


def test_migration_to_tags(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    for i, script in enumerate(SCHEMA[:13], start=1):
        conn.executescript("BEGIN;" + script + f"PRAGMA user_version={i}; COMMIT;")
    conn.execute("INSERT INTO videos (url, title, folder, external, source, tags, created_at, status) "
                 "VALUES ('file:///x', 'Pho', 'cook/RaymondBlanc', 1, 'local', '[\"Cooking\"]', '2026-01-01', 'done')")
    conn.execute("INSERT INTO playlists (name, created_at) VALUES ('Old', '2026-01-01')")
    conn.commit()
    conn.close()
    db = DB(path)
    assert db.one("PRAGMA user_version")["user_version"] == len(SCHEMA)
    assert db.video(1)["categories"] == [] and db.one("SELECT rule FROM playlists")["rule"] is None
    tagging.seed_once(db)
    assert {t["name"] for t in tagging.labels(db, [1])[1]} == {"Cook", "Raymond Blanc", "Cooking"}
    db.run("DELETE FROM video_tags")
    tagging.seed_once(db)                     # only once
    assert tagging.labels(db, [1])[1] == []


def test_tags_only_on_private_videos_are_not_listed_for_others(env):
    p = env.submit("kid", 3, private=True)["id"]
    tag(env, "kid", p, add=["secret project"])
    names = lambda who: {t["name"] for t in env.req(who, "get", "/api/tags").json()}   # noqa: E731
    assert "secret project" in names("kid") and "secret project" in names("admin")
    assert "secret project" not in names("bob")
    # a tag with no videos yet (made for a rule) is listed for everyone
    env.req("bob", "post", "/api/tag-rules", json={"tag": "later", "contains": "nothing matches this"})
    assert "later" in names("kid")


def test_messages_naming_a_private_video_go_only_to_its_owner(env):
    p = env.submit("kid", 4, private=True)["id"]
    s = env.submit("kid", 5)["id"]
    pm = env.app.state.svc.player
    assert pm.audience([s]) is None and pm.audience([p]) == env.ids["kid"] and pm.audience([s, p]) == env.ids["kid"]
