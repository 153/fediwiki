"""The interface in other languages, and the language of subwikis."""

import re

import pytest
from sqlalchemy import select

from conftest import csrf_of
from fediwiki import lang, phrases
from test_wiki import AP, db, make_admin, page_of, people  # noqa: F401

OTHERS = [code for code in lang.catalogs() if code != "en"]


def marks(text):
    return sorted(re.findall(r"\{\w+\}|</?[a-z]+\d*[ >]", text))


@pytest.mark.parametrize("code", OTHERS)
def test_files(code):
    """A translation can't lose a name or a link that the English has, bring its own tags, or fall behind unnoticed."""
    _, found, _ = lang.read_file((lang.FOLDER / f"{code}.po").read_text(encoding="utf-8"))
    wanted = phrases.texts()
    assert not set(found) ^ set(wanted), "run: python -m fediwiki texts"
    for text, forms in found.items():
        plural = wanted[text][0]
        for form in filter(None, forms):
            allowed = [marks(text)] + ([marks(plural), [m for m in marks(plural) if m != "{n}"]] if plural else [])
            assert marks(form) in allowed, text
            if "<" not in text:
                assert "<" not in form, text


@pytest.mark.parametrize("code", OTHERS)
def test_complete(code):
    found = lang.catalogs()[code]
    assert found.name == lang.WRITTEN[code] and not set(phrases.texts()) - set(found.texts)


def test_which_language():
    assert lang.preferred("de-CH,de;q=0.9,en;q=0.8") == "de"
    assert lang.preferred("en-GB,de;q=0.5") == "en"
    assert lang.preferred("xx, de;q=0.3, en;q=0.2") == "de"
    assert lang.preferred("de;q=0, en") == lang.preferred("") == lang.preferred(";;q=..,,") == "en"
    assert lang.written_in("de-AT") == "de" and lang.written_in("nb") == "no"
    assert lang.written_in('x" onclick') == lang.written_in(None) == lang.written_in({"a": 1}) == ""


def test_words():
    with lang.using("de"):
        assert lang.many("{n} page", "{n} pages", 1) == "1 Seite" and lang.many("{n} page", "{n} pages", 0) == "0 Seiten"
        assert lang.say("Every edit from a.net waits for a moderator here.") == "Jede Bearbeitung von a.net wartet hier auf die Moderation."
        assert lang.say("Something a person wrote") == "Something a person wrote" and lang.say(None) == ""
        assert lang.tr("No such text {n}", n=3) == "No such text 3"
        assert lang.tr("Edit {title}", title="{title} {n}") == "{title} {n} bearbeiten"        # what's filled in isn't a pattern
        assert lang.decimal(1.5) == "1,5"
    with lang.using("fr"):                                            # nought is singular
        assert lang.many("{n} hour ago", "{n} hours ago", 0) == "il y a 0 heure"
        assert lang.many("{n} hour ago", "{n} hours ago", 2) == "il y a 2 heures"
    with lang.using("id"):                                            # one form for every number
        assert lang.many("{n} page", "{n} pages", 1) == "1 halaman" and lang.many("{n} page", "{n} pages", 5) == "5 halaman"
    assert lang.current() == "en" and lang.decimal(1.5) == "1.5"


def test_choosing(people):  # noqa: F811
    ann = people("ann")
    german = {"accept-language": "de-DE,de;q=0.9"}
    page = ann.c.get("/about", headers=german)
    assert '<html lang="de"' in page.text and "Was öffentlich ist" in page.text and "Accept-Language" in page.headers["vary"]
    assert '<html lang="en"' in ann.get("/about") and "data-words" not in ann.get("/about")
    assert "data-words" in page.text
    # Chosen in the footer, it counts for more than the browser's, and comes back with the account.
    ann.post("/theme", language="de", back="/about")
    assert '<html lang="de"' in ann.get("/about")
    ann.post("/logout")
    assert '<html lang="de"' in ann.get("/about")
    ann.post("/theme", language="en", back="/about")
    ann.post("/theme", language="zz", back="/about")
    assert '<html lang="en"' in ann.get("/about")
    ann.post("/login", page="/login", username=ann.name, password="correct horse")
    assert '<html lang="de"' in ann.get("/about")
    shown = ann.post("/login", page="/login", username=ann.name, password="no").text
    assert "Benutzername und Passwort passen nicht zusammen" in shown


