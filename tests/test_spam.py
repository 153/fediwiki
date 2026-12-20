"""Keeping spammers out, and cleaning up after them."""

import re

import pytest
from sqlalchemy import select

from conftest import csrf_of
from test_wiki import Person, db, make_admin, newest_edit, page_of, people, set_db  # noqa: F401


@pytest.fixture(autouse=True)
def _as_new():
    yield
    set_db("DELETE FROM key_values WHERE key IN ('signups', 'filters')")
    set_db("DELETE FROM signups")
    set_db("DELETE FROM address_bans")


def ask(c, name, password="correct horse", **data):
    return c.post("/register", data={"csrf": csrf_of(c.get("/register").text), "username": name, "password": password, **data})


def log_in(c, name, password="correct horse"):
    return c.post("/login", data={"csrf": csrf_of(c.get("/login").text), "username": name, "password": password})


def test_signups_by_request(people, make_client):  # noqa: F811
    ann, bob = people("ann"), people("bob")
    make_admin(ann)
    assert bob.post("/admin/signups", mode="closed").status_code == 403
    assert ann.post("/admin/signups", mode="sideways").status_code == 400
    ann.post("/admin/signups", mode="ask")
    c = make_client()
    assert "Why you&#39;d like to join" in c.get("/register").text or "Why you'd like to join" in c.get("/register").text
    assert ask(c, "cleo_ask").status_code == 400                        # no reason given
    assert ask(c, "cleo_ask", note="I bake <b>bread</b>").headers["location"] == "/login"
    assert "1 to let in" in ann.get("/about") and "like an account" in ann.get("/alerts")
    shown = ann.get("/admin")
    assert "I bake &lt;b&gt;bread" in shown
    # Until then there's no such account, and nobody else can take the name.
    assert log_in(c, "cleo_ask").status_code == 403 and "hasn&#39;t looked at" in log_in(c, "cleo_ask").text
    assert "don&#39;t match" in log_in(c, "cleo_ask", "wrong password").text
    ann.get("/u/cleo_ask", status=404)
    assert "is taken" in ask(make_client(), "cleo_ask", note="Me too").text
    number = re.search(r'/admin/signups/(\d+)"', shown)[1]
    assert bob.post(f"/admin/signups/{number}", action="accept").status_code == 403
    ann.post(f"/admin/signups/{number}", action="accept")
    assert ann.post(f"/admin/signups/{number}", action="accept").status_code == 404
    assert log_in(c, "cleo_ask").status_code == 303 and "cleo_ask" in c.get("/").text
    # Turned down, they can see why, and the public log doesn't name them.
    d = make_client()
    ask(d, "dan_ask", note="Buy my watches")
    number = re.search(r'/admin/signups/(\d+)"', ann.get("/admin"))[1]
    ann.post(f"/admin/signups/{number}", action="decline", reason="No advertising")
    assert "No advertising" in log_in(d, "dan_ask").text
    assert "turned down a new account" in ann.get("/log") and "dan_ask" not in ann.get("/log")
    assert ask(d, "dan_ask", note="I'm sorry").status_code == 303
    for i in range(3):
        ask(make_client(), f"flood_{i}", note="hello")
    last = re.search(r'name="last" value="(\d+)"', ann.get("/admin"))[1]
    ann.post("/admin/signups/all", last=last)
    assert "/admin/signups/all" not in ann.get("/admin") and "flood_1" not in ann.get("/admin")
    ann.post("/admin/signups", mode="closed")
    front = make_client().get("/").text                                        # the welcome doesn't offer what can't be had
    assert "Start a wiki about anything" in front and 'href="/register"' not in front
    assert ask_closed(make_client()) and make_client().get("/nodeinfo/2.1").json()["openRegistrations"] is False


def ask_closed(c):
    page = c.get("/register").text
    r = c.post("/register", data={"csrf": csrf_of(page), "username": "late_one", "password": "correct horse"})
    return "taking new accounts" in page and 'name="username"' not in page and r.status_code == 403


