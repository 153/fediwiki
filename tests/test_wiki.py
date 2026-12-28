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
        page = pages.find(s, wikis.find(s, wiki), title)
        return page if page is None or page.revision else None       # its text is read now, while it can be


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


def test_moderator_renames(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("renames")
    ann.write(w, "Bred", "Dough.")
    ann.write(w, "Cake", "Sweet.")
    page = page_of(w, "Bred")
    path = f"/page/{page.id}/rename"
    assert "Rename page" in ann.get(f"/w/{w}/Bred") and "Rename page" not in bob.get(f"/w/{w}/Bred")
    assert "Rename page" not in ann.get(f"/w/{w}")                                       # the front page
    assert bob.post(path, title="Mine").status_code == 403
    ann.post(f"/page/{page.id}/protect", on="1")                                        # locked pages too
    for title, problem in (("cake", "already a page"), ("Bred", "already has"), (" ", "flash error")):
        r = ann.post(path, title=title)
        assert r.headers["location"] == f"/w/{w}/Bred" and problem in ann.get(r.headers["location"])
    assert ann.post(f"/page/{page_of(w, 'Home').id}/rename", title="Front").status_code == 303
    assert page_of(w, "Home").title == "Home"
    r = ann.post(path, title="Bread", note="Spelling")
    assert r.headers["location"] == f"/w/{w}/Bread"
    assert "Dough." in bob.get(f"/w/{w}/Bread")
    r = bob.c.get(f"/w/{w}/Bred")
    assert r.status_code == 301 and r.headers["location"].startswith(f"/w/{w}/Bread")
    assert "Spelling" in bob.get(f"/page/{page.id}/history")
    log = bob.get(f"/wiki/{w}/log")
    assert "renamed a page" in log and "Bred to Bread: Spelling" in log
    assert page_of(w, "Bread").revision_number == 2


def test_categories(people):
    ann = people("ann")
    w = ann.wiki("sorted")
    ann.write(w, "Éclair", "Cream.\n\nCategory: Sweet things\nCategory: French")
    ann.write(w, "eel", "Fish.\n\n[[category:sweet_things]] See [[:Category:French]].")
    ann.write(w, "7-up", "Drink.\nCategory: Sweet things")
    ann.write(w, "Bun", "Category: Sweet things")
    ann.write(w, "Talk", "```\nCategory: Not this\n```")
    html = ann.get(f"/w/{w}/%C3%89clair")
    box = re.search(r'<nav class="categories".*?</nav>', html, re.S)[0]
    assert "Categories" in box and f'href="/wiki/{w}/category/Sweet_things">Sweet things</a>' in box and ">French<" in box
    assert "Category: French" not in html
    assert f'href="/wiki/{w}/category/French">Category:French</a>' in ann.get(f"/w/{w}/eel")
    assert 'class="categories"' not in ann.get(f"/w/{w}/Talk")
    html = ann.get(f"/wiki/{w}/category/sweet_things")
    assert "<h1>Category: Sweet things</h1>" in html and "4 pages are" in html
    index = re.search(r'<div class="letters">(.*?)</div>', html, re.S)[1]
    assert re.findall(r"<h2>(.*?)</h2>|<li><a[^>]*>(.*?)</a>", index) == [
        ("0–9", ""), ("", "7-up"), ("B", ""), ("", "Bun"), ("E", ""), ("", "Éclair"), ("", "eel")]
    assert "One page is" in ann.get(f"/wiki/{w}/category/French")
    r = ann.c.get(f"/w/{w}/Category:Sweet things")
    assert r.headers["location"] == f"/wiki/{w}/category/Sweet_things"
    page = page_of(w, "Bun")
    ann.post(f"/page/{page.id}/talk", title="Where?", source="Should it be this?\n\nCategory: Bread")
    assert "Category: Bread" in ann.get(f"/page/{page.id}/talk")

    # Pages from before such lines meant anything are found by the upgrade.
    from sqlalchemy import text
    from fediwiki.db import MIGRATIONS, engine
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM categories WHERE page_id = :p"), {"p": page.id})
    assert 'class="categories"' not in ann.get(f"/w/{w}/Bun")
    with engine.begin() as conn:
        MIGRATIONS[4](conn)
    assert "Sweet things" in ann.get(f"/w/{w}/Bun") and "4 pages are" in ann.get(f"/wiki/{w}/category/Sweet_things")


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


def test_short_name_of_an_import(people):
    """It's forgiving, and says what it wants when someone gives a web address instead."""
    from fediwiki import wikis
    assert [wikis.short_name(n) for n in (" !Giko-Wiki ", "my old wiki", "a_b")] == ["giko_wiki", "my_old_wiki", "a_b"]
    ann = people("ann")
    for kind in ({}, {"kind": "mediawiki", "license": wikis.DEFAULT_LICENSE}):
        r = ann.post("/restore", page="/new-wiki", name="https://wiki.example.org", files={"download": ("w.zip", b"x", "application/zip")}, **kind)
        assert r.status_code == 400 and "not a web address" in r.text
    r = ann.post("/restore", page="/new-wiki", name="Old-Wiki 2", files={"download": ("w.zip", b"x", "application/zip")})
    assert r.status_code == 303 and "!old_wiki_2" in ann.get("/new-wiki")
    ann.post("/restore/withdraw", page="/new-wiki")


def test_font_for_sjis_art(people):
    ann = people("ann")
    css = ann.c.get("/static/style.css").text
    name = re.search(r'url\("([^"/]+\.woff2)"\)', css)[1]
    r = ann.c.get(f"/static/{name}")
    assert r.status_code == 200 and r.content[:4] == b"wOF2" and "font-src 'self'" in r.headers["content-security-policy"]


def test_several_pictures_at_once(people):
    ann = people("ann")
    w = ann.wiki("snaps")

    def send(*names, **data):
        return ann.post(f"/wiki/{w}/files", files=[("picture", (n, picture(), "image/jpeg")) for n in names], **data)

    def credit(name):
        from fediwiki import wikis
        with db() as s:
            file = wikis.find_file(s, wikis.find(s, w), name)
            return file.credit.replace(file.uploader.split("@")[0], "ann")
    assert send("a.jpg", "b.jpg").status_code == 303
    assert credit("a.jpg") == credit("b.jpg") == "ann (@ann@testserver), CC BY-SA 4.0"
    send("c.jpg", "d.jpg", name="Loaf", anonymous="1")
    assert credit("Loaf_1.jpg") == credit("Loaf_2.jpg") == "Anonymous, CC BY-SA 4.0"
    send("e.jpg", credit="From an old forum", anonymous="1")
    assert credit("e.jpg") == "Anonymous, From an old forum"
    send("f.jpg", credit="Bob, CC0")
    assert credit("f.jpg") == "Bob, CC0"
    r = send("a.jpg", "g.jpg")                      # one of them is there already
    html = ann.get(f"/wiki/{w}/files")
    assert r.status_code == 303 and "g.jpg" in html and "Not added: a.jpg" in html
    assert send(*[f"{n}.jpg" for n in range(21)]).status_code == 400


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


# ---- talk, alerts, resets, feeds and looks ------------------------------------------------------------


def comments_on(page_id):
    from fediwiki.models import Comment
    with db() as s:
        return list(s.scalars(select(Comment).where(Comment.page_id == page_id).order_by(Comment.id)))


def test_talk(people, make_client):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("talky", "reviewNewcomers")
    ann.write(w, "Bread", "Flour.")
    page = page_of(w, "Bread")
    talk = f"/page/{page.id}/talk"
    assert "Nobody has said anything" in ann.get(talk)
    r = ann.post(talk, title="Salt?", source="How <script>much</script> **salt**? See [[Bread]].")
    assert r.status_code == 303 and r.headers["location"].startswith(talk + "#c")
    topic = comments_on(page.id)[0]
    html = ann.get(talk)
    assert "Salt?" in html and "<strong>salt</strong>" in html and "<script>much" not in html
    assert f'/w/{w}/Bread" class="wikilink"' in html or 'class="wikilink"' in html
    assert '<span class="count">1</span>' in ann.get(f"/w/{w}/Bread")
    assert "Salt?" in ann.get(f"/wiki/{w}/recent")
    assert ann.post(talk, title="", source="x").status_code == 400
    assert ann.post(talk, title="Empty", source="  ").status_code == 400
    r = ann.post(talk, title="Long", source="y" * 20_001)
    assert r.status_code == 413 and "yyyy" in r.text                          # what they wrote isn't lost

    # A newcomer's comment waits.
    assert "wait for a moderator" in bob.get(talk)
    assert bob.post(talk, source="A pinch.", topic=topic.id).status_code == 303
    reply = comments_on(page.id)[-1]
    assert reply.status == "held"
    assert "A pinch." in bob.get(talk) and "A pinch." not in ann.get(talk)
    assert "A pinch." in ann.get("/review") and "1 to review" in ann.get("/")
    assert bob.post(f"/comments/{reply.id}/approve").status_code == 403
    assert ann.post(f"/comments/{reply.id}/approve").status_code == 303
    assert ann.post(f"/comments/{reply.id}/approve").status_code == 400
    visitor = make_client()
    assert "A pinch." in visitor.get(talk).text and "Log in</a> to comment" in visitor.get(talk).text
    assert "replied in" in ann.get("/alerts")

    bob.post(talk, source="Nonsense.", title="Hm")
    silly = comments_on(page.id)[-1]
    ann.post(f"/comments/{silly.id}/reject", note="Not helpful")
    assert "Not helpful" in bob.get(talk) and "Nonsense." not in ann.get(talk)

    # Talking about a locked page is fine. Others' comments can't be removed, except by moderators.
    ann.post(f"/page/{page.id}/lock", on="1")
    assert bob.post(f"/comments/{topic.id}/remove").status_code == 403
    path = topic.ap_id.removeprefix("http://testserver")
    note = visitor.get(path, headers=AP).json()
    assert note["wikiComment"] is True and note["inReplyTo"] == page.ap_id and note["name"] == "Salt?"
    assert visitor.get(path).status_code == 303
    listing = visitor.get(f"/page/{page.id}/comments", params={"page": 1}, headers=AP).json()
    assert [n["source"]["content"] for n in listing["orderedItems"]][1:] == ["A pinch.\n"]
    assert listing["orderedItems"][1]["inReplyTo"] == topic.ap_id
    assert ann.post(f"/comments/{topic.id}/remove").status_code == 303
    html = visitor.get(talk).text
    assert "This comment was removed." in html and "A pinch." in html and "Salt?" not in html
    assert visitor.get(path, headers=AP).status_code == 410
    assert bob.post(talk, source="More.", topic=topic.id).status_code == 400
    assert bob.post(f"/comments/{reply.id}/remove").status_code == 303
    assert "A pinch." not in visitor.get(talk).text
    ann.post(f"/wiki/{w}/role", who=bob.name, role="banned")
    assert bob.post(talk, source="Back again.", title="Me").status_code == 403


def test_mentions(people):
    ann, bob, cat = people("ann"), people("bob"), people("cat")
    w = ann.wiki("mentions")
    ann.write(w, "Bread", "Not in pages: @" + bob.name)
    talk = f"/page/{page_of(w, 'Bread').id}/talk"
    link = f'<a class="mention" href="/u/{bob.name}" title="@{bob.name}@testserver">@{bob.name}</a>'
    assert 'class="mention"' not in ann.get(f"/w/{w}/Bread") and "about pages" not in bob.get("/")
    ann.post(talk, title="Salt?", source=f"@{bob.name}, _@{bob.name}_ and @{bob.name}@testserver: how much? @nobody_here x@{cat.name} `@{cat.name}` "
                                         f"[@{cat.name}](https://example.com) @{ann.name}")
    html = ann.get(talk)
    assert html.count(link) == 2 and f"<em>{link}</em>" in html and f">@{bob.name}@testserver</a>" in html
    assert f'href="/u/{cat.name}"' not in html and 'href="/u/nobody_here"' not in html
    assert "1 about pages" in bob.get("/") and "about pages" not in cat.get("/") and "about pages" not in ann.get("/")
    alerts = bob.get("/alerts")
    assert "mentioned you in" in alerts and ">Salt?</a>" in alerts
    # In a topic they're in, it's one alert, and says the more important thing.
    topic = comments_on(page_of(w, "Bread").id)[0]
    ann.post(f"/messages/{cat.name}", text="Hi")
    bob.post(talk, source="A pinch.", topic=topic.id)
    ann.post(talk, source=f"Thanks @{bob.name.upper()}", topic=topic.id)
    assert "1 about pages" in bob.get("/") and bob.get("/alerts").count("mentioned you in") == 2
    # Not from someone they've blocked.
    assert cat.post(f"/messages/{ann.name}/block").status_code == 303
    ann.post(talk, source=f"@{cat.name}?", topic=topic.id)
    assert "about pages" not in cat.get("/")
    bob.post(talk, source=f"@{cat.name}?", topic=topic.id)
    assert "1 about pages" in cat.get("/")


def test_mentions_wait_for_review(people):
    ann, bob, cat = people("ann"), people("bob"), people("cat")
    w = ann.wiki("mentionheld", "reviewNewcomers")
    ann.write(w, "Bread", "x")
    page = page_of(w, "Bread")
    bob.post(f"/page/{page.id}/talk", title="Hello", source=f"@{cat.name} look")
    assert "about pages" not in cat.get("/")
    ann.post(f"/comments/{comments_on(page.id)[0].id}/approve")
    assert "1 about pages" in cat.get("/")


def test_random_page(people):
    ann = people("ann")
    w = ann.wiki("randomly")
    at = lambda: ann.c.get(f"/wiki/{w}/random")
    assert f'href="/wiki/{w}/random"' in ann.get(f"/w/{w}")
    assert at().status_code == 302 and at().headers["location"] == f"/w/{w}/Home"           # there's nothing else yet
    for title, text in (("Bread", "x"), ("Rye", "x"), ("Loaf", "#REDIRECT [[Bread]]"), ("Template:T", "x"), ("Category:C", "x")):
        ann.write(w, title, text)
    assert {at().headers["location"] for _ in range(60)} == {f"/w/{w}/Bread", f"/w/{w}/Rye"}
    assert at().headers["cache-control"] == "no-store"


def test_watching(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("watched")
    ann.write(w, "Bread", "one")
    page = page_of(w, "Bread")
    assert 'aria-label="Watch this page"' in bob.get(f"/w/{w}/Bread")
    assert "about pages" not in bob.get("/")
    r = bob.post(f"/page/{page.id}/watch", back=f"/w/{w}/Bread")
    assert r.status_code == 303 and 'aria-label="Stop watching' in bob.get(f"/w/{w}/Bread")
    ann.edit(page.id, "two")
    ann.edit(page.id, "three")
    bob.edit(page.id, "four")                                                  # their own doesn't count
    assert "1 about pages" in bob.get("/")                                          # both changes are one alert
    ann.post(f"/page/{page.id}/talk", title="Why?", source="Why four?")
    assert "2 about pages" in bob.get("/")
    html = bob.get("/alerts")
    assert f"/page/{page.id}/diff?old=1&amp;new=3" in html and "the latest of 2 changes" in html
    assert "commented on" in html and html.count('class="mark new"') == 2
    assert "about pages" not in bob.get("/") and 'class="mark new"' not in bob.get("/alerts")
    bob.post(f"/page/{page.id}/watch", stop="1", back="https://evil.example/")
    ann.edit(page.id, "five")
    assert "about pages" not in bob.get("/") and "Stop watching" not in bob.get("/alerts")


def test_password_reset(people, make_client):
    ann, bob = people("ann"), people("bob")
    from fediwiki.models import PasswordReset, User
    assert ann.post("/admin/reset", username=bob.name).status_code == 403
    with db() as s:
        s.scalar(select(User).where(User.username == ann.name)).is_admin = True
        s.commit()
    r = ann.post("/admin/reset", page="/admin", username=bob.name)
    first = re.search(r'value="http://testserver(/reset/[^"]+)"', r.text)[1]
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    link = re.search(r'value="http://testserver(/reset/[^"]+)"',
                     ann.post("/admin/reset", page="/admin", username=bob.name).text)[1]
    c = make_client()
    assert c.get(first).status_code == 404                                       # the newer link replaced it
    page = c.get(link)
    assert bob.name in page.text and page.headers["cache-control"] == "no-store"
    with db() as s:
        assert link.split("/")[-1] not in "".join(s.scalars(select(PasswordReset.token)))
    assert c.post(link, data={"csrf": csrf_of(page.text), "new": "short"}).status_code == 400
    assert c.post(link, data={"csrf": csrf_of(c.get(link).text), "new": "a better horse"}).headers["location"] == "/login"
    assert c.get(link).status_code == 404
    assert bob.c.get("/settings").status_code in (302, 303)                        # logged out elsewhere

    def login(password):
        return c.post("/login", data={"csrf": csrf_of(c.get("/login").text), "username": bob.name, "password": password})
    assert login("correct horse").status_code != 303 and login("a better horse").status_code == 303
    assert "made a password reset link" in ann.get("/log")
    link = re.search(r'value="http://testserver(/reset/[^"]+)"',
                     ann.post("/admin/reset", page="/admin", username=bob.name).text)[1]
    with db() as s:
        from datetime import timedelta
        for row in s.scalars(select(PasswordReset)):
            row.created_at -= timedelta(days=3)
        s.commit()
    assert c.get(link).status_code == 404


def test_feeds(people):
    from xml.etree import ElementTree
    ann = people("ann")
    w = ann.wiki("fed")
    ann.write(w, "Bread & butter", "one thing")
    page = page_of(w, "Bread & butter")
    ann.edit(page.id, "one thing more", summary="Better & <shorter>")
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for path, count in ((f"/wiki/{w}/feed", 3), (f"/page/{page.id}/feed", 2)):
        r = ann.c.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/atom+xml")
        entries = ElementTree.fromstring(r.content).findall("a:entry", ns)
        assert len(entries) == count
        assert entries[0].find("a:title", ns).text == "Bread & butter"
        assert entries[0].find("a:summary", ns).text == "Better & <shorter>"
        address = entries[0].find("a:link", ns).get("href").removeprefix("http://testserver")
        assert "<ins>" in ann.get(address)
        assert ann.c.get(path, headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    assert f'href="/wiki/{w}/feed"' in ann.get(f"/w/{w}")
    assert ann.c.get("/wiki/nothing-here/feed").status_code == 404


def test_looks(people):
    from PIL import Image
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("looks")
    ann.write(w, "Start", "x")
    settings, look = f"/wiki/{w}/settings", f"/wiki/{w}/look"
    assert "data-accent" not in re.search("<html[^>]*>", ann.get(f"/w/{w}"))[0]
    r = ann.post(look, page=settings, files={"logo": ("l.png", picture(), "image/png")}, accent="teal",
                 menu="### Here\n- [[Start]]\n- <script>x</script>")
    assert r.status_code == 303, r.text
    html = ann.get(f"/w/{w}")
    assert 'data-accent="teal"' in re.search("<html[^>]*>", html)[0]
    menu = re.search(r'<div class="side-menu">(.*?)</div>', html, re.S)[1]
    assert f"/w/{w}/Start" in menu and "<script" not in menu
    path = re.search(r'src="(?:http://testserver)?(/logo/[^"]+)"', html)[1]
    assert re.search(r'class="wiki-badge"[^>]*><img src="(?:http://testserver)?' + re.escape(path), ann.get("/"))   # on the homepage too
    r = ann.c.get(path)
    assert r.headers["content-type"] == "image/png" and max(Image.open(io.BytesIO(r.content)).size) <= 256
    actor = ann.c.get(f"/w/{w}", headers=AP).json()
    assert actor["accent"] == "teal" and actor["icon"]["url"].endswith(path) and actor["menu"]["content"].startswith("### Here")
    assert actor["commentPolicy"] == "wikis"
    assert ann.post(look, page=settings, accent="plaid").status_code == 400
    assert ann.post(look, page=settings, menu="é" * 2600).status_code == 413
    assert ann.post(look, page=settings, files={"logo": ("l.png", b"not a picture", "image/png")}).status_code == 400
    assert bob.post(look, accent="red").status_code == 403

    # It all comes along in a download, with the talk pages.
    page = page_of(w, "Start")
    ann.post(f"/page/{page.id}/talk", title="Hello", source="First.")
    ann.post(f"/page/{page.id}/talk", source="Second.", topic=comments_on(page.id)[0].id)
    from fediwiki import archive, wikis
    from fediwiki.models import User
    with db() as s:
        wiki = wikis.find(s, w)
        data = ann.c.get(f"/wiki/{w}/download").content
        who = s.scalar(select(User).where(User.username == ann.name))
        new = archive.restore(s, who, io.BytesIO(data), f"{w}2")
        assert new.accent == "teal" and new.menu == wiki.menu and new.logo_url != wiki.logo_url and new.logo_url
    copy = page_of(f"{w}2", "Start")
    first, second = comments_on(copy.id)
    assert first.title == "Hello" and second.topic_id == first.id and second.source == "Second.\n"
    assert first.ap_id != comments_on(page.id)[0].ap_id
    html = ann.get(f"/page/{copy.id}/talk")
    assert "Second." in html and "author not confirmed" in html
    ann.post(look, page=settings, no_logo="1")
    assert "/logo/" not in ann.get(f"/w/{w}") and ann.c.get(path).status_code == 404
    assert re.search(r'class="wiki-badge"[^>]*>[A-Z]</a>', ann.get("/"))                    # without one, its first letter


def test_custom_css(people):
    from fediwiki import archive, wikis
    from fediwiki.models import User
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("styled")
    ann.write(w, "Start", "x")
    settings, look = f"/wiki/{w}/settings", f"/wiki/{w}/look"
    sheet = f"/wiki/{w}/style.css"
    assert sheet not in ann.get(f"/w/{w}") and ann.c.get(sheet).status_code == 404
    css = "h1 > a::before { content: \"</style><b>\"; color: red }"
    assert ann.post(look, page=settings, css=css).status_code == 303
    link = re.search(r'<link rel="stylesheet" href="(' + re.escape(sheet) + r'\?v=\w+)">', bob.get(f"/w/{w}/Start"))[1]
    r = bob.c.get(link)
    assert r.headers["content-type"].startswith("text/css") and r.text == css + "\n"
    assert sheet not in ann.get("/") and sheet not in ann.get(settings)          # only its pages, and never where it's changed
    assert "&lt;/style&gt;" in ann.get(settings)
    bob.c.cookies.set("theme", "contrast")
    assert sheet not in bob.get(f"/w/{w}")
    assert ann.c.get(f"/w/{w}", headers=AP).json()["css"] == css + "\n"
    for bad in ("a { background: URL(//x.net) }", "@Import '//x.net';", "a { background: u\\72l(//x.net) }",
                "a { background: -webkit-image-set('//x.net' 1x) }", "a { background: image('//x.net') }"):
        assert ann.post(look, page=settings, css=bad).status_code == 400, bad
        assert not wikis.safe_css(bad)
    assert ann.post(look, page=settings, css="a" * 20_001).status_code == 413
    assert bob.post(look, css="a {}").status_code == 403
    assert ann.c.get(sheet).text == css + "\n"
    with db() as s:
        who = s.scalar(select(User).where(User.username == ann.name))
        assert archive.restore(s, who, io.BytesIO(ann.c.get(f"/wiki/{w}/download").content), f"{w}2").css == css + "\n"
    ann.post(look, page=settings)
    assert sheet not in ann.get(f"/w/{w}") and ann.c.get(sheet).status_code == 404


def test_upgrading(tmp_path):
    """A database from version 2 ends up like a new one."""
    from sqlalchemy import create_engine, inspect
    from fediwiki import models, search  # noqa: F401
    from fediwiki.db import MIGRATIONS, SCHEMA_VERSION, Base

    def made(name):
        engine = create_engine(f"sqlite:///{tmp_path / name}")
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            search.create(conn)
        return engine

    def shape(engine):
        i = inspect(engine)
        return {t: ({c["name"]: (str(c["type"]), c["nullable"]) for c in i.get_columns(t)},
                    sorted((x["name"] or "", tuple(x["column_names"]), bool(x["unique"])) for x in i.get_indexes(t)),
                    sorted((tuple(f["constrained_columns"]), f["referred_table"]) for f in i.get_foreign_keys(t)))
                for t in i.get_table_names() if not t.startswith("page_index")}
    new, old = made("new.db"), made("old.db")
    assert SCHEMA_VERSION == 16
    with old.begin() as conn:
        for table in ("signups", "address_bans", "messages", "blocks", "reports", "picture_offers", "adoptions", "thumbs", "file_versions", "server_rules", "listings", "versions", "drafts", "alerts", "watches", "comments", "password_resets", "logos"):
            conn.exec_driver_sql(f"DROP TABLE {table}")
        conn.exec_driver_sql("DROP INDEX ix_pages_fork_of")
        conn.exec_driver_sql("DROP INDEX ix_pages_index_again")
        for table, columns in (("wikis", ("comment_policy", "logo_url", "accent", "menu", "css", "listed", "directory_url", "filters",
                                          "link_limit", "moved_to", "rename_policy", "max_picture_bytes", "language", "anonymous_edits")),
                               ("pages", ("comments_url", "talk_fetched_at", "locked_until", "fork_of", "fork_revision",
                                          "fork_number", "fork_title", "fork_wiki", "index_again")),
                               ("roles", ("until",)), ("revisions", ("hidden", "minor")), ("edits", ("flag", "minor", "anonymous")),
                               ("users", ("last_seen_at", "message_policy", "alerts_seen_at", "language", "last_address", "anonymous", "hides_name")), ("deliveries", ("message_id",)),
                               ("imports", ("license",)), ("files", ("added_by",))):
            for column in columns:
                conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.exec_driver_sql("INSERT INTO wikis (id, name, domain, local, ap_id, title, description, license, edit_policy, protocol, "
                             "max_source_bytes, deleted, created_at) VALUES (1, 'w', 'a.net', 1, 'x', 'W', '', '', 'open', 1, 1, 0, '2026-01-01')")
        conn.exec_driver_sql("INSERT INTO users (id, username, domain, local, ap_id, is_admin, is_bot, suspended, deleted, bio, "
                             "session_version, created_at) VALUES (1, 'ann', 'a.net', 1, 'u', 0, 0, 0, 0, '', 1, '2026-01-01')")
        conn.exec_driver_sql("INSERT INTO pages (id, wiki_id, title, title_key, protected, deleted, revision_id, revision_number, "
                             "created_at, updated_at) VALUES (1, 1, 'P', 'p', 0, 0, 1, 1, '2026-01-01', '2026-01-01')")
        conn.exec_driver_sql("INSERT INTO revisions (id, page_id, ap_id, number, author_id, accepted_by, edit_ap_id, merged, title, source, "
                             "digest, summary, license, published_at, confirm_tries) VALUES (1, 1, 'r', 1, 1, 'x', 'e', 0, 'P', '[[File:My loaf.jpg]]', "
                             "'d', '', '', '2026-01-01', 0)")
        for step in range(3, SCHEMA_VERSION + 1):
            MIGRATIONS[step](conn)
    assert shape(old) == shape(new)
    with old.connect() as conn:
        assert conn.exec_driver_sql("SELECT wiki, title_key FROM links").all() == [("w@a.net", "file:my_loaf.jpg")]
    from sqlalchemy.orm import Session
    from fediwiki.models import User, utcnow
    with Session(old) as s:
        assert abs((s.get(User, 1).last_seen_at - utcnow()).total_seconds()) < 60


# ---- stage 3 ------------------------------------------------------------------------------------


def set_db(sql, *args):
    from fediwiki.db import engine
    with engine.begin() as conn:
        conn.exec_driver_sql(sql, args)


def newest_edit(person):
    from fediwiki.models import Edit, User
    with db() as s:
        return s.scalar(select(Edit).join(User, Edit.author_id == User.id).where(User.username == person.name)
                        .order_by(Edit.id.desc()).limit(1))


def test_trusted_editors_settle_edits(people):
    people("first")                                              # whoever comes first is an admin
    ann, bob, cid = people("ann"), people("bob"), people("cid")
    w = ann.wiki("trust", policy="reviewNewcomers")
    cid.write(w, "Bread", "Flour.")
    edit = newest_edit(cid)
    assert edit.status == "held"
    for url in (f"/edits/{edit.id}/approve", f"/edits/{edit.id}/reject"):
        assert bob.post(url).status_code == 404                  # he can't even see it
    ann.post(f"/wiki/{w}/role", who=bob.name, role="reviewer")
    assert "Trusted editor" in ann.get(f"/wiki/{w}/settings") and "to review" in bob.get("/")
    assert "Bread" in bob.get("/review") and "Approve" in bob.get(f"/edits/{edit.id}")
    assert bob.post(f"/edits/{edit.id}/approve").status_code == 303
    page = page_of(w, "Bread")
    assert "Flour." in cid.get(f"/w/{w}/Bread") and "approved by " + bob.name in cid.get(f"/page/{page.id}/history")
    # His own go live at once, but he isn't a moderator.
    bob.edit(page.id, "Rye.")
    assert newest_edit(bob).status == "accepted"
    assert bob.post(f"/page/{page.id}/protect", on="1").status_code == 403
    # Once a page is locked, an edit of it is for moderators to decide on.
    cid.edit(page.id, "Wheat.")
    edit = newest_edit(cid)
    ann.post(f"/page/{page.id}/protect", on="1")
    assert bob.post(f"/edits/{edit.id}/approve").status_code == 403 and newest_edit(cid).status == "held"
    ann.post(f"/edits/{edit.id}/approve")
    assert newest_edit(cid).status == "accepted"
    # Comments too.
    dan = people("dan")
    dan.post(f"/page/{page.id}/talk", title="Why", source="No salt?")
    c = re.search(r"/comments/(\d+)/approve", bob.get("/review"))[1]
    assert bob.post(f"/comments/{c}/approve").status_code == 303 and "No salt?" in cid.get(f"/page/{page.id}/talk")


def test_bans_and_locks_end(people):
    from fediwiki import editing
    people("first")
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("ends")
    ann.write(w, "Bread", "Flour.")
    page = page_of(w, "Bread")
    ann.post(f"/wiki/{w}/role", who=bob.name, role="banned", days="7")
    assert "Banned, until" in ann.get(f"/wiki/{w}/settings") and "banned for a week" in ann.get(f"/wiki/{w}/log")
    bob.edit(page.id, "Mine.")
    assert newest_edit(bob).reason == "banned"
    set_db("UPDATE roles SET until='2020-01-01 00:00:00.000000' WHERE role='banned'")
    assert "Banned until" not in ann.get(f"/wiki/{w}/settings")
    bob.edit(page.id, "Mine.")
    assert newest_edit(bob).status == "accepted"
    ann.post(f"/wiki/{w}/role", who=bob.name, role="banned")           # after one that ended
    bob.edit(page.id, "Again.", base=page_of(w, "Bread").revision_id)
    assert newest_edit(bob).reason == "banned"
    ann.post(f"/wiki/{w}/role", who=bob.name, role="")

    ann.post(f"/page/{page.id}/protect", on="1", days="1")
    assert "locked until" in ann.get(f"/w/{w}/Bread") and "is locked" in bob.get(f"/page/{page.id}/edit")
    base = page_of(w, "Bread").revision_id
    bob.edit(page.id, "No.", base=base)
    assert newest_edit(bob).reason == "protected"
    editing.unlock_expired()
    assert page_of(w, "Bread").protected
    set_db("UPDATE pages SET locked_until='2020-01-01 00:00:00.000000' WHERE id=?", page.id)
    bob.edit(page.id, "Yes.", base=base)                                # even before the worker gets to it
    assert newest_edit(bob).status == "accepted"
    editing.unlock_expired()
    assert not page_of(w, "Bread").protected
    assert ann.post(f"/page/{page.id}/protect", on="1", days="999").status_code == 400


def test_hiding_a_version(people, make_client):
    people("first")
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("hide")
    ann.write(w, "Bread", "Flour.")
    page = page_of(w, "Bread")
    bob.edit(page.id, "SECRETNUMBER 555", summary="SECRETNOTE")
    bad = page_of(w, "Bread").revision_id
    edit = newest_edit(bob)
    assert "Put another version back first" in ann.post(f"/rev/{bad}/hide").text
    ann.post(f"/page/{page.id}/revert", number="1")
    assert bob.post(f"/rev/{bad}/hide").status_code == 403
    assert ann.post(f"/rev/{bad}/hide", note="Private").status_code == 303
    guest = make_client()
    for path in (f"/rev/{bad}", f"/page/{page.id}/diff?new=2", f"/page/{page.id}/diff?new=3"):
        r = guest.get(path)
        assert r.status_code == 403 and "SECRET" not in r.text
        assert "SECRET" in ann.get(path)
        assert "SECRET" not in bob.get(path, 403)
    history = guest.get(f"/page/{page.id}/history").text
    assert "hidden by a moderator" in history and "SECRET" not in history and bob.name in history
    for path in (f"/wiki/{w}/recent", f"/u/{bob.name}", f"/wiki/{w}/feed", f"/page/{page.id}/feed"):
        assert "SECRET" not in guest.get(path).text
    assert "Private" in guest.get(f"/wiki/{w}/log").text
    data = guest.get(f"/rev/{bad}", headers=AP)
    assert data.json()["hidden"] is True and "SECRET" not in data.text
    assert "SECRET" not in guest.get(f"/page/{page.id}/revisions?page=1", headers=AP).text
    assert guest.get(edit.ap_id, headers=AP).status_code == 410
    assert bob.post(f"/page/{page.id}/revert", number="2").status_code == 403
    cid = people("cid")                                  # nor by starting an edit from it
    cid.edit(page.id, "Anything", base=bad)
    assert "SECRETNUMBER" not in cid.get(f"/edits/{newest_edit(cid).id}")
    # A download doesn't have it, and can still be restored.
    from fediwiki import archive, wikis
    with db() as s:
        out = io.BytesIO()
        archive.download(s, wikis.find(s, w), out)
        assert b"SECRET" not in b"".join(zipfile.ZipFile(out).read(n) for n in zipfile.ZipFile(out).namelist())
        me = wikis.find(s, w).creator_id
        from fediwiki.models import User
        archive.restore(s, s.get(User, me), out, f"{w}2")
    again = page_of(f"{w}2", "Bread")
    assert "hidden by a moderator" in guest.get(f"/page/{again.id}/history").text
    ann.post(f"/rev/{bad}/hide", undo="1")
    assert "SECRET" in guest.get(f"/rev/{bad}").text


def test_spam_filter(people):
    people("first")
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("spam")
    r = ann.post(f"/wiki/{w}/filters", filters="cheap watches\ncasino.example\n\n", link_limit="2")
    assert r.status_code == 303 and bob.post(f"/wiki/{w}/filters", filters="").status_code == 403
    assert ann.post(f"/wiki/{w}/filters", filters="ab").status_code == 400
    ann.write(w, "Bread", "We say cheap watches here.")                   # moderators can
    assert newest_edit(ann).status == "accepted"
    page = page_of(w, "Bread")
    bob.edit(page.id, "We say cheap watches here. And more.")              # it was there already
    assert newest_edit(bob).status == "accepted"
    for text in ("Buy Cheap Watches!", "See https://casino.example/win"):
        bob.write(w, "Other", text)
        edit = newest_edit(bob)
        assert edit.status == "held" and "spam filter" in edit.note
        assert "It adds “" not in bob.get(f"/edits/{edit.id}") and "It adds “" in ann.get(f"/edits/{edit.id}")
    bob.write(w, "Fine", "notacasino.example.org")
    assert newest_edit(bob).status == "accepted"
    cid = people("cid")
    cid.write(w, "Links", "https://a.example https://b.example https://c.example")
    assert newest_edit(cid).status == "held" and "3 web links" in ann.get("/review")
    cid.write(w, "Links", "https://a.example https://b.example")
    assert newest_edit(cid).status == "accepted"
    cid.post(f"/page/{page.id}/talk", title="Hello", source="Get cheap watches")
    assert "cheap watches”" in ann.get("/review") and "spam filter stopped" in cid.get(f"/page/{page.id}/talk")


def test_forking_here(people):
    people("first")
    ann, bob, cid = people("ann"), people("bob"), people("cid")
    w, mine = ann.wiki("orig", policy="reviewNewcomers"), bob.wiki("forks")
    png = io.BytesIO()
    from PIL import Image
    Image.new("RGB", (5, 5), "red").save(png, "PNG")
    ann.post(f"/wiki/{w}/files", page=f"/wiki/{w}/files", files={"picture": ("loaf.png", png.getvalue())}, credit="Ann")
    ann.write(w, "Bread", f"one\n\ntwo [[!{w}/Yeast]]\n\nthree\n\n[[File:loaf.png|Loaf]] [[Salt]]")
    page = page_of(w, "Bread")
    ann.edit(page.id, page.revision.source.replace("one", "ONE"), summary="Louder")
    other = io.BytesIO()
    Image.new("RGB", (5, 5), "blue").save(other, "PNG")
    bob.post(f"/wiki/{mine}/files", page=f"/wiki/{mine}/files", files={"picture": ("loaf.png", other.getvalue())}, credit="Bob")

    assert "Fork this page" in bob.get(f"/w/{w}/Bread") and mine in bob.get(f"/page/{page.id}/fork")
    assert bob.post(f"/page/{page.id}/fork", into=mine, title="Home").status_code == 400      # taken
    assert cid.post(f"/page/{page.id}/fork", into=w, title="X").status_code == 400            # the same subwiki
    r = bob.post(f"/page/{page.id}/fork", into=mine, title="Better bread")
    assert r.status_code == 303, r.text
    html = bob.get(f"/w/{mine}/Better_bread")
    assert "Forked from" in html and "version 2" in html and "ONE" in html
    fork = page_of(mine, "Better bread")
    assert fork.revision_number == 3 and fork.fork_of == page.ap_id
    assert f"[[!{w}@testserver/Yeast]]" in fork.revision.source and "[[File:loaf_2.png|Loaf]]" in fork.revision.source
    assert "[[Salt]]" in fork.revision.source and "loaf_2.png" in bob.get(f"/wiki/{mine}/files")
    history = bob.get(f"/page/{fork.id}/history")
    assert "Louder" in history and ann.name in history and "from the original" in history
    assert bob.get(f"/wiki/{mine}/recent").count("Better bread") == 1                          # only the fork itself is news
    assert "Better bread" not in ann.get(f"/u/{ann.name}")

    # He's new to the original's subwiki, so its moderators decide whether to list the fork.
    assert "Better bread" not in cid.get(f"/page/{page.id}/versions")
    assert "Better bread" in ann.get("/review") and "1 to review" in ann.get("/")
    v = re.search(r'action="/versions/(\d+)"', ann.get("/review"))[1]
    assert bob.post(f"/versions/{v}", show="1").status_code == 403
    ann.post(f"/versions/{v}", show="1")
    assert "Better bread" in cid.get(f"/page/{page.id}/versions") and "Other versions (1)" in cid.get(f"/w/{w}/Bread")
    items = cid.c.get(f"/page/{page.id}/forks?page=1", headers=AP).json()["orderedItems"]
    assert items == [{"id": fork.ap_id, "type": "Article", "name": "Better bread", "wikiAddress": f"!{mine}@testserver"}]

    # Both change. The fork takes the original's changes over, and the other way round.
    bob.edit(fork.id, fork.revision.source.replace("three", "THREE"))
    ann.edit(page.id, page_of(w, "Bread").revision.source.replace("two", "TWO"))
    compare = bob.get(f"/page/{fork.id}/compare?to={page.ap_id}")
    assert "has changed 1 time" in compare and "Bring its changes" in compare
    html = bob.get(f"/page/{fork.id}/bring?to={page.ap_id}")
    text = re.search(r'<textarea id="source"[^>]*>(.*?)</textarea>', html, re.S)[1]
    assert "TWO" in text and "THREE" in text and f"!{w}@testserver/Yeast" in text and "&lt;&lt;" not in text
    html = ann.get(f"/page/{page.id}/bring?to={fork.ap_id}")
    text = re.search(r'<textarea id="source"[^>]*>(.*?)</textarea>', html, re.S)[1]
    assert "TWO" in text and "THREE" in text and f"[[!{w}/Yeast]]" in text
    ann.post(f"/versions/{v}", page="/about")
    assert "Better bread" not in cid.get(f"/page/{page.id}/versions")
    # A page that's missing from the fork's subwiki may be in the original's.
    assert f"!{w}@testserver" in bob.get(f"/w/{mine}/Salt", 404)


def test_fork_licences(people):
    from fediwiki import forks, wikis
    by_sa, by, cc0 = wikis.LICENSES
    assert forks.fits(cc0, by_sa) and forks.fits(by, by_sa) and forks.fits(by_sa, by_sa)
    assert not forks.fits(by_sa, by) and not forks.fits(by, cc0) and not forks.fits("https://x.example/", by_sa)
    ann = people("ann")
    w = ann.wiki("strict")
    ann.write(w, "Bread", "Flour.")
    free = f"{w}free"
    ann.post("/new-wiki", page="/new-wiki", name=free, title="Free", policy="open", license=cc0)
    page = page_of(w, "Bread")
    assert free not in re.search(r"<select name=\"into\".*?</select>|$", ann.get(f"/page/{page.id}/fork"), re.S)[0]
    r = ann.post(f"/page/{page.id}/fork", into=free, title="Bread")
    assert r.status_code == 400 and "CC0" in r.text


def test_directory(people):
    ann = people("ann")
    w = ann.wiki("listme")
    link = f'href="/w/{w}"'
    assert link not in ann.get("/directory?find=listme")                     # only its front page so far
    ann.write(w, "Bread", "Flour.")
    html = ann.get("/directory?find=LISTME")
    assert link in html and "2 pages" in html
    items = ann.c.get("/ap/directory?page=1").json()["orderedItems"]
    assert next(i for i in items if i["preferredUsername"] == w)["pageCount"] == 2
    ann.post(f"/wiki/{w}/settings", title="Listme", policy="open", talk="wikis", unlisted="1")
    assert link not in ann.get("/directory?find=listme") and f'class="what" {link}' not in ann.get("/")
    assert w not in ann.c.get("/ap/directory?page=1").text


def test_drafts(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("drafts")
    r = ann.post("/drafts", handle=w, title="Bread", source="Half a thou")
    assert r.status_code == 303 and page_of(w, "Bread") is None
    draft = r.headers["location"]
    html = ann.get(draft)
    assert "Half a thou" in html and "Half a thou" not in ann.get(f"/wiki/{w}/new")
    assert "You have a draft" in ann.get(f"/wiki/{w}/new") and "Bread" in ann.get("/edits")
    bob.get(draft, 404)
    n = draft.rsplit("/", 1)[1]
    assert bob.post(f"{draft}/delete").status_code == 303 and "Half a thou" in ann.get(draft)
    # The script's way: the same draft again.
    body = {"csrf": csrf_of(ann.get("/about")), "handle": w, "title": "Bread", "source": "A whole thought", "draft": n}
    assert ann.c.post("/drafts", data=body, headers={"Accept": "application/json"}).json() == {"draft": int(n)}
    ann.write(w, "Bread", "A whole thought.", draft=n)
    ann.get(draft, 404)
    page = page_of(w, "Bread")
    # Of a page that then changes.
    ann.edit(page.id, "one\n\ntwo\n\nthree")
    base = page_of(w, "Bread").revision_id
    body = {"csrf": csrf_of(ann.get("/about")), "handle": w, "page": page.id, "base": base, "title": "Bread",
            "source": "one\n\ntwo\n\nTHREE"}
    n = ann.c.post("/drafts", data=body, headers={"Accept": "application/json"}).json()["draft"]
    bob.edit(page.id, "ONE\n\ntwo\n\nthree")
    assert "has changed since you started" in ann.get(f"/drafts/{n}")
    ann.edit(page.id, "one\n\ntwo\n\nTHREE", base=base, draft=n)
    assert page_of(w, "Bread").revision.source == "ONE\n\ntwo\n\nTHREE\n"
    ann.get(f"/drafts/{n}", 404)
    assert "nothing to save" in ann.post("/drafts", handle=w).text


# ---- stage 4 ------------------------------------------------------------------------------------


def make_admin(person):
    set_db("UPDATE users SET is_admin=1 WHERE username=?", person.name)


def test_category_pages(people):
    ann = people("ann")
    w = ann.wiki("cats")
    at = f"/wiki/{w}/category"
    ann.write(w, "Rye", "x\n\nCategory: Bread")
    assert "Write about this category" in ann.get(f"{at}/Bread") and "Rye" in ann.get(f"{at}/Bread")
    r = ann.write(w, "category: Bread", "All about **bread**.\n\nCategory: Food")
    assert r.headers["location"] == f"{at}/Bread"
    html = ann.get(f"{at}/bread")
    assert "All about <strong>bread" in html and "Rye" in html and f'href="{at}/Food"' in html
    food = ann.get(f"{at}/Food")
    assert "Category in this one" in food and f'href="{at}/Bread"' in food and "No pages" not in food
    assert ann.c.get(f"/w/{w}/Category:Bread").headers["location"] == f"{at}/Bread"
    # It's a page like others, with a history, but it keeps its title, and nothing can become one.
    page = page_of(w, "Category:Bread")
    assert "Category:Bread" in ann.get(f"/page/{page.id}/history")
    assert "keeps its title" in ann.edit(page.id, "x", title="Bread").text
    assert "keeps its title" in ann.edit(page_of(w, "Rye").id, "x", title="Category:Rye").text
    ann.post(f"/page/{page.id}/rename", title="Bread")
    assert page_of(w, "Category:Bread").title == "Category:Bread"
    # A circle does no harm.
    ann.write(w, "Category:Food", "x\n\nCategory: Bread")
    ann.get(f"{at}/Food")
    assert '"Category:' not in ann.c.get("/api/titles", params={"wiki": w, "q": "Bread"}).text
    assert "Category:Bread" not in ann.get(f"/wiki/{w}/pages")
    ann.get(f"{at}/a/b")
    ann.get(f"{at}/a%5Bb", 404)


def test_unlinked_pages(people):
    ann = people("ann")
    w = ann.wiki("lonely")
    ann.write(w, "Alone", "[[Alone]] [[Friend]]")
    ann.write(w, "Friend", "x")
    ann.write(w, "Old way", "#REDIRECT [[Friend]]")
    ann.write(w, "Category:Things", "x")

    def unlinked():
        from fediwiki import pages, wikis
        with db() as s:
            return [p.title for p in pages.unlinked(s, wikis.find(s, w))]
    assert unlinked() == ["Alone"] and "Nothing links to these" in ann.get(f"/wiki/{w}/pages")
    friend = page_of(w, "Friend")
    ann.edit(friend.id, "x", title="Pal")                       # the old title still counts
    assert unlinked() == ["Alone"]
    ann.post(f"/wiki/{w}/look", menu="- [[Alone]]")
    assert unlinked() == []


def coloured(colour, size=(1000, 500), kind="JPEG"):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, kind)
    return out.getvalue()


def test_replacing_pictures(people):
    from PIL import Image
    ann, bob, eve = people("ann"), people("bob"), people("eve")
    w = ann.wiki("pics")

    def send(who, path, data, credit="Me", name="loaf.jpg"):
        return who.post(path, files={"picture": (name, data, "image/jpeg")}, credit=credit)

    def colour(query=""):
        img = Image.open(io.BytesIO(ann.c.get(f"/files/{w}/loaf.jpg{query}").content)).convert("RGB")
        return img.size, "red" if img.getpixel((5, 5))[0] > 200 else "blue"
    assert send(bob, f"/wiki/{w}/files", coloured("red")).status_code == 303
    bob.write(w, "Bread", "[[File:Loaf.jpg|300px|right|It]]")
    assert colour() == ((1000, 500), "red") and colour("?width=300") == ((400, 200), "red") and colour("?width=900")[0] == (1000, 500)
    at = f"/wiki/{w}/file/loaf.jpg"
    assert "Bread" in bob.get(at) and "Replace it" in bob.get(at) and "Replace it" not in eve.get(at)
    r = ann.c.get(f"/files/{w}/loaf.jpg")
    assert ann.c.get(f"/files/{w}/loaf.jpg", headers={"If-None-Match": r.headers["etag"]}).status_code == 304

    assert send(eve, at, coloured("blue")).status_code == 403
    assert "so what replaces it has to be one too" in send(bob, at, coloured("blue", kind="PNG")).text
    assert send(bob, at, coloured("blue"), "Bob again").status_code == 303
    assert colour() == ((1000, 500), "blue") and colour("?width=300") == ((400, 200), "blue")
    assert ann.c.get(f"/files/{w}/loaf.jpg", headers={"If-None-Match": r.headers["etag"]}).status_code == 200
    version = re.search(r"\?version=(\d+)", ann.get(at))[1]
    assert colour(f"?version={version}")[1] == "red" and ann.c.get(f"/files/{w}/loaf.jpg?version=99999").status_code == 404
    data = ann.c.get(f"/wiki/{w}/download").content

    change = f"{at}/versions/{version}"
    assert eve.post(change, action="back").status_code == 403 and bob.post(change, action="delete").status_code == 403
    assert ann.post(change, action="back").status_code == 303 and colour()[1] == "red"
    version = re.search(r"\?version=(\d+)", ann.get(at))[1]
    assert ann.post(f"{at}/versions/{version}", action="delete").status_code == 303
    assert "<h2>What it was before" not in ann.get(at) and "replaced a picture" in ann.get(f"/wiki/{w}/log")

    # The older versions go along in a download.
    make_admin(ann)
    ann.post("/restore", page="/new-wiki", name=f"{w}2", files={"download": ("w.zip", data, "application/zip")})
    html = ann.get(f"/wiki/{w}2/file/loaf.jpg")
    assert "What it was before" in html and "Bob again" in html
    assert ann.post(f"/wiki/{w}/files/delete", name="loaf.jpg").status_code == 303
    ann.get(at, 404)


def test_about_a_picture(people):
    ann, bob, eve = people("ann"), people("bob"), people("eve")
    w = ann.wiki("gallery")
    send = lambda who, name: who.post(f"/wiki/{w}/files", files={"picture": (name, picture(), "image/jpeg")}, credit="Bob, CC0")
    assert send(bob, "my_loaf.jpg").status_code == 303 and send(bob, "bun.jpg").status_code == 303
    at = f"/wiki/{w}/file/my_loaf.jpg"
    ann.write(w, "Bread", "[[File:my loaf.jpg]] and [[:File:bun.jpg]], [[:File:none.jpg|none]]")
    html = ann.get(f"/w/{w}/Bread")
    assert f'class="wikilink" href="/wiki/{w}/file/bun.jpg"' in html and f'class="wikilink new" href="/wiki/{w}/file/none.jpg"' in html

    # A description is a page: it has a history, a talk page, and the picture above it.
    assert "Nobody has described" in eve.get(at) and "title=File:my_loaf.jpg" in eve.get(at)
    assert eve.write(w, "File:nothing.jpg", "x").status_code == 400
    r = eve.write(w, "file:my loaf.jpg", "A **loaf** on a table.")
    assert r.status_code == 303 and r.headers["location"].endswith(at)
    html = bob.get(at)
    assert "<strong>loaf</strong>" in html and "one-picture" in html and "Bob, CC0" in html and "Nobody has described" not in html
    assert "Bread" in html and "Replace it" in html and "Fork this page" not in html
    page = page_of(w, "File:my_loaf.jpg")
    assert ann.c.get(f"/w/{w}/File:my_loaf.jpg").headers["location"].endswith(at)
    ann.post(f"/page/{page.id}/rename", title="Other")
    assert "keeps its title" in ann.get(at) and page_of(w, "Other") is None
    assert "File:my_loaf.jpg" not in ann.get(f"/wiki/{w}/pages")
    assert ann.c.get(f"{at}/talk").headers["location"] == f"/page/{page.id}/talk"

    # A category line in it puts the picture in a category, which shows it.
    category = f"/wiki/{w}/category/Baked"
    assert "Nobody has" not in html and "No pages are" in ann.get(category)
    assert ann.edit(page.id, "A **loaf**.\n\nCategory: Baked", title=page.title).status_code == 303
    html = ann.get(category)
    assert f'src="/files/{w}/my_loaf.jpg?width=400"' in html and f'href="{at}"' in html and "Picture in this category" in html
    assert "No pages are" not in html and "page is in" not in html and "File:my_loaf.jpg" not in html
    assert f'href="{category}">Baked</a>' in ann.get(at)
    ann.write(w, "Category:Baked", "From the oven.")
    assert "From the oven." in ann.get(category) and "my_loaf.jpg?width=400" in ann.get(category)

    # Talking about one that has no description.
    talk = f"/wiki/{w}/file/bun.jpg/talk"
    assert "Nobody has said anything" in eve.get(talk)
    assert eve.post(talk, title="Hm", source=" ").status_code == 400 and page_of(w, "File:bun.jpg") is None
    assert eve.post(talk, title="Where", source="Where is this?").status_code == 303
    empty = page_of(w, "File:bun.jpg")
    assert "Where is this?" in bob.get(f"/page/{empty.id}/talk") and "Nobody has described" in bob.get(f"/wiki/{w}/file/bun.jpg")
    from fediwiki import wikis
    from fediwiki.models import User
    with db() as s:
        who = s.scalar(select(User).where(User.username == eve.name))
        assert wikis.accepted_edits(s, wikis.find(s, w), who) == 1               # the description, not the empty page
    assert bob.edit(empty.id, "A bun.", title="File:bun.jpg").status_code == 303
    assert "A bun." in eve.get(f"/wiki/{w}/file/bun.jpg")

    # Its credit and licence.
    assert eve.post(f"{at}/credit", credit="Eve").status_code == 403
    assert bob.post(f"{at}/credit", credit=" ").status_code == 400
    assert bob.post(f"{at}/credit", credit="Bob, CC BY 4.0").status_code == 303
    assert "Bob, CC BY 4.0" in eve.get(at) and "What it was before" not in eve.get(at)
    assert "which said: Bob, CC0" in eve.get(f"/wiki/{w}/log")

    # Both go with the picture.
    assert ann.post(f"/wiki/{w}/files/delete", name="my_loaf.jpg").status_code == 303
    ann.get(at, 404)
    assert page_of(w, "File:my_loaf.jpg") is None or page_of(w, "File:my_loaf.jpg").deleted


def test_minor_edits(people):
    ann = people("ann")
    w = ann.wiki("minor")
    ann.write(w, "Bread", "Fluor.", summary="Began", minor="1")
    page = page_of(w, "Bread")
    assert not page.revision.minor
    ann.edit(page.id, "Flour.", summary="Spelling", minor="1")
    page = page_of(w, "Bread")
    assert page.revision.minor and ">minor<" in ann.get(f"/page/{page.id}/history")
    assert "Spelling" in ann.get(f"/wiki/{w}/recent") and "Spelling" not in ann.get(f"/wiki/{w}/recent?minor=no")
    assert ann.c.get(f"/rev/{page.revision_id}", headers=AP).json()["minor"] is True
    body = {"csrf": csrf_of(ann.get("/about")), "handle": w, "page": page.id, "base": page.revision_id, "title": "Bread",
            "source": "x", "minor": "1"}
    draft = ann.c.post("/drafts", data=body).headers["location"]
    assert re.search(r'name="minor" value="1" checked', ann.get(draft))
    make_admin(ann)
    data = ann.c.get(f"/wiki/{w}/download").content
    ann.post("/restore", page="/new-wiki", name=f"{w}2", files={"download": ("w.zip", data, "application/zip")})
    assert page_of(f"{w}2", "Bread").revision.minor


def test_someone_is_editing(people):
    from fediwiki import presence
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("both")
    ann.write(w, "Bread", "one")
    page = page_of(w, "Bread")

    def warned(html):
        return re.search(r"also-editing\" role=\"status\"( hidden)?><strong>(.*?)</strong>", html).groups()
    assert warned(ann.get(f"/page/{page.id}/edit")) == (" hidden", "")
    assert warned(bob.get(f"/page/{page.id}/edit")) == (None, f"{ann.name} is editing this page right now.")
    at = f"/page/{page.id}/editing"
    assert ann.post(at).json() == {"others": f"{bob.name} is editing this page right now."}
    bob.post(at, leave="1")
    assert ann.post(at).json() == {"others": ""}
    bob.post(at)                                                    # only looking
    assert ann.post(at).json() == {"others": ""}
    bob.post(at, typed="1")
    assert ann.post(at).json() == {"others": f"{bob.name} is editing this page right now."}
    bob.edit(page.id, "two")
    assert ann.post(at).json() == {"others": ""}
    bob.post(at, typed="1")
    old, presence.STAYS = presence.STAYS, -1
    try:
        assert ann.post(at).json() == {"others": ""}
    finally:
        presence.STAYS = old


def test_adopting(people):
    ann, bob, eve, admin = people("ann"), people("bob"), people("eve"), people("adm")
    make_admin(admin)
    w = ann.wiki("orphan")
    at = f"/wiki/{w}/adopt"
    assert "still comes here" in bob.get(at) and bob.post(at, note="Please").status_code == 400
    assert "Would you like to run it" not in bob.get(f"/w/{w}")
    long_ago = "2020-01-01 00:00:00.000000"
    set_db("UPDATE users SET last_seen_at=? WHERE username=?", long_ago, ann.name)
    assert "Would you like to run it" in bob.get(f"/w/{w}") and w in bob.get("/directory")
    assert bob.post(at, note=" ").status_code == 400
    assert bob.post(at, note="I bake <b>daily</b>").status_code == 303 and eve.post(at, note="Me too").status_code == 303
    assert bob.post(at, note="Again").status_code == 400
    html = admin.get("/admin")
    assert "2 to adopt" in html and "I bake &lt;b&gt;daily" in html and "nobody in charge" in html

    def offer(who):
        with db() as s:
            from fediwiki.models import Adoption, User
            return s.scalar(select(Adoption.id).join(User, Adoption.user_id == User.id).where(User.username == who.name))
    assert bob.post(f"/admin/adoptions/{offer(bob)}", action="accept").status_code == 403
    admin.post(f"/admin/adoptions/{offer(eve)}", action="decline", reason="Too new")
    assert "turned down your offer" in eve.get("/alerts") and "Too new" in eve.get(at)
    assert "after a month" in eve.post(at, note="Please").text

    # A moderator who comes back keeps it.
    assert "offered to run" in ann.get("/alerts")
    r = admin.post(f"/admin/adoptions/{offer(bob)}", action="accept")
    assert r.status_code == 400 and "is back" in r.text and "a moderator is back" in admin.get("/admin")
    set_db("UPDATE users SET last_seen_at=? WHERE username=?", long_ago, ann.name)
    assert admin.post(f"/admin/adoptions/{offer(bob)}", action="accept").status_code == 303
    assert "made you a moderator" in bob.get("/alerts") and "gave an abandoned subwiki" in bob.get(f"/wiki/{w}/log")
    bob.get(f"/wiki/{w}/settings")
    assert "Would you like to run it" not in eve.get(f"/w/{w}") and ann.name in bob.get(f"/wiki/{w}/settings")
    # One whose only moderator deleted their account has nobody at once.
    w2 = eve.wiki("orphan2")
    eve.post("/settings/delete", page="/settings", password="correct horse")
    from fediwiki import adoption, wikis
    with db() as s:
        wiki = wikis.find(s, w2)
        assert adoption.is_abandoned(s, wiki) == (adoption.last_seen(s, wiki) is None)


def test_joining_a_talk_page_from_another_app(people):
    ann = people("ann")
    w = ann.wiki("joinin")
    ann.write(w, "Bread", "Flour.")
    page = page_of(w, "Bread")
    at, note = f"/page/{page.id}/talk", "Join in from another app"
    assert note not in ann.get(at)                                  # replies from elsewhere are off
    ann.post(f"/wiki/{w}/settings", title="Join", policy="open", talk="anyone")
    html = ann.get(at)
    assert note in html and f'<code class="copy">{page.ap_id}</code>' in html
    # The address leads apps to the page as a post, and people to the page. That goes for the front page too.
    for title in ("Bread", "Home"):
        path = page_of(w, title).ap_id.removeprefix("http://testserver")
        found = ann.c.get(path, headers=AP, follow_redirects=True).json()
        assert (found["type"], found["name"], found["commentsEnabled"]) == ("Article", title, True)
        ann.get(path)


def test_removing_an_old_address(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("oldnames")
    ann.write(w, "Bred", "Flour.")
    ann.write(w, "Cake", "Like [[Bred]].")
    page = page_of(w, "Bred")
    ann.post(f"/page/{page.id}/rename", title="Bread")
    assert ann.c.get(f"/w/{w}/Bred").headers["location"].startswith(f"/w/{w}/Bread") or "Bread" in ann.get(f"/w/{w}/Bred")
    html = ann.get(f"/w/{w}/Bread")
    assert "Old addresses (1)" in html and "1 page links to it" in html
    assert "Old addresses" not in bob.get(f"/w/{w}/Bread")
    assert ann.c.get(f"/page/{page.id}", headers=AP).json()["oldTitles"] == ["Bred"]
    assert bob.post(f"/page/{page.id}/old-title", title="Bred").status_code == 403
    assert ann.post(f"/page/{page.id}/old-title", title="Cake").status_code == 400          # that's a page, not an old title
    assert ann.post(f"/page/{page.id}/old-title", title="Bred").status_code == 303
    assert "Old addresses" not in ann.get(f"/w/{w}/Bread")
    assert ann.c.get(f"/page/{page.id}", headers=AP).json()["oldTitles"] == []
    assert ann.c.get(f"/w/{w}/Bred", follow_redirects=True).status_code == 404
    assert "removed an old address" in ann.get("/log")
    ann.write(w, "Bred", "A misspelling.")                                                 # the title is free again
    assert page_of(w, "Bred").id != page.id


def test_who_can_rename(people):
    people("first")
    ann, bob, cid = people("ann"), people("bob"), people("cid")
    w = ann.wiki("renaming")
    ann.write(w, "Bread", "Flour.")
    page = page_of(w, "Bread")

    def edit(who, title, text):
        with db() as s:
            from fediwiki.models import Page
            revision = s.get(Page, page.id).revision_id
        return who.post(f"/page/{page.id}/edit", title=title, source=text, base=revision)

    def title():
        with db() as s:
            from fediwiki.models import Page
            return s.get(Page, page.id).title
    settings = dict(title="Renaming", policy="open", talk="wikis")
    assert edit(bob, "Loaf", "Flour. 1").status_code == 303 and title() == "Loaf"           # anyone, to begin with
    assert edit(ann, "Bread", "Flour. 2").status_code == 303 and title() == "Bread"

    ann.post(f"/wiki/{w}/settings", rename="moderators", **settings)
    assert ann.c.get(f"/w/{w}", headers=AP, follow_redirects=True).json()["renamePolicy"] == "moderators"
    assert 'type="hidden" name="title" value="Bread"' in bob.get(f"/page/{page.id}/edit")
    r = edit(bob, "Loaf", "Flour. 3")
    assert r.status_code == 403 and "Only moderators can rename" in r.text and "Flour. 3" in r.text and title() == "Bread"
    assert 'type="hidden" name="title" value="Bread"' in r.text                             # so saving again works
    assert edit(bob, "Bread", "Flour. 3").status_code == 303
    assert edit(ann, "Loaf", "Flour. 3").status_code == 303 and title() == "Loaf"

    ann.post(f"/wiki/{w}/settings", rename="trusted", **settings)
    ann.post(f"/wiki/{w}/role", who=cid.name, role="editor")
    assert edit(bob, "Bun", "Flour. 4").status_code == 403
    assert edit(cid, "Bun", "Flour. 4").status_code == 303 and title() == "Bun"
    ann.post(f"/wiki/{w}/settings", **settings)                                             # saved without it: as it was
    assert edit(bob, "Roll", "Flour. 5").status_code == 403
    assert "changed who can rename pages" in ann.get("/log")


def test_approving_a_rename(people):
    """One that was waiting when the rule changed: its approver has to be allowed to rename."""
    people("first")
    ann, bob, cid = people("ann"), people("bob"), people("cid")
    w = ann.wiki("renaming2", policy="reviewNewcomers")
    ann.write(w, "Bread", "Flour.")
    page = page_of(w, "Bread")
    bob.post(f"/page/{page.id}/edit", title="Loaf", source="Flour.", base=page.revision_id)
    edit = newest_edit(bob)
    assert edit.status == "held"
    ann.post(f"/wiki/{w}/role", who=cid.name, role="reviewer")
    ann.post(f"/wiki/{w}/settings", title="R", policy="reviewNewcomers", talk="wikis", rename="moderators")
    assert cid.post(f"/edits/{edit.id}/approve").status_code == 403 and newest_edit(bob).status == "held"
    ann.post(f"/edits/{edit.id}/approve")
    assert newest_edit(bob).status == "accepted" and page_of(w, "Loaf").id == page.id


# ---- descriptions and messages ---------------------------------------------------------------------


def test_description(people):
    ann, bob = people("ann"), people("bob")
    assert "Write a description" in ann.get(f"/u/{ann.name}") and "Write a description" not in bob.get(f"/u/{ann.name}")
    bio = "I bake <b>bread</b>.\r\n\r\n\r\n\r\nSee https://example.org/a?b=1&c=(d).\r\nBye"
    assert ann.post("/settings/profile", display_name="Ann", bio=bio).headers["location"] == f"/u/{ann.name}"
    html = bob.get(f"/u/{ann.name}")
    assert "<p>I bake &lt;b&gt;bread&lt;/b&gt;.</p>" in html
    assert 'See <a href="https://example.org/a?b=1&amp;c=(d)" rel="nofollow noopener">' in html and "</a>.<br>Bye</p>" in html
    actor = bob.c.get(f"/u/{ann.name}", headers=AP).json()
    assert actor["summary"].startswith("<p>I bake &lt;b&gt;")
    ann.post("/settings/profile", display_name="Ann", bio="x" * 900)
    assert "x" * 500 in bob.get(f"/u/{ann.name}") and "x" * 501 not in bob.get(f"/u/{ann.name}")


def test_messages(people):
    ann, bob, eve = people("ann"), people("bob"), people("eve")
    assert f'/messages/{bob.name}#latest">Send a message' in ann.get(f"/u/{bob.name}")
    assert ann.post("/messages", to=f"@{bob.name}").headers["location"] == f"/messages/{bob.name}"
    assert "couldn&#39;t be found" in ann.post("/messages", to="nobody_at_all").text
    assert "That&#39;s you" in ann.post("/messages", to=ann.name).text
    for to in ("wikibot", "nobody_at_all"):
        assert ann.post(f"/messages/{to}", text="x").status_code == 404
    assert ann.post(f"/messages/{bob.name}", text="Hi <i>Bob</i>\n\nhttps://example.org/").status_code == 303
    assert 'title="1 new message"' in bob.get("/") and "1 new message" not in ann.get("/")
    assert "1 new" in bob.get("/messages") and "Hi &lt;i&gt;Bob" in bob.get("/messages")
    html = bob.get(f"/messages/{ann.name}")
    assert "<p>Hi &lt;i&gt;Bob&lt;/i&gt;</p>" in html and '<a href="https://example.org/"' in html and 'mark new">new' in html
    assert bob.c.get(f"/messages/{ann.name}").headers["cache-control"] == "no-store"
    assert "1 new message" not in bob.get("/") and 'mark new">new' not in bob.get(f"/messages/{ann.name}")
    bob.post(f"/messages/{ann.name}", text="Hello Ann")
    assert "Hello Ann" in ann.get(f"/messages/{bob.name}")
    # Nobody else can see them, whatever they try.
    assert "Hello Ann" not in eve.get(f"/messages/{ann.name}") + eve.get("/messages")
    from fediwiki.models import Message
    with db() as s:
        row = s.scalar(select(Message).where(Message.text == "Hello Ann", Message.outgoing))
    path = row.ap_id.removeprefix("http://testserver")
    eve.get(path, 404)
    eve.get(f"/messages/{row.id}/status", 404)
    assert "Hello Ann" in ann.get(path)
    eve.c.cookies.clear()
    for url in ("/messages", f"/messages/{ann.name}", path):
        assert eve.c.get(url).headers["location"].startswith("/login")
    assert eve.c.get(path, headers=AP).status_code != 200
    assert ann.post(f"/messages/{bob.name}", text=" \n ").status_code == 400
    r = ann.post(f"/messages/{bob.name}", text="y" * 10_001)
    assert r.status_code == 413 and "y" * 10_001 in r.text                     # it isn't lost
    # Deleting a conversation leaves the other side alone.
    assert ann.post(f"/messages/{bob.name}/delete").status_code == 303
    assert "Hello Ann" not in ann.get(f"/messages/{bob.name}") and "Hello Ann" in bob.get(f"/messages/{ann.name}")


def test_many_messages_come_in_parts(people):
    ann, bob = people("ann"), people("bob")
    from fediwiki import accounts, messages
    with db() as s:
        a, b = accounts.find_local(s, ann.name), accounts.find_local(s, bob.name)
        for n in range(28):
            messages.send(s, a, b, f"number {n} here")
        from fediwiki import ratelimit
        ratelimit.messages_sent.clear()
        for n in range(28, 56):
            messages.send(s, b, a, f"number {n} here")
    html = ann.get(f"/messages/{bob.name}")
    assert "number 55 here" in html and "number 6 here" in html and "number 5 here" not in html
    older = re.search(r'href="(/messages/[^"]+before=\d+)"', html)[1]
    html = ann.get(older)
    assert "number 5 here" in html and "number 0 here" in html and "number 6 here" not in html and "Earlier" not in html


def test_who_can_write(people):
    ann, bob = people("ann"), people("bob")
    assert bob.post("/settings/messages", policy="x").status_code == 400
    bob.post("/settings/messages", policy="known")
    r = ann.post(f"/messages/{bob.name}", text="Hi, it's me")
    assert r.status_code == 403 and "take messages from you" in r.text and "it&#39;s me" in r.text
    bob.post(f"/messages/{ann.name}", text="You can write now")
    assert ann.post(f"/messages/{bob.name}", text="Thanks").status_code == 303
    bob.post("/settings/messages", policy="here")
    assert bob.post(f"/messages/{ann.name}/block").status_code == 303
    blocked = ann.post(f"/messages/{bob.name}", text="Hi")
    assert blocked.status_code == 403 and "take messages from you" in blocked.text and "blocked" not in blocked.text
    assert bob.post(f"/messages/{ann.name}", text="Hi").status_code == 403
    assert f"@{ann.name}" in bob.get("/settings")
    bob.post(f"/messages/{ann.name}/block", undo="1", back="settings")
    assert ann.post(f"/messages/{bob.name}", text="Hi").status_code == 303


def test_message_limits(people):
    ann, bob = people("ann"), people("bob")
    from fediwiki import ratelimit
    for _ in range(30):
        assert ann.post(f"/messages/{bob.name}", text="again").status_code == 303
    assert ann.post(f"/messages/{bob.name}", text="again").status_code == 429
    ratelimit.messages_sent.clear()
    from fediwiki import accounts
    with db() as s:
        me = accounts.find_local(s, ann.name).id
    for _ in range(14):
        ratelimit.new_conversations.count((me,))
    cat = people("cat")
    assert ann.post(f"/messages/{cat.name}", text="hello").status_code == 429
    assert ann.post(f"/messages/{bob.name}", text="hello").status_code == 303


def test_reporting_messages(people):
    ann, bob, eve = people("ann"), people("bob"), people("eve")
    from fediwiki import accounts
    with db() as s:
        accounts.find_local(s, eve.name).is_admin = True
        s.commit()
    assert bob.post(f"/messages/{ann.name}/report", note="x").status_code == 400
    ann.post(f"/messages/{bob.name}", text="Buy <my> pills")
    assert "Buy" not in eve.get("/admin")
    for note in ("Spam", "Spam!"):
        assert bob.post(f"/messages/{ann.name}/report", note=note).status_code == 303
    html = eve.get("/admin")
    assert "Buy &lt;my&gt; pills" in html and "Spam!" in html and "1 reported" in html
    number = re.search(r"/admin/reports/(\d+)", html)[1]
    assert ann.post(f"/admin/reports/{number}").status_code == 403
    eve.post(f"/admin/reports/{number}", page="/admin")
    assert "Buy" not in eve.get("/admin")


def test_deleting_an_account_deletes_its_messages(people):
    ann, bob = people("ann"), people("bob")
    ann.post(f"/messages/{bob.name}", text="Soon gone")
    bob.post(f"/messages/{ann.name}", text="Why?")
    assert ann.post("/settings/delete", password="correct horse").status_code == 303
    assert "Soon gone" not in bob.get("/messages")
    bob.get(f"/messages/{ann.name}", 410)
    from fediwiki.models import Message
    with db() as s:
        assert s.scalar(select(Message).where(Message.text.in_(("Soon gone", "Why?")))) is None


def test_bell(people):
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("bells", policy="reviewNewcomers")

    def rings(who):
        answer = who.c.get("/alerts/count").json()
        shown = re.findall(r'<span class="rings"( hidden)?>(\d+)<', who.get("/about"))
        assert [(int(n), bool(hidden)) for hidden, n in shown] == [(answer[k], not answer[k]) for k in ("messages", "alerts")]
        return answer["alerts"], answer["about"], answer["messages"]
    from fediwiki import accounts
    with db() as s:
        me = accounts.find_local(s, ann.name)
        me.is_admin = False
        s.commit()
    assert rings(ann) == (0, "", 0)
    bob.write(w, "Rye", "one")
    assert rings(ann) == (1, "1 to review", 0) and rings(bob)[0] == 0
    ann.get(f"/w/{w}")                                             # only looking at the alerts quiets it
    bob.post(f"/messages/{ann.name}", text="Please look")
    assert rings(ann) == (1, "1 to review", 1)
    html = ann.get("/alerts")
    assert "1 edit, comment or fork to review" in html and "1 new</span>" in html
    assert rings(ann) == (0, "", 1)                          # a message counts until it's read
    assert "Review (1)" in ann.get("/")                            # what's waiting can still be seen
    ann.get(f"/messages/{bob.name}")
    assert rings(ann) == (0, "", 0)
    bob.write(w, "Oats", "two")
    assert rings(ann) == (1, "1 to review", 0)
    html = ann.get("/alerts")
    assert "2 edits, comments and forks to review" in html and "1 new</span>" in html
    with db() as s:
        accounts.find_local(s, ann.name).is_admin = True
        s.commit()
    ann.get("/alerts")
    cat = people("cat")
    bob.post(f"/messages/{cat.name}", text="Pills")
    cat.post(f"/messages/{bob.name}/report", note="Spam")
    assert "1 reported" in rings(ann)[1] and "reported" not in rings(bob)[1]
    assert 'href="/admin#reports">' in ann.get("/alerts") and "reported" not in rings(ann)[1]
    cat.c.cookies.clear()
    assert cat.c.get("/alerts/count").json() == {"alerts": 0, "about": "", "messages": 0}
    assert "data-count" not in cat.get("/about")


MW_HEAD = """<mediawiki xmlns="http://www.mediawiki.org/xml/export-0.11/" version="0.11" xml:lang="de"><siteinfo>
<sitename>Brotwiki</sitename><base>https://brot.example.org/wiki/Hauptseite</base><case>first-letter</case><namespaces>
<namespace key="0" case="first-letter" /><namespace key="1">Diskussion</namespace><namespace key="6">Datei</namespace>
<namespace key="14">Kategorie</namespace></namespaces></siteinfo>"""


def mw_page(title, *versions, ns=0, redirect=False):
    from xml.sax.saxutils import escape
    out = f"<page><title>{escape(title)}</title><ns>{ns}</ns><id>1</id>" + ('<redirect title="x" />' if redirect else "")
    for n, (who, text) in enumerate(versions, 1):
        who = f"<ip>{who}</ip>" if who[:1].isdigit() else f"<username>{who}</username><id>3</id>" if who else ""
        body = '<text bytes="5" deleted="deleted" />' if text is None else f'<text xml:space="preserve">{escape(text)}</text>'
        out += (f"<revision><id>{n + 70}</id><timestamp>201{n}-05-06T07:08:09Z</timestamp><contributor>{who}</contributor>"
                f"<minor /><comment>Change {n}</comment><model>wikitext</model>{body}</revision>")
    return out + "</page>"


def test_mediawiki_text():
    from fediwiki.mwtext import Site, convert
    from fediwiki.wikitext import render
    site = Site("W", "en.wikipedia.org", {"file": (6, "File"), "category": (14, "Category"), "user": (2, "User"), "talk": (1, "Talk")},
                {"Main Page": "Home", "Bread": "Bread"})

    def to(text):
        return convert(text, "Rye", site).text.strip()
    for old, new in {
        "'''Rye''' is ''good'' and '''''both'''''": "**Rye** is *good* and ***both***",
        "l'''homme'' et '''x'''": "l'*homme* et **x**",
        "== Old ==\n=== Newer ===": "## Old\n\n### Newer",
        "[[bread]]s, [[Bread#Crust|crust]], [[main Page]], [[User:Joe|Joe]]": "[[Bread|breads]], [[Bread#Crust|crust]], [[Home|main Page]], Joe",
        "[[w:Salt]] [[de:Brot]]": "[w:Salt](https://en.wikipedia.org/wiki/Salt)",
        "[https://example.com/a_b Site] and https://example.com/x.": "[Site](https://example.com/a_b) and https://example.com/x.",
        "* a\n** b\n* c\n# d\n## e": "- a\n  - b\n- c\n1. d\n   1. e",
        "{|\n! A !! B\n|-\n| rowspan=2 | 1 || [[Bread|x]]\n|-\n| 2\n|}": "| A | B |\n|---|---|\n| 1 | [[Bread\\|x]] |\n|  | 2 |",
        "One<ref name=a>Book</ref> two<ref name=a/>": "One[^1] two[^1]\n\n[^1]: Book",
        "2 * 3 <nowiki>''x''</nowiki> <code>a*b</code>": "2 \\* 3 ''x'' `a*b`",
        "{{Odd|1={{Other}}}} and {{nowrap|this}}": "`{{Odd|1={{Other}}}}` and this",
        "<math>x^2</math> H<sub>2</sub>O": "$x^2$ H₂O",
        "[[File:A b.JPG|thumb|left|upright=1.2|A ''loaf'']]": "[[File:A_b.jpg|thumb|left|A loaf]]",
        "Text\n[[Category:Breads|key]]\n[[:Category:Breads]]": "Text\n\n[[:Category:Breads]]\n\nCategory: Breads",
        "{{Infobox food\n| name = Rye\n| image = Rye.png\n| type = [[Bread]]\n| empty =\n}}":
            "```infobox\ntitle: Rye\nimage: Rye.png\nType: [[Bread]]\n```",
        "{{Infobox x|logo=A.svg|photo=[[File:b c.jpeg]]}}": "```infobox\ntitle: Rye\nimage: A.svg.png\nimage: b_c.jpg\n```",
        "<pre>a\n  b</pre>": "```\na\n  b\n```", "# one\n#: more": "1. one\\\n   more", "#REDIRECT [[bread]]": "#REDIRECT [[Bread]]",
        "{{Navbox|group1=Old|list1=\n* [[Plato]] (Athens)\n* [[Seneca]]\n|below=[[A]] • [[B]]}}":
            "```navbox\nOld:\n* [[Plato]] (Athens)\n* [[Seneca]]\n[[A]] • [[B]]\n```",
        "1. not a list\n- nor this": "1\\. not a list \\- nor this", "one\ntwo<br>three\n\nfour": "one two\\\nthree\n\nfour",
    }.items():
        assert to(old) == new, old
    made = convert("{{Odd}} {{Cite web|title=T|url=https://e.org}}\n<gallery>\nFile:x y.png|X\n</gallery>", "Rye", site)
    assert made.templates == {"Odd"} and made.pictures == {"x_y.png": "X y.png"}
    html = render(to("a <script>alert(1)</script> [javascript:alert(1) x] [[File:x.png|\"onerror=alert(1)]]"), "w", "x").html
    assert "<script" not in html and 'href="javascript' not in html and 'alt="&quot;onerror' in html
    # Nothing someone can put in a page takes long.
    from time import perf_counter
    start = perf_counter()
    for bad in ("{{", "[[", "<ref>", "{|\n", "'''''", "<s>", "[[File:", "<references>", "{{{a|", "'"):
        convert(bad * 20_000, "Rye", site)
    assert perf_counter() - start < 20


def test_mediawiki_import(people):
    import gzip
    from fediwiki import imports
    from fediwiki.models import Import, Revision, User
    ann, bob = people("ann"), people("bob")
    with db() as s:
        s.scalar(select(User).where(User.username == ann.name)).is_admin = True
        s.commit()
    pages_ = (mw_page("Hauptseite", ("Anna", "Hallo [[roggenbrot]]."))
              + mw_page("Roggenbrot", ("Anna", "Ein Brot."), ("", None), ("192.0.2.7", "Ein ''Brot''. {{Odd}}\n[[Datei:Korn.png]]\n[[Kategorie:Brote]]"))
              + mw_page("RoggenBrot", ("Anna", "#REDIRECT [[Roggenbrot]]"), redirect=True)
              + mw_page("Brot", ("Anna", "#WEITERLEITUNG [[Roggenbrot]]"), redirect=True)
              + mw_page("Kategorie:Brote", ("Anna", "Alle."), ns=14) + mw_page("Diskussion:Brot", ("Anna", "Hm."), ns=1))
    good = (MW_HEAD + pages_ + "</mediawiki>").encode()
    by_sa = "https://creativecommons.org/licenses/by-sa/3.0/"

    def send(who, name, content, license=by_sa):
        return who.post("/restore", page="/new-wiki", name=name, kind="mediawiki", license=license,
                        files={"download": ("w.xml", content, "application/xml")})
    assert send(bob, "brot", good, "").status_code == 400 and send(bob, "brot", good, "https://x.org/").status_code == 400
    assert send(bob, "brot", gzip.compress(good)).status_code == 303
    assert bob.c.get("/w/brot").status_code == 404
    with db() as s:
        row = s.scalar(select(Import))
    html = ann.get(f"/admin/imports/{row.id}")
    for words in ("Brotwiki", "CC BY-SA 3.0", "check it on the old wiki", "talk pages: 1", "Korn.png", "Odd, on 1 page", "Hauptseite → Home", "User:Anna"):
        assert words in html, words
    r = ann.post(f"/admin/imports/{row.id}", page="/admin", action="approve")
    assert r.headers["location"] == "/w/brot", r.text
    home, rye, notes = (page_of("brot", t) for t in ("Home", "roggenbrot", "Import notes"))
    assert home.protected and page_of("brot", "Hauptseite").id == home.id
    with db() as s:
        rows = list(s.scalars(select(Revision).where(Revision.page_id == rye.id).order_by(Revision.number)))
        assert [(r.author.username, r.hidden, r.published_at.year) for r in rows] == [("Anna", False, 2011), ("unknown", True, 2012), ("192.0.2.7", False, 2013)]
        assert rows[0].author.domain == "brot.example.org" and rows[0].license == by_sa and rows[0].minor
        assert s.get(Revision, notes.revision_id).author.username == bob.name
        assert "`Korn.png`, for [[Roggenbrot]]" in s.get(Revision, notes.revision_id).source
    assert "Roggenbrot" in bob.get("/wiki/brot/category/Brote") and "<em>Brot</em>" in bob.get("/w/brot/Roggenbrot")
    assert "Anna" in bob.get(f"/page/{rye.id}/history") and "Anna" in bob.get("/u/Anna@brot.example.org")
    assert "Roggenbrot" in bob.c.get("/w/brot/Brot", follow_redirects=True).text
    assert bob.edit(rye.id, "Mehr.").status_code == 303
    # What's imported can be downloaded and restored like any other subwiki.
    copy = bob.c.get("/wiki/brot/download").content
    assert ann.post("/restore", page="/new-wiki", name="brot2", files={"download": ("w.zip", copy, "application/zip")}).status_code == 303

    bomb = b'<!DOCTYPE m [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]>' + good.replace(b"Hallo", b"&b;")
    for bad, why in ((b"no", "damaged"), (good[:-40], "damaged"), (bomb, "DOCTYPE"), (b"<html></html>", "start as one"), (gzip.compress(good)[:-30], "damaged"),
                     ((MW_HEAD + "</mediawiki>").encode(), "no pages"), (good.replace(b"2011-", b"x-"), "no date"),
                     (good.replace(b"<ns>0", b"<ns>z"), "namespace")):
        r = send(ann, "eleven", bad)
        assert r.status_code == 400 and "MediaWiki export" in r.text and why in r.text, why
    assert ann.c.get("/w/eleven").status_code == 404
    assert send(ann, "eleven", gzip.compress(good)).headers["location"] == "/w/eleven"      # an admin needs nobody's approval


def test_templates_on_a_server(people):
    first = people("first")                                        # an admin, if nobody came before
    ann, bob = people("ann"), people("bob")
    w = ann.wiki("templ")
    ann.write(w, "Template:Bread", "```navbox\ntitle: Breads\nAll: [[Rye]] · [[Wheat]]\n```\nCategory: Breads\n\n{{end}}\nShows the breads, {{{x}}}.")
    template = page_of(w, "Template:Bread")
    assert template.protected
    ann.write(w, "Rye", "Dark.\n\n{{Bread}}")
    html = ann.get(f"/w/{w}/Rye")
    assert 'class="navbox"' in html and "Shows the breads" not in html and f'/wiki/{w}/category/Breads' in html
    edit = f"/wiki/{w}/new?title=Template%3ABread"
    talk = f"/wiki/{w}/talk?title=Template%3ABread"
    assert ann.c.get(talk, follow_redirects=False).headers["location"] == f"/page/{template.id}/talk"
    assert f'href="{edit}"' in html and ann.c.get(edit, follow_redirects=False).headers["location"] == f"/page/{template.id}/edit"
    assert "Rye" in ann.get(f"/wiki/{w}/category/Breads")
    html = ann.get(f"/w/{w}/Template:Bread")
    assert '<code class="copy">{{Bread}}</code>' in html and "Shows the breads" in html
    assert "Rye" in ann.get(f"/page/{template.id}/links")
    listed = ann.get(f"/wiki/{w}/pages")
    assert 'id="templates"' in listed and "Nothing links to these" not in listed
    assert "Wheat" in listed.partition("not written yet")[2]
    # Only moderators change it, or start one, unless they say otherwise.
    assert bob.edit(template.id, "Vandal", title="Template:Bread", base=template.revision_id).status_code == 303
    assert last_edit().status == "refused" and last_edit().reason == "protected"
    bob.write(w, "Template:Note", "A note about {{{1}}}.")
    held = last_edit()
    assert held.status == "held" and page_of(w, "Template:Note") is None
    ann.post(f"/edits/{held.id}/approve")
    assert page_of(w, "Template:Note").protected
    # A change reaches the pages that use it, with their categories.
    ann.edit(template.id, "Short. {{Note|bread}}\n\nCategory: Loaves", title="Template:Bread")
    html = ann.get(f"/w/{w}/Rye")
    assert "A note about bread." in html and "Breads" not in html and f"/wiki/{w}/category/Loaves" in html
    ann.edit(page_of(w, "Template:Note").id, "Changed, {{{1}}}.\n\nCategory: Noted", title="Template:Note")       # one inside another
    assert "Rye" in ann.get(f"/wiki/{w}/category/Noted")
    # Renamed, it still works. No page becomes a template or stops being one.
    ann.post(f"/page/{template.id}/rename", title="Template:Bakery")
    assert "Changed, bread." in ann.get(f"/w/{w}/Rye")
    for page, title in ((template, "Bakery"), (page_of(w, "Rye"), "Template:Rye")):
        ann.post(f"/page/{page.id}/rename", title=title)
        assert page_of(w, title) is None
    # Other software gets the page with its templates in place.
    article = ann.c.get(page_of(w, "Rye").ap_id.removeprefix("http://testserver"), headers=AP).json()
    assert "Changed, bread." in article["content"] and "{{Bread}}" in article["source"]["content"]
    assert [t["name"] for t in article["templates"]] == ["Template:Bakery", "Template:Note"]
    article = ann.c.get(template.ap_id.removeprefix("http://testserver"), headers=AP).json()
    assert not any("Public" in to for to in article["to"])
    shown = ann.post("/preview", handle=w, title="Wheat", source="{{Bakery}} {{Note|x}}").json()
    assert "Changed, x." in shown["html"] and "Noted" in shown["categories"]
    # A fork says which templates it lacks.
    w2 = ann.wiki("templb")
    ann.post(f"/page/{page_of(w, 'Rye').id}/fork", into=w2, title="Rye")
    assert page_of(w2, "Rye") is not None
    ann.post(f"/page/{template.id}/delete")
    assert "Template:Bread" in ann.get(f"/w/{w}/Rye") and "Noted" not in ann.get(f"/w/{w}/Rye")
    assert first


def test_index_waiting(people):
    from fediwiki import pages
    ann = people("ann")
    w = ann.wiki("waiting")
    ann.write(w, "Template:T", "Category: One")
    for n in range(pages.INDEX_AT_ONCE + 5):
        ann.write(w, f"Page {n}", "x\n\n{{T}}")
    ann.edit(page_of(w, "Template:T").id, "Category: Two", title="Template:T")
    with db() as s:
        assert pages.index_waiting(s) == 5 and pages.index_waiting(s) == 0
    assert ann.get(f"/wiki/{w}/category/Two").count("Page ") >= pages.INDEX_AT_ONCE + 5


def test_mediawiki_templates():
    from fediwiki.mediawiki import Export
    texts = {
        "Template:Bread": "<noinclude>Docs</noinclude>{{Navbox|name=Bread|title=Breads|group1=Basics|list1=* [[Flour]]\n* [[Rye bread|Rye]]}}<includeonly>[[Category:Breads]]</includeonly>",
        "Template:Stub": "''About {{{1|something}}}, {{PAGENAME}}''", "Template:St": "#REDIRECT [[Template:Stub]]",
        "Template:Hard": "{{#if:{{{1|}}}|a|b}}", "Template:Uses hard": "x {{Hard|1}}", "Template:Wrap": "{{stub|{{{topic}}}}} and"}
    body = mw_page("Rye", ("A", "{{stub|''rye''}} {{St}} {{Hard|2}} {{uses hard}} {{Wrap|topic=[[Flour|fl]]}}\n\n{{Bread}}"))
    body += "".join(mw_page(t, ("A", s), ns=10, redirect=s.startswith("#")) for t, s in texts.items())
    e = Export(io.BytesIO((MW_HEAD + body + "</mediawiki>").encode()), "L")
    found = {rows[-1]["name"]: (entry, rows[-1]["source"]) for entry, rows in e.each_page()}
    assert set(found) == {"Rye", "Template:Bread", "Template:Stub", "Template:Wrap"}
    assert found["Rye"][1] == ("{{Stub|*rye*}} {{Stub}} `{{Hard|2}}` `{{uses hard}}` {{Wrap|topic=[[Flour|fl]]}}\n\n{{Bread}}\n")
    assert found["Template:Bread"][1] == "```navbox\ntitle: Breads\nBasics:\n* [[Flour]]\n* [[Rye bread|Rye]]\n```\n\nCategory: Breads\n"
    assert found["Template:Stub"][1] == "*About {{{1|something}}}, {{PAGENAME}}*\n" and found["Template:Stub"][0]["protected"]
    assert set(e.templates) == {"Hard", "uses hard"}


def test_intro_and_header_styles(people):
    """The header's layout once had the same class as the text before a page's first heading, and put its paragraphs side by side."""
    from pathlib import Path
    import fediwiki
    ann = people("ann")
    w = ann.wiki("intro")
    ann.write(w, "Page", "One.\n\nTwo.\n\n## A\n\nx\n\n## B\n\nx\n\n## C\n\nx")
    shown = ann.get(f"/w/{w}/Page")
    assert '<div class="text lead">' in shown and '<div class="bar-start">' in shown
    css = (Path(fediwiki.__file__).parent / "static" / "style.css").read_text(encoding="utf-8")
    assert not re.search(r"(?:^|[\s},])\.lead\s*\{", css)


def test_welcome(people, make_client):
    """Newcomers are told what this is, until they close it."""
    ann = people("ann")
    text = "Start a wiki about anything"
    c = make_client()
    front = c.get("/").text
    assert text in front and "other Fediwiki servers" in front and ">Create an account</a>" in front
    assert text in c.get("/").text                                                  # seeing it once isn't closing it
    assert text not in ann.get("/") and text in ann.get("/about")
    assert c.post("/welcome/close").status_code == 403                              # not without the form
    r = c.post("/welcome/close", data={"csrf": csrf_of(front)})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert re.search(r"welcomed=1;.*Max-Age=34560000", r.headers["set-cookie"])
    assert text not in c.get("/").text and text in c.get("/about").text
    assert text in make_client().get("/").text                                      # others still see it


def test_subwiki_subdomains(people, monkeypatch):
    from fediwiki.config import settings
    ann = people("ann")
    w = ann.wiki("subdom")
    ann.write(w, "Bread", "See [[Help]] and [[Loaf]].")
    ann.write(w, "Help", "Not the site's help.")
    here = {"host": f"{w}.testserver"}
    assert ann.c.get("/", headers=here).status_code == 200 and "Help" not in ann.get("/help")  # off: just the site
    assert "See <a" not in ann.c.get("/Bread", headers=here).text
    monkeypatch.setattr(settings, "wiki_subdomains", True)
    front = ann.c.get("/", headers=here)
    assert front.status_code == 200 and "Welcome to" in front.text and 'href="http://testserver/"' in front.text
    assert f'>{w}.testserver</a>' not in ann.get(f"/w/{w}")                  # its own address isn't repeated in the sidebar
    assert f'href="http://{w}.testserver/"' in ann.get("/")                  # but the front page links to it
    # So do its lists of changes and the main subwiki's text, except to subwikis that can't have one.
    ann.write(w, "search", "One whose address is the site's own.")
    ann.edit(page_of(w, "Bread").id, "See [[Help]] and [[Loaf]] now.", title="Bread")
    other = ann.wiki("sub_dom")
    ann.write(other, "Rye", "x")
    ann.edit(page_of(w, "Home").id, f"[[Bread]] [[!{other}/Rye]] [[Category:Grain]]", title="Home")
    monkeypatch.setattr(settings, "main_wiki", w)
    html, own = ann.get("/"), f"http://{w}.testserver"
    text, lists = html.split('<div class="cols">')
    assert f'href="{own}/Bread"' in text and f'href="{own}/wiki/{w}/category/Grain"' in text and f'href="/w/{other}/Rye"' in text
    assert "In the subwikis you follow" in lists and lists.count(f'href="{own}/Bread"') >= 2 and f'href="{own}/">!{w}<' in lists
    assert f'href="{own}/page/{page_of(w, "Bread").id}/diff?new=2"' in lists and f'href="/w/{other}/Rye"' in lists
    assert f'href="{own}/w/{w}/search"' in lists                             # there, /search is the site's own
    assert f'href="/w/{w}/' not in lists and f'href="/w/{w}/Bread"' in ann.get(f"/u/{ann.name}")
    monkeypatch.setattr(settings, "wiki_subdomains", False)
    assert own not in ann.get("/") and f'href="/w/{w}/Bread"' in ann.get("/")
    monkeypatch.setattr(settings, "wiki_subdomains", True)

    html = ann.c.get("/Bread", headers=here).text
    assert "See" in html and 'href="/Help"' in html and 'href="/Loaf"' in html
    assert "Not the site" in ann.c.get("/Help", headers=here).text
    assert ann.c.get("/help", headers=here).status_code == 200                # the site's own addresses still work
    assert "Not the site" not in ann.c.get("/help", headers=here).text
    assert ann.c.get(f"/w/{w}/Bread", headers=here).status_code == 200
    r = ann.c.get("/Bread", headers={"host": "nothere.testserver"})
    assert r.status_code == 307 and r.headers["location"] == "http://testserver/Bread"
    assert "See" in ann.get(f"/w/{w}/Bread")                                  # and the main address is as it was
    from fediwiki.models import Wiki
    from sqlalchemy import select
    with db() as s:
        assert s.scalar(select(Wiki.ap_id).where(Wiki.name == w)) == f"http://testserver/w/{w}"


def test_to_the_subdomain(people, monkeypatch):
    from fediwiki.config import settings
    ann = people("ann")
    w, other = ann.wiki("sentto"), ann.wiki("sent_to")
    ann.write(w, "Café au lait", "x\n\nCategory: Drinks")
    ann.write(w, "search", "x")
    ann.write(other, "Tea", "x")
    html, own = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}, f"http://{w}.testserver"

    def sent(path, headers=html):
        r = ann.c.get(path, headers=headers)
        return r.headers["location"] if r.status_code == 307 else r.status_code
    page = f"/w/{w}/Caf%C3%A9_au_lait"
    assert sent(page) == 200                                                # off
    monkeypatch.setattr(settings, "wiki_subdomains", True)
    assert sent(page) == f"{own}/Caf%C3%A9_au_lait" and sent(f"{page}?a=b%20c") == f"{own}/Caf%C3%A9_au_lait?a=b%20c"
    assert sent(f"/w/{w}") == f"{own}/" and sent(f"/w/{w}/search") == f"{own}/w/{w}/search"
    assert sent(f"/wiki/{w}/category/Drinks") == f"{own}/wiki/{w}/category/Drinks"
    r = ann.c.get("/Caf%C3%A9_au_lait", headers=html | {"host": f"{w}.testserver"})     # and it stays there
    assert r.status_code == 200 and f'rel="canonical" href="{own}/Caf%C3%A9_au_lait"' in r.text
    assert ann.c.get(f"/w/{w}/search", headers=html | {"host": f"{w}.testserver"}).status_code == 200
    # Not what other servers ask for, what has no address of its own, or the site's other pages.
    r = ann.c.get(f"/w/{w}", headers={"accept": "application/activity+json"})
    assert r.status_code == 200 and r.json()["id"] == f"http://testserver/w/{w}"
    assert sent(page, {"accept": "application/activity+json, text/html;q=0.1"}) != f"{own}/Caf%C3%A9_au_lait"
    assert sent(f"/w/{other}/Tea") == 200 and sent("/w/nothere/Tea") == 404
    assert sent(f"/wiki/{w}/recent") == 200 and sent("/about") == 200


def test_subdomain_cookies(monkeypatch):
    import asyncio
    from fediwiki.config import settings
    from fediwiki.web import subdomains
    monkeypatch.setattr(settings, "base_url", "https://wiki.example.org")
    assert subdomains.cookie_domain() is None
    monkeypatch.setattr(settings, "wiki_subdomains", True)
    assert subdomains.cookie_domain() == "wiki.example.org"
    sent = []

    async def send(message):
        sent.append(message)
    start = {"type": "http.response.start", "status": 200,
             "headers": [(b"set-cookie", b"fediwiki_session=abc; path=/"), (b"set-cookie", b"theme=moss")]}
    asyncio.run(subdomains._sharing_cookies(send)(start))
    cookies = [v for k, v in sent[0]["headers"]]
    assert b"fediwiki_session=abc; path=/; Domain=wiki.example.org" in cookies
    assert b"theme=moss; Domain=wiki.example.org" in cookies
    assert any(c.startswith(b'fediwiki_session=""; Max-Age=0') for c in cookies)   # the old one, for this address only


def test_print_button(people):
    ann = people("ann")
    w = ann.wiki("printed")
    ann.write(w, "Bread", "Flour and water")
    page = page_of(w, "Bread")
    read = people("bob").get(f"/w/{w}/Bread")
    assert 'class="print"' in read and re.search(rf'class="on-paper">[^<]*http[^<]*/w/{w}/Bread</p>', read)
    for other in ("talk", "history", "edit"):
        assert 'class="print"' not in ann.get(f"/page/{page.id}/{other}")
