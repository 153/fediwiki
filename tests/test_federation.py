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
