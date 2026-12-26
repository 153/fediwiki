"""Downloading a whole subwiki, and restoring one from a download (on this server or another).

A download is a zip file:
  fediwiki.json       what the subwiki is, and lists of its pages and pictures
  pages/0001.json     each page with every revision, oldest first
  text/0001 Bread.md  the latest text of each page, for people without Fediwiki
  files/…             the pictures, and in files/old/ what they were before they were replaced
  logo.png            the logo, if it has one
"""

from __future__ import annotations

import json
import re
import zipfile
from typing import IO, Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import mediawiki, pages, urls, wikis
from .ap import iso, parse_time, text_of
from .ap.remote import stub_user
from .config import settings
from .errors import ServiceError
from .lang import tr, written_in
from .models import Alias, Comment, File, FileVersion, Logo, Page, Revision, User, Wiki, utcnow
from .wikitext import HOME, TitleError, clean_line, clean_title, digest, parse_wiki_address, title_key

FORMAT = "fediwiki-subwiki"
VERSION = 1
FORK = ("fork_of", "fork_revision", "fork_number", "fork_title", "fork_wiki")      # what a page says about its original
MAX_JSON = 100_000_000              # bytes in one unpacked page with its history, which is read in one go

README = """This is a copy of the wiki {address}, "{title}", made on {date}.

The folder "text" has the latest text of each page. "pages" has every version of each page with
who wrote it and its talk page, and "files" has the pictures. To put the wiki on a Fediwiki server, choose
"Import a subwiki" where you'd start a new subwiki there.

Licence of the text: {license}
Its authors are named in the files in "pages". Keep their names with it when you share it.
The pictures have their own credits, listed in fediwiki.json.
"""


# ---- downloading ------------------------------------------------------------------------------


def _person(user: User) -> dict:
    return {"id": user.ap_id, "name": f"{user.username}@{user.domain}" if not user.deleted else "deleted user"}


def _revision(r: Revision) -> dict:
    return {"id": r.ap_id, "revisionNumber": r.number, "name": r.title, "source": None if r.hidden else r.source,
            "sourceDigest": r.digest, "hidden": r.hidden, "summary": "" if r.hidden else r.summary, "attributedTo": _person(r.author), "acceptedBy": r.accepted_by,
            "edit": r.edit_ap_id, "merged": r.merged, "minor": r.minor, "license": r.license, "restoredFrom": r.restored_from,
            "published": iso(r.published_at)}


def _comment(c: Comment) -> dict:
    return {"id": c.ap_id, "inReplyTo": c.topic.ap_id if c.topic else None, "name": c.title, "source": c.source,
            "attributedTo": _person(c.author), "license": c.license, "wikiComment": not c.outside,
            "published": iso(c.published_at)}


def download(db: Session, wiki: Wiki, out: IO[bytes]) -> None:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        def put(name: str, obj) -> None:
            z.writestr(name, json.dumps(obj, ensure_ascii=False, indent=1))
        page_list = []
        for n, page in enumerate(pages.all_pages(db, wiki), 1):
            path = f"pages/{n:04}.json"
            revisions = db.scalars(select(Revision).where(Revision.page_id == page.id).order_by(Revision.number))
            talk = db.scalars(select(Comment).where(Comment.page_id == page.id, Comment.status == "shown")
                              .order_by(Comment.published_at, Comment.id))
            put(path, {"title": page.title, "forkedFrom": {k: getattr(page, k) for k in FORK} if page.fork_of else None,
                       "revisions": [_revision(r) for r in revisions],
                       "comments": [_comment(c) for c in talk]})
            aliases = list(db.scalars(select(Alias.title).where(Alias.page_id == page.id)))
            page_list.append({"title": page.title, "id": page.ap_id, "path": path, "protected": page.protected,
                              "formerTitles": aliases})
            stem = re.sub(r"[^\w \-().,]", "_", page.title)[:80].strip(" .")
            z.writestr(f"text/{n:04} {stem}.md", page.revision.source or "")
        file_list = []
        for file in wikis.files(db, wiki):
            z.writestr(f"files/{file.name}", file.data, zipfile.ZIP_STORED)
            old = []
            for v in reversed(wikis.file_versions(db, file)):
                path = f"files/old/{len(old) + 1} {file.name}"
                z.writestr(path, v.data, zipfile.ZIP_STORED)
                old.append({"path": path, "credit": v.credit, "uploader": v.uploader, "published": iso(v.created_at)})
            file_list.append({"name": file.name, "mediaType": file.media_type, "credit": file.credit,
                              "uploader": file.uploader, "published": iso(file.created_at), "versions": old})
        if logo := db.get(Logo, wiki.id):
            z.writestr("logo.png", logo.data, zipfile.ZIP_STORED)
        put("fediwiki.json", {
            "format": FORMAT, "version": VERSION, "downloaded": iso(utcnow()),
            "wiki": {"id": wiki.ap_id, "address": wiki.address, "name": wiki.title, "summary": wiki.description, "contentLanguage": wiki.language,
                     "license": wiki.license, "editPolicy": wiki.edit_policy, "renamePolicy": wiki.rename_policy,
                     "commentPolicy": wiki.comment_policy, "anonymousEdits": wiki.anonymous_edits, "accent": wiki.accent, "menu": wiki.menu,
                     "css": wiki.css},
            "pages": page_list, "files": file_list})
        z.writestr("README.txt", README.format(address=wiki.address, title=wiki.title, date=f"{utcnow():%Y-%m-%d}",
                                               license=wiki.license))