def test_server_filter(people, make_client):  # noqa: F811
    ann, bob = people("ann"), people("bob")
    make_admin(ann)
    w = bob.wiki("ownplace")
    assert bob.post("/admin/filters", filters="nothing").status_code == 403
    assert ann.post("/admin/filters", filters="ab*").status_code == 400
    ann.post("/admin/filters", filters="casino*\ncheap watches\nBad.Example")
    # Even where he's the moderator. His text is still there to change.
    r = bob.write(w, "Games", "Try our new Casinos today")
    assert r.status_code == 403 and "casino*" in r.text and "Try our new Casinos today" in r.text and page_of(w, "Games") is None
    assert bob.write(w, "Games", "An occasinoal word, a cheap watch and notbad.example").status_code == 303
    page = page_of(w, "Games")
    assert bob.post(f"/page/{page.id}/talk", title="Hi", source="https://bad.example/x").status_code == 403
    assert bob.post("/settings/profile", display_name="Casino Bob", bio="").status_code == 403
    assert bob.post(f"/messages/{ann.name}", text="CHEAP WATCHES").status_code == 403
    assert bob.post("/new-wiki", page="/new-wiki", name="sp_w", title="Best casino", policy="open",
                    license="https://creativecommons.org/licenses/by-sa/4.0/").status_code == 403
    assert ask(make_client(), "casino_royal").status_code == 403
    # What was there before can stay, and admins can write what they like.
    ann.write(w, "About casinos", "A casino is a place.")
    page = page_of(w, "About casinos")
    assert bob.edit(page.id, "A casino is a place for games.", title="About casinos").status_code == 303
    assert page_of(w, "About casinos").revision.source == "A casino is a place for games.\n" or \
        page_of(w, "About casinos").revision.source == "A casino is a place for games."


def test_far_server_filter_for_other_servers(people):  # noqa: F811
    from fediwiki import comments, editing, spam, wikis
    from fediwiki.models import Comment, Edit, User
    ann = people("ann")
    w = ann.wiki("faraway")
    ann.write(w, "Page", "Text.")
    with db() as s:
        admin = s.scalar(select(User).where(User.username == ann.name))
        spam.set_server_filters(s, admin, "cheap watches")
        wiki = wikis.find(s, w)
        who = User(username="eve", domain="far.example", ap_id="https://far.example/u/eve", local=False)
        s.add(who)
        s.flush()
        edit = editing.fork_edit(who, wiki, "Offer", "")
        edit.source, edit.ap_id, edit.offer_id = "cheap watches", "https://far.example/edit/1", "https://far.example/offer/1"
        s.add(edit)
        editing.decide(s, edit)
        assert (edit.status, edit.reason, edit.note) == ("refused", "not-permitted", spam.REFUSED)
        page = page_of(w, "Page")
        comment = Comment(ap_id="https://far.example/c/1", page_id=page.id, author_id=who.id, source="cheap watches", title="x",
                          license=wiki.license, status="sending", confirmed=True)
        s.add(comment)
        s.flush()
        comments.decide(s, comment)
        assert comment.status == "refused"
        assert s.scalar(select(Edit.status).where(Edit.ap_id == edit.ap_id)) == "refused"


def test_clean_up(people):  # noqa: F811
    from fediwiki.models import Comment, Edit, User
    ann, bob, eve = people("ann"), people("bob"), people("eve")
    w = ann.wiki("mess")
    for title in ("One", "Two", "Three"):
        ann.write(w, title, f"{title} is good.\n\nMore about it.")
    ids = {t: page_of(w, t).id for t in ("One", "Two", "Three")}
    for title in ids:
        eve.edit(ids[title], f"{title} is bad.\n\nMore about it.", title=title)
    eve.edit(ids["One"], "One is worse.", title="One")                         # twice in a row
    ann.edit(ids["Two"], "Two is bad.\n\nMuch more about it.", title="Two")     # someone worked on top of it
    ann.post(f"/page/{ids['Three']}/revert", number=1)                          # and someone put this back already
    eve.write(w, "Buy this", "Now.")
    eve.post(f"/page/{ids['One']}/talk", title="Buy", source="Really.")
    path = f"/u/{eve.name}/cleanup"
    assert "Clean up after them" in ann.get(f"/u/{eve.name}") and "Clean up" not in bob.get(f"/u/{eve.name}")
    bob.get(f"{path}?wiki={w}", status=403)
    ann.get(path, status=403)                                                  # the whole server is for admins
    ann.get(f"/u/{ann.name}/cleanup?wiki={w}", status=400)
    shown = ann.get(f"{path}?wiki={w}")
    back, rest = shown.split("Pages to delete")
    assert ">One</a>" in back and ">Two<" not in back and "Buy this" in rest
    assert ">Two</a>" in rest.split("Pages to look at yourself")[1] and ">Three<" not in shown
    assert bob.post(path, wiki=w, days="7", stop="1").status_code == 403
    r = ann.post(path, wiki=w, days="7", stop="1", note="spam")
    assert r.status_code == 303
    assert "1 page put back, 1 page deleted and 1 comment removed." in ann.get(r.headers["location"])
    assert page_of(w, "One").revision.source.startswith("One is good.") and page_of(w, "Two").revision.source.startswith("Two is bad")
    assert page_of(w, "Buy this") is None or page_of(w, "Buy this").deleted
    with db() as s:
        who = s.scalar(select(User).where(User.username == eve.name))
        assert s.scalar(select(Comment.status).where(Comment.author_id == who.id)) == "removed" and not who.suspended
    eve.write(w, "Again", "x")
    assert newest_edit(eve).reason == "banned" and "cleaned up after" in ann.get(f"/wiki/{w}/log")
    # An admin, in every subwiki at once. What waits for review goes too, and so do subwikis they started.
    make_admin(bob)
    other, theirs = ann.wiki("mess2", policy="reviewNewcomers"), eve.wiki("evil_place")
    eve.write(other, "Held", "x")
    ann.write(theirs, "Good", "Not spam.")
    r = bob.post(path, wiki="", days="", stop="1", started="1")
    assert "1 waiting edit turned down" in bob.get(r.headers["location"])
    with db() as s:
        who = s.scalar(select(User).where(User.username == eve.name))
        assert who.suspended and s.scalar(select(Edit.status).where(Edit.title == "Held", Edit.author_id == who.id)) == "refused"
    bob.get(f"/w/{theirs}", status=410)
    bob.get(f"/u/{ann.name}/cleanup?days=99", status=400)
    assert bob.c.get(f"/u/{ann.name}/cleanup").status_code == 200