def test_stored_text_is_english(people):  # noqa: F811
    """What several people read isn't in the language of whoever caused it."""
    from fediwiki.models import Edit, LogEntry
    ann, bob = people("ann"), people("bob")
    make_admin(ann)
    ann.post("/theme", language="de")
    w = ann.wiki("stored", policy="reviewNewcomers")
    bob.c.headers["accept-language"] = "de"
    bob.write(w, "Brot", "Mehl.")
    ann.write(w, "Seite", "Text.")
    page = page_of(w, "Seite")
    ann.post(f"/page/{page.id}/protect", on="1", days="7")
    with db() as s:
        assert s.scalar(select(LogEntry.action).order_by(LogEntry.id.desc()).limit(1)) == "locked a page for a week"
        assert s.scalar(select(Edit.note).where(Edit.title == "Brot")) == "A moderator looks at people's first few edits here."
    assert "hat eine Seite für eine Woche geschützt" in ann.get(f"/wiki/{w}/log")
    ann.post("/theme", language="en")
    assert "locked a page for a week" in ann.get(f"/wiki/{w}/log")
    assert "Die ersten Bearbeitungen einer Person" in bob.get("/edits") + bob.get(f"/edits/{newest(bob)}")


def newest(person):
    from test_wiki import newest_edit
    return newest_edit(person).id


def test_language_of_a_subwiki(people, make_client):  # noqa: F811
    ann = people("ann")
    r = ann.post("/new-wiki", page="/new-wiki", name="brot_l", title="Brot", policy="open", language="de",
                 license="https://creativecommons.org/licenses/by-sa/4.0/")
    assert r.status_code == 303
    home = ann.get("/w/brot_l")                                       # the interface is English, and the page German
    assert '<html lang="en"' in home and '<div class="text" lang="de">' in home and "Willkommen bei" in home
    ann.write("brot_l", "Roggen", "Mehl und Wasser.\n\n[[Salz]]")
    page = page_of("brot_l", "Roggen")
    actor = ann.c.get("/w/brot_l", headers=AP).json()
    article = ann.c.get(f"/page/{page.id}", headers=AP, follow_redirects=True).json()
    assert actor["contentLanguage"] == "de" and article["nameMap"] == {"de": "Roggen"}
    assert "noch nicht geschrieben" in article["content"]
    assert "Brot" in ann.get("/directory?language=de") and "/w/brot_l" not in ann.get("/directory?language=fr")
    # It can be changed, but only to a language there is.
    save = {"title": "Brot", "policy": "open", "talk": "wikis", "rename": "editors"}
    ann.post("/wiki/brot_l/settings", language="ar", **save)
    assert '<div class="text" lang="ar" dir="rtl">' in ann.get("/w/brot_l")
    ann.post("/wiki/brot_l/settings", language='"><b>', **save)
    assert '<div class="text" lang="ar" dir="rtl">' in ann.get("/w/brot_l")
    # A download keeps it.
    make_admin(ann)
    data = ann.c.get("/wiki/brot_l/download").content
    ann.post("/restore", files={"download": ("w.zip", data, "application/zip")}, name="brot_l2")
    assert ann.c.get("/w/brot_l2", headers=AP).json().get("contentLanguage") == "ar"


@pytest.mark.parametrize("code, word, now, gone", [
    ("de", "Verzeichnis", "gerade eben", "Seite gibt es nicht"), ("fr", "Annuaire", "à l'instant", "page n'existe pas"),
    ("id", "Direktori", "baru saja", "Halaman itu tidak ada")])
def test_pages(people, code, word, now, gone):  # noqa: F811
    """Every kind of page opens in each language."""
    import html
    ann = people(f"ann_{code}")
    ann.post("/theme", language=code)
    make_admin(ann)
    w = ann.wiki(f"seiten_{code}")
    ann.write(w, "Brot", "## Eins\n\n[[Nichts]]\n\n## Zwei\n\nCategory: Essen")
    page = page_of(w, "Brot")
    ann.post(f"/page/{page.id}/talk", title="Frage", source="Warum?")
    paths = ["/", "/about", "/help", "/directory", "/settings", "/messages", "/alerts", "/edits", "/review", "/admin", "/log", "/new-wiki",
             "/search?q=brot", f"/w/{w}/Brot", f"/u/{ann.name}", f"/wiki/{w}/category/Essen"]
    paths += [f"/wiki/{w}/{x}" for x in ("pages", "recent", "files", "log", "settings", "new")]
    paths += [f"/page/{page.id}/{x}" for x in ("edit", "history", "links", "talk", "versions", "fork")]
    for path in paths:
        shown = ann.get(path)
        assert f'<html lang="{code}"' in shown and word in shown, path
    assert "<code>*</code>" in ann.get("/help")                       # a name filled in a translated text
    assert now in html.unescape(ann.get(f"/page/{page.id}/history"))
    assert gone in html.unescape(ann.get("/page/99999/history", status=404))
    assert csrf_of(ann.get("/settings"))
