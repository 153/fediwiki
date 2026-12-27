"""Forks: a page's own copy of a page from another subwiki, for when people disagree (PROTOCOL.md, section 15).

A fork is an ordinary page that says where it came from. Its history starts with a copy of the original's, followed
by a version that's the forker's. Each page here also has a list of its forks, which its moderators control.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import blocks, editing, pages, spam, urls, wikis
from .ap import remote
from .ap.remote import FetchError
from .config import settings
from .errors import ServiceError
from .lang import many, tr, tr_in
from .merge import Merged, merge3
from .models import Alias, Edit, File, Page, Revision, User, Version, Wiki, utcnow
from .wikitext import HOME, TitleError, clean_line, clean_title, digest, is_picture, is_template, template_of, title_key

MAX_PICTURES = 30

BY_SA, BY, CC0 = list(wikis.LICENSES)
# Text under the first may be used in a subwiki under any of the others.
FITS = {CC0: {CC0, BY, BY_SA}, BY: {BY, BY_SA}, BY_SA: {BY_SA}}


def fits(license: str, into: str) -> bool:
    return license == into or into in FITS.get(license, ())


# ---- text ------------------------------------------------------------------------------------------

_SHORT_LINK_RE = re.compile(r"(\[\[\s*!\s*[a-z0-9_.\-]{1,64})(?=\s*(?:[/|#]|\]\]))", re.I)


def expand_links(text: str, domain: str) -> str:
    """[[!baking/Bread]] means a subwiki on the page's own server, so elsewhere it needs the whole address."""
    return blocks.change_text(text, lambda line: _SHORT_LINK_RE.sub(rf"\g<1>@{domain}", line))


def shorten_links(text: str, domain: str) -> str:
    """The reverse, for text going back to where it came from."""
    full = re.compile(rf"(\[\[\s*!\s*[a-z0-9_.\-]{{1,64}})@{re.escape(domain)}(?=\s*(?:[/|#]|\]\]))", re.I)
    return blocks.change_text(text, lambda line: full.sub(r"\1", line))


# ---- making one ---------------------------------------------------------------------------------------


def why_not(db: Session, user: User, wiki: Wiki) -> str:
    """Why this person can't fork a page into this subwiki. Empty if they can."""
    if not wiki.local or wiki.deleted:
        return "A page can only be forked into a subwiki on your own server."
    if user.suspended or wikis.is_banned(db, wiki, user):
        return "You're banned from this subwiki."
    if wikis.needs_review(db, wiki, user):
        return "You can fork pages into this subwiki once your first edits there have been approved."
    return ""


def destinations(db: Session, user: User, page: Page) -> list[Wiki]:
    """Where this person can fork the page to: the subwikis they run or follow first."""
    mine = {w.id for w in wikis.moderated_by(db, user)} if not user.is_admin else set()
    mine |= {f.wiki_id for f in wikis.following(db, user)}
    found = [w for w in wikis.local_wikis(db)
             if w.id != page.wiki_id and fits(page.revision.license, w.license) and not why_not(db, user, w)]
    return sorted(found, key=lambda w: w.id not in mine)


@dataclass
class _Picture:
    name: str
    data: bytes
    media_type: str
    credit: str
    uploader: str


def _pictures(db: Session, page: Page, text: str) -> tuple[list[tuple[str, _Picture]], list[str]]:
    """The pictures a page shows, by the names it uses, and the names of those that can't be had."""
    wanted: list[str] = []
    blocks.change_pictures(text, lambda name: (wanted.append(name), name)[1])
    wanted = list(dict.fromkeys(wanted))
    found, lost, credits = [], wanted[MAX_PICTURES:], None
    for name in wanted[:MAX_PICTURES]:
        if page.wiki.local:
            file = wikis.find_file(db, page.wiki, name.replace(" ", "_"))
            if file is not None:
                found.append((name, _Picture(file.name, file.data, file.media_type, file.credit, file.uploader)))
                continue
        elif page.wiki.files_url and remote.reachable(page.wiki.domain):
            try:
                if credits is None:
                    credits = remote.picture_credits(db, page.wiki)
                data = remote.fetch_picture(db, page.wiki, name.replace(" ", "_"))
                data, media_type, ext = wikis.clean_image(data)
                credit, uploader = credits.get(name.replace(" ", "_").lower(), ("", ""))
                found.append((name, _Picture(wikis.file_name(name.replace(" ", "_"), ext), data, media_type,
                                             credit or f"Copied from {page.wiki.address}, which may say who made it",
                                             uploader)))
                continue
            except (FetchError, ServiceError):
                pass
        lost.append(name)
    return found, lost


