"""Edits without a name: who can see whose they are, and who can't."""

import io
import json
import re
import zipfile

import pytest

from test_federation import AP, servers, wait_for  # noqa: F401
from test_wiki import db, page_of, people  # noqa: F401


@pytest.fixture
def four(people):  # noqa: F811
    """An admin, or a stand-in; a subwiki's moderator; who edits; and a passer-by."""
    root, ann, bob, eve = (people(n) for n in ("root", "ann", "bob", "eve"))
    with db() as s:
        from fediwiki import accounts
        accounts.find_local(s, root.name).is_admin = True
        for who in (ann, bob, eve):
            accounts.find_local(s, who.name).is_admin = False
        s.commit()
    return root, ann, bob, eve


def shared():
    from fediwiki import accounts
    with db() as s:
        return accounts.anonymous(s)


def ticked(html):
    return bool(re.search(r'name="anonymous" value="1" checked', html))


def test_names_stay_hidden(four, make_client):  # noqa: F811
    root, ann, bob, eve = four
    w = ann.wiki("anon_one")
    assert bob.write(w, "Secret", "By nobody", anonymous="1", summary="psst").status_code == 303
    page = page_of(w, "Secret")
    assert page.revision.author_id == shared().id
    rev, guest = page.revision_id, make_client()
    places = [f"/w/{w}/Secret", f"/page/{page.id}/history", f"/rev/{rev}", f"/page/{page.id}/diff?new=1", f"/wiki/{w}/recent", "/",
              f"/page/{page.id}/feed", f"/wiki/{w}/feed", f"/wiki/{w}/log", f"/u/{shared().username}", f"/search?q=Secret"]
    for path in places:
        seen, public = eve.get(path), guest.get(path, follow_redirects=True).text
        assert bob.name not in seen and bob.name not in public, path
    assert "Anonymous" in eve.get(f"/page/{page.id}/history") and "Secret" not in eve.get(f"/u/{bob.name}")
    for who in (root, ann, bob):                                    # an admin, the moderator, and who it was
        for path in (f"/page/{page.id}/history", f"/rev/{rev}", f"/wiki/{w}/recent", "/"):
            html = who.get(path)
            assert f'/u/{bob.name}">{bob.name}</a></span>' in html, (who.name, path)
    for path in (f"/page/{page.id}", f"/rev/{rev}", f"/page/{page.id}/revisions?page=1", f"/edit/{_edit(rev).ap_id.rsplit('/', 1)[1]}"):
        r = guest.get(path, headers=AP)
        assert r.status_code == 200 and bob.name not in r.text, path
    assert guest.get(f"/rev/{rev}", headers=AP).json()["attributedTo"] == shared().ap_id
    actor = guest.get(f"/u/{shared().username}", headers=AP).json()
    assert actor["anonymous"] is True and actor["type"] == "Service"
    assert guest.get(f"/w/{w}", headers=AP).json()["anonymousEdits"] is True
    with zipfile.ZipFile(io.BytesIO(ann.c.get(f"/wiki/{w}/download").content)) as z:
        assert not any(bob.name.encode() in z.read(n) for n in z.namelist())
    assert "Secret" in bob.get("/edits") and ">anonymous</span>" in bob.get("/edits")
    assert "Anonym" in guest.get(f"/page/{page.id}/history", headers={"Accept-Language": "de"}).text


def _edit(revision_id):
    from sqlalchemy import select
    from fediwiki.models import Edit, Revision
    with db() as s:
        return s.scalar(select(Edit).where(Edit.ap_id == s.get(Revision, revision_id).edit_ap_id))


def test_it_stays_ticked(four):
    _, ann, bob, _ = four
    w = ann.wiki("anon_two")
    assert not ticked(bob.get(f"/wiki/{w}/new"))
    bob.write(w, "One", "x", anonymous="1")
    assert ticked(bob.get(f"/wiki/{w}/new")) and not ticked(ann.get(f"/wiki/{w}/new"))
    one = page_of(w, "One")
    bob.edit(one.id, "y", title="One", anonymous="1")
    assert "Anonymously, as you chose" in bob.get(f"/rev/{one.revision_id}")
    assert bob.post(f"/page/{one.id}/revert", number="1").status_code == 303        # a button does as they chose
    assert page_of(w, "One").revision.author_id == shared().id and page_of(w, "One").revision.number == 3
    for path in (f"/page/{one.id}/fork", f"/page/{one.id}/talk"):          # pictures have a box of their own
        assert "this will show your name" in bob.get(path) and "this will show your name" not in ann.get(path), path
    bob.edit(one.id, "z", title="One")                                             # unticked
    assert bob.name in ann.get(f"/w/{w}/One") and not ticked(bob.get(f"/page/{one.id}/edit"))
    bob.post("/drafts", handle=w, title="Two", source="half", anonymous="1")        # a draft remembers it too
    draft = re.search(r'/drafts/(\d+)"', bob.get("/edits"))[1]
    assert ticked(bob.get(f"/drafts/{draft}")) and not ticked(bob.get(f"/wiki/{w}/new"))


