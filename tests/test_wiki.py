"""One server on its own: accounts, pages, review, moderation, downloads."""

import io
import json
import re
import zipfile

import pytest
from sqlalchemy import select

from conftest import csrf_of

AP = {"Accept": "application/activity+json"}


class Person:
    """Someone using the site in a browser."""

    def __init__(self, client, name):
        self.c, self.name = client, name
        r = self.post("/register", page="/register", username=name, password="correct horse")
        assert r.status_code == 303, r.text

    def get(self, path, status=200):
        r = self.c.get(path, follow_redirects=True)
        assert r.status_code == status, (path, r.status_code, r.text[:2000])
        return r.text

    def post(self, path, page="/about", files=None, **data):
        data["csrf"] = csrf_of(self.c.get(page, follow_redirects=True).text)
        return self.c.post(path, data=data, files=files)

    def wiki(self, name, policy="open"):
        r = self.post("/new-wiki", page="/new-wiki", name=name, title=name.title(), policy=policy,
                      license="https://creativecommons.org/licenses/by-sa/4.0/")
        assert r.status_code == 303, r.text
        return name

    def write(self, wiki, title, source, **more):
        return self.post(f"/wiki/{wiki}/new", title=title, source=source, **more)

    def edit(self, page_id, source, base=None, title="", **more):
        base = base or re.search(r'name="base" value="(\d+)"', self.get(f"/page/{page_id}/edit"))[1]
        return self.post(f"/page/{page_id}/edit", source=source, base=base, title=title, **more)


def db():
    from fediwiki.db import SessionLocal
    return SessionLocal()


def page_of(wiki, title):
    from fediwiki import pages, wikis
    with db() as s:
        return pages.find(s, wikis.find(s, wiki), title)


@pytest.fixture
def people(make_client, request):
    n = re.sub(r"\W", "", request.node.name)[5:14].lower()

    def make(name):
        return Person(make_client(), f"{name}_{n}")
    return make


def test_write_edit_and_history(people):
    ann = people("ann")
    w = ann.wiki("one")
    assert "Welcome to" in ann.get(f"/w/{w}")
    assert ann.get(f"/w/{w}/Bread", 404).count("Write it") == 1
    assert ann.write(w, "Bread", "Flour & water.\n\n## Baking\n\nHot. [[Yeast]]").status_code == 303
    html = ann.get(f"/w/{w}/Bread")
    assert "Flour &amp; water." in html and 'wikilink new"' in html
    page = page_of(w, "bread")
    assert ann.edit(page.id, "Flour, water, salt.", summary="Salt!").status_code == 303
    html = ann.get(f"/page/{page.id}/history")
    assert "Salt!" in html
    assert "<ins>" in ann.get(f"/page/{page.id}/diff?new=2")
    ann.get(f"/rev/{page.revision_id}")
    assert ann.post(f"/page/{page.id}/revert", number=1).status_code == 303
    assert page_of(w, "Bread").revision_number == 3
    assert "Flour &amp; water." in ann.get(f"/w/{w}/Bread")
    for path in ("", "/pages", "/recent", "/files", "/log", "/settings", "/category/X"):
        if path:
            ann.get(f"/wiki/{w}{path}")
    for path in ("/", "/edits", "/review", "/search?q=flour", "/settings", "/help", "/about", "/log", "/admin" if
                 "admin" in ann.get("/") else "/", f"/u/{ann.name}", f"/page/{page.id}/links"):
        ann.get(path)
    assert "Yeast" in ann.get(f"/wiki/{w}/pages")
    assert ann.c.get(f"/api/titles?wiki={w}&q=bre").json() == ["Bread"]


def test_rename_keeps_old_links(people):
    ann = people("ann")
    w = ann.wiki("two")
    ann.write(w, "Loaf", "A loaf.")
    ann.write(w, "List", "See [[Loaf]].")
    page = page_of(w, "Loaf")
    assert ann.edit(page.id, "A loaf.", title="Loaves").status_code == 303
    r = ann.c.get(f"/w/{w}/Loaf")
    assert r.status_code == 301 and r.headers["location"].startswith(f"/w/{w}/Loaves")
    assert 'wikilink new"' not in ann.get(f"/w/{w}/List")
    assert "List" in ann.get(f"/page/{page.id}/links")
    assert ann.write(w, "Loaf", "Something else now.").status_code == 303
    assert last_edit().status == "refused" and "already a page" in ann.get(f"/edits/{last_edit().id}")