def _store_pictures(db: Session, user: User, wiki: Wiki, found: list[tuple[str, _Picture]], text: str) -> str:
    """Put them in the subwiki. One whose name is taken there gets another, and the text is changed to match."""
    names: dict[str, str] = {}
    for used, picture in found:
        name, n = picture.name, 1
        while (there := wikis.find_file(db, wiki, name)) is not None and there.data != picture.data:
            n += 1
            stem, _, ext = picture.name.rpartition(".")
            name = f"{stem}_{n}.{ext}"
        if there is None:
            db.add(File(wiki_id=wiki.id, name=name, media_type=picture.media_type, data=picture.data,
                        size=len(picture.data), credit=picture.credit[:300],
                        uploader=picture.uploader or f"{user.username}@{user.domain}"))
            db.flush()
        if name.lower() != used.replace(" ", "_").lower():
            names[used] = name
    if not names:
        return text
    return blocks.change_pictures(text, lambda name: names.get(name, name))


def fork(db: Session, user: User, page: Page, wiki: Wiki, title: str) -> tuple[Page, list[str]]:
    """Copy a page, with its history and pictures, into a subwiki here. Also gives what couldn't be copied, in words."""
    from .ap import outbound
    if wiki.id == page.wiki_id:
        raise ServiceError(tr("The page is already in this subwiki. Pick another one to fork it into."))
    if problem := why_not(db, user, wiki):
        raise ServiceError(tr(problem), 403)
    if page.deleted or page.revision is None or page.revision.source is None:
        raise ServiceError(tr("There's no page to fork."), 410)
    if not fits(page.revision.license, wiki.license):
        raise ServiceError(tr("The page is under {license_name}, so it can't become part of a "
                           "subwiki under {license_name2}.",
                              license_name=wikis.license_name(page.revision.license), license_name2=wikis.license_name(wiki.license)))
    try:
        title = clean_title(title)
    except TitleError as e:
        raise ServiceError(str(e)) from None
    if is_picture(title) or is_picture(page.title):
        raise ServiceError(tr("A page about a picture can't be forked. Fork a page that shows it: the picture comes along."))
    if is_template(title) != is_template(page.title):
        raise ServiceError(tr(editing.TEMPLATE_TITLE))
    if is_template(title) and not wikis.can_moderate(db, user, wiki):
        raise ServiceError(tr("Only the subwiki's moderators can fork a template into it."), 403)
    missing = []
    if not page.wiki.local:
        try:
            if not remote.reachable(page.wiki.domain):
                raise FetchError("it was down a moment ago")
            remote.fetch_history(db, page)
        except FetchError:
            db.rollback()
    original = db.get(Revision, page.revision_id)
    history = [r for r in reversed(pages.history(db, page)) if r.number <= original.number]
    if len(history) < original.number:
        missing.append(tr("some older versions"))
    if not is_template(title) and (absent := [template_of(t.title) for t in pages.template_pages(db, page)
                                             if pages.find(db, wiki, t.title) is None]):
        missing.append(many("{n} template ({names}), which a moderator can fork too", "{n} templates ({names}), which a moderator can fork too",
                            len(absent), names=", ".join(absent[:5])))
    pictures, lost = _pictures(db, page, original.source)
    if lost:
        missing.append(many("{n} picture ({names})", "{n} pictures ({names})", len(lost), names=", ".join(lost[:5])))
    text = expand_links(original.source, page.wiki.domain)
    spam.check(db, user, f"{title}\n{text}")
    if found := wikis.spam_found(db, wiki, user, f"{title}\n{text}"):
        raise ServiceError(tr("This subwiki's spam filter doesn't let you fork the page there. {found}", found=found), 403)

    with editing.LOCK:
        try:
            edit = editing.fork_edit(user, wiki, title, tr_in(
                wiki.language, "Forked from {page}, version {number}", page=f"!{page.wiki.name}@{page.wiki.domain}/{page.title}",
                number=original.number))
            db.add(edit)
            db.flush()
            editing._check(db, edit)
            if editing.title_taken(db, wiki, title):
                raise editing.Refused("title-taken")
        except editing.Refused as e:
            db.rollback()
            raise ServiceError(tr(editing.REASONS[e.reason]) + (" " + tr("Pick another one.") if e.reason == "title-taken" else "")) from None
        copy = Page(wiki_id=wiki.id, title=title, title_key=title_key(title), fork_of=page.ap_id, protected=is_template(title),
                    fork_revision=original.ap_id, fork_number=original.number, fork_title=page.title,
                    fork_wiki=f"{page.wiki.name}@{page.wiki.domain}")
        copy.wiki = wiki
        db.add(copy)
        db.flush()
        copy.ap_id = urls.page(copy.id)
        if old := db.get(Alias, (wiki.id, copy.title_key)):     # it led to a page that's been deleted
            db.delete(old)
        previous = None
        for n, r in enumerate(history, 1):
            revision = Revision(page_id=copy.id, number=n, previous_ap_id=previous.ap_id if previous else None,
                                author_id=r.author_id, accepted_by=r.accepted_by, edit_ap_id=r.edit_ap_id, merged=r.merged,
                                title=r.title, source=None if r.hidden else r.source, digest=r.digest,
                                summary="" if r.hidden else r.summary, license=r.license, minor=r.minor, restored_from=r.ap_id,
                                confirmed=False, hidden=r.hidden, published_at=r.published_at)
            revision.page = copy
            db.add(revision)
            db.flush()
            revision.ap_id = urls.revision(revision.id)
            previous = revision
        edit.source = _store_pictures(db, user, wiki, pictures, text)
        edit.digest = digest(edit.source)
        revision = editing._add_revision(db, edit, copy, previous, title, edit.source, wiki.ap_id)
        editing._accept(db, edit, copy, revision)
        if page.wiki.local:
            note(db, page, copy.ap_id, f"{wiki.name}@{wiki.domain}", title, user)
        else:
            outbound.send_fork(db, user, copy, page.wiki)
        outbound.announce_page(db, copy, created=True)
        editing._finish(db)
    return copy, missing