# ---- restoring ----------------------------------------------------------------------------------


def _bad(what: str) -> ServiceError:
    return ServiceError(tr("This isn't a subwiki download that can be restored: {what}.", what=what))


class Download:
    """A download, checked from start to end before anything from it is used."""

    def __init__(self, data: IO[bytes]):
        try:
            self.zip = zipfile.ZipFile(data)
        except zipfile.BadZipFile:
            raise _bad(tr("it isn't a zip file")) from None
        infos = self.zip.infolist()
        self.budget = settings.restore_max_mb * 5_000_000        # unpacked; keeps "zip bombs" out
        if len(infos) > 200_000 or sum(i.file_size for i in infos) > self.budget:
            raise _bad(tr("it's too large unpacked"))
        index = self._json("fediwiki.json")
        if index.get("format") != FORMAT:
            raise _bad(tr("fediwiki.json isn't what it should be"))
        if index.get("version") != VERSION:
            raise _bad(tr("it was made by a newer version of fediwiki"))
        self.wiki = index.get("wiki")
        self.pages, self.files = index.get("pages"), index.get("files")
        if not isinstance(self.wiki, dict) or not isinstance(self.pages, list) or not isinstance(self.files, list):
            raise _bad(tr("fediwiki.json is incomplete"))
        self.license = text_of(self.wiki.get("license"))
        if not self.license.startswith("https://") or len(self.license) > 300:
            raise _bad(tr("its licence is missing"))
        titles: set[str] = set()
        for entry, revisions in self.each_page():
            key = title_key(revisions[-1]["name"])
            if key in titles:
                raise _bad(tr("two pages are called {value}", value=revisions[-1]['name']))
            titles.add(key)
        self.logo = self._read("logo.png") if "logo.png" in self.zip.namelist() else b""
        if self.logo:
            try:
                wikis.clean_image(self.logo)
            except ServiceError:
                raise _bad(tr("its logo is damaged")) from None
        for entry in self.files:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise _bad(tr("its list of pictures is damaged"))
            if not isinstance(entry.get("versions", []), list) or any(
                    not isinstance(v, dict) or not isinstance(v.get("path"), str) for v in entry.get("versions", [])):
                raise _bad(tr("the list of older versions of {value} is damaged", value=entry['name']))
            try:
                for path in [f"files/{entry['name']}", *(v["path"] for v in entry.get("versions", []))]:
                    wikis.clean_image(self._read(path))
            except ServiceError:
                raise _bad(tr("the picture {value} is damaged", value=entry['name'])) from None

    def _read(self, name: str) -> bytes:
        try:
            info = self.zip.getinfo(name)
            with self.zip.open(info) as f:
                data = f.read(info.file_size + 1)
        except (KeyError, zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError):
            raise _bad(tr("{name} is missing or damaged", name=name)) from None
        if len(data) > info.file_size:
            raise _bad(tr("{name} is damaged", name=name))
        return data

    def _json(self, name: str) -> dict:
        try:
            if self.zip.getinfo(name).file_size > MAX_JSON:
                raise _bad(tr("{name} is too large", name=name))
            data = json.loads(self._read(name))
        except KeyError:
            raise _bad(tr("{name} is missing or damaged", name=name)) from None
        except (ValueError, RecursionError):
            raise _bad(tr("{name} is damaged", name=name)) from None
        if not isinstance(data, dict):
            raise _bad(tr("{name} is damaged", name=name))
        return data

    def each_page(self) -> Iterator[tuple[dict, list[dict]]]:
        for entry in self.pages:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise _bad(tr("its list of pages is damaged"))
            whole = self._json(entry["path"])
            revisions = whole.get("revisions")
            entry["comments"] = self._comments(whole.get("comments"), entry["path"])
            entry["fork"] = self._origin(whole.get("forkedFrom"))
            if not isinstance(revisions, list) or not revisions:
                raise _bad(tr("{value} has no revisions", value=entry['path']))
            for n, r in enumerate(revisions, 1):
                who = r.get("attributedTo") if isinstance(r, dict) else None
                # An older version's text may be missing: a moderator hid it, or it couldn't be copied to a fork.
                no_text = isinstance(r, dict) and r.get("source", "") is None and n < len(revisions)
                if not isinstance(who, dict) or not isinstance(who.get("id"), str) \
                        or not (no_text or isinstance(r.get("source"), str)) or not isinstance(r.get("sourceDigest"), str) \
                        or r.get("revisionNumber") != n or not (no_text or digest(r["source"]) == r["sourceDigest"]) \
                        or parse_time(r.get("published")) is None or not isinstance(r.get("id"), str):
                    raise _bad(tr("version {n} in {value} is damaged", n=n, value=entry['path']))
                try:
                    r["name"] = clean_title(r.get("name"))
                except TitleError:
                    raise _bad(tr("version {n} in {value} has a title that can't be used", n=n, value=entry['path'])) from None
            yield entry, revisions

    def _origin(self, row) -> dict:
        if not isinstance(row, dict) or not isinstance(row.get("fork_number"), int) \
                or any(not isinstance(row.get(k), str) or len(row[k]) > 1000 for k in FORK if k != "fork_number") \
                or not row["fork_of"].startswith(("https://", "http://")) or parse_wiki_address(row["fork_wiki"]) is None:
            return {}
        return {k: row[k] for k in FORK}

    def _comments(self, rows, path: str) -> list[dict]:
        """Downloads from before there were talk pages have none."""
        for c in rows if isinstance(rows, list) else []:
            who = c.get("attributedTo") if isinstance(c, dict) else None
            if not isinstance(who, dict) or not isinstance(who.get("id"), str) or not isinstance(c.get("id"), str) \
                    or not isinstance(c.get("source"), str) or len(c["source"]) > 100_000 \
                    or parse_time(c.get("published")) is None:
                raise _bad(tr("a comment in {path} is damaged", path=path))
        return rows if isinstance(rows, list) else []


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