def test_review_bans_and_clean_up_still_work(four):
    root, ann, bob, eve = four
    w = ann.wiki("anon_three", policy="reviewNewcomers")
    ann.post(f"/wiki/{w}/role", who=eve.name, role="reviewer")                       # a trusted editor isn't a moderator
    bob.write(w, "Held", "spam", anonymous="1")
    assert bob.name in ann.get("/review") and bob.name in root.get("/review")
    seen = eve.get("/review")
    assert "Anonymous" in seen and bob.name not in seen and "accepted before" not in seen
    number = re.search(r'/edits/(\d+)">Held', seen)[1]
    assert bob.name not in eve.get(f"/edits/{number}") and bob.name in ann.get(f"/edits/{number}")
    r = eve.post(f"/edits/{number}/approve")
    assert r.status_code == 303 and bob.name not in eve.get(f"/wiki/{w}/log")
    assert "by anonymous" in eve.get(f"/wiki/{w}/log")
    with db() as s:
        from fediwiki import accounts, wikis
        assert wikis.accepted_edits(s, wikis.find(s, w), accounts.find_local(s, bob.name)) == 1      # it counts for them
    assert "Held" in ann.get(f"/u/{bob.name}/cleanup?wiki={w}")
    ann.post(f"/u/{bob.name}/cleanup", wiki=w, days="7", stop="1")
    assert page_of(w, "Held") is None
    bob.write(w, "Again", "spam", anonymous="1")                                    # banned, with or without a name
    again = re.search(r'/edits/(\d+)">Again', bob.get("/edits"))[1]
    assert page_of(w, "Again") is None and "banned from this subwiki" in bob.get(f"/edits/{again}")
    assert ann.post(f"/wiki/{w}/role", who=shared().username, role="banned").status_code == 400


def test_a_fork_doesnt_tell(four):
    _, ann, bob, eve = four
    w, mine = ann.wiki("anon_four"), eve.wiki("anon_eve")
    bob.write(w, "Forked", "x", anonymous="1")
    page = page_of(w, "Forked")
    assert eve.post(f"/page/{page.id}/fork", into=mine, title="Forked").status_code == 303
    copy = page_of(mine, "Forked")
    assert "Moderate this page" in eve.get(f"/w/{mine}/Forked")                     # she's the moderator there
    assert bob.name not in eve.get(f"/page/{copy.id}/history") and bob.name not in eve.get(f"/w/{mine}/Forked")
    assert "Clean up after them" not in eve.get(f"/u/{bob.name}")


def test_turned_off(four):
    _, ann, bob, _ = four
    w = ann.wiki("anon_five")
    bob.write(w, "One", "x", anonymous="1")
    ann.post(f"/wiki/{w}/settings", title="Five", policy="open", talk="wikis", named="1")
    assert "stopped anonymous edits" in bob.get(f"/wiki/{w}/log")
    form = bob.get(f"/wiki/{w}/new")
    assert 'name="anonymous"' not in form and "this one will show your name" in form
    r = bob.write(w, "Two", "x", anonymous="1")                                     # a form opened before
    assert r.status_code == 403 and "take anonymous edits" in r.text and page_of(w, "Two") is None
    one = page_of(w, "One")
    bob.write(w, "Two", "x")
    assert bob.name in ann.get(f"/w/{w}/Two")
    other = ann.wiki("anon_six")
    assert ticked(bob.get(f"/wiki/{other}/new"))                                    # they never unticked it
    assert "doesn't take anonymous edits" in bob.get(f"/page/{one.id}/edit").replace("&#39;", "'")


