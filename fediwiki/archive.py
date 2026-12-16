"""Downloading a whole subwiki, and restoring one from a download (on this server or another).

A download is a zip file:
  fediwiki.json       what the subwiki is, and lists of its pages and pictures
  pages/0001.json     each page with every revision, oldest first
  text/0001 Bread.md  the latest text of each page, for people without Fediwiki
  files/…             the pictures
"""

from __future__ import annotations

import json
import re
import zipfile
from typing import IO, Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import pages, urls, wikis
from .ap import iso, parse_time, text_of
from .ap.remote import stub_user
from .config import settings
from .errors import ServiceError
from .models import Alias, File, Page, Revision, User, Wiki, utcnow
from .wikitext import HOME, TitleError, clean_line, clean_title, digest, title_key

FORMAT = "fediwiki-subwiki"
VERSION = 1
MAX_JSON = 100_000_000              # bytes in one unpacked page with its history, which is read in one go

README = """This is a copy of the wiki {address}, "{title}", made on {date}.

The folder "text" has the latest text of each page. "pages" has every version of each page with
who wrote it, and "files" has the pictures. To put the wiki on a Fediwiki server, choose
"Import a subwiki" where you'd start a new subwiki there.

Licence of the text: {license}
Its authors are named in the files in "pages". Keep their names with it when you share it.
The pictures have their own credits, listed in fediwiki.json.
"""


# ---- downloading ------------------------------------------------------------------------------


def _person(user: User) -> dict:
    return {"id": user.ap_id, "name": f"{user.username}@{user.domain}" if not user.deleted else "deleted user"}


def _revision(r: Revision) -> dict:
    return {"id": r.ap_id, "revisionNumber": r.number, "name": r.title, "source": r.source, "sourceDigest": r.digest,
            "summary": r.summary, "attributedTo": _person(r.author), "acceptedBy": r.accepted_by,
            "edit": r.edit_ap_id, "merged": r.merged, "license": r.license, "restoredFrom": r.restored_from,
            "published": iso(r.published_at)}


def download(db: Session, wiki: Wiki, out: IO[bytes]) -> None:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        def put(name: str, obj) -> None:
            z.writestr(name, json.dumps(obj, ensure_ascii=False, indent=1))
        page_list = []
        for n, page in enumerate(pages.all_pages(db, wiki), 1):
            path = f"pages/{n:04}.json"
            revisions = db.scalars(select(Revision).where(Revision.page_id == page.id).order_by(Revision.number))
            put(path, {"title": page.title, "revisions": [_revision(r) for r in revisions]})
            aliases = list(db.scalars(select(Alias.title).where(Alias.page_id == page.id)))
            page_list.append({"title": page.title, "id": page.ap_id, "path": path, "protected": page.protected,
                              "formerTitles": aliases})
            stem = re.sub(r"[^\w \-().,]", "_", page.title)[:80].strip(" .")
            z.writestr(f"text/{n:04} {stem}.md", page.revision.source or "")
        file_list = []
        for file in wikis.files(db, wiki):
            z.writestr(f"files/{file.name}", file.data, zipfile.ZIP_STORED)
            file_list.append({"name": file.name, "mediaType": file.media_type, "credit": file.credit,
                              "uploader": file.uploader, "published": iso(file.created_at)})
        put("fediwiki.json", {
            "format": FORMAT, "version": VERSION, "downloaded": iso(utcnow()),
            "wiki": {"id": wiki.ap_id, "address": wiki.address, "name": wiki.title, "summary": wiki.description,
                     "license": wiki.license, "editPolicy": wiki.edit_policy},
            "pages": page_list, "files": file_list})
        z.writestr("README.txt", README.format(address=wiki.address, title=wiki.title, date=f"{utcnow():%Y-%m-%d}",
                                               license=wiki.license))


# ---- restoring ----------------------------------------------------------------------------------


