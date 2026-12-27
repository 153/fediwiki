"""The one path every edit takes, whoever makes it and wherever (PROTOCOL.md, section 5).

Someone here proposes an edit with propose(). If the subwiki lives here, decide() settles it at
once; if not, it's sent to the subwiki's server, whose answer arrives in ap/inbox.py. Edits that
arrive from other servers go through decide() too.
"""

from __future__ import annotations

import threading
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import alerts, pages, spam, urls, wikis
from .config import settings
from .db import SessionLocal
from .errors import ServiceError
from .accounts import anonymous as anonymous_account
from .anonymity import NOT_HERE
from .lang import tr, tr_in
from .merge import Merged, has_markers, merge3, merge_title
from .models import Alias, Edit, Page, Revision, User, Wiki, utcnow
from .wikitext import HOME, TitleError, clean_line, clean_title, digest, is_category, is_picture, is_template, normalize_text, picture_of, title_key

# Edits to subwikis here are settled strictly one at a time.
LOCK = threading.RLock()

REASONS = {
    "conflict": "Someone else changed the same lines first.",
    "not-permitted": "This account can't edit here.",
    "banned": "This account is banned from this subwiki.",
    "protected": "This page is locked: only moderators can edit it.",
    "rejected-by-moderator": "A moderator turned this edit down.",
    "license-mismatch": "The subwiki's licence isn't the one this edit was made under.",
    "title-taken": "There's already a page with this title.",
    "page-deleted": "This page has been deleted.",
    "unknown-base": "The version this edit started from isn't one of this page's.",
    "too-large": "The text is too long.",
    "rate-limited": "Too many edits in a short time. Wait a few minutes, then try again.",
    "expired": "The edit was made too long ago.",
    "invalid": "The edit couldn't be understood.",
}
MAX_HELD = 20            # edits one person can have waiting in one subwiki
SHARED = 5               # times as many for the account that another server uses for all its anonymous editors


class Refused(Exception):
    def __init__(self, reason: str, revision: Revision | None = None, note: str = ""):
        super().__init__(reason)
        self.reason, self.revision, self.note = reason, revision, note


# ---- proposing ----------------------------------------------------------------------------------