def opened(data: IO[bytes], license: str = "", quick: bool = False) -> Download | mediawiki.Export:
    """With a licence it's a MediaWiki export, which doesn't say what that is."""
    return mediawiki.Export(data, license, quick) if license else Download(data)


def restore(db: Session, user: User, data: IO[bytes], name: str, license: str = "") -> Wiki:
    """A new subwiki with everything in the download. Its credits are the download's word for it,
    and each revision says so. Only for an admin's own import or one they approved: see imports.py."""
    from . import editing
    d = opened(data, license)
    policy = d.wiki.get("editPolicy")
    wiki = wikis.new_wiki(db, user, name, text_of(d.wiki.get("name")), text_of(d.wiki.get("summary")), d.license,
                          policy if policy in wikis.POLICIES else "reviewNewcomers")
    wiki.language = written_in(d.wiki.get("contentLanguage"))
    accent, menu, css = (text_of(d.wiki.get(key)) for key in ("accent", "menu", "css"))
    renamers = text_of(d.wiki.get("renamePolicy"))
    wiki.rename_policy = renamers if renamers in wikis.RENAMERS else "editors"
    wiki.anonymous_edits = d.wiki.get("anonymousEdits") is not False
    wiki.accent = accent if accent in wikis.ACCENTS else ""
    wiki.menu = menu if len(menu.encode("utf-8", "replace")) <= wikis.MAX_MENU else ""
    wiki.css = css if wikis.safe_css(css) else ""
    # Taking replies from other software is for the new moderator to turn on.
    if d.logo:
        wikis.store_logo(db, wiki, d.logo)
    wiki.restored_from = clean_line(text_of(d.wiki.get("address")), 200)
    wiki.deleted = True                     # out of sight until it's complete
    aliases: list[tuple[Page, str]] = []
    for n, (entry, revisions) in enumerate(d.each_page(), 1):
        title = revisions[-1]["name"]
        page = Page(wiki_id=wiki.id, title=title, title_key=title_key(title), protected=entry.get("protected") is True,
                    created_at=parse_time(revisions[0]["published"]), **entry["fork"])
        page.wiki = wiki
        db.add(page)
        db.flush()
        page.ap_id = urls.page(page.id)
        previous = None
        for r in revisions:
            revision = Revision(page_id=page.id, number=r["revisionNumber"], previous_ap_id=previous,
                                author_id=_author(db, r["attributedTo"]).id,
                                accepted_by=clean_line(text_of(r.get("acceptedBy")), 500) or wiki.ap_id,
                                edit_ap_id=clean_line(text_of(r.get("edit")), 500), merged=r.get("merged") is True, minor=r.get("minor") is True,
                                title=r["name"], source=r["source"], digest=r["sourceDigest"],
                                summary=clean_line(text_of(r.get("summary")), 300),
                                license=clean_line(text_of(r.get("license")), 300) or wiki.license,
                                restored_from=clean_line(r["id"], 500), confirmed=False, hidden=r.get("hidden") is True,
                                published_at=min(parse_time(r["published"]) or utcnow(), utcnow()))
            revision.page = page
            db.add(revision)
            db.flush()
            previous = revision.ap_id = urls.revision(revision.id)
        page.revision, page.revision_number, page.updated_at = revision, revision.number, revision.published_at
        db.flush()
        pages.index(db, page, revision.source)
        _restore_comments(db, page, entry["comments"])
        aliases += [(page, t) for t in entry.get("formerTitles") or [] if isinstance(t, str)]
        if n % 50 == 0 or license:
            db.commit()                     # let other people's changes through now and then, and while text is converted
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
            def about(row: dict) -> dict:
                return {"credit": clean_line(text_of(row.get("credit")), 300),
                        "uploader": clean_line(text_of(row.get("uploader")), 200),
                        "created_at": min(parse_time(row.get("published")) or utcnow(), utcnow())}
            file = File(wiki_id=wiki.id, name=filename, media_type=media_type, data=image, size=len(image), **about(entry))
            db.add(file)
            db.flush()
            for v in entry.get("versions", []):
                image, kind, _ = wikis.clean_image(d._read(v["path"]))
                if kind == media_type:
                    db.add(FileVersion(file_id=file.id, data=image, size=len(image), **about(v)))
            db.flush()
    wiki.deleted = False
    wikis.log(db, wiki, user, "imported this subwiki from MediaWiki" if license else "restored this subwiki from a download",
              wiki.restored_from)
    db.commit()
    if pages.find(db, wiki, HOME) is None:
        first = editing.propose(db, user, wiki, None, HOME, f"Welcome to **{wiki.title}**.\n", "Start the front page")
        first.page.protected = True
        db.commit()
    if license and (notes := d.notes(wiki.max_source_bytes)):
        title = next(t for t in ("Import notes", *(f"Import notes ({n})" for n in range(2, 100)))
                     if pages.find(db, wiki, t) is None)
        editing.propose(db, user, wiki, None, title, notes, "List what the import couldn't do")
        db.commit()
    return wiki


def _restore_comments(db: Session, page: Page, rows: list[dict]) -> None:
    """New comments with the old words. As for revisions, who wrote them is the download's word."""
    made: dict[str, Comment] = {}
    for c in rows:
        parent = c.get("inReplyTo")
        topic = made.get(parent) if isinstance(parent, str) else None
        if isinstance(parent, str) and topic is None:                # its topic was removed
            topic = made[parent] = Comment(ap_id=urls.new_comment(), page_id=page.id, status="removed")
            db.add(topic)
            db.flush()
        topic = (topic.topic or topic) if topic else None
        comment = Comment(ap_id=urls.new_comment(), page_id=page.id, author_id=_author(db, c["attributedTo"]).id,
                          title="" if topic else clean_line(text_of(c.get("name")), 200), source=c["source"],
                          license=clean_line(text_of(c.get("license")), 300), outside=c.get("wikiComment") is False,
                          status="shown", confirmed=False,
                          published_at=min(parse_time(c["published"]) or utcnow(), utcnow()))
        comment.page, comment.topic = page, topic
        db.add(comment)
        db.flush()
        made[c["id"]] = comment