def _bad(what: str) -> ServiceError:
    return ServiceError(f"This isn't a subwiki download that can be restored: {what}.")


class Download:
    """A download, checked from start to end before anything from it is used."""

    def __init__(self, data: IO[bytes]):
        try:
            self.zip = zipfile.ZipFile(data)
        except zipfile.BadZipFile:
            raise _bad("it isn't a zip file") from None
        infos = self.zip.infolist()
        self.budget = settings.restore_max_mb * 5_000_000        # unpacked; keeps "zip bombs" out
        if len(infos) > 200_000 or sum(i.file_size for i in infos) > self.budget:
            raise _bad("it's too large unpacked")
        index = self._json("fediwiki.json")
        if index.get("format") != FORMAT:
            raise _bad("fediwiki.json isn't what it should be")
        if index.get("version") != VERSION:
            raise _bad("it was made by a newer version of fediwiki")
        self.wiki = index.get("wiki")
        self.pages, self.files = index.get("pages"), index.get("files")
        if not isinstance(self.wiki, dict) or not isinstance(self.pages, list) or not isinstance(self.files, list):
            raise _bad("fediwiki.json is incomplete")
        self.license = text_of(self.wiki.get("license"))
        if not self.license.startswith("https://") or len(self.license) > 300:
            raise _bad("its licence is missing")
        titles: set[str] = set()
        for entry, revisions in self.each_page():
            key = title_key(revisions[-1]["name"])
            if key in titles:
                raise _bad(f"two pages are called {revisions[-1]['name']}")
            titles.add(key)
        for entry in self.files:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise _bad("its list of pictures is damaged")
            try:
                wikis.clean_image(self._read(f"files/{entry['name']}"))
            except ServiceError:
                raise _bad(f"the picture {entry['name']} is damaged") from None

    def _read(self, name: str) -> bytes:
        try:
            info = self.zip.getinfo(name)
            with self.zip.open(info) as f:
                data = f.read(info.file_size + 1)
        except (KeyError, zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError):
            raise _bad(f"{name} is missing or damaged") from None
        if len(data) > info.file_size:
            raise _bad(f"{name} is damaged")
        return data

    def _json(self, name: str) -> dict:
        try:
            if self.zip.getinfo(name).file_size > MAX_JSON:
                raise _bad(f"{name} is too large")
            data = json.loads(self._read(name))
        except KeyError:
            raise _bad(f"{name} is missing or damaged") from None
        except (ValueError, RecursionError):
            raise _bad(f"{name} is damaged") from None
        if not isinstance(data, dict):
            raise _bad(f"{name} is damaged")
        return data

    def each_page(self) -> Iterator[tuple[dict, list[dict]]]:
        for entry in self.pages:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise _bad("its list of pages is damaged")
            revisions = self._json(entry["path"]).get("revisions")
            if not isinstance(revisions, list) or not revisions:
                raise _bad(f"{entry['path']} has no revisions")
            for n, r in enumerate(revisions, 1):
                who = r.get("attributedTo") if isinstance(r, dict) else None
                if not isinstance(who, dict) or not isinstance(who.get("id"), str) or not isinstance(r.get("source"), str) \
                        or r.get("revisionNumber") != n or digest(r["source"]) != r.get("sourceDigest") \
                        or parse_time(r.get("published")) is None or not isinstance(r.get("id"), str):
                    raise _bad(f"version {n} in {entry['path']} is damaged")
                try:
                    r["name"] = clean_title(r.get("name"))
                except TitleError:
                    raise _bad(f"version {n} in {entry['path']} has a title that can't be used") from None
            yield entry, revisions


def _author(db: Session, who: dict) -> User:
    ap_id = who["id"]
    user = db.scalar(select(User).where(User.ap_id == ap_id))
    if user is not None:
        return user
    if urls.is_local(ap_id) or not ap_id.startswith(("https://", "http://")):
        # Says it's from here, but we have no such account: don't let it take the name.
        ap_id = f"unknown:{digest(ap_id)}"
        return (db.scalar(select(User).where(User.ap_id == ap_id))
                or stub_user(db, ap_id, text_of(who.get("name")).partition("@")[0]))
    return stub_user(db, ap_id, text_of(who.get("name")).partition("@")[0])