def test_alerts_and_who_is_editing(four):
    _, ann, bob, eve = four
    w = ann.wiki("anon_seven")
    ann.write(w, "Watched", "x")
    page = page_of(w, "Watched")
    for who in (ann, bob):
        who.post(f"/page/{page.id}/watch")
    bob.get(f"/page/{page.id}/edit")
    assert f"{bob.name} is editing" in eve.get(f"/page/{page.id}/edit")
    bob.post(f"/page/{page.id}/editing", typed="1", anonymous="1")
    assert bob.name not in eve.get(f"/page/{page.id}/edit")
    bob.edit(page.id, "y", title="Watched", anonymous="1")
    bob.get(f"/page/{page.id}/edit")                                                # ticked already
    assert bob.name not in eve.get(f"/page/{page.id}/edit")
    assert "Anonymous</span> changed" in ann.get("/alerts") and bob.name not in ann.get("/alerts")
    assert "Anonymous</span> changed" not in bob.get("/alerts")                     # not about their own


def test_a_taken_name(four):
    from sqlalchemy import update
    from fediwiki import accounts
    from fediwiki.models import User
    _, ann, _, _ = four
    assert ann.post("/register", page="/register", username="anonymous", password="correct horse").status_code == 400
    with db() as s:                                                                 # someone had it before
        s.execute(update(User).where(User.local, User.anonymous).values(anonymous=False))
        s.flush()
        new = accounts.anonymous(s)
        assert new.username.startswith("anonymous_") and new.anonymous
        s.delete(new)
        s.execute(update(User).where(User.local, User.username == "anonymous").values(anonymous=True))
        s.commit()


# ---- between servers ---------------------------------------------------------------------------------


def test_far_away(servers):  # noqa: F811
    a, b, c = servers
    ann, bob, eve = a.person("ann"), b.person("bob"), c.person("eve")
    w = ann.wiki("faraway")                                                         # anyone can edit, and at once
    assert "isn&#39;t told that it was you" in bob.get(f"/wiki/{w}/new") or "isn't told that it was you" in bob.get(f"/wiki/{w}/new")
    bob.write(w, "Leak", "From somewhere", anonymous="1")
    edit = bob.settled()
    assert edit["status"] == "held" and edit["anonymous"] == 1                      # always waits
    there = a.sql("SELECT e.*, u.username, u.anonymous AS shared, u.ap_id AS who FROM edits e JOIN users u ON u.id=e.author_id "
                  "WHERE e.ap_id=?", edit["ap_id"])[0]
    assert (there["username"], there["shared"], there["who"]) == ("anonymous", 1, f"{b.base}/u/anonymous")
    sent = b.sql("SELECT payload FROM deliveries WHERE payload LIKE ?", f"%{edit['ap_id']}%")
    assert not any(bob.id in row["payload"] for row in sent)
    seen = ann.get("/review")
    assert f'Anonymous<span class="at">@{b.domain}</span>' in seen and "/u/bob" not in seen
    ann.post(f"/edits/{there['id']}/approve")
    wait_for(lambda: bob.last_edit()["status"] == "accepted", "the answer to reach bob")
    page = bob.page(w, "Leak")
    assert "/u/bob" in bob.get(f"/page/{page['id']}/history")                        # his own server tells him, and only him
    assert "author not confirmed" not in bob.get(f"/page/{page['id']}/history")

    far = eve.page(w, "Leak")                                                       # a third server asks b.org whether it's so
    wait_for(lambda: c.sql("SELECT confirmed FROM revisions WHERE page_id=?", far["id"])[0]["confirmed"] == 1, "the check", 40)
    assert "/u/bob" not in eve.get(f"/page/{far['id']}/history")
    for server in (a, c):                                                           # nothing that was kept names him with this edit
        assert not server.sql("SELECT 1 FROM edits e JOIN users u ON u.id=e.author_id WHERE e.ap_id=? AND u.ap_id=?", edit["ap_id"], bob.id)
        assert not server.sql("SELECT 1 FROM revisions r JOIN users u ON u.id=r.author_id WHERE r.edit_ap_id=? AND u.ap_id=?",
                              edit["ap_id"], bob.id)
    assert bob.id not in httpx_json(edit["ap_id"])

    bob.edit(w, "Leak", "From somewhere else", anonymous="1")                       # still waits, and he can take it back
    assert bob.settled("held")["status"] == "held"
    last = bob.last_edit()
    bob.post(f"/edits/{last['id']}/withdraw")
    wait_for(lambda: a.sql("SELECT status FROM edits WHERE ap_id=?", last["ap_id"])[0]["status"] == "withdrawn", "the withdrawal")

    assert ann.post("/wiki/faraway/role", who=f"anonymous@{b.domain}", role="editor").status_code == 400
    assert ann.post("/wiki/faraway/role", who=f"anonymous@{b.domain}", role="banned").status_code == 303
    bob.edit(w, "Leak", "Once more", anonymous="1")
    assert bob.settled("refused")["reason"] == "banned"
    bob.edit(w, "Leak", "With my name")                                             # the ban isn't on him
    assert bob.settled("accepted")["anonymous"] == 0