def test_not_after_moderators(people):  # noqa: F811
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("peers")
    ann.post(f"/wiki/{w}/role", who=bob.name, role="moderator")
    bob.write(w, "Page", "x")
    ann.get(f"/u/{bob.name}/cleanup?wiki={w}", status=403)
    assert "Clean up" not in ann.get(f"/u/{bob.name}")


def test_banned_addresses(people, monkeypatch):  # noqa: F811
    from fediwiki.web import deps
    ann, bob = people("ann"), people("bob")
    make_admin(ann)
    w = bob.wiki("netw")
    where = {"now": "203.0.113.7"}
    monkeypatch.setattr(deps, "address", lambda request: where["now"])
    from fediwiki.web import account_routes
    monkeypatch.setattr(account_routes, "address", lambda request: where["now"])
    bob.write(w, "Before", "x")
    assert "203.0.113.7" in ann.get("/admin") and bob.c.get("/admin").status_code == 403
    for wrong in ("nonsense", "10.0.0.0/8", "203.0.0.0/16"):                 # the last has the admin's own
        assert ann.post("/admin/addresses", network=wrong, days="7").status_code == 400, wrong
    where["now"] = "198.51.100.1"
    assert ann.post("/admin/addresses", network="203.0.113.0/24", days="7", note="A flood of adverts").status_code == 303
    ann.get("/about")                                                          # shows the notice
    assert "203.0.113" not in ann.get("/log")
    where["now"] = "::ffff:203.0.113.99"
    r = bob.write(w, "After", "x")
    assert r.status_code == 403 and "A flood of adverts" in r.text and page_of(w, "After") is None
    bob.get(f"/w/{w}/Before")                                                  # reading still works
    assert bob.post("/welcome/close").status_code == 303
    assert bob.post("/theme", mode="dark").status_code == 303 and bob.post("/logout").status_code == 303
    assert log_in(bob.c, bob.name).status_code == 403
    where["now"] = "198.51.100.1"
    number = re.search(r'name="remove" value="(\d+)">Lift', ann.get("/admin"))[1]
    ann.post("/admin/addresses", remove=number)
    where["now"] = "203.0.113.7"
    assert log_in(bob.c, bob.name).status_code == 303


def test_guest_pages(people, make_client, monkeypatch):  # noqa: F811
    from fediwiki import network
    from fediwiki.config import settings
    from fediwiki.web import deps
    ann = people("ann")
    w = ann.wiki("pace")
    monkeypatch.setattr(settings, "guest_pages_per_minute", 3)
    where = {"now": "203.0.113.7"}
    monkeypatch.setattr(deps, "address", lambda request: where["now"])
    guest = make_client()
    monkeypatch.setattr("ipaddress.IPv4Address.is_private", False)            # these addresses are for examples
    assert [guest.get(f"/w/{w}").status_code for _ in range(3)] == [200] * 3
    where["now"] = "203.0.113.8"                                               # a neighbour counts as the same
    r = guest.get(f"/w/{w}")
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert guest.get("/login").status_code == 200 and guest.get(f"/wiki/{w}/feed").status_code == 200
    assert guest.get(f"/w/{w}", headers={"Accept": "application/activity+json"}).status_code == 200
    assert ann.c.get(f"/w/{w}").status_code == 200
    assert network.group("2001:db8:1:2:3::4") == network.group("2001:db8:1:2:ffff::1") != network.group("2001:db8:1:3::1")


def test_passwords_and_devices(people, make_client):  # noqa: F811
    ann = people("ann")
    for weak in ("password1", "PassW0rd", "aaaaaaaaaa", "dora_pw1"):
        assert "among the first" in ask(make_client(), "dora_pw", weak).text, weak
    phone = make_client()
    log_in(phone, ann.name)
    assert phone.get("/settings").status_code == 200
    ann.post("/settings/logout")
    assert phone.get("/settings").status_code == 303 and ann.c.get("/settings").status_code == 200