# ---- the list of other versions ----------------------------------------------------------------------------


def note(db: Session, page: Page, ap_id: str, wiki: str, title: str, author: User) -> None:
    """Someone forked a page here. Listed at once if their edits here would go live at once. Doesn't commit."""
    if page.deleted or author.suspended or author.deleted or wikis.is_banned(db, page.wiki, author):
        return
    known = db.scalar(select(Version).where(Version.page_id == page.id, Version.ap_id == ap_id))
    if known is not None:
        return
    flagged = wikis.spam_found(db, page.wiki, author, title)
    status = "held" if flagged or wikis.needs_review(db, page.wiki, author) else "shown"
    if status == "held" and (db.scalar(select(func.count()).select_from(Version).where(
            Version.author_id == author.id, Version.status == "held")) or 0) >= editing.MAX_HELD:
        return
    db.add(Version(page_id=page.id, ap_id=ap_id, wiki=wiki, title=title, author_id=author.id, status=status))
    db.flush()


def set_status(db: Session, moderator: User, version: Version, shown: bool) -> None:
    wikis.require_moderator(db, moderator, version.page.wiki)
    version.status = "shown" if shown else "hidden"
    wikis.log(db, version.page.wiki, moderator, "listed a fork" if shown else "took a fork off the list",
              f"of {version.page.title}: !{version.wiki}/{version.title}")
    db.commit()


def held(db: Session, wiki_list: list[Wiki]) -> list[Version]:
    return list(db.scalars(select(Version).join(Page, Version.page_id == Page.id).where(
        Page.wiki_id.in_([w.id for w in wiki_list]), Page.deleted.is_(False), Version.status == "held").order_by(Version.id)))


def shown(db: Session, page: Page) -> list[Version]:
    return list(db.scalars(select(Version).where(Version.page_id == page.id, Version.status == "shown")
                           .order_by(Version.id)))


@dataclass
class Other:
    """A line in the list. `row` is there if this server's moderators decide about it."""
    ap_id: str
    wiki: str
    title: str
    row: Version | None = None

    @property
    def path(self) -> str:
        name, _, domain = self.wiki.partition("@")
        return urls.page_path(name if domain == settings.domain else self.wiki, self.title)


