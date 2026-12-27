"""Two or three real servers talking over HTTP. The numbers are PROTOCOL.md's test cases (section 13)."""

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from conftest import csrf_of

AP = {"Accept": "application/activity+json"}
LICENSE = "https://creativecommons.org/licenses/by-sa/4.0/"


def wait_for(check, what="something", seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(0.1)
    raise AssertionError(f"waited {seconds}s for {what}")


class Server:
    def __init__(self, name, folder):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.name, self.domain = name, f"127.0.0.1:{self.port}"
        self.base, self.db = f"http://{self.domain}", os.path.join(folder, f"{name}.db")
        self.logfile = open(os.path.join(folder, f"{name}.log"), "ab")
        self.env = {**os.environ, "FEDIWIKI_DB": self.db, "FEDIWIKI_BASE_URL": self.base, "FEDIWIKI_SECRET": name,
                    "FEDIWIKI_DELIVERY": "1", "FEDIWIKI_ALLOW_PRIVATE": "1", "FEDIWIKI_RETRY_BASE": "0.3",
                    "FEDIWIKI_RESEND_AFTER": "2", "FEDIWIKI_PORT": str(self.port)}
        self.people = {}
        self.start()

    def start(self):
        self.process = subprocess.Popen([sys.executable, "-m", "fediwiki", "serve"], env=self.env,
                                        cwd=Path(__file__).parent.parent, stdout=self.logfile, stderr=self.logfile)

        def up():
            try:
                return httpx.get(f"{self.base}/about").status_code == 200
            except httpx.HTTPError:
                return False
        wait_for(up, f"{self.name} to start")

    def stop(self):
        self.process.kill()
        self.process.wait()

    def sql(self, query, *args):
        con = sqlite3.connect(self.db, timeout=20)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(query, args).fetchall()
            con.commit()
            return rows
        finally:
            con.close()

    def person(self, name):
        if name not in self.people:
            self.people[name] = Person(self, name)
        return self.people[name]


class Person:
    def __init__(self, server, name):
        self.server, self.name, self.id = server, name, f"{server.base}/u/{name}"
        self.c = httpx.Client(base_url=server.base, timeout=30)
        assert self.post("/register", page="/register", username=name, password="correct horse").status_code == 303

    def get(self, path, status=200):
        r = self.c.get(path, follow_redirects=True)
        assert r.status_code == status, (path, r.status_code, r.text[-1500:])
        return r.text

    def post(self, path, page="/about", **data):
        data["csrf"] = csrf_of(self.c.get(page, follow_redirects=True).text)
        return self.c.post(path, data=data)

    def wiki(self, name, policy="open"):
        r = self.post("/new-wiki", page="/new-wiki", name=name, title=name.title(), policy=policy, license=LICENSE)
        assert r.status_code == 303, r.text
        return f"{name}@{self.server.domain}"

    def last_edit(self):
        return self.server.sql("SELECT e.* FROM edits e JOIN users u ON u.id=e.author_id WHERE u.ap_id=? "
                               "ORDER BY e.id DESC", self.id)[0]

    def settled(self, *statuses):
        statuses = statuses or ("accepted", "refused", "held")
        wait_for(lambda: self.last_edit()["status"] in statuses,
                 f"{self.name}'s edit to be {statuses}, not {dict(self.last_edit())}")
        return self.last_edit()

    def write(self, wiki, title, source, **more):
        r = self.post(f"/wiki/{wiki}/new", title=title, source=source, **more)
        assert r.status_code == 303, r.text
        return r

    def page(self, wiki, title):
        """Open the page, and say what this person's server holds of it."""
        self.get(f"/w/{wiki}/{title}")
        name, _, domain = wiki.partition("@")
        return self.server.sql("SELECT p.*, r.source FROM pages p JOIN wikis w ON w.id=p.wiki_id JOIN revisions r ON "
                               "r.id=p.revision_id WHERE w.name=? AND w.domain=? AND p.title=?",
                               name, domain or self.server.domain, title)[0]

    def edit(self, wiki, page_title, source, base=None, **more):
        page = self.page(wiki, page_title)
        html = self.get(f"/page/{page['id']}/edit")
        base = base or re.search(r'name="base" value="(\d+)"', html)[1]
        more.setdefault("title", page_title)
        r = self.post(f"/page/{page['id']}/edit", source=source, base=base, **more)
        assert r.status_code == 303, r.text
        return page


@pytest.fixture(scope="module")
def servers():
    folder = tempfile.mkdtemp(prefix="fediwiki-fed-")
    made = [Server(n, folder) for n in ("a", "b", "c")]
    yield made
    for s in made:
        s.stop()
    for s in made:
        s.logfile.close()
        text = Path(folder, f"{s.name}.log").read_text(errors="replace")
        assert "Traceback" not in text, text[text.index("Traceback") - 300:][:4000]


@pytest.fixture
def ann(servers):
    return servers[0].person("ann")


@pytest.fixture
def bob(servers):
    return servers[1].person("bob")


@pytest.fixture
def eve(servers):
    return servers[2].person("eve")


def signed(person, activity, to, status=None):
    """Send an activity straight from someone's server, bypassing its own checks."""
    from fediwiki.ap.signatures import sign_request
    key = (person.server.sql("SELECT private_key_pem k FROM users WHERE ap_id=?", person.id)
           or person.server.sql("SELECT private_key_pem k FROM wikis WHERE ap_id=?", person.id))[0]["k"]
    body = json.dumps(activity).encode()
    r = httpx.post(to, content=body, headers=sign_request("POST", to, f"{person.id}#main-key", key, body=body,
                                                          extra_headers={"Content-Type": "application/activity+json"}))
    if status:
        assert r.status_code == status, r.text
    return r.status_code


def offer(person, wiki_id, n, **changes):
    """An Offer of a new page, as another server would write it."""
    from fediwiki.wikitext import digest
    base, text = person.server.base, changes.pop("text", "Text.\n")
    edit = {"id": f"{base}/edit/{n}", "type": "Edit", "attributedTo": person.id, "audience": wiki_id, "name": f"Page {n}",
            "source": {"content": text, "mediaType": "text/markdown"}, "sourceDigest": digest(text), "license": LICENSE,
            "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **changes}
    return {"@context": "https://www.w3.org/ns/activitystreams", "id": f"{base}/activities/offer/{n}", "type": "Offer",
            "actor": person.id, "to": [wiki_id], "target": wiki_id, "object": edit}


def test_01_to_03_edit_merge_conflict(ann, bob):
    w = ann.wiki("cooking")
    ann.write("cooking", "Bread", "one\n\ntwo\n\nthree\n\nfour")
    assert "one" in bob.get(f"/w/{w}/Bread")                        # opened from its server
    assert "A copy from" in bob.get(f"/w/{w}")

    page = bob.edit(w, "Bread", "one\n\ntwo\n\nthree\n\nFOUR", summary="Louder")      # 1
    base = page["revision_id"]
    edit = bob.settled()
    assert edit["status"] == "accepted", dict(edit)
    assert bob.page(w, "Bread")["source"] == ann.page("cooking", "Bread")["source"] == "one\n\ntwo\n\nthree\n\nFOUR\n"
    html = ann.get(f"/page/{ann.page('cooking', 'Bread')['id']}/history")
    assert f"bob<span class=\"at\">@{bob.server.domain}</span>" in html and "Louder" in html

    ann.edit("cooking", "Bread", "ONE\n\ntwo\n\nthree\n\nFOUR")                         # 2
    bob.edit(w, "Bread", "one\n\ntwo\n\nTHREE\n\nfour", base=base)
    edit = bob.settled()
    assert edit["status"] == "accepted" and ann.page("cooking", "Bread")["source"] == "ONE\n\ntwo\n\nTHREE\n\nFOUR\n"
    bob.edit(w, "Bread", "one\n\ntwo\n\nthree\n\nfour\n\nfive", base=base)
    assert bob.settled()["reason"] == "conflict"
    ann.write("cooking", "Cake", "a\n\nb\n\nc\n\nd\n\ne")
    base = bob.page(w, "Cake")["revision_id"]
    ann.edit("cooking", "Cake", "A\n\nb\n\nc\n\nd\n\ne")
    bob.edit(w, "Cake", "a\n\nb\n\nc\n\nd\n\nE", base=base)
    edit = bob.settled()
    assert edit["status"] == "accepted" and ann.page("cooking", "Cake")["source"] == "A\n\nb\n\nc\n\nd\n\nE\n"
    assert "combined with changes" in bob.get(f"/edits/{edit['id']}")

    ann.edit("cooking", "Cake", "Alpha\n\nb\n\nc\n\nd\n\nE")                          # 3
    bob.edit(w, "Cake", "Aleph\n\nb\n\nc\n\nd\n\nE", base=bob.server.sql(
        "SELECT revision_id r FROM edits WHERE id=?", edit["id"])[0]["r"])
    edit = bob.settled()
    assert edit["reason"] == "conflict"
    html = bob.get(f"/edits/{edit['id']}/fix")
    assert "Alpha" in html and "Aleph" in html and "&lt;&lt;&lt;&lt;&lt;&lt;&lt;" in html
    r = bob.post(f"/page/{edit['page_id']}/edit", source="Aleph\n\nb\n\nc\n\nd\n\nE", title="Cake",
                 base=re.search(r'name="base" value="(\d+)"', html)[1], replaces=edit["id"])
    assert r.status_code == 303
    assert bob.settled()["status"] == "accepted" and ann.page("cooking", "Cake")["source"].startswith("Aleph")


def test_04_to_07_review(ann, bob):
    w = ann.wiki("careful", "reviewNewcomers")
    ann.write("careful", "Rules", "one\n\ntwo")

    def hold(source, title="Rules"):
        bob.edit(w, title, source)
        assert bob.settled()["status"] == "held"
        assert "Waiting for a moderator" in bob.get("/edits")
        return ann.server.sql("SELECT id FROM edits ORDER BY id DESC")[0]["id"]
    ann.post(f"/edits/{hold('ONE' + chr(10) * 2 + 'two')}/approve")                          # 4
    assert bob.settled("accepted")
    assert "approved by ann" in ann.get(f"/page/{ann.page('careful', 'Rules')['id']}/history")
    ann.post(f"/edits/{hold('spam')}/reject", note="Please don't")                     # 5
    assert bob.settled("refused")["reason"] == "rejected-by-moderator"
    assert "Please don&#39;t" in bob.get(f"/edits/{bob.last_edit()['id']}")
    n = hold("uno\n\ntwo")                                                                # 6
    ann.edit("careful", "Rules", "eins\n\ntwo")
    ann.post(f"/edits/{n}/approve")
    assert bob.settled("refused")["reason"] == "conflict"
    n = hold("mine\n\ntwo")                                                               # 7
    bob.post(f"/edits/{bob.last_edit()['id']}/withdraw")
    wait_for(lambda: ann.server.sql("SELECT status FROM edits WHERE id=?", n)[0]["status"] == "withdrawn", "withdrawal")
    assert ann.post(f"/edits/{n}/approve").status_code == 400


def test_08_repeated_offer(ann, bob):
    w = ann.wiki("repeats")
    wiki_id = f"{ann.server.base}/w/repeats"
    bob.get(f"/w/{w}")
    for _ in range(3):
        signed(bob, offer(bob, wiki_id, "same"), f"{ann.server.base}/ap/w/repeats/inbox", 202)
    signed(bob, offer(bob, wiki_id, "same", text="Other text.\n"), f"{ann.server.base}/inbox", 202)
    assert ann.page("repeats", "Page same")["source"] == "Text.\n"
    assert ann.page("repeats", "Page same")["revision_number"] == 1

    def answers():
        rows = ann.server.sql("SELECT payload FROM deliveries WHERE payload LIKE '%/activities/offer/same%'")
        return len(rows) == 4 and len({r["payload"] for r in rows}) == 1
    wait_for(answers, "four identical answers")


def test_09_home_server_down(servers, ann, bob):
    w = ann.wiki("downtime")
    ann.write("downtime", "Page", "one")
    bob.page(w, "Page")
    ann.server.stop()
    try:
        assert "be reached right now" in bob.get(f"/w/{w}/Missing", 502)
        bob.edit(w, "Page", "two")
        time.sleep(1.5)
        assert bob.last_edit()["status"] == "sending"
        assert "one" in bob.get(f"/w/{w}/Page")                              # not shown as live yet
    finally:
        ann.server.start()
    assert bob.settled()["status"] == "accepted"
    assert ann.page("downtime", "Page")["source"] == "two\n"


def test_10_lost_answer(ann, bob):
    w = ann.wiki("lost")
    ann.write("lost", "Page", "one")
    bob.edit(w, "Page", "two")
    edit = bob.settled()
    # As if the answer had never come.
    bob.server.sql("UPDATE edits SET status='sending', sends=1, revision_id=NULL, sent_at=? WHERE id=?",
                   (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S.%f"), edit["id"])
    assert bob.settled("accepted")["sends"] == 2
    assert ann.page("lost", "Page")["revision_number"] == 2


def test_11_to_13_refusals_and_revert(ann, bob):
    w = ann.wiki("strict")
    bob.write(w, "Taken", "mine")
    assert bob.settled()["status"] == "accepted"
    bob.write(w, "Other", "x")
    bob.settled()
    signed(bob, offer(bob, f"{ann.server.base}/w/strict", "dup", name="taken"), f"{ann.server.base}/inbox", 202)   # 11
    assert ann.server.sql("SELECT reason FROM edits ORDER BY id DESC")[0]["reason"] == "title-taken"

    bob.edit(w, "Taken", "changed")                                                           # 13
    bob.settled()
    page = bob.page(w, "Taken")
    assert bob.post(f"/page/{page['id']}/revert", number=1).status_code == 303
    assert bob.settled()["status"] == "accepted"
    assert ann.page("strict", "Taken")["source"] == "mine\n" and ann.page("strict", "Taken")["revision_number"] == 3

    ann.post("/wiki/strict/role", who=f"bob@{bob.server.domain}", role="banned")                # 12
    bob.edit(w, "Taken", "again")
    assert bob.settled("refused")["reason"] == "banned"


def test_14_15_16_18_forgeries(ann, bob, eve):
    w = ann.wiki("target")
    ann.write("target", "Page", "one")
    inbox, wiki_id = f"{ann.server.base}/inbox", f"{ann.server.base}/w/target"
    bob.get(f"/w/{w}"), eve.get(f"/w/{w}")

    def made(title):
        return ann.server.sql("SELECT 1 FROM pages WHERE title=?", title)
    # 14: Eve sends an edit of Bob's, signed by her.
    forged = offer(bob, wiki_id, "f1")
    assert signed(eve, forged, inbox) in (401, 403)
    forged["actor"] = eve.id
    assert signed(eve, forged, inbox) == 403
    forged = offer(eve, wiki_id, "f2", attributedTo=bob.id)
    assert signed(eve, forged, inbox) == 403
    assert not made("Page f1") and not made("Page f2")

    # 15: Eve's subwiki answers an edit Bob sent to Ann's.
    ew = eve.wiki("evil")
    bob.get(f"/w/{ew}")
    ann.server.sql("UPDATE wikis SET edit_policy='approvedEditors' WHERE name='target'")
    bob.edit(w, "Page", "two")
    edit = bob.settled("held")
    evil = type("W", (), {"server": eve.server, "id": f"{eve.server.base}/w/evil"})
    signed(evil, {"id": f"{eve.server.base}/activities/accept/x", "type": "Accept", "actor": evil.id, "to": [bob.id],
                  "object": edit["offer_id"], "result": {}}, f"{bob.server.base}/inbox", 202)
    # Nor may it announce pages of Ann's.
    page = httpx.get(f"{ann.server.base}/page/{ann.page('target', 'Page')['id']}", headers=AP).json()
    page["source"]["content"] = "hacked\n"
    for audience in (wiki_id, evil.id):
        signed(evil, {"id": f"{eve.server.base}/activities/announce/{len(audience)}", "type": "Announce", "actor": evil.id,
                      "object": {"id": f"{eve.server.base}/activities/update/1", "type": "Update", "actor": evil.id,
                                 "object": {**page, "audience": audience}}}, f"{bob.server.base}/inbox", 202)
    assert bob.last_edit()["status"] == "held" and bob.page(w, "Page")["source"] == "one\n"

    # 16: what Mastodon might send.
    page_id = page["id"]
    for kind, obj in (("Update", {**page, "attributedTo": eve.id}), ("Create", {
            "id": f"{eve.server.base}/note/1", "type": "Note", "attributedTo": eve.id, "inReplyTo": page_id,
            "content": "<p>Edit this!</p>"}), ("Like", page_id), ("Delete", page_id), ("Announce", page_id)):
        signed(eve, {"id": f"{eve.server.base}/x/{kind}", "type": kind, "actor": eve.id, "object": obj}, inbox, 202)
    assert ann.page("target", "Page")["source"] == "one\n"

    # 18, and other broken edits.
    ann.server.sql("UPDATE wikis SET edit_policy='open' WHERE name='target'")
    old = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for n, change, reason in (("b1", {"sourceDigest": "sha-256:00"}, "invalid"), ("b2", {"published": old}, "expired"),
                              ("b3", {"license": "https://example.com/"}, "license-mismatch"), ("b4", {"name": "a[[b"}, "invalid"),
                              ("b5", {"page": page_id, "baseRevision": f"{ann.server.base}/rev/999999"}, "unknown-base"),
                              ("b6", {"page": page_id}, "invalid"), ("b7", {"text": "x" * 600_000}, "too-large"),
                              ("b8", {"source": None}, "invalid"), ("b9", {"name": 7, "published": []}, "invalid")):
        signed(bob, offer(bob, wiki_id, n, **change), inbox, 202)
        row = ann.server.sql("SELECT status, reason FROM edits WHERE ap_id=?", f"{bob.server.base}/edit/{n}")[0]
        assert tuple(row) == ("refused", reason), n


def test_17_following_and_order(ann, bob, eve):
    w = ann.wiki("news")
    ann.write("news", "First", "one")
    for person in (bob, eve):
        person.get(f"/w/{w}")
        person.post(f"/wiki/{w}/follow")
        # Following brings the pages that are already there.
        wait_for(lambda: person.server.sql("SELECT 1 FROM pages p JOIN wikis w ON w.id=p.wiki_id WHERE w.name='news' "
                                           "AND p.title='First'"), "the first page")
    bob.write(w, "Second", "from bob")
    assert bob.settled()["status"] == "accepted"

    def eve_has(title, source, confirmed=None):
        rows = eve.server.sql("SELECT r.source, r.confirmed FROM pages p JOIN revisions r ON r.id=p.revision_id JOIN wikis w "
                              "ON w.id=p.wiki_id WHERE w.name='news' AND p.title=? AND NOT p.deleted", title)
        return bool(rows) and rows[0]["source"] == source and (confirmed is None or rows[0]["confirmed"] == confirmed)
    wait_for(lambda: eve_has("Second", "from bob\n", 1), "Bob's page at Eve's, checked with his server")
    ann.edit("news", "Second", "two", title="Renamed")
    wait_for(lambda: eve_has("Renamed", "two\n"), "the rename")
    assert "Renamed" in eve.get(f"/w/{w}/Second") and "Renamed" in eve.get("/")

    # 17: an old announcement comes again.
    old = ann.server.sql("SELECT payload FROM deliveries WHERE payload LIKE '%from bob%' AND payload LIKE '%Announce%'")
    for row in old:
        news = type("W", (), {"server": ann.server, "id": f"{ann.server.base}/w/news"})
        signed(news, json.loads(row["payload"]), f"{eve.server.base}/inbox", 202)
    assert old and eve_has("Renamed", "two\n")

    page = ann.page("news", "Renamed")
    copy = eve.page(w, "Renamed")
    html = eve.get(f"/page/{copy['id']}/history")
    assert "bob" in html and "ann" in html and "not confirmed" not in html
    eve.get(f"/page/{copy['id']}/diff?new=2")
    ann.post(f"/page/{page['id']}/protect", on="1")
    wait_for(lambda: eve.server.sql("SELECT protected FROM pages WHERE id=?", copy["id"])[0][0], "protection")
    ann.post(f"/page/{page['id']}/delete")
    wait_for(lambda: eve.server.sql("SELECT deleted FROM pages WHERE id=?", copy["id"])[0][0], "deletion")
    eve.get(f"/w/{w}/Renamed", 404)
    ann.post(f"/page/{page['id']}/delete", undo="1")
    wait_for(lambda: eve_has("Renamed", "two\n"), "the page to come back")
    ann.post("/wiki/news/settings", title="Good news", policy="open")
    wait_for(lambda: "Good news" in eve.get(f"/w/{w}"), "the new title")

    eve.post(f"/wiki/{w}/follow", stop="1")
    wait_for(lambda: len(ann.server.sql("SELECT 1 FROM follows f JOIN wikis w ON w.id=f.wiki_id WHERE w.name='news'")) == 2,
             "the unfollow")


def test_false_credit_is_noticed(ann, bob, eve):
    """Ann's server says Bob wrote something he didn't."""
    w = ann.wiki("gossip")
    eve.get(f"/w/{w}")
    eve.post(f"/wiki/{w}/follow")
    wait_for(lambda: ann.server.sql("SELECT 1 FROM follows f JOIN users u ON u.id=f.user_id WHERE u.username='eve'"), "follow")
    bob.write(w, "Quote", "I said this.")
    assert bob.settled()["status"] == "accepted"
    from fediwiki.wikitext import digest
    ann.server.sql("UPDATE revisions SET source=?, digest=? WHERE source='I said this.\n'", "I never said this.\n",
                   digest("I never said this.\n"))
    eve.server.sql("DELETE FROM revisions WHERE page_id IN (SELECT id FROM pages WHERE title='Quote')")
    eve.server.sql("DELETE FROM pages WHERE title='Quote'")
    page = eve.page(w, "Quote")
    wait_for(lambda: eve.server.sql("SELECT confirmed FROM revisions WHERE id=?", page["revision_id"])[0][0] == 0, "the check")
    assert "author not confirmed" in eve.get(f"/page/{page['id']}/history")


def test_blocked_server_and_account_deletion(ann, bob, eve):
    w = ann.wiki("quiet")
    dan = bob.server.person("dan")
    dan.write(w, "Dan's page", "hello")
    assert dan.settled()["status"] == "accepted"
    dan.post("/settings/delete", password="correct horse")
    wait_for(lambda: "deleted user" in ann.get("/w/quiet/Dan's_page"), "Dan's name to go")

    # The test servers share a host name, so this blocks them all.
    ann.server.sql("INSERT INTO blocked_servers (domain, note, created_at) VALUES ('127.0.0.1', 'spam', '2026-01-01 00:00:00')")
    try:
        assert signed(eve, offer(eve, f"{ann.server.base}/w/quiet", "z1"), f"{ann.server.base}/inbox") == 403
    finally:
        ann.server.sql("DELETE FROM blocked_servers")


def test_many_at_once(ann, bob):
    """Twelve people, on two servers, each add a line to the same page at the same moment."""
    from concurrent.futures import ThreadPoolExecutor
    w = ann.wiki("busy")
    lines = [f"line {n}" for n in range(12)]
    ann.write("busy", "List", "\n\n".join(x for n in lines for x in (n, "-")))
    people = [(ann.server if n % 2 else bob.server).person(f"p{n}") for n in range(12)]
    pages = [p.page(w if p.server is bob.server else "busy", "List") for p in people]

    def change(n):
        source = pages[n]["source"].replace(f"line {n}\n", f"LINE {n}\n")
        r = people[n].post(f"/page/{pages[n]['id']}/edit", source=source, base=pages[n]["revision_id"], title="List")
        return r.status_code
    with ThreadPoolExecutor(12) as pool:
        assert set(pool.map(change, range(12))) == {303}
    for p in people:
        assert p.settled()["status"] == "accepted"
    page = ann.page("busy", "List")
    assert page["revision_number"] == 13 and page["source"].count("LINE") == 12
    numbers = [r[0] for r in ann.server.sql("SELECT number FROM revisions WHERE page_id=? ORDER BY number", page["id"])]
    assert numbers == list(range(1, 14))


def test_many_open_a_new_page(ann, bob):
    """Nobody on Bob's server has seen this subwiki. Many people open it at the same moment."""
    from concurrent.futures import ThreadPoolExecutor
    w = ann.wiki("sudden")
    ann.write("sudden", "News", "It's here.")

    def look(_):
        r = httpx.get(f"{bob.server.base}/w/{w}/News", timeout=30, cookies=dict(bob.c.cookies))
        return "fine" if r.status_code == 200 else re.sub(r"\s+", " ", r.text.split("<main")[1].split("</main>")[0])
    with ThreadPoolExecutor(25) as pool:
        assert set(pool.map(look, range(25))) == {"fine"}
    assert len(bob.server.sql("SELECT 1 FROM pages WHERE title='News'")) == 1


def test_moving_by_download(ann, bob, eve):
    """Ann reverts an edit of Bob's, downloads the subwiki, and Eve restores it on her server."""
    w = ann.wiki("moving")
    ann.write("moving", "Story", "Once.")
    bob.edit(w, "Story", "Nonsense")
    assert bob.settled()["status"] == "accepted"
    page = ann.page("moving", "Story")
    assert ann.post(f"/page/{page['id']}/revert", number=1).status_code == 303
    assert "Once." in bob.get(f"/w/{w}/Story") or wait_for(lambda: bob.server.sql(
        "UPDATE pages SET fetched_at=NULL WHERE title='Story' RETURNING id") and "Once." in bob.get(f"/w/{w}/Story"))

    data = ann.c.get("/wiki/moving/download").content
    r = eve.c.post("/restore", data={"name": "moved", "csrf": csrf_of(eve.get("/new-wiki"))},
                   files={"download": ("moving.zip", data, "application/zip")})
    assert r.status_code == 303, r.text
    copy = eve.page("moved", "Story")
    assert copy["source"] == "Once.\n" and copy["revision_number"] == 3
    html = eve.get(f"/page/{copy['id']}/history")
    assert f"ann<span class=\"at\">@{ann.server.domain}</span>" in html and "bob" in html and "restored" in html
    # It's a subwiki like any other now: Bob can open it from his server, with its credits.
    there = bob.page(f"moved@{eve.server.domain}", "Story")
    assert there["source"] == "Once.\n"
    assert "ann" in bob.get(f"/page/{there['id']}/history")


def comments(server, page_title):
    return server.sql("SELECT c.*, u.ap_id author, t.ap_id topic FROM comments c JOIN pages p ON p.id=c.page_id "
                      "LEFT JOIN users u ON u.id=c.author_id LEFT JOIN comments t ON t.id=c.topic_id "
                      "WHERE p.title=? ORDER BY c.id", page_title)


def said(server, page_title, status="shown"):
    return {c["source"].strip() for c in comments(server, page_title) if c["status"] == status}


def comment(person, wiki, about, source, **more):
    page = person.page(wiki, about)
    r = person.post(f"/page/{page['id']}/talk", source=source, **more)
    assert r.status_code == 303, r.text
    return comments(person.server, about)[-1]


def test_19_to_22_talk(servers, ann, bob, eve):
    w = ann.wiki("chatty")
    ann.write("chatty", "Dough", "x")
    for person in (bob, eve):
        person.get(f"/w/{w}/Dough")
    eve.post(f"/wiki/{w}/follow")
    wait_for(lambda: eve.server.sql("SELECT 1 FROM follows WHERE accepted"), "the follow")
    eve.post(f"/page/{eve.page(w, 'Dough')['id']}/watch")

    topic = comment(bob, w, "Dough", "How long?", title="Baking")                             # 19
    wait_for(lambda: "How long?" in said(ann.server, "Dough"), "the comment to arrive")
    wait_for(lambda: "How long?" in said(bob.server, "Dough"), "the answer")
    wait_for(lambda: "How long?" in said(eve.server, "Dough"), "the announcement")
    wait_for(lambda: comments(eve.server, "Dough")[0]["confirmed"] == 1, "the check")
    assert "commented on" in eve.get("/alerts")
    comment(eve, w, "Dough", "An hour.", topic=comments(eve.server, "Dough")[0]["id"])
    wait_for(lambda: "An hour." in said(ann.server, "Dough"), "the reply to arrive")
    assert comments(ann.server, "Dough")[1]["topic"] == topic["ap_id"]
    # Bob's server doesn't follow, so it asks when the talk page is opened.
    bob.server.sql("UPDATE pages SET talk_fetched_at=NULL")
    html = bob.get(f"/page/{bob.page(w, 'Dough')['id']}/talk")
    assert "An hour." in html and "How long?" in html and "author not confirmed" not in html
    assert "replied in" in bob.get("/alerts")

    note = {"id": topic["ap_id"], "type": "Note", "wikiComment": True, "attributedTo": bob.id}              # 21
    page_id, wiki_id = ann.page("chatty", "Dough")["ap_id"], f"{ann.server.base}/w/chatty"
    inbox = f"{ann.server.base}/inbox"
    note = httpx.get(topic["ap_id"], headers=AP).json()
    create = {"id": topic["activity_id"], "type": "Create", "actor": bob.id, "object": note}
    assert signed(bob, create, inbox) == 202 and len(comments(ann.server, "Dough")) == 2
    new = {**note, "id": f"{bob.server.base}/comment/forged"}
    new.pop("@context", None)
    assert signed(eve, {**create, "id": f"{bob.server.base}/x1", "object": new}, inbox) in (401, 403)
    assert signed(eve, {**create, "id": f"{eve.server.base}/x2", "actor": eve.id, "object": new}, inbox) == 403
    assert len(comments(ann.server, "Dough")) == 2
    for n, (reason, changes) in enumerate({
            "invalid": {"source": {"content": " ", "mediaType": "text/markdown"}}, "license-mismatch": {"license": "x"},
            "topic-gone": {"inReplyTo": f"{ann.server.base}/comment/none"}, "expired": {"published": "2020-01-01T00:00:00Z"},
    }.items()):
        bad = {**new, "id": f"{bob.server.base}/comment/bad{n}", **changes}
        assert signed(bob, {**create, "id": f"{bob.server.base}/bad{n}", "object": bad}, inbox, 202)
        last = comments(ann.server, "Dough")[-1]
        assert (last["status"], last["reason"]) == ("refused", reason)
    # Only the subwiki can announce comments, and only its own.
    fake = {"id": f"{bob.server.base}/y", "type": "Announce", "actor": bob.id,
            "object": {**create, "object": {**new, "attributedTo": ann.id}}}
    signed(bob, fake, f"{eve.server.base}/inbox")
    assert len(comments(eve.server, "Dough")) == 2

    bob.post(f"/comments/{topic['id']}/remove")                                                     # 22
    for server in servers:
        wait_for(lambda: "How long?" not in said(server, "Dough"), f"the removal on {server.name}")
    assert said(ann.server, "Dough") == said(eve.server, "Dough") == {"An hour."}
    reply = [c for c in comments(ann.server, "Dough") if c["source"].strip() == "An hour."][0]
    ann.post(f"/comments/{reply['id']}/remove", note="Wrong")
    wait_for(lambda: not said(eve.server, "Dough"), "the second removal")
    bob.server.sql("UPDATE pages SET talk_fetched_at=NULL")
    assert "An hour." not in bob.get(f"/page/{bob.page(w, 'Dough')['id']}/talk")
    assert page_id and wiki_id


def test_mentions_between_servers(ann, bob, eve):
    """Eve's server doesn't follow the subwiki or have the page, but she's told."""
    w = ann.wiki("naming")
    ann.write("naming", "Crust", "x")
    bob.get(f"/w/{w}/Crust")
    names = [p.id.rsplit("/", 1)[1] for p in (ann, bob, eve)]
    a, b, e = (f"{name}@{p.server.base.split('//')[1]}" for name, p in zip(names, (ann, bob, eve)))
    eve.post(f"/messages/{a}", text="So we know each other")
    wait_for(lambda: ann.server.sql("SELECT 1 FROM users WHERE ap_id=?", eve.id), "Ann's server to know Eve")
    comment(bob, w, "Crust", f"@{names[1]} is me. @{a} and @{e}, what do you think?", title="Dark?")
    wait_for(lambda: "mentioned you in" in ann.get("/alerts"), "Ann's alert")
    wait_for(lambda: "mentioned you in" in eve.get("/alerts"), "Eve's alert")
    assert eve.page(w, "Crust") and "Dark?" in eve.get("/alerts")
    html = eve.get(f"/page/{eve.page(w, 'Crust')['id']}/talk")
    assert f'href="/u/{b}"' in html and f'href="/u/{names[2]}"' in html         # the same people as where it was written
    assert "mentioned you" not in bob.get("/alerts")


def test_20_talk_review(ann, bob):
    w = ann.wiki("shy", "reviewNewcomers")
    ann.write("shy", "Manners", "x")
    comment(bob, w, "Manners", "Hello!", title="Hi")
    wait_for(lambda: "Hello!" in said(bob.server, "Manners", "held"), "the comment to be held")
    assert "Only you can see this" in bob.get(f"/page/{bob.page(w, 'Manners')['id']}/talk")
    ann.post(f"/comments/{comments(ann.server, 'Manners')[-1]['id']}/approve")
    wait_for(lambda: "Hello!" in said(bob.server, "Manners"), "the approval")
    comment(bob, w, "Manners", "Buy things.", title="Offer")
    wait_for(lambda: "Buy things." in said(ann.server, "Manners", "held"), "the second comment")
    ann.post(f"/comments/{comments(ann.server, 'Manners')[-1]['id']}/reject", note="No adverts")
    wait_for(lambda: "Buy things." in said(bob.server, "Manners", "refused"), "the refusal")
    assert "No adverts" in bob.get(f"/page/{bob.page(w, 'Manners')['id']}/talk")


def test_talk_while_the_home_server_is_down(ann, bob):
    w = ann.wiki("sleepy")
    ann.write("sleepy", "Nap", "x")
    bob.page(w, "Nap")
    ann.server.stop()
    try:
        comment(bob, w, "Nap", "Anyone?", title="Hello")
        time.sleep(1)
        assert said(bob.server, "Nap", "sending") == {"Anyone?"}
        html = bob.get(f"/page/{bob.page(w, 'Nap')['id']}/talk")
        assert "On its way to" in html and "reached right now" in html
    finally:
        ann.server.start()
    wait_for(lambda: said(bob.server, "Nap") == {"Anyone?"}, "the comment to be shown")
    # As if the answer had been lost.
    bob.server.sql("UPDATE comments SET status='sending', sent_at=? WHERE source LIKE 'Anyone%'",
                   (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S.%f"))
    wait_for(lambda: said(bob.server, "Nap") == {"Anyone?"}, "the answer to the second sending")
    assert len(comments(ann.server, "Nap")) == 1


def test_23_replies_from_other_software(ann, bob, eve):
    """Eve's server stands in for Mastodon."""
    ann.wiki("plaza")
    ann.write("plaza", "Square", "x")
    page, public = ann.page("plaza", "Square"), "https://www.w3.org/ns/activitystreams#Public"
    inbox = f"{ann.server.base}/inbox"

    def reply(n, text, to=(public,), about=None, **more):
        note = {"id": f"{eve.server.base}/statuses/{n}", "type": "Note", "attributedTo": eve.id, "to": list(to),
                "inReplyTo": about or page["ap_id"], "content": text, "name": None,
                "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **more}
        return signed(eve, {"id": f"{eve.server.base}/statuses/{n}/activity", "type": "Create", "actor": eve.id,
                            "to": list(to), "object": note}, inbox)
    reply(1, "<p>Off by default</p>")
    assert not comments(ann.server, "Square")
    assert httpx.get(page["ap_id"], headers=AP).json()["commentsEnabled"] is False
    r = ann.post("/wiki/plaza/settings", title="Plaza", policy="open", talk="anyone")
    assert r.status_code == 303
    assert httpx.get(page["ap_id"], headers=AP).json()["commentsEnabled"] is True
    reply(2, "<p>Just between us</p>", to=(ann.id,))                     # it's a message to Ann instead
    assert inbox_of(ann)[-1]["text"] == "Just between us"
    assert not comments(ann.server, "Square")
    reply(3, '<p><span class="h-card"><a href="x">@<span>plaza</span></a></span> Nice <b>page</b> &lt;b&gt;</p><p>Really</p>')
    first = comments(ann.server, "Square")[-1]
    assert first["source"].strip() == "Nice page <b>\n\nReally" and first["outside"] and first["status"] == "shown"
    reply(4, "<p>And another</p>", about=first["ap_id"])
    reply(5, "<p>Deeper</p>", about=f"{eve.server.base}/statuses/4", to=(f"{eve.id}/followers",), cc=[public])
    assert [c["topic"] for c in comments(ann.server, "Square")] == [None, first["ap_id"], first["ap_id"]]
    assert not ann.server.sql("SELECT 1 FROM deliveries WHERE payload LIKE '%/statuses/3/activity%' AND "
                              "payload LIKE '%\"Accept\"%'")
    html = ann.get(f"/page/{page['id']}/talk")
    assert "from the Fediverse" in html and "Nice page &lt;b&gt;" in html
    html = bob.get(f"/page/{bob.page(f'plaza@{ann.server.domain}', 'Square')['id']}/talk")
    assert "Really" in html and "Deeper" in html and "from the Fediverse" in html
    # Answers go straight to her, from their authors, wherever those are.
    for who, at, words in ((ann, page, "Thanks, Eve"), (bob, bob.page(f"plaza@{ann.server.domain}", "Square"), "From me too")):
        topic = who.server.sql("SELECT id FROM comments WHERE ap_id=?", first["ap_id"])[0][0]
        assert who.post(f"/page/{at['id']}/talk", source=words, topic=topic).status_code == 303
        wait_for(lambda: words in said(ann.server, "Square"))
        wait_for(lambda: who.server.sql("SELECT 1 FROM deliveries WHERE signer=? AND inbox LIKE ?", who.id, eve.server.base + "%"))
        mine = who.server.sql("SELECT id, ap_id FROM comments WHERE source LIKE ?", words + "%")[0]
        note = httpx.get(mine[1], headers=AP).json()
        assert note["tag"] == [{"type": "Mention", "href": eve.id, "name": f"@{eve.name}@{eve.server.domain}"}] and eve.id in note["cc"]
        n = who.server.sql("SELECT count(*) FROM deliveries WHERE signer=? AND inbox LIKE ?", who.id, eve.server.base + "%")[0][0]
        assert who.post(f"/comments/{mine[0]}/remove").status_code == 303
        assert who.server.sql("SELECT count(*) FROM deliveries WHERE signer=? AND inbox LIKE ?", who.id, eve.server.base + "%")[0][0] == n + 1
        wait_for(lambda: words not in said(ann.server, "Square"))
    actor = httpx.get(f"{ann.server.base}/.well-known/webfinger?resource=acct:actor@{ann.server.domain}").json()
    assert actor["links"][-1]["href"] == f"{ann.server.base}/actor"           # Mastodon asks, before it trusts our requests
    signed(eve, {"id": f"{eve.server.base}/del4", "type": "Delete", "actor": eve.id,
                 "object": {"id": f"{eve.server.base}/statuses/4", "type": "Tombstone"}}, inbox)
    assert said(ann.server, "Square") == {"Nice page <b>\n\nReally", "Deeper"}


def test_looks_travel(ann, bob):
    w = ann.wiki("pretty")
    r = ann.post("/wiki/pretty/look", accent="violet", menu="- [[Home]]", css="h1 { color: red }")
    assert r.status_code == 303, r.text
    ann.server.sql("UPDATE wikis SET language='de' WHERE name='pretty'")
    html = bob.get(f"/w/{w}")
    assert '<div class="text" lang="de">' in html and 'data-accent="violet"' in html and 'class="side-menu"' in html and f"/w/{w}" in html
    link = re.search(r'<link rel="stylesheet" href="(/wiki/[^"]+)">', html)[1]
    assert bob.get(link) == "h1 { color: red }\n"


def editor_text(html):
    import html as h
    return h.unescape(re.search(r'<textarea id="source"[^>]*>(.*?)</textarea>', html, re.S)[1])


def test_24_25_forks(servers, ann, bob, eve):
    from io import BytesIO
    from PIL import Image
    w = ann.wiki("source", policy="reviewNewcomers")
    png = BytesIO()
    Image.new("RGB", (6, 6), "red").save(png, "PNG")
    data = {"csrf": csrf_of(ann.get("/about")), "credit": "Taken by Ann"}
    assert ann.c.post("/wiki/source/files", data=data, files={"picture": ("loaf.png", png.getvalue())}).status_code == 303
    ann.write("source", "Bread", "one\n\ntwo [[!source/Yeast]]\n\nthree\n\n[[File:loaf.png]]")
    page = ann.edit("source", "Bread", "ONE\n\ntwo [[!source/Yeast]]\n\nthree\n\n[[File:loaf.png]]", summary="Louder")
    hidden = ann.edit("source", "Bread", "PRIVATE")
    ann.post(f"/page/{page['id']}/revert", number="2")
    ann.post(f"/rev/{ann.server.sql('SELECT id FROM revisions WHERE page_id=? AND number=3', page['id'])[0][0]}/hide")
    assert hidden

    # 24: Bob forks it, having seen only its newest version. The texts of the older ones follow.
    mine = bob.wiki("bobs")
    copy = bob.page(w, "Bread")
    r = bob.post(f"/page/{copy['id']}/fork", into="bobs", title="Bread")
    assert r.status_code == 303, r.text
    html = bob.get("/w/bobs/Bread")
    assert "Forked from" in html and "couldn't be copied" not in html
    fork = bob.page("bobs", "Bread")
    assert fork["revision_number"] == 5 and fork["fork_of"] == f"{ann.server.base}/page/{page['id']}"
    assert f"[[!source@{ann.server.domain}/Yeast]]" in fork["source"]
    assert bob.server.sql("SELECT credit FROM files")[0][0] == "Taken by Ann"
    assert bob.c.get("/files/bobs/loaf.png").status_code == 200

    def texts():
        return [r["source"] for r in bob.server.sql("SELECT source FROM revisions WHERE page_id=? ORDER BY number", fork["id"])]
    wait_for(lambda: texts()[0] and texts()[1], "the older texts", 40)
    assert texts()[0].startswith("one") and texts()[2] is None                     # what was hidden isn't copied
    history = bob.get(f"/page/{fork['id']}/history")
    assert "Louder" in history and "ann" in history and "from the original" in history

    # Others see the fork as a fork.
    eve.get(f"/w/{mine}/Bread")
    assert "Forked from" in eve.get(f"/w/{mine}/Bread")

    # 25: Bob is new at Ann's, so she decides whether it's listed. Then everyone can find it.
    wait_for(lambda: ann.server.sql("SELECT 1 FROM versions WHERE status='held'"), "Ann to hear of the fork")
    their_copy = eve.page(w, "Bread")
    assert mine in ann.get("/review")
    v = ann.server.sql("SELECT id FROM versions")[0][0]
    ann.post(f"/versions/{v}", show="1")
    assert f"!{mine}" in eve.get(f"/page/{their_copy['id']}/versions") and f"!{mine}" in ann.get(f"/page/{page['id']}/versions")

    # Comparing, and bringing changes over, both ways.
    ann.edit("source", "Bread", "ONE\n\nTWO [[!source/Yeast]]\n\nthree\n\n[[File:loaf.png]]")
    bob.edit("bobs", "Bread", fork["source"].replace("three", "THREE"))
    assert "Bring its changes" in bob.get(f"/page/{fork['id']}/compare?to={fork['fork_of']}")
    text = editor_text(bob.get(f"/page/{fork['id']}/bring?to={fork['fork_of']}"))
    assert "TWO" in text and "THREE" in text and "<<<<" not in text
    text = editor_text(ann.get(f"/page/{page['id']}/bring?to={fork['ap_id']}"))
    assert "TWO" in text and "THREE" in text and "[[!source/Yeast]]" in text
    # Offered back, it's an ordinary edit, and waits like one.
    text = editor_text(bob.get(f"/page/{copy['id']}/bring?to={fork['ap_id']}"))
    bob.edit(w, "Bread", text, summary="From my fork")
    assert bob.settled("held")["status"] == "held"

    # Nobody can list a page on another server as a fork, or speak for another person.
    note = {"id": f"{eve.server.base}/activities/offer/f1", "type": "Offer", "actor": eve.id, "target": f"{ann.server.base}/w/source",
            "object": {"id": f"{bob.server.base}/page/1", "type": "Article", "name": "Fake", "wikiAddress": f"!bobs@{bob.server.domain}",
                       "forkedFrom": {"id": fork["fork_of"]}}}
    assert signed(eve, note, f"{ann.server.base}/inbox") == 403
    note["object"].update(id=f"{eve.server.base}/page/1")
    assert signed(eve, note, f"{ann.server.base}/inbox") == 403
    assert len(ann.server.sql("SELECT 1 FROM versions")) == 1


def test_26_hiding_travels(ann, bob, eve):
    w = ann.wiki("secrets")
    ann.write("secrets", "Bread", "one")
    bob.get(f"/w/{w}")
    bob.post(f"/wiki/{w}/follow")
    copy = bob.page(w, "Bread")
    eve.edit(w, "Bread", "PRIVATE", summary="PRIVATE too")                       # her server doesn't follow the subwiki
    edit = eve.settled("accepted")
    page = ann.page("secrets", "Bread")
    wait_for(lambda: bob.page(w, "Bread")["source"] == "PRIVATE\n", "Eve's edit at Bob's")
    ann.post(f"/page/{page['id']}/revert", number="1")
    wait_for(lambda: bob.page(w, "Bread")["revision_number"] == 3, "the revert at Bob's")
    eve.get(f"/w/{w}/Bread")
    eve.server.sql("UPDATE pages SET fetched_at='2020-01-01 00:00:00.000000'")
    assert eve.page(w, "Bread")["revision_number"] == 3
    rev = ann.server.sql("SELECT id FROM revisions WHERE page_id=? AND number=2", page["id"])[0][0]
    assert ann.post(f"/rev/{rev}/hide", note="Private").status_code == 303

    def gone(person):
        rows = person.server.sql("SELECT source, summary, hidden FROM revisions WHERE ap_id=?", f"{ann.server.base}/rev/{rev}")
        return tuple(rows[0]) == (None, "", 1)
    wait_for(lambda: gone(bob), "Bob's server to drop it")
    wait_for(lambda: gone(eve), "Eve's server to drop it")
    assert httpx.get(edit["ap_id"], headers=AP).status_code == 410
    bob.get(f"/page/{copy['id']}/diff?new=2", 403)
    assert "PRIVATE" not in bob.get(f"/page/{copy['id']}/history")
    ann.post(f"/rev/{rev}/hide", undo="1")
    wait_for(lambda: bob.server.sql("SELECT source FROM revisions WHERE ap_id=?", f"{ann.server.base}/rev/{rev}")[0][0]
             == "PRIVATE\n", "it to come back")


def test_rules_for_a_server(ann, bob, eve):
    w = ann.wiki("gates")
    ann.write("gates", "Bread", "one")
    host = bob.server.domain.split(":")[0]
    # The test servers share a host, so this is for both of the others.
    assert ann.post("/wiki/gates/server", domain=host, rule="hold").status_code == 400            # it's also this one's
    ann.server.sql("INSERT INTO server_rules (wiki_id, domain, rule, note, created_at) SELECT id, ?, 'hold', '', "
                   "'2026-01-01 00:00:00.000000' FROM wikis WHERE name='gates'", host)
    bob.edit(w, "Bread", "two")
    assert "waits for a moderator" in bob.settled("held")["note"]
    assert "Always reviewed" in ann.get("/wiki/gates/settings")
    ann.post("/wiki/gates/role", who=f"bob@{bob.server.domain}", role="editor")                   # he's known to be fine
    bob.edit(w, "Bread", "three")
    assert bob.settled("accepted")["status"] == "accepted"
    assert "account on this server" in ann.post("/wiki/gates/role", who=f"bob@{bob.server.domain}", role="reviewer").text
    ann.server.sql("UPDATE server_rules SET rule='ban'")
    eve.edit(w, "Bread", "four")
    assert eve.settled("refused")["reason"] == "banned"
    ann.server.sql("DELETE FROM server_rules")


def test_27_directory(ann, bob):
    w = ann.wiki("findme")
    ann.write("findme", "Bread", "one")
    ann.wiki("emptyone")
    ann.wiki("unseen")                                      # nobody at Bob's has ever opened this one
    ann.write("unseen", "Bread", "one")
    bob.get(f"/w/{w}")
    bob.server.sql("DELETE FROM key_values WHERE key LIKE 'directory %'")
    wait_for(lambda: bob.server.sql("SELECT 1 FROM listings WHERE name='unseen'"), "Ann's directory at Bob's", 40)
    html = bob.get("/directory")
    assert f'href="/w/{w}"' in html and f'href="/w/unseen@{ann.server.domain}"' in html and "emptyone" not in html


def test_28_moved(ann, bob, eve):
    """Moving itself comes later. Here Ann's server is made to say what one that can would say."""
    old, new = ann.wiki("leaving"), eve.wiki("arrived")
    ann.write("leaving", "Bread", "one")
    eve.write("arrived", "Bread", "one")
    old_id, new_id = f"{ann.server.base}/w/leaving", f"{eve.server.base}/w/arrived"
    bob.get(f"/w/{old}/Bread")
    bob.post(f"/wiki/{old}/follow")
    follows = ("SELECT w.name, f.accepted FROM follows f JOIN wikis w ON w.id=f.wiki_id JOIN users u ON u.id=f.user_id "
               "WHERE u.username='bob' AND w.name IN ('leaving', 'arrived')")
    wait_for(lambda: [tuple(r) for r in bob.server.sql(follows)] == [("leaving", 1)], "the follow")
    subwiki = type("W", (), {"server": ann.server, "id": old_id})
    move = {"id": f"{old_id}#move", "type": "Move", "actor": old_id, "object": old_id, "target": new_id, "to": [f"{old_id}/followers"]}
    signed(subwiki, move, f"{bob.server.base}/inbox", 202)
    assert [tuple(r) for r in bob.server.sql(follows)] == [("leaving", 1)]             # the new one doesn't agree

    # A stand-in that does agree: Eve's subwiki, as its own server would describe it.
    import http.server
    import threading
    actor = httpx.get(new_id, headers=AP).json()

    class Agreeing(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            base = f"http://{self.headers['Host']}"
            obj = {**json.loads(json.dumps(actor).replace(eve.server.base, base)), "alsoKnownAs": [old_id]}
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/activity+json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.send_response(202)
            self.end_headers()

        def log_message(self, *args):
            pass
    stand_in = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Agreeing)
    threading.Thread(target=stand_in.serve_forever, daemon=True).start()
    try:
        there = f"127.0.0.1:{stand_in.server_port}"
        move.update(id=f"{old_id}#move2", target=f"http://{there}/w/arrived")
        assert signed(bob, {**move, "actor": bob.id}, f"{ann.server.base}/inbox") == 202             # not his to say
        signed(subwiki, move, f"{bob.server.base}/inbox", 202)
        wait_for(lambda: [r["name"] for r in bob.server.sql(follows)] == ["arrived"], "the follow to switch over")
        html = bob.get(f"/w/{old}/Bread")
        assert "has moved to" in html and f"/w/arrived@{there}" in html
        page = bob.page(old, "Bread")
        r = bob.post(f"/page/{page['id']}/edit", source="two", base=page["revision_id"], title="Bread")
        assert r.status_code == 410 and "has moved" in r.text and "two" in r.text
        assert f'href="/w/{old}"' not in bob.get("/directory")
    finally:
        stand_in.shutdown()


def test_29_minor_edits_and_category_texts_travel(ann, bob, eve):
    w = ann.wiki("tools")
    ann.write("tools", "Bread", "Fluor.\n\nCategory: Basics")
    ann.write("tools", "Category:Basics", "Where to **begin**.\n\nCategory: Everything")
    bob.edit(w, "Bread", "Flour.\n\nCategory: Basics", summary="Spelling", minor="1")
    assert bob.settled("accepted")["minor"] == 1
    page = ann.page("tools", "Bread")
    assert ann.server.sql("SELECT minor FROM revisions WHERE id=?", page["revision_id"])[0][0] == 1
    copy = eve.page(w, "Bread")
    assert eve.server.sql("SELECT minor FROM revisions WHERE id=?", copy["revision_id"])[0][0] == 1
    # A category's text is fetched when someone opens the category, and can be edited from there.
    html = eve.get(f"/wiki/{w}/category/Basics")
    assert "Where to <strong>begin" in html and "Bread" in html and f"/wiki/{w}/category/Everything" in html
    about = eve.server.sql("SELECT p.* FROM pages p WHERE p.title='Category:Basics'")[0]
    base = re.search(r'name="base" value="(\d+)"', eve.get(f"/page/{about['id']}/edit"))[1]
    eve.post(f"/page/{about['id']}/edit", base=base, title="Category:Basics", source="Start here.")
    eve.settled("accepted")
    assert "Start here." in ann.get("/wiki/tools/category/Basics")
    assert "Write about this category" in eve.get(f"/wiki/{w}/category/Nothing")


def test_30_pictures_in_sizes(ann, bob):
    from io import BytesIO
    from PIL import Image
    w = ann.wiki("sizes")

    def send(path, colour, **more):
        out = BytesIO()
        Image.new("RGB", (900, 600), colour).save(out, "PNG")
        data = {"csrf": csrf_of(ann.get("/about")), "credit": "Ann", **more}
        assert ann.c.post(path, data=data, files={"picture": ("loaf.png", out.getvalue())}).status_code == 303
    send("/wiki/sizes/files", "red")
    ann.write("sizes", "Bread", "```gallery\nloaf.png | One\n```\n\n[[File:loaf.png|300px|right|Two]]")
    html = bob.get(f"/w/{w}/Bread")
    src = f"{ann.server.base}/files/sizes/loaf.png?width=600"
    assert f'src="{src}"' in html and 'class="gallery"' in html

    def seen():
        img = Image.open(BytesIO(httpx.get(src).content)).convert("RGB")
        return img.size, img.getpixel((1, 1))
    assert seen() == ((800, 533), (255, 0, 0))
    send("/wiki/sizes/file/loaf.png", "blue")
    assert seen() == ((800, 533), (0, 0, 255))
    # A fork takes the pictures of a gallery along too.
    bob.wiki("sizes2")
    bob.post(f"/page/{bob.page(w, 'Bread')['id']}/fork", into="sizes2", title="Bread")
    assert bob.c.get("/files/sizes2/loaf.png").status_code == 200


def picture(colour="red", size=(900, 600), kind="PNG"):
    from io import BytesIO
    from PIL import Image
    out = BytesIO()
    Image.new("RGB", size, colour).save(out, kind)
    return out.getvalue()


def send_picture(person, path, data, credit="Me, CC0", filename="loaf.png", **more):
    more = {"csrf": csrf_of(person.get("/about")), "credit": credit, **more}
    return person.c.post(path, data=more, files={"picture": (filename, data)})


def offer_of(person):
    return person.server.sql("SELECT o.*, length(o.data) size FROM picture_offers o JOIN users u ON u.id=o.author_id "
                             "WHERE u.ap_id=? ORDER BY o.id DESC", person.id)[0]


def settled_picture(person, *statuses):
    wait_for(lambda: offer_of(person)["status"] in (statuses or ("accepted", "refused")), f"{person.name}'s picture to be settled")
    return offer_of(person)


def test_31_old_addresses_and_rename_rules_travel(ann, bob, eve):
    w = ann.wiki("titles")
    ann.write("titles", "Bred", "Flour.")
    bob.get(f"/w/{w}/Bred")
    bob.post(f"/wiki/{w}/follow")
    follows = "SELECT f.accepted FROM follows f JOIN wikis w ON w.id=f.wiki_id WHERE w.name='titles'"
    wait_for(lambda: [r for r in bob.server.sql(follows) if r["accepted"]], "the follow")
    page = ann.page("titles", "Bred")["id"]
    ann.post(f"/page/{page}/rename", title="Bread")
    old = "SELECT a.title FROM aliases a JOIN wikis w ON w.id=a.wiki_id WHERE w.name='titles'"
    wait_for(lambda: [r["title"] for r in bob.server.sql(old)] == ["Bred"], "the rename")
    assert eve.page(w, "Bread") and [r["title"] for r in eve.server.sql(old)] == ["Bred"]   # someone new hears of it too
    ann.post(f"/page/{page}/old-title", title="Bred")
    wait_for(lambda: not bob.server.sql(old), "the old address to go")

    # Who can rename: the editor elsewhere leaves the title alone, and a server that doesn't know the rule is refused.
    ann.post("/wiki/titles/settings", title="Titles", policy="open", talk="wikis", rename="moderators")
    rule = "SELECT rename_policy FROM wikis WHERE name='titles'"
    wait_for(lambda: bob.server.sql(rule)[0][0] == "moderators", "the rule")
    copy = bob.page(w, "Bread")
    assert 'type="hidden" name="title" value="Bread"' in bob.get(f"/page/{copy['id']}/edit")
    bob.server.sql("UPDATE wikis SET rename_policy='editors' WHERE name='titles'")
    bob.post(f"/page/{copy['id']}/edit", base=copy["revision_id"], title="Loaf", source="Flour. More.")
    edit = bob.settled("refused")
    assert edit["reason"] == "not-permitted" and "Only moderators can rename" in edit["note"]
    assert ann.page("titles", "Bread")["source"] == "Flour.\n"


def test_32_adding_a_picture_from_elsewhere(servers, ann, bob, eve):
    w = ann.wiki("snaps")
    assert "None yet" in bob.get(f"/wiki/{w}/files")
    photo = picture()
    assert send_picture(bob, f"/wiki/{w}/files", b"not a picture").status_code == 400
    assert send_picture(bob, f"/wiki/{w}/files", photo, name="My loaf").status_code == 303
    offer = settled_picture(bob, "accepted")
    assert offer["size"] is None                                                            # no need to keep it
    assert bob.c.get(offer["url"]).status_code == 404
    file = ann.server.sql("SELECT * FROM files WHERE name='My_loaf.png'")[0]
    assert file["uploader"] == f"bob@{bob.server.domain}" and file["credit"] == "Me, CC0"
    html = bob.get(f"/wiki/{w}/files")
    assert "My_loaf.png" in html and "On its way" not in html
    assert f"{ann.server.base}/files/snaps/My_loaf.png?width=400" in html
    assert bob.c.get("/api/titles", params={"q": "File:loaf", "wiki": w}).json() == ["File:My_loaf.png"]
    assert "My_loaf.png" in bob.get(f"/wiki/{w}/file/My_loaf.png")
    bob.get(f"/wiki/{w}/file/Other.png", 404)

    # The same name again, and putting another in its place: by whoever added it, but not just anyone.
    send_picture(eve, f"/wiki/{w}/files", picture("green"), name="my_LOAF")
    assert settled_picture(eve)["reason"] == "name-taken"
    html = eve.get(f"/wiki/{w}/files")
    assert "Not accepted" in html and "already a picture with this name" in html
    eve.post(f"/pictures/{offer_of(eve)['id']}/dismiss")
    assert "Not accepted" not in eve.get(f"/wiki/{w}/files")
    send_picture(eve, f"/wiki/{w}/file/My_loaf.png", picture("green"))
    assert settled_picture(eve)["reason"] == "not-permitted"
    assert send_picture(bob, f"/wiki/{w}/file/My_loaf.png", picture("blue", kind="JPEG")).status_code == 400
    assert send_picture(bob, f"/wiki/{w}/file/My_loaf.png", picture("blue")).status_code == 303
    settled_picture(bob, "accepted")
    assert len(ann.server.sql("SELECT v.* FROM file_versions v JOIN files f ON f.id=v.file_id WHERE f.name='My_loaf.png'")) == 1
    assert "What it was before" in ann.get("/wiki/snaps/file/My_loaf.png")

    # Newcomers wait until their edits have been approved, as at home.
    r = ann.wiki("snaps2", policy="reviewNewcomers")
    send_picture(bob, f"/wiki/{r}/files", photo)
    offer = settled_picture(bob, "refused")
    assert offer["reason"] == "not-permitted" and "first edits" in offer["note"]
    assert not ann.server.sql("SELECT f.* FROM files f JOIN wikis w ON w.id=f.wiki_id WHERE w.name='snaps2'")


def test_a_pictures_page_from_elsewhere(ann, bob, eve):
    w = ann.wiki("snaps5")
    send_picture(ann, "/wiki/snaps5/files", picture("green"), name="Roll")
    assert ann.post("/wiki/snaps5/file/Roll.png/talk", title="Hm", source="Which flour?").status_code == 303
    send_picture(bob, f"/wiki/{w}/files", picture(), name="Bun")
    settled_picture(bob, "accepted")
    at = f"/wiki/{w}/file/Bun.png"
    assert "Nobody has described" in bob.get(at) and "describing it first" in bob.get(f"{at}/talk")
    bob.write(w, "File:Bun.png", "A round one.")
    bob.settled("accepted")
    assert "A round one." in ann.get("/wiki/snaps5/file/Bun.png") and "A round one." in bob.get(at)
    bob.write(w, "File:None.png", "Nothing.")
    assert bob.settled("refused")["reason"] == "not-permitted"

    copy = bob.server.sql("SELECT * FROM pages WHERE title='File:Bun.png'")[0]
    bob.post(f"/page/{copy['id']}/edit", base=copy["revision_id"], title=copy["title"], source="A round one.\n\nCategory: Buns")
    bob.settled("accepted")
    assert "/files/snaps5/Bun.png?width=400" in ann.get("/wiki/snaps5/category/Buns")
    bob.get(at)
    wait_for(lambda: f"{ann.server.base}/files/snaps5/Bun.png?width=400" in bob.get(f"/wiki/{w}/category/Buns"), "the category")

    # Another credit, without a new picture.
    before = ann.server.sql("SELECT * FROM files WHERE name='Bun.png'")[0]
    assert bob.post(f"{at}/credit", credit="Bob, CC BY 4.0").status_code == 303
    settled_picture(bob, "accepted")
    after = ann.server.sql("SELECT * FROM files WHERE name='Bun.png'")[0]
    assert after["credit"] == "Bob, CC BY 4.0" and after["data"] == before["data"] and after["created_at"] == before["created_at"]
    assert not ann.server.sql("SELECT v.id FROM file_versions v WHERE v.file_id=?", after["id"])
    assert "Bob, CC BY 4.0" in bob.get(at)
    eve.post(f"{at}/credit", credit="Eve")
    assert settled_picture(eve)["reason"] == "not-permitted"

    # A talk page started at home, before there's a description, can be read elsewhere.
    there = f"/wiki/{w}/file/Roll.png"
    assert "Nobody has described" in bob.get(there)
    page = re.search(r"/page/(\d+)/talk", bob.get(there))
    assert "Which flour?" in bob.get(page[0])


def test_32_a_picture_while_the_home_server_is_down(servers, ann, bob):
    w = ann.wiki("snaps3")
    bob.get(f"/wiki/{w}/files")
    servers[0].stop()
    try:
        assert send_picture(bob, f"/wiki/{w}/files", picture()).status_code == 303
        html = bob.get(f"/wiki/{w}/files")
        assert "On its way" in html and offer_of(bob)["size"] > 0
    finally:
        servers[0].start()
    settled_picture(bob, "accepted")


def test_33_forged_pictures(ann, bob, eve):
    from fediwiki.pictures import picture_digest
    ann.wiki("snaps4")
    wiki_id, inbox = f"{ann.server.base}/w/snaps4", f"{ann.server.base}/inbox"

    def message(n, sender=bob, **changes):
        base = sender.server.base
        obj = {"id": f"{base}/picture/{n}", "type": "Image", "attributedTo": sender.id, "audience": wiki_id, "name": f"{n}.png",
               "url": f"{base}/about", "mediaType": "image/png", "pictureDigest": picture_digest(b""), "credit": "Me",
               "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **changes}
        return {"@context": "https://www.w3.org/ns/activitystreams", "id": f"{base}/activities/offer/{n}", "type": "Offer",
                "actor": sender.id, "to": [wiki_id], "target": wiki_id, "object": obj}

    def outcome(n):
        row = wait_for(lambda: ann.server.sql("SELECT * FROM picture_offers WHERE ap_id LIKE ? AND status!='fetching'", f"%/picture/{n}"),
                       f"an answer to {n}")[0]
        return row["status"], row["reason"]
    signed(bob, message("p1", attributedTo=eve.id), inbox, 403)                             # someone else's
    signed(bob, message("p2", url=f"{eve.server.base}/about"), inbox, 403)                  # on another server
    signed(bob, message("p3", url=f"{ann.server.base}/about"), inbox, 403)                  # on the subwiki's own
    signed(bob, message("p4"), inbox, 202)
    assert outcome("p4") == ("refused", "invalid")                                          # not what the digest says
    about = httpx.get(f"{bob.server.base}/static/icon.svg").content
    signed(bob, message("p5", url=f"{bob.server.base}/static/icon.svg", pictureDigest=picture_digest(about)), inbox, 202)
    assert outcome("p5") == ("refused", "invalid")                                          # it isn't a picture we take
    signed(bob, message("p6", url=f"{bob.server.base}/picture/none"), inbox, 202)
    assert outcome("p6") == ("refused", "unavailable")
    signed(bob, message("p7", credit=""), inbox, 202)
    assert outcome("p7") == ("refused", "invalid")
    signed(bob, message("p8", published="2020-01-01T00:00:00Z"), inbox, 202)
    assert outcome("p8") == ("refused", "expired")
    signed(bob, message("p8"), inbox, 202)                                                  # again: the same answer, no second row
    assert len(ann.server.sql("SELECT * FROM picture_offers WHERE ap_id LIKE '%/picture/p8'")) == 1
    assert not ann.server.sql("SELECT f.* FROM files f JOIN wikis w ON w.id=f.wiki_id WHERE w.name='snaps4'")


def inbox_of(person):
    """The messages this person has, newest last."""
    return [dict(r) for r in person.server.sql("SELECT m.*, o.ap_id AS other FROM messages m JOIN users u ON u.id=m.owner_id "
                                               "JOIN users o ON o.id=m.other_id WHERE u.ap_id=? ORDER BY m.id", person.id)]


def send_message(person, to, text):
    r = person.post("/messages", to=f"{to.name}@{to.server.domain}")
    assert r.status_code == 303, r.text
    r = person.post(r.headers["location"], text=text)
    assert r.status_code == 303, r.text


def test_34_messages_travel(servers, ann, bob):
    text = "Hello\n\nSee https://example.org/  and <b>this</b>"
    send_message(ann, bob, text)
    got = wait_for(lambda: inbox_of(bob), "Ann's message")[-1]
    assert got["text"] == "Hello\n\nSee https://example.org/  and <b>this</b>" and got["other"] == ann.id and not got["seen"]
    wait_for(lambda: inbox_of(ann)[-1]["status"] == "sent", "word that it arrived")
    assert not ann.server.sql("SELECT 1 FROM deliveries WHERE message_id IS NOT NULL AND payload LIKE '%Hello%'")
    handle = f"{ann.name}@{ann.server.domain}"
    assert "1 new message" in bob.get("/") and "&lt;b&gt;this" in bob.get(f"/messages/{handle}")
    assert bob.post(f"/messages/{handle}", text="Hello back").status_code == 303
    answer = wait_for(lambda: [m for m in inbox_of(ann) if m["other"] == bob.id and not m["outgoing"]], "Bob's answer")[-1]
    assert answer["text"] == "Hello back"
    note = json.loads(bob.server.sql("SELECT payload FROM deliveries WHERE message_id IS NOT NULL ORDER BY id DESC")[0]["payload"])
    assert note == {} or note["object"]["inReplyTo"] == got["ap_id"]
    # Nothing anywhere shows it to others.
    assert httpx.get(got["ap_id"], headers=AP).status_code != 200 and httpx.get(answer["ap_id"], headers=AP).status_code != 200
    # It waits for a server that's down.
    bob.server.stop()
    try:
        assert ann.post(f"/messages/{bob.name}@{bob.server.domain}", text="Are you there?").status_code == 303
        time.sleep(1)
        assert inbox_of(ann)[-1]["status"] == "sending" and "on its way" in ann.get(f"/messages/{bob.name}@{bob.server.domain}")
    finally:
        bob.server.start()
    wait_for(lambda: inbox_of(bob)[-1]["text"] == "Are you there?", "the message to arrive late")
    # Someone who blocked the sender gets nothing, and the sender sees that it wasn't delivered.
    bob.post(f"/messages/{handle}/block")
    ann.post(f"/messages/{bob.name}@{bob.server.domain}", text="Still there?")
    wait_for(lambda: inbox_of(ann)[-1]["status"] == "failed", "the refusal")
    assert "not delivered" in ann.get(f"/messages/{bob.name}@{bob.server.domain}")
    assert inbox_of(bob)[-1]["text"] == "Are you there?"
    bob.post(f"/messages/{handle}/block", undo="1")


def private_note(person, whom, n, content, kind="Create", status=None, **more):
    """As Mastodon sends them."""
    note = {"id": f"{person.server.base}/statuses/m{n}", "type": "Note", "attributedTo": person.id, "to": [whom.id], "cc": [],
            "content": content, "tag": [{"type": "Mention", "href": whom.id, "name": f"@{whom.name}@{whom.server.domain}"}],
            "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **more}
    return signed(person, {"id": f"{person.server.base}/statuses/m{n}/{kind}", "type": kind, "actor": person.id,
                           "to": note["to"], "object": note}, f"{whom.server.base}/ap/u/{whom.name}/inbox", status)


MENTION = '<span class="h-card"><a href="x" class="u-url mention">@<span>ann</span></a></span>'


def test_35_messages_from_other_software(ann, bob, eve):
    def latest():
        rows = [m for m in inbox_of(ann) if m["other"] == eve.id]
        return rows[-1] if rows else None
    private_note(eve, ann, 1, f"<p>{MENTION} Hi<br>Ann</p><p>Bye</p>")
    assert latest()["text"] == "Hi\nAnn\n\nBye"
    private_note(eve, ann, 1, "<p>sent twice</p>")
    assert "sent twice" not in {m["text"] for m in inbox_of(ann)}
    private_note(eve, ann, 1, f"<p>{MENTION} Changed</p>", kind="Update")
    assert latest()["text"] == "Changed" and "edited" in ann.get(f"/messages/{eve.name}@{eve.server.domain}")
    private_note(eve, ann, 2, f"<p>{MENTION}</p>", summary="Food", to=[ann.id, bob.id],
                 attachment=[{"type": "Document", "url": f"{eve.server.base}/cake.jpg"}, {"type": "Document", "url": "javascript:x"}])
    assert latest()["text"] == f"[Food]\n\nAttached: {eve.server.base}/cake.jpg" and latest()["others"] == 1
    # Posts for everyone or for followers aren't messages. Nor is anything said in someone else's name.
    public = "https://www.w3.org/ns/activitystreams#Public"
    private_note(eve, ann, 3, "<p>All</p>", to=[public, ann.id])
    private_note(eve, ann, 4, "<p>Fans</p>", to=[f"{eve.id}/followers"], cc=[ann.id])
    private_note(eve, ann, 5, "<p>Not me</p>", attributedTo=bob.id, status=403)
    private_note(eve, ann, 6, "<p>Not there</p>", id=f"{bob.server.base}/statuses/9", status=403)
    assert latest()["text"].startswith("[Food]")
    # Nobody else can change or take back a message.
    target = f"{eve.server.base}/statuses/m1"
    signed(bob, {"id": f"{bob.server.base}/x1", "type": "Update", "actor": bob.id, "to": [ann.id],
                 "object": {"id": target, "type": "Note", "attributedTo": bob.id, "content": "Hacked"}}, f"{ann.server.base}/inbox")
    signed(bob, {"id": f"{bob.server.base}/x2", "type": "Delete", "actor": bob.id, "object": target}, f"{ann.server.base}/inbox")
    assert "Changed" in {m["text"] for m in inbox_of(ann)} and "Hacked" not in {m["text"] for m in inbox_of(ann)}
    signed(eve, {"id": f"{eve.server.base}/x3", "type": "Delete", "actor": eve.id, "object": {"id": target, "type": "Tombstone"}},
           f"{ann.server.base}/inbox")
    assert "Changed" not in {m["text"] for m in inbox_of(ann)}
    # People choose who can write to them.
    ann.post("/settings/messages", policy="here")
    private_note(eve, ann, 7, "<p>Let me in</p>", status=403)
    ann.post(f"/messages/{eve.name}@{eve.server.domain}", text="All right")
    private_note(eve, ann, 8, "<p>Thanks</p>")
    assert latest()["text"] == "Thanks"
    ann.post("/settings/messages", policy="anyone")


def test_messages_for_lemmy():
    from fediwiki.ap.outbound import other_form
    note = {"id": "https://a.net/message/1", "type": "Note", "attributedTo": "https://a.net/u/ann", "to": ["https://l.org/u/lou"],
            "tag": [{"type": "Mention"}], "content": "<p>@lou Hi</p>", "source": {"content": "Hi", "mediaType": "text/plain"}}
    sent = other_form(json.dumps({"type": "Create", "object": note}))
    assert json.loads(sent)["object"] == {"id": note["id"], "type": "ChatMessage", "attributedTo": note["attributedTo"], "to": note["to"],
                                          "content": "<p>Hi</p>", "source": {"content": "Hi", "mediaType": "text/markdown"}}
    assert other_form(sent) is None                                   # once is enough


def test_36_a_changed_description_travels(ann, bob):
    send_message(ann, bob, "Look at my page")
    wait_for(lambda: inbox_of(bob) and inbox_of(bob)[-1]["text"] == "Look at my page", "the message")
    ann.post("/settings/profile", display_name="Ann B.", bio="Baker.\n\nhttps://example.org/")
    path = f"/u/{ann.name}@{ann.server.domain}"
    html = wait_for(lambda: (h := bob.get(path)) and "Baker." in h and h, "Ann's description")
    assert "Ann B." in html and '<a href="https://example.org/" rel="nofollow noopener">' in html


def test_37_templates_travel(ann, bob, eve):
    w = ann.wiki("templates")
    ann.write(w, "Template:Note", "First words about {{{1}}}.")
    ann.write(w, "Template:Outer", "{{Note|{{{1}}}}} Category too.\n")
    ann.write(w, "Rye", "{{Outer|rye}}")
    # Bob only reads. His server fetches what the page needs.
    assert "First words about rye." in bob.get(f"/w/{w}/Rye")
    # Eve follows, so a change to a template reaches her server by itself.
    eve.get(f"/w/{w}/Rye")
    eve.post(f"/wiki/{w}/follow")
    wait_for(lambda: ann.server.sql("SELECT 1 FROM follows f JOIN users u ON u.id=f.user_id WHERE u.ap_id=? AND f.accepted", eve.id), "the follow")
    ann.edit(w, "Template:Note", "Second words about {{{1}}}.\n\nCategory: Noted")
    wait_for(lambda: eve.server.sql("SELECT 1 FROM revisions WHERE source LIKE 'Second words about%'"), "the new template")
    wait_for(lambda: "Second words about" in eve.get(f"/w/{w}/Rye"), "the page with it")
    # Bob's copy is old. Opening the page brings the template along, though the page itself didn't change.
    bob.server.sql("UPDATE pages SET fetched_at='2026-01-01 00:00:00.000000'")
    assert "Second words about rye." in bob.get(f"/w/{w}/Rye")
    # It's locked for people elsewhere, and theirs wait for a moderator.
    page = bob.page(w, "Template:Note")
    assert "is locked" in bob.get(f"/page/{page['id']}/edit")
    bob.write(w, "Template:Mine", "Bob's.")
    assert bob.settled()["status"] == "held"