def httpx_json(address):
    import httpx
    return json.dumps(httpx.get(address, headers=AP).json())


def test_no_older_attempt_gives_it_away(four):
    """Correcting a refused edit says which one it replaces, unless only one of them has a name."""
    from fediwiki import accounts, editing, pages, wikis
    _, ann, bob, _ = four
    w = ann.wiki("anon_eight")
    with db() as s:
        wiki, who = wikis.find(s, w), accounts.find_local(s, bob.name)
        first = editing.propose(s, who, wiki, None, "Home", "taken")
        assert first.status == "refused"
        assert editing.propose(s, who, wiki, None, "New", "x", replaces=first, anonymous=True).replaces is None
        assert editing.propose(s, who, wiki, None, "Newer", "x", replaces=first).replaces == first.ap_id
        assert pages.find(s, wiki, "New").revision.author_id == accounts.anonymous(s).id


def test_anonymous_pictures(four, make_client):  # noqa: F811
    from PIL import Image
    root, ann, bob, eve = four
    w, guest = ann.wiki("anon_pics"), make_client()

    def send(who, path, name, colour="red", **data):
        out = io.BytesIO()
        Image.new("RGB", (40, 30), colour).save(out, "JPEG")
        return who.post(path, page=f"/wiki/{w}/files", files={"picture": (name, out.getvalue(), "image/jpeg")}, **data)
    assert send(bob, f"/wiki/{w}/files", "hidden.jpg", anonymous="1").status_code == 303
    with db() as s:
        from fediwiki import wikis
        file = wikis.find_file(s, wikis.find(s, w), "hidden.jpg")
        assert file.uploader.startswith(f"{shared().username}@") and file.credit == "Anonymous, CC BY-SA 4.0"
    places = (f"/wiki/{w}/files", f"/wiki/{w}/file/hidden.jpg")
    for path in places:
        assert bob.name not in eve.get(path) and bob.name not in guest.get(path).text, path
        assert "Anonymous" in eve.get(path)
        for who in (root, ann, bob):                                    # an admin, the moderator, and who it was
            assert f'/u/{bob.name}">{bob.name}</a></span>' in who.get(path), (who.name, path)
    assert bob.name not in guest.get(f"/files/{w}/", headers=AP).text
    assert send(eve, f"/wiki/{w}/file/hidden.jpg", "x.jpg", "green", credit="Eve").status_code == 403
    assert send(bob, f"/wiki/{w}/file/hidden.jpg", "x.jpg", "blue", anonymous="1").status_code == 303    # still his to replace
    html = eve.get(f"/wiki/{w}/file/hidden.jpg")
    assert bob.name not in html and "What it was before" in html
    assert bob.post(f"/wiki/{w}/file/hidden.jpg/credit", credit="Anonymous, CC0").status_code == 303
    log = guest.get(f"/wiki/{w}/log").text                              # the log doesn't give it away either
    assert "replaced a picture" in log and "changed a picture&#39;s credit" in log and bob.name not in log
    assert send(bob, f"/wiki/{w}/files", "named.jpg").status_code == 303
    assert f"by {bob.name}" in eve.get(f"/wiki/{w}/file/named.jpg").replace(f'<a class="person" href="/u/{bob.name}">', "by ")

    ann.post(f"/wiki/{w}/settings", title="Pics", policy="open", talk="wikis", named="1")
    assert "will still say that you added it" in bob.get(f"/wiki/{w}/files")
    send(bob, f"/wiki/{w}/files", "shown.jpg", anonymous="1")
    with db() as s:
        file = wikis.find_file(s, wikis.find(s, w), "shown.jpg")
        assert file.uploader.startswith(f"{bob.name}@") and file.added_by is None and file.credit.startswith("Anonymous")