def last_edit():
    from fediwiki.models import Edit
    with db() as s:
        return s.scalar(select(Edit).order_by(Edit.id.desc()).limit(1))


def test_home_keeps_its_title(people):
    ann = people("ann")
    w = ann.wiki("three")
    home = page_of(w, "Home")
    ann.edit(home.id, "Hi", title="Start")
    assert last_edit().status == "refused" and page_of(w, "Home").title == "Home"
    assert ann.post(f"/page/{home.id}/delete").status_code == 400


def test_front_page_starts_locked(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("sixteen")
    home = page_of(w, "Home")
    assert home.protected and ">Locked<" in bob.get(f"/w/{w}") and ">Locked<" not in ann.get(f"/w/{w}")
    bob.edit(home.id, "Mine now", base=home.revision_id)
    assert last_edit().reason == "protected"
    assert ann.edit(home.id, "Hello").headers["location"] == f"/w/{w}/Home"
    html = ann.get(f"/w/{w}")
    assert "Unlock page" in html and "Delete page" not in html
    ann.post(f"/page/{home.id}/protect")
    assert "Lock page" in ann.get(f"/w/{w}")
    assert bob.edit(home.id, "Hello all").headers["location"] == f"/w/{w}/Home"
    bob.write(w, "Other", "text")
    assert not page_of(w, "Other").protected              # only the front page starts locked


def test_editing_a_section(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("seventeen")
    ann.write(w, "Bread", "Intro.[^1]\n\n## Flour\n\nWhite.\n\n### Rye\n\nDark.\n\n## Water\n\nWet.\n\n[^1]: A book")
    page = page_of(w, "Bread")
    assert ann.get(f"/w/{w}/Bread").count('class="edit-section"') == 3
    html = ann.get(f"/w/{w}/Bread")
    assert html.index("Intro.") < html.index('class="toc"') < html.index('<h2 id="flour">')
    header = html[html.index('<header class="site">'):html.index("</header>")]
    assert f'<a class="brand" href="/w/{w}"' in header and '<a class="server" href="/">' in header
    assert html.index('id="menu-open"') < html.index("<header") and 'for="menu-open"' in header      # the phone menu
    assert '<a class="brand" href="/">' in ann.get("/") and 'class="server"' not in ann.get("/")
    path = f"/page/{page.id}/edit?section=flour"
    html = bob.get(path)
    assert "White." in html and "Dark." in html and "Wet." not in html and "Intro." not in html
    assert 'data-notes="1"' in html and 'name="section" value="flour"' in html

    def save(who, section, source, base=page.revision_id, **more):
        return who.post(f"/page/{page.id}/edit", section=section, source=source, base=base, **more)
    # Ann changes another section, and renames nothing, while Bob writes: both are kept.
    r = save(ann, "water", "## Water\n\nWarm.\n\n[^1]: A book", summary="Warmer")
    assert r.headers["location"] == f"/w/{w}/Bread#water"
    r = save(bob, "flour", "## Flours\n\nBrown.")
    assert r.headers["location"] == f"/w/{w}/Bread#flours"
    now = page_of(w, "Bread")
    with db() as s:
        from fediwiki.models import Revision
        latest = s.get(Revision, now.revision_id)
        assert latest.source == "Intro.[^1]\n\n## Flours\n\nBrown.\n\n## Water\n\nWarm.\n\n[^1]: A book\n"
        assert latest.summary == "In “Flour”"
        assert s.scalar(select(Revision).where(Revision.page_id == page.id, Revision.number == 2)).summary == "In “Water”: Warmer"
    assert "isn&#39;t in the page any more" in bob.get(path) or "isn't in the page any more" in bob.get(path)
    # A section that can't be found never replaces the page, and an error keeps what was written.
    assert save(bob, "nothing", "Oops").status_code == 400 and save(bob, "flour", "Oops", base=0).status_code == 400
    assert page_of(w, "Bread").revision_id == now.revision_id
    r = save(bob, "flours", "## Flours\n\n" + "long " * 200_000, base=now.revision_id)
    assert r.status_code == 413 and 'name="section" value="flours"' in r.text and "Intro." not in r.text
    r = bob.post("/preview", handle=w, section="flours", base=now.revision_id, source="## Flours\n\nFact.[^1]").json()
    assert "A book" in r["html"]
    # Nobody is offered what they can't do.
    ann.post(f"/page/{page.id}/protect", on="1")
    assert "edit-section" in ann.get(f"/w/{w}/Bread") and "edit-section" not in bob.get(f"/w/{w}/Bread")


def test_merge_and_conflict(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("four")
    ann.write(w, "P", "one\n\ntwo\n\nthree\n\nfour")
    page = page_of(w, "P")
    base = page.revision_id
    ann.edit(page.id, "ONE\n\ntwo\n\nthree\n\nfour")
    r = bob.edit(page.id, "one\n\ntwo\n\nthree\n\nFOUR", base=base)
    assert r.headers["location"] == f"/w/{w}/P"
    assert "combined" in bob.get(f"/w/{w}/P")
    with db() as s:
        from fediwiki.models import Revision
        rev = s.get(Revision, page_of(w, "P").revision_id)
        assert rev.source == "ONE\n\ntwo\n\nthree\n\nFOUR\n" and rev.merged
    r = bob.edit(page.id, "uno\n\ntwo\n\nthree\n\nfour", base=base)
    status = r.headers["location"]
    assert "Sort out the changes" in bob.get(status)
    html = bob.get(status + "/fix")
    assert "&lt;&lt;&lt;&lt;&lt;&lt;&lt;" in html and "ONE" in html and "uno" in html
    marked = re.search(r"<textarea[^>]*>(.*?)</textarea>", html, re.S)[1].replace("&lt;", "<").replace("&gt;", ">")
    edit_id = re.search(r'name="replaces" value="(\d+)"', html)[1]
    new_base = re.search(r'name="base" value="(\d+)"', html)[1]
    r = bob.post(f"/page/{page.id}/edit", source=marked, base=new_base, title="P", replaces=edit_id)
    assert r.status_code == 400 and "still marked" in r.text            # forgot to sort it out
    r = bob.post(f"/page/{page.id}/edit", source="uno\n\ntwo\n\nthree\n\nFOUR", base=new_base, title="P", replaces=edit_id)
    assert r.headers["location"] == f"/w/{w}/P"
    # Nobody else may open Bob's edit but a moderator.
    cat = people("cat")
    cat.get(status, 404)
    ann.get(status)


def test_review_of_newcomers(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("five", "reviewNewcomers")
    for n in range(3):
        r = bob.write(w, f"Page {n}", "text")
        assert r.headers["location"].startswith("/edits/")
        edit = last_edit()
        assert edit.status == "held"
        bob.get(f"/w/{w}/Page_{n}", 404)
        assert bob.post(f"/edits/{edit.id}/approve").status_code == 403
        assert f"Page {n}" in ann.get("/review") and "1 to review" in ann.get("/")
        ann.get(f"/edits/{edit.id}")
        assert ann.post(f"/edits/{edit.id}/approve").status_code == 303
        bob.get(f"/w/{w}/Page_{n}")
    assert bob.write(w, "Page 4", "text").headers["location"] == f"/w/{w}/Page_4"       # trusted now
    cat = people("cat")
    cat.write(w, "Spam", "buy")
    edit = last_edit()
    ann.post(f"/edits/{edit.id}/reject", note="No adverts")
    assert "No adverts" in cat.get(f"/edits/{edit.id}")
    cat.write(w, "Spam", "buy")
    edit = last_edit()
    assert cat.post(f"/edits/{edit.id}/withdraw").status_code == 303
    assert ann.post(f"/edits/{edit.id}/approve").status_code == 400
    ann.get(f"/w/{w}/Spam", 404)


def test_moderation(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("six")
    bob.write(w, "Fact", "A fact.")
    page = page_of(w, "Fact")
    assert bob.post(f"/page/{page.id}/protect", on="1").status_code == 403
    assert bob.post(f"/page/{page.id}/delete").status_code == 403
    assert bob.post(f"/wiki/{w}/settings", title="x", policy="open").status_code == 403
    assert bob.post(f"/wiki/{w}/role", who=bob.name, role="moderator").status_code == 403
    assert bob.c.get(f"/wiki/{w}/download").status_code == 403
    ann.post(f"/page/{page.id}/protect", on="1")
    html = bob.get(f"/page/{page.id}/edit")
    assert "is locked" in html and "A fact." in html and 'name="source"' not in html
    bob.edit(page.id, "Changed", base=page.revision_id)
    assert last_edit().reason == "protected" and "page is locked" in bob.get(f"/edits/{last_edit().id}")
    ann.post(f"/page/{page.id}/protect")
    ann.post(f"/wiki/{w}/role", who=bob.name, role="banned", note="spam")
    bob.edit(page.id, "Changed")
    assert last_edit().reason == "banned"
    assert "banned" in bob.get(f"/wiki/{w}/log") and "spam" in bob.get("/log")
    ann.post(f"/page/{page.id}/delete", note="gone")
    bob.get(f"/w/{w}/Fact", 404)
    bob.get(f"/page/{page.id}/history", 410)
    bob.get(f"/rev/{page.revision_id}", 410)
    assert bob.c.get(f"/page/{page.id}", headers=AP).status_code == 410
    assert "Fact" in ann.get(f"/wiki/{w}/pages")
    ann.post(f"/page/{page.id}/delete", undo="1")
    bob.get(f"/w/{w}/Fact")
    assert ann.post(f"/wiki/{w}/role", who=ann.name, role="").status_code == 400         # the last moderator


def test_safety(people, make_client):
    ann = people("ann")
    w = ann.wiki("seven")
    ann.write(w, "X", '<script>alert(1)</script> [a](javascript:alert(1)) <img src=x onerror=alert(1)> "q"')
    html = ann.get(f"/w/{w}/X")
    assert "<script>alert" not in html and 'href="javascript' not in html and "<img src=x" not in html
    assert ann.c.post(f"/wiki/{w}/new", data={"title": "Y", "source": "y"}).status_code == 403     # no token
    guest = make_client()
    assert guest.get(f"/wiki/{w}/new").status_code == 303
    assert guest.get("/admin").status_code == 303
    r = guest.get("/login?next=//evil.example")
    assert 'value="/"' in r.text and "evil" not in r.text.split("<main")[1].split("</main>")[0]
    assert "script-src 'self'" in r.headers["content-security-policy"]


def test_redirect_pages(people):
    ann = people("ann")
    w = ann.wiki("eight")
    ann.write(w, "UK", "#REDIRECT [[United Kingdom]]")
    ann.write(w, "United Kingdom", "A country.")
    r = ann.c.get(f"/w/{w}/UK")
    assert r.status_code == 302 and "from=UK" in r.headers["location"]
    assert "You came here from" in ann.get(f"/w/{w}/UK")
    ann.write(w, "A", "#REDIRECT [[B]]")
    ann.write(w, "B", "#REDIRECT [[A]]")
    ann.get(f"/w/{w}/A")                  # no endless loop
    assert "only points to" in ann.get(f"/w/{w}/UK?redirect=no")


def picture():
    from PIL import Image
    out = io.BytesIO()
    exif = Image.Exif()
    exif[0x010E] = "secret place"
    Image.new("RGB", (40, 30), "red").save(out, "JPEG", exif=exif)
    return out.getvalue()


def test_pictures_and_download(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("nine")
    r = ann.post(f"/wiki/{w}/files", files={"picture": ("My loaf.jpg", picture(), "image/jpeg")}, credit="Me, CC0")
    assert r.status_code == 303, r.text
    r = ann.c.get(f"/files/{w}/My_loaf.jpg")
    assert r.headers["content-type"] == "image/jpeg" and b"secret" not in r.content
    assert ann.post(f"/wiki/{w}/files", files={"picture": ("x.jpg", b"<svg>", "image/jpeg")}, credit="x").status_code == 400
    bob.write(w, "Loaf", "[[File:My_loaf.jpg|Mine]] [[Category:Bread]]")
    assert f"/files/{w}/My_loaf.jpg" in bob.get(f"/w/{w}/Loaf")

    def ask(q):
        return bob.c.get("/api/titles", params={"wiki": w, "q": q}).json()
    assert ask("File:") == ask("file:loaf") == ["File:My_loaf.jpg"] and ask("Category:br") == ["Category:Bread"]
    assert ask("File:%") == [] and ask("Category:zzz") == []
    r = bob.post("/preview", handle=w, source="**Hi** <script> [[Category:Bread]]").json()
    assert "<strong>Hi</strong>" in r["html"] and "<script>" not in r["html"] and r["categories"] == ["Bread"]
    page = page_of(w, "Loaf")
    ann.edit(page.id, "Better. [[Category:Bread]]", title="Good loaf")

    data = ann.c.get(f"/wiki/{w}/download")
    assert data.headers["content-type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(data.content)).namelist()
    assert "README.txt" in names and "files/My_loaf.jpg" in names

    def send(who, name, content):
        return who.post("/restore", page="/new-wiki", name=name, files={"download": ("w.zip", content, "application/zip")})
    from fediwiki import imports
    from fediwiki.models import Import, User
    with db() as s:
        s.scalar(select(User).where(User.username == ann.name)).is_admin = True
        s.commit()

    # A member's import waits for an admin, and nobody else can look at it or approve it.
    assert send(bob, "ten", data.content).headers["location"] == "/new-wiki"
    assert bob.c.get("/w/ten").status_code == 404 and "waiting for an admin" in bob.get("/new-wiki")
    assert "already have an import" in send(bob, "ten2", data.content).text
    with db() as s:
        row = s.scalar(select(Import))
    assert imports.path(row).read_bytes() == data.content
    assert bob.c.get(f"/admin/imports/{row.id}").status_code == 403
    assert bob.c.get(f"/admin/imports/{row.id}/file").status_code == 403
    assert bob.post(f"/admin/imports/{row.id}", action="approve").status_code == 403
    assert "1 to import" in ann.get("/") and "to import" not in bob.get("/")
    assert "Look inside" in ann.get("/admin") and ann.c.get(f"/admin/imports/{row.id}/file").content == data.content
    html = ann.get(f"/admin/imports/{row.id}")
    assert "Good loaf" in html and "on this server" in html and f"/u/{bob.name}" in html
    r = ann.post(f"/admin/imports/{row.id}", page="/admin", action="approve")
    assert r.headers["location"] == "/w/ten", r.text
    assert not imports.path(row).exists() and "to import" not in ann.get("/")
    assert ann.post(f"/admin/imports/{row.id}", page="/admin", action="approve").status_code == 404
    assert "approved an import" in bob.get("/log")
    copy = page_of("ten", "Loaf")                 # by its old title
    assert copy.title == "Good loaf" and copy.revision_number == 2
    html = bob.get(f"/page/{copy.id}/history")
    assert ann.name in html and bob.name in html and "restored" in html
    assert "Good loaf" in bob.get("/wiki/ten/category/Bread")
    assert "Download everything" in bob.get("/wiki/ten/settings")
    assert bob.edit(copy.id, "Better still.").headers["location"] == "/w/ten/Good_loaf"

    # Damaged or dishonest files are refused, and leave nothing behind.
    def changed(**edits):
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data.content)) as old, zipfile.ZipFile(out, "w") as new:
            for n in old.namelist():
                body = old.read(n)
                for part, fn in edits.items():
                    if part in n:
                        body = fn(body)
                new.writestr(n, body)
        return out.getvalue()
    for bad in (b"not a zip", changed(fediwiki=lambda b: b"{}"), changed(pages=lambda b: b.replace(b"Better", b"Worse")),
                changed(fediwiki=lambda b: b"[" * 200_000), changed(files=lambda b: b"not a picture")):
        r = send(ann, "eleven", bad)
        assert r.status_code == 400 and "subwiki download" in r.text
    assert ann.c.get("/w/eleven").status_code == 404

    # An admin sees what's wrong with a member's file, can't approve it, and can say why not.
    assert send(bob, "eleven", b"not a zip").status_code == 303
    with db() as s:
        row = s.scalar(select(Import))
    html = ann.get(f"/admin/imports/{row.id}")
    assert "a zip file" in html and "Approve and import" not in html
    assert ann.post(f"/admin/imports/{row.id}", page="/admin", action="approve").status_code == 400
    assert "1 to import" in ann.get("/")
    ann.post(f"/admin/imports/{row.id}", page="/admin", action="refuse", reason="It's broken")
    assert "broken" in bob.get("/new-wiki") and not imports.path(row).exists()
    assert send(bob, "eleven", data.content).status_code == 303          # they can try again
    bob.post("/restore/withdraw", page="/new-wiki")
    assert "Your import" not in bob.get("/new-wiki") and not list(imports.FOLDER.iterdir())


def test_activitypub_views(people):
    ann = people("ann")
    w = ann.wiki("twelve")
    ann.write(w, "Bread", "Flour. [[Yeast]]")
    page = page_of(w, "Bread")
    get = ann.c.get
    wiki = get(f"/w/{w}", headers=AP).json()
    assert wiki["type"] == "Group" and wiki["wikiProtocol"] == 1 and wiki["postingRestrictedToMods"] is True
    article = get(f"/page/{page.id}", headers=AP).json()
    assert article["attributedTo"].endswith("/u/wikibot") and article["audience"] == wiki["id"]
    assert f'http://testserver/w/{w}/Yeast' in article["content"]
    rev = get(article["currentRevision"]["id"], headers=AP).json()
    assert rev["source"]["content"] == "Flour. [[Yeast]]\n" and "source" not in article["currentRevision"]
    assert get(f"{wiki['pages']}?title=bread").json()["id"] == article["id"]
    assert get(f"{wiki['pages']}?title=nope").status_code == 404
    listed = get(f"{wiki['pages']}?page=1").json()
    assert {i["name"] for i in listed["orderedItems"]} == {"Home", "Bread"}
    assert len(get(f"{article['revisions']}?page=1").json()["orderedItems"]) == 1
    assert get(wiki["outbox"] + "?page=1").json()["orderedItems"][0]["object"]["type"] == "Create"
    assert get(wiki["followers"]).json()["totalItems"] == 1
    assert get(rev["edit"], headers=AP).json()["sourceDigest"] == rev["sourceDigest"]
    finger = get(f"/.well-known/webfinger?resource=acct:{w}@testserver").json()
    assert finger["links"][1]["href"] == wiki["id"]
    assert get("/u/wikibot", headers=AP).json()["type"] == "Service"
    assert get("/nodeinfo/2.1").json()["software"]["name"] == "fediwiki"
    assert get("/actor").json()["type"] == "Application"


def test_accounts(people, make_client):
    ann = people("ann")
    w = ann.wiki("thirteen")
    ann.write(w, "Mine", "words")
    r = make_client()
    assert "don&#39;t match" in r.post("/login", data={"csrf": csrf_of(r.get("/login").text), "username": ann.name, "password": "wrong"}).text
    assert ann.post("/settings/password", old="correct horse", new="battery staple").status_code == 303
    assert ann.post("/settings/delete", password="nope").status_code in (400, 403)
    assert ann.post("/settings/delete", password="battery staple").status_code == 303
    guest = make_client()
    assert guest.get(f"/u/{ann.name}").status_code == 410
    html = guest.get(f"/w/{w}/Mine").text
    assert "deleted user" in html and ann.name not in html
    r = guest.post("/register", data={"csrf": csrf_of(guest.get("/register").text), "username": ann.name,
                                      "password": "correct horse"})
    assert r.status_code == 400


def test_names(people, make_client):
    ann = people("ann")
    w = ann.wiki("fifteen")
    guest = make_client()

    def sign_up(name):
        return guest.post("/register", data={"csrf": csrf_of(guest.get("/register").text), "username": name,
                                             "password": "correct horse"})
    assert "Nobody can use the name admin" in sign_up("Admin").text
    assert f"The name {ann.name} is taken" in sign_up(ann.name).text
    assert f"The name {w} is taken" in sign_up(w).text
    assert sign_up("somebody_new").status_code == 303


def test_admin(people):
    from fediwiki.models import User
    ann, bob = people("ann"), people("bob")
    assert bob.c.get("/admin").status_code == 403
    with db() as s:
        s.scalar(select(User).where(User.username == ann.name)).is_admin = True
        s.commit()
    w = bob.wiki("fourteen")
    assert bob.name in ann.get(f"/admin?q={bob.name}") and "Fourteen" in ann.get("/admin")
    assert ann.post("/admin/server", domain="https://Bad.example/", note="spam").status_code == 303
    assert "bad.example" in ann.get("/admin")
    with db() as s:
        from fediwiki.ap.remote import is_blocked
        assert is_blocked(s, "https://sub.bad.example/x") and not is_blocked(s, "https://notbad.example/x")
    ann.post("/admin/server", domain="bad.example", remove="1")
    ann.post("/admin/wiki", name=w, action="delete")
    assert bob.c.get(f"/w/{w}").status_code == 410 and bob.c.get(f"/w/{w}", headers=AP).status_code == 410
    ann.post("/admin/wiki", name=w, action="restore")
    bob.get(f"/w/{w}")
    ann.post("/admin/user", username=bob.name, action="suspend")
    assert bob.c.get("/edits").status_code == 303                  # logged out
    assert "suspended an account" in ann.get("/log")
    assert ann.post("/admin/user", username=ann.name, action="suspend").status_code == 400


def test_protocol_document_matches():
    """PROTOCOL.md's context is the one we send."""
    from pathlib import Path

    from fediwiki.ap import CONTEXT
    text = (Path(__file__).parent.parent / "PROTOCOL.md").read_text(encoding="utf-8")
    blocks = [json.loads(b) for b in re.findall(r"```json\n(.*?)```", text, re.S)]
    assert next(b["@context"] for b in blocks if isinstance(b.get("@context"), list) and len(b["@context"]) == 3
                and isinstance(b["@context"][2], dict)) == CONTEXT