def restore(db: Session, user: User, data: IO[bytes], name: str) -> Wiki:
    """A new subwiki with everything in the download. Its credits are the download's word for it,
    and each revision says so. Only for an admin's own import or one they approved: see imports.py."""
    from . import editing
    d = Download(data)
    policy = d.wiki.get("editPolicy")
    wiki = wikis.new_wiki(db, user, name, text_of(d.wiki.get("name")), text_of(d.wiki.get("summary")), d.license,
                          policy if policy in wikis.POLICIES else "reviewNewcomers")
    wiki.restored_from = clean_line(text_of(d.wiki.get("address")), 200)
    wiki.deleted = True                     # out of sight until it's complete
    aliases: list[tuple[Page, str]] = []
    for n, (entry, revisions) in enumerate(d.each_page(), 1):
        title = revisions[-1]["name"]
        page = Page(wiki_id=wiki.id, title=title, title_key=title_key(title), protected=entry.get("protected") is True,
                    created_at=parse_time(revisions[0]["published"]))
        page.wiki = wiki
        db.add(page)
        db.flush()
        page.ap_id = urls.page(page.id)
        previous = None
        for r in revisions:
            revision = Revision(page_id=page.id, number=r["revisionNumber"], previous_ap_id=previous,
                                author_id=_author(db, r["attributedTo"]).id,
                                accepted_by=clean_line(text_of(r.get("acceptedBy")), 500) or wiki.ap_id,
                                edit_ap_id=clean_line(text_of(r.get("edit")), 500), merged=r.get("merged") is True,
                                title=r["name"], source=r["source"], digest=r["sourceDigest"],
                                summary=clean_line(text_of(r.get("summary")), 300),
                                license=clean_line(text_of(r.get("license")), 300) or wiki.license,
                                restored_from=clean_line(r["id"], 500), confirmed=False,
                                published_at=min(parse_time(r["published"]) or utcnow(), utcnow()))
            revision.page = page
            db.add(revision)
            db.flush()
            previous = revision.ap_id = urls.revision(revision.id)
        page.revision, page.revision_number, page.updated_at = revision, revision.number, revision.published_at
        db.flush()
        pages.index(db, page, revision.source)
        aliases += [(page, t) for t in entry.get("formerTitles") or [] if isinstance(t, str)]
        if n % 50 == 0:
            db.commit()                     # let other people's changes through now and then
    for page, old in aliases:
        try:
            old = clean_title(old)
        except TitleError:
            continue
        if pages.find(db, wiki, old) is None:
            db.add(Alias(wiki_id=wiki.id, title_key=title_key(old), page_id=page.id, title=old))
            db.flush()
    for entry in d.files:
        image, media_type, ext = wikis.clean_image(d._read(f"files/{entry['name']}"))
        filename = wikis.file_name(entry["name"], ext)
        if wikis.find_file(db, wiki, filename) is None:
            db.add(File(wiki_id=wiki.id, name=filename, media_type=media_type, data=image, size=len(image),
                        credit=clean_line(text_of(entry.get("credit")), 300),
                        uploader=clean_line(text_of(entry.get("uploader")), 200),
                        created_at=parse_time(entry.get("published")) or utcnow()))
            db.flush()
    wiki.deleted = False
    wikis.log(db, wiki, user, "restored this subwiki from a download", wiki.restored_from)
    db.commit()
    if pages.find(db, wiki, HOME) is None:
        first = editing.propose(db, user, wiki, None, HOME, f"Welcome to **{wiki.title}**.\n", "Start the front page")
        first.page.protected = True
        db.commit()
    return wiki