def others(db: Session, page: Page, moderator: bool = False) -> list[Other]:
    """The forks of a page: from its own list here, or from its server's and what this server has seen."""
    found: dict[str, Other] = {}
    if page.wiki.local:
        for v in db.scalars(select(Version).where(Version.page_id == page.id).order_by(Version.id)):
            if v.status == "shown" or moderator:
                found[v.ap_id] = Other(v.ap_id, v.wiki, v.title, v)
    else:
        try:
            if remote.reachable(page.wiki.domain):
                for ap_id, wiki, title in remote.fetch_forks(db, page):
                    found[ap_id] = Other(ap_id, wiki, title)
        except FetchError:
            db.rollback()
        for p in db.scalars(select(Page).where(Page.fork_of == page.ap_id, Page.deleted.is_(False))):
            found[p.ap_id] = Other(p.ap_id, f"{p.wiki.name}@{p.wiki.domain}", p.title)
    for p in db.scalars(select(Page).where(Page.ap_id.in_(found))):
        if p.deleted or p.wiki.deleted:
            found.pop(p.ap_id)
        else:
            found[p.ap_id].title = p.title                  # it may have been renamed since
    return [o for o in found.values() if not remote.is_blocked(db, o.wiki.partition("@")[2])]


# ---- comparing, and taking changes over ---------------------------------------------------------------------


def related(one: Page, other: Page) -> bool:
    return one.fork_of == other.ap_id or other.fork_of == one.ap_id


def _common(db: Session, page: Page, other: Page) -> str | None:
    """The text they both started from."""
    child, parent = (page, other) if page.fork_of == other.ap_id else (other, page)
    rows = db.scalars(select(Revision).where(
        (Revision.ap_id == child.fork_revision) | ((Revision.restored_from == child.fork_revision)
                                                   & (Revision.page_id == child.id)), Revision.hidden.is_(False)))
    rows = list(rows)
    for r in rows:
        if r.source is not None:
            return r.source
    for p in (child, parent):
        if not p.wiki.local:
            try:
                remote.fetch_history(db, p)
                r = db.scalar(select(Revision).where(Revision.page_id == p.id, Revision.hidden.is_(False),
                                                     (Revision.ap_id == child.fork_revision)
                                                     | (Revision.restored_from == child.fork_revision)))
                if r is not None:
                    remote.fetch_source(db, r)
                    return r.source
            except FetchError:
                db.rollback()
    return None


def bring(db: Session, page: Page, other: Page) -> Merged:
    """This page's text, with what `other` changed since one was forked from the other."""
    if not related(page, other):
        raise ServiceError(tr("Changes can only be brought over between a page and its fork."))
    if not fits(other.revision.license, page.wiki.license):
        raise ServiceError(tr("That page is under {license_name}, so its changes can't be used "
                           "in a subwiki under {license_name2}.",
                              license_name=wikis.license_name(other.revision.license), license_name2=wikis.license_name(page.wiki.license)))
    common = _common(db, page, other)
    if common is None:
        raise ServiceError(tr("The version they both started from can't be fetched right now, so their changes can't be combined. "
                           "You can still compare them."), 502)
    if page.fork_of == other.ap_id:
        domain = other.wiki.domain
        return merge3(expand_links(common, domain), page.revision.source, expand_links(other.revision.source, domain))
    return merge3(common, page.revision.source, shorten_links(other.revision.source, page.wiki.domain))


def origins(db: Session, wiki: Wiki, limit: int = 5) -> list[str]:
    """Subwikis that pages here were forked from: they may have a page that's missing here. As name@domain."""
    return list(db.scalars(select(Page.fork_wiki).where(Page.wiki_id == wiki.id, Page.deleted.is_(False),
                                                        Page.fork_wiki.is_not(None))
                           .group_by(Page.fork_wiki).order_by(func.count().desc()).limit(limit)))


def origin_of(data: dict) -> dict:
    """Where a page from another server says it came from, as the columns of a Page. Empty if it isn't a fork."""
    from .ap import id_of, text_of
    from .wikitext import parse_wiki_address
    source, number = data.get("forkedFrom"), None
    revision = id_of(data.get("forkedRevision"))
    if not isinstance(source, dict) or not revision:
        return {}
    ap_id, address, number = id_of(source), text_of(source.get("wikiAddress")), source.get("revisionNumber")
    parsed = parse_wiki_address(address) if address.startswith("!") and "@" in address else None
    if not ap_id or parsed is None or not ap_id.startswith(("https://", "http://")) or len(ap_id) > 1000 \
            or len(revision) > 1000 or urls.host_of(ap_id) != parsed[1] or urls.host_of(revision) != parsed[1]:
        return {}
    try:
        title = clean_title(text_of(source.get("name")))
    except TitleError:
        title = clean_line(text_of(source.get("name")), 200) or HOME
    return {"fork_of": ap_id, "fork_revision": revision, "fork_number": number if isinstance(number, int) else None,
            "fork_title": title, "fork_wiki": f"{parsed[0]}@{parsed[1]}"}