def propose(db: Session, author: User, wiki: Wiki, page: Page | None, title: str, source: str, summary: str = "",
            base: Revision | None = None, revert_to: Revision | None = None, replaces: Edit | None = None,
            minor: bool = False, anonymous: bool = False) -> Edit:
    """An edit made here. It's settled on return if the subwiki is here; otherwise it's on its way.
    `anonymous`: their name is only for the subwiki's moderators, if they're here, and this server's admins."""
    from .ap import outbound
    if author.suspended or author.deleted:
        raise ServiceError(tr("This account is suspended."), 403)
    if wiki.deleted:
        raise ServiceError(tr("This subwiki has been deleted."), 410)
    wikis.check_not_moved(wiki)
    if wiki.protocol != wikis.PROTOCOL:
        raise ServiceError(tr("This subwiki's server uses a version of the edit protocol that this one doesn't know."))
    try:
        title = clean_title(title)
    except TitleError as e:
        raise ServiceError(str(e)) from None
    source = normalize_text(source)
    if not source:
        raise ServiceError(tr("The page is empty. Write something, or ask a moderator to delete it."))
    if has_markers(source):
        raise ServiceError(tr("Some changes are still marked with <<<<<<< and >>>>>>>. "
                           "Keep the text you want from each, and take the marks out."))
    if len(source.encode()) > wiki.max_source_bytes:
        raise ServiceError(tr("The page is too long: at most {n} KB.", n=wiki.max_source_bytes // 1000), 413)
    if lacks_picture(db, wiki, page, title):
        raise ServiceError(tr(NO_PICTURE))
    if page is not None and base is None:
        raise ServiceError(tr("The version this edit started from is missing. Open the page and edit it again."))
    if base is not None and (problem := _wrong_kind(base.title, title)):
        raise ServiceError(tr(problem))
    if base is not None and title != base.title and not wikis.can_rename(db, author, wiki):
        raise ServiceError(tr("{value} The title is back to what it was. Save again to keep "
                           "the rest of your edit.", value=tr(wikis.RENAME_REFUSED[wiki.rename_policy])), 403)
    spam.check(db, author, f"{title}\n{summary}\n{source}", f"{base.title}\n{base.source}" if base else "")
    if anonymous:
        if not wiki.anonymous_edits:
            raise ServiceError(f"{tr(NOT_HERE)} {tr('Untick “Edit anonymously” to save it under your name.')}", 403)
        if not wiki.local and _too_many(db, author, wiki):     # the other server can't tell one anonymous editor from another
            raise ServiceError(tr(REASONS["rate-limited"]), 429)
        anonymous_account(db)
    if replaces is not None and replaces.anonymous != anonymous:     # it would give the name away
        replaces = None
    ap_id = urls.new_edit()
    edit = Edit(ap_id=ap_id, offer_id=ap_id.replace("/edit/", "/activities/offer/"), author_id=author.id, anonymous=anonymous,
                minor=minor and page is not None, wiki_id=wiki.id, page_id=page.id if page else None, page_ap_id=page.ap_id if page else None,
                base_ap_id=base.ap_id if base else None, base_title=base.title if base else None,
                base_source=base.source if base else None, title=title, source=source, digest=digest(source),
                summary=clean_line(summary, 300), license=wiki.license, status="sending",
                revert_to=revert_to.ap_id if revert_to else None, replaces=replaces.ap_id if replaces else None,
                published_at=utcnow())
    edit.author, edit.wiki, edit.page = author, wiki, page
    db.add(edit)
    if wiki.local:
        decide(db, edit)
    else:
        outbound.send_offer(db, edit)
        db.commit()
        outbound.wake()
    return edit


def _too_many(db: Session, author: User, wiki: Wiki) -> bool:
    """Of their anonymous edits: waiting there, or sent in a short time."""
    theirs = select(func.count()).select_from(Edit).where(Edit.wiki_id == wiki.id, Edit.author_id == author.id, Edit.anonymous)
    return (db.scalar(theirs.where(Edit.status.in_(("sending", "held")))) or 0) >= MAX_HELD \
        or (db.scalar(theirs.where(Edit.published_at > utcnow() - timedelta(minutes=10))) or 0) >= settings.edits_per_10_minutes


def fork_edit(author: User, wiki: Wiki, title: str, summary: str) -> Edit:
    """The edit that a fork counts as. forks.py gives it its text."""
    ap_id = urls.new_edit()
    edit = Edit(ap_id=ap_id, offer_id=ap_id.replace("/edit/", "/activities/offer/"), author_id=author.id,
                wiki_id=wiki.id, title=title, source="", digest="", summary=clean_line(summary, 300),
                license=wiki.license, status="sending", published_at=utcnow())
    edit.author, edit.wiki = author, wiki
    return edit


CATEGORY_TITLE = ("A page about a category keeps its title, and other pages can't become one. To rename a category, change it on "
                  "the pages that are in it.")


TEMPLATE_TITLE = ("A template's title starts with “Template:”, and other pages' titles can't. To turn a page into a template, start "
                  "a new one with its text.")


PICTURE_TITLE = "A page about a picture keeps its title, and other pages can't become one."
NO_PICTURE = "There's no picture with this name."


def _wrong_kind(old: str, new: str) -> str:
    """Why a page can't go from one title to the other. Empty if it can."""
    if (is_category(old) or is_category(new)) and title_key(old) != title_key(new):
        return CATEGORY_TITLE
    if (is_picture(old) or is_picture(new)) and title_key(old) != title_key(new):
        return PICTURE_TITLE
    return TEMPLATE_TITLE if is_template(old) != is_template(new) else ""


def lacks_picture(db: Session, wiki: Wiki, page: Page | None, title: str) -> bool:
    """Whether this would start a page about a picture that isn't there. Only known for subwikis here."""
    return page is None and wiki.local and is_picture(title) and wikis.find_file(db, wiki, picture_of(title)) is None


def open_picture_page(db: Session, user: User, wiki: Wiki, name: str) -> Page:
    """An empty page about a picture nobody has described, so that people can talk about it. It isn't an edit that counts
    towards being trusted: see wikis.accepted_edits. Doesn't commit."""
    if user.suspended or user.deleted:
        raise ServiceError(tr("This account is suspended."), 403)
    wikis.check_not_moved(wiki)
    with LOCK:
        title = f"File:{name}"
        if (page := pages.find(db, wiki, title)) is not None:
            return page
        edit = fork_edit(user, wiki, title, tr_in(wiki.language, "Started its talk page"))
        edit.digest = digest("")
        db.add(edit)
        try:
            db.flush()
            _check(db, edit)
            _apply(db, edit, wiki.ap_id)
        except Refused as e:
            db.rollback()
            raise ServiceError(tr(e.note or REASONS[e.reason]), 403) from None
        return edit.page


def starts_template(db: Session, edit: Edit) -> bool:
    """A template shows in many pages at once, so it's for moderators to start one. It's locked from then on."""
    return edit.page is None and is_template(edit.title) and not wikis.can_moderate(db, edit.author, edit.wiki)


def withdraw(db: Session, author: User, edit: Edit) -> None:
    from .ap import outbound
    if edit.author_id != author.id:
        raise ServiceError(tr("That isn't your edit."), 403)
    with LOCK:
        db.refresh(edit)
        if edit.status not in ("sending", "held"):
            raise ServiceError(tr("This edit has already been settled."))
        edit.status = "withdrawn"
        if not edit.wiki.local:
            outbound.send_withdrawal(db, edit)
        _finish(db)


def conflict_of(edit: Edit) -> Merged | None:
    """For an edit made here and refused as a conflict: both sets of changes, combined where they can be."""
    if edit.reason != "conflict" or edit.revision is None or edit.revision.source is None or edit.base_source is None:
        return None
    return merge3(edit.base_source, edit.revision.source, edit.source)


# ---- settling (subwikis here) ----------------------------------------------------------------------


def decide(db: Session, edit: Edit) -> None:
    """Accept, hold or refuse a new edit, and tell its author."""
    with LOCK:
        db.flush()
        try:
            _check(db, edit)
            base = _base(db, edit) if edit.page is not None else None
            found = wikis.spam_found(db, edit.wiki, edit.author, f"{edit.title}\n{edit.summary}\n{edit.source}",
                                     f"{base.title}\n{base.source}" if base else "")
            if why := wikis.why_review(db, edit.wiki, edit.author) or (found and "The subwiki's spam filter stopped this edit.") \
                    or (starts_template(db, edit) and "Templates show in many pages, so a moderator looks at each new one."):
                edit.flag = found
                _hold(db, edit, why)
            else:
                _apply(db, edit, edit.wiki.ap_id)
        except Refused as e:
            _refuse(db, edit, e)
        _finish(db)


def approve(db: Session, moderator: User, edit: Edit) -> None:
    """Accept a held edit, onto the page as it is now. Trusted editors can too, except on a locked page."""
    wikis.require_reviewer(db, moderator, edit.wiki)
    with LOCK:
        _reload_held(db, edit)
        try:
            _check(db, edit, again=True)
            if starts_template(db, edit) or (edit.page is not None and edit.page.protected):
                wikis.require_moderator(db, moderator, edit.wiki)
            if _renames(db, edit) and not any(wikis.can_rename(db, u, edit.wiki) for u in (edit.author, moderator)):
                raise ServiceError(tr("This edit renames the page. {value}",
                                      value=tr(wikis.RENAME_REFUSED[edit.wiki.rename_policy])), 403)
            _apply(db, edit, moderator.ap_id)
            wikis.log(db, edit.wiki, moderator, "approved an edit", f"{edit.title}, by {edit.credited.handle}")
        except Refused as e:
            _refuse(db, edit, e)
        _finish(db)


def reject(db: Session, moderator: User, edit: Edit, note: str = "") -> None:
    wikis.require_reviewer(db, moderator, edit.wiki)
    with LOCK:
        _reload_held(db, edit)
        _refuse(db, edit, Refused("rejected-by-moderator"), clean_line(note, 500))
        wikis.log(db, edit.wiki, moderator, "turned down an edit", f"{edit.title}, by {edit.credited.handle}")
        _finish(db)


def refuse_unread(db: Session, edit: Edit, reason: str) -> None:
    """Refuse an edit from another server before looking at what it changes."""
    with LOCK:
        db.flush()
        _refuse(db, edit, Refused(reason))
        _finish(db)


def _reload_held(db: Session, edit: Edit) -> None:
    db.refresh(edit)
    if edit.status != "held":
        raise ServiceError(tr("This edit has already been settled."))


def _finish(db: Session) -> None:
    from .ap import outbound
    db.commit()
    outbound.wake()


def _check(db: Session, edit: Edit, again: bool = False) -> None:
    """Whether this person may make this edit at all. `again`: it was held, and is being approved."""
    wiki, author = edit.wiki, edit.author
    moderator = wikis.can_moderate(db, author, wiki)
    if wiki.deleted or author.deleted:
        raise Refused("not-permitted")
    if author.suspended or wikis.is_banned(db, wiki, author):
        raise Refused("banned")
    if (edit.anonymous or author.anonymous) and not wiki.anonymous_edits and not again:
        raise Refused("not-permitted", note=NOT_HERE)
    if len(edit.source.encode()) > wiki.max_source_bytes:
        raise Refused("too-large")
    if edit.license != wiki.license:
        raise Refused("license-mismatch")
    if not edit.page_ap_id and lacks_picture(db, wiki, None, edit.title):
        raise Refused("not-permitted", note=NO_PICTURE)
    if edit.page_ap_id:
        # Read again: another request may have changed the page since this session first saw it.
        page = db.scalar(select(Page).where(Page.ap_id == edit.page_ap_id, Page.wiki_id == wiki.id)
                         .execution_options(populate_existing=True))
        if page is None or page.deleted:
            raise Refused("page-deleted")
        edit.page = page
        if page.protected and not (moderator or again) and not (page.locked_until and page.locked_until <= utcnow()):
            raise Refused("protected")
        if _base(db, edit) is None:
            raise Refused("unknown-base")
        if not again and _renames(db, edit) and not wikis.can_rename(db, author, wiki):
            raise Refused("not-permitted", note=wikis.RENAME_REFUSED[wiki.rename_policy])
    if not again and not author.local:               # people here have been told before it got this far
        base = _base(db, edit) if edit.page_ap_id else None
        if spam.refused(db, author, f"{edit.title}\n{edit.summary}\n{edit.source}", f"{base.title}\n{base.source}" if base else ""):
            raise Refused("not-permitted", note=spam.REFUSED)
    if not again and not moderator:
        recent = db.scalar(select(func.count()).select_from(Edit).where(
            Edit.wiki_id == wiki.id, Edit.author_id == author.id, Edit.id != edit.id,
            Edit.updated_at > utcnow() - timedelta(minutes=10))) or 0
        if recent >= settings.edits_per_10_minutes * (SHARED if author.anonymous else 1):
            raise Refused("rate-limited")


def _base(db: Session, edit: Edit) -> Revision | None:
    return db.scalar(select(Revision).where(Revision.ap_id == edit.base_ap_id, Revision.page_id == edit.page.id))


def _renames(db: Session, edit: Edit) -> bool:
    return edit.page is not None and edit.title != _base(db, edit).title


def _hold(db: Session, edit: Edit, why: str) -> None:
    waiting = db.scalar(select(func.count()).select_from(Edit).where(
        Edit.wiki_id == edit.wiki_id, Edit.author_id == edit.author_id, Edit.status == "held")) or 0
    if waiting >= MAX_HELD * (SHARED if edit.author.anonymous else 1):
        raise Refused("rate-limited")
    edit.status, edit.note = "held", why
    _answer(db, edit)


def title_taken(db: Session, wiki: Wiki, title: str, page: Page | None = None) -> bool:
    other = pages.find(db, wiki, title)
    return other is not None and (page is None or other.id != page.id)


def _apply(db: Session, edit: Edit, accepted_by: str) -> None:
    from .ap import outbound
    wiki, page = edit.wiki, edit.page
    title, source, merged, is_new = edit.title, edit.source, False, page is None
    if page is None:
        if title_taken(db, wiki, title):
            raise Refused("title-taken")
        page = Page(wiki_id=wiki.id, title=title, title_key=title_key(title), protected=is_template(title))
        page.wiki = wiki
        db.add(page)
        db.flush()
        page.ap_id = urls.page(page.id)
        if old := db.get(Alias, (wiki.id, page.title_key)):     # it led to a page that's been deleted
            db.delete(old)
        previous = None
    else:
        current, base = db.get(Revision, page.revision_id), _base(db, edit)
        previous = current
        if base.id != current.id:
            result = merge3(base.source, current.source, source)
            merged_title = merge_title(base.title, current.title, title)
            if not result.clean or merged_title is None:
                raise Refused("conflict", current)
            merged = True
            source, title = result.text, merged_title
        if title == current.title and source == current.source:      # nothing left to change
            _accept(db, edit, page, current)
            return
        if title_key(title) != page.title_key:
            if page.title_key == title_key(HOME) or _wrong_kind(page.title, title):
                raise Refused("not-permitted")                       # these keep their titles
            if title_taken(db, wiki, title, page):
                raise Refused("title-taken")
        pages.set_title(db, page, title)
    revision = _add_revision(db, edit, page, previous, title, source, accepted_by, merged)
    if not is_new:
        alerts.page_changed(db, page, revision, revision.number - 1)
    _accept(db, edit, page, revision)
    outbound.announce_page(db, page, created=is_new)


def _add_revision(db: Session, edit: Edit, page: Page, previous: Revision | None, title: str, source: str,
                  accepted_by: str, merged: bool = False) -> Revision:
    """Make the edit's text the page's."""
    revision = Revision(page_id=page.id, number=(previous.number if previous else 0) + 1,
                        previous_ap_id=previous.ap_id if previous else None, author_id=edit.credited.id,
                        accepted_by=accepted_by, edit_ap_id=edit.ap_id, merged=merged, title=title, source=source,
                        digest=digest(source), summary=edit.summary, license=edit.license, confirmed=True, minor=edit.minor,
                        published_at=utcnow())
    revision.author, revision.page = edit.credited, page
    db.add(revision)
    db.flush()
    revision.ap_id = urls.revision(revision.id)
    page.revision, page.revision_number, page.updated_at = revision, revision.number, revision.published_at
    db.flush()
    pages.index(db, page, source)
    return revision


def _accept(db: Session, edit: Edit, page: Page, revision: Revision) -> None:
    edit.status, edit.reason, edit.note = "accepted", None, ""
    edit.page, edit.revision = page, revision
    _answer(db, edit)


def _refuse(db: Session, edit: Edit, e: Refused, note: str = "") -> None:
    edit.status, edit.reason, edit.note, edit.revision = "refused", e.reason, note or e.note, e.revision
    _answer(db, edit)


def _answer(db: Session, edit: Edit) -> None:
    from .ap import outbound
    db.flush()
    if not edit.author.local:
        outbound.send_answer(db, edit)


# ---- moderating pages ---------------------------------------------------------------------------------


def set_protected(db: Session, moderator: User, page: Page, protected: bool, days: str = "") -> None:
    """`days`: how long the lock lasts."""
    from .ap import outbound
    wikis.require_moderator(db, moderator, page.wiki)
    with LOCK:
        until = wikis.end_of(days) if protected else None
        db.refresh(page)
        page.protected, page.locked_until = protected, until
        wikis.log(db, page.wiki, moderator, "unlocked a page" if not protected else
                  f"locked a page {wikis.DURATIONS[days]}" if until else "locked a page", page.title)
        db.flush()
        outbound.announce_page(db, page)
        _finish(db)


def unlock_expired() -> None:
    """Open the pages whose lock has run out."""
    from .ap import outbound
    due = select(Page).where(Page.protected, Page.locked_until <= utcnow())
    with SessionLocal() as db:
        if db.scalar(due.limit(1)) is None:
            return
        db.rollback()
        with LOCK:
            for page in db.scalars(due):
                page.protected, page.locked_until = False, None
                db.flush()
                if not page.deleted and not page.wiki.deleted:
                    outbound.announce_page(db, page)
            _finish(db)


def set_hidden(db: Session, moderator: User, revision: Revision, hidden: bool, note: str = "") -> None:
    """Hide what one version of a page said, here and in copies. Who made it, and when, can still be seen."""
    from .ap import outbound
    page = revision.page
    wikis.require_moderator(db, moderator, page.wiki)
    note = clean_line(note, 300)
    with LOCK:
        db.refresh(page)
        db.refresh(revision)
        if revision.hidden == hidden:
            return
        if hidden and revision.id == page.revision_id:
            raise ServiceError(tr("This is what the page says now. Put another version back first, then hide this one."))
        revision.hidden = hidden
        wikis.log(db, page.wiki, moderator, "hid a version" if hidden else "stopped hiding a version",
                  f"{page.title}, version {revision.number}" + (f": {note}" if note else ""))
        db.flush()
        outbound.announce_revision(db, revision)
        _finish(db)


def rename(db: Session, moderator: User, page: Page, title: str, note: str = "") -> None:
    """An ordinary edit that only changes the title, so it's in the history and reaches other servers as one."""
    wikis.require_moderator(db, moderator, page.wiki)
    note = clean_line(note, 300)
    with LOCK:
        db.refresh(page)
        old = page.title
        try:
            title = clean_title(title)
        except TitleError as e:
            raise ServiceError(str(e)) from None
        if title == old:
            raise ServiceError(tr("That's the title it already has."))
        if page.title_key == title_key(HOME):
            raise ServiceError(tr("The front page can't be renamed."))
        if problem := _wrong_kind(old, title):
            raise ServiceError(tr(problem))
        if title_taken(db, page.wiki, title, page):
            raise ServiceError(tr(REASONS["title-taken"]))
        current = db.get(Revision, page.revision_id)
        edit = propose(db, moderator, page.wiki, page, title, current.source, note or tr_in(page.wiki.language, "Renamed from “{old}”", old=old), current)
        if edit.status != "accepted":
            raise ServiceError(tr(REASONS.get(edit.reason or "", "The page couldn't be renamed.")))
        wikis.log(db, page.wiki, moderator, "renamed a page", f"{old} to {title}" + (f": {note}" if note else ""))
        _finish(db)


def remove_old_title(db: Session, moderator: User, page: Page, title: str) -> None:
    """A title the page used to have stops leading to it, here and in copies, and is free for another page."""
    from .ap import outbound
    wikis.require_moderator(db, moderator, page.wiki)
    with LOCK:
        alias = db.get(Alias, (page.wiki_id, title_key(title)), populate_existing=True)
        if alias is None or alias.page_id != page.id:
            raise ServiceError(tr("That address doesn't lead to this page any more."))
        db.delete(alias)
        wikis.log(db, page.wiki, moderator, "removed an old address", f"{alias.title}, which led to {page.title}")
        db.flush()
        if not page.deleted:
            outbound.announce_page(db, page)
        _finish(db)


def set_deleted(db: Session, moderator: User, page: Page, deleted: bool, note: str = "") -> None:
    """A deleted page keeps its history, and moderators can bring it back."""
    from .ap import outbound
    wikis.require_moderator(db, moderator, page.wiki)
    note = clean_line(note, 300)
    with LOCK:
        db.refresh(page)
        if page.deleted == deleted:
            return
        if deleted and page.title_key == title_key(HOME):
            raise ServiceError(tr("The front page can't be deleted. Edit it instead."))
        if not deleted and title_taken(db, page.wiki, page.title, page):
            raise ServiceError(tr("There's another page with this title now. Rename that one first."))
        page.deleted = deleted
        db.flush()
        pages.index(db, page, page.revision.source)
        wikis.log(db, page.wiki, moderator, "deleted a page" if deleted else "restored a page",
                  page.title + (f": {note}" if note else ""))
        if deleted:
            outbound.announce_page_deletion(db, page)
        else:
            outbound.announce_page(db, page)
        _finish(db)
