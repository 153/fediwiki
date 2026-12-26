"""Undoing what a spammer or vandal did, all at once.

Pages they changed last go back to the version before them, pages only they wrote are deleted, and their comments
and waiting edits go. A page that someone else has worked on since is left for a person to look at. Everything but the
words of comments can be brought back.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import comments, editing, forks, wikis
from .anonymity import written_by
from .errors import ServiceError
from .lang import tr, tr_in
from .models import Comment, Edit, File, Page, Revision, User, Version, Wiki, utcnow
from .wikitext import HOME, clean_line, title_key

MAX_AT_ONCE = 100
SINCE = {"1": "In the last day", "7": "In the last week", "30": "In the last month", "": "Ever"}


@dataclass
class Plan:
    """What there is to clean up."""
    back: list[tuple[Page, Revision]] = field(default_factory=list)      # and the version they go back to
    delete: list[Page] = field(default_factory=list)
    look: list[Page] = field(default_factory=list)
    comments: list[Comment] = field(default_factory=list)
    edits: list[Edit] = field(default_factory=list)
    forks: list[Version] = field(default_factory=list)
    pictures: list[tuple[Wiki, int]] = field(default_factory=list)       # these aren't touched
    started: list[Wiki] = field(default_factory=list)
    more: bool = False

    @property
    def total(self) -> int:
        return len(self.back) + len(self.delete) + len(self.comments) + len(self.edits) + len(self.forks)


def _exempt(who: User) -> bool:
    """The account for anonymous edits from another server can be cleaned up after. The one here has people behind it."""
    return who.is_bot and (who.local or not who.anonymous) or who.local and who.is_admin


def check(db: Session, user: User, who: User, wiki: Wiki | None) -> None:
    """`wiki`: None for the whole server."""
    if who.id == user.id:
        raise ServiceError(tr("You can't do that to your own account."))
    if wiki is None:
        if not user.is_admin:
            raise ServiceError(tr("Only admins can do that."), 403)
    else:
        wikis.require_moderator(db, user, wiki)
        if wikis.role_of(db, wiki, who) == "moderator" and not user.is_admin:
            raise ServiceError(tr("{name} is a moderator here. Only an admin can do this.", name=who.label), 403)
    if _exempt(who):
        raise ServiceError(tr("This can't be done to an admin."), 403)


def places(db: Session, user: User | None, who: User) -> list[Wiki]:
    """The subwikis this person moderates where `who` has been."""
    if user is None or user.id == who.id or _exempt(who):
        return []
    been = set(db.scalars(select(Page.wiki_id).join(Revision, Revision.page_id == Page.id).where(
        (Revision.author_id == who.id) | (written_by(who) & Revision.restored_from.is_(None))).distinct()))
    been |= set(db.scalars(select(Page.wiki_id).join(Comment, Comment.page_id == Page.id).where(Comment.author_id == who.id).distinct()))
    been |= set(db.scalars(select(Edit.wiki_id).where(Edit.author_id == who.id, Edit.status == "held").distinct()))
    return [w for w in wikis.local_wikis(db) if w.id in been and wikis.can_moderate(db, user, w)
            and (user.is_admin or wikis.role_of(db, w, who) != "moderator")]


def plan(db: Session, who: User, wiki: Wiki | None, days: str) -> Plan:
    """In one subwiki, or in all those here that someone else started."""
    if days not in SINCE:
        raise ServiceError(tr("Pick how far back to go."))
    since = utcnow() - timedelta(days=int(days)) if days else datetime.min
    found = Plan()
    if wiki is None:
        found.started = [w for w in wikis.local_wikis(db) if w.creator_id == who.id]
        places = [w.id for w in wikis.local_wikis(db) if w.creator_id != who.id]
    else:
        places = [wiki.id]
    theirs = select(Page).where(Page.wiki_id.in_(places), Page.deleted.is_(False), Page.id.in_(
        select(Revision.page_id).where(written_by(who), Revision.restored_from.is_(None),
                                       Revision.published_at > since))).order_by(Page.id)
    for page in db.scalars(theirs):
        if len(found.back) + len(found.delete) >= MAX_AT_ONCE:
            found.more = True
            break
        _look_at(db, found, page, who, since)

    def limited(query, table) -> list:
        rows = list(db.scalars(query.order_by(table.id).limit(MAX_AT_ONCE + 1)))
        found.more = found.more or len(rows) > MAX_AT_ONCE
        return rows[:MAX_AT_ONCE]
    here = Page.wiki_id.in_(places)
    found.comments = limited(select(Comment).join(Page, Comment.page_id == Page.id).where(
        here, Comment.author_id == who.id, Comment.status.in_(("shown", "held")), Comment.published_at > since), Comment)
    found.edits = limited(select(Edit).where(Edit.wiki_id.in_(places), Edit.author_id == who.id, Edit.status == "held"), Edit)
    found.forks = limited(select(Version).join(Page, Version.page_id == Page.id).where(
        here, Version.author_id == who.id, Version.status != "hidden", Version.created_at > since), Version)
    counted = dict(db.execute(select(File.wiki_id, func.count()).where(
        File.wiki_id.in_(places), ((File.uploader == f"{who.username}@{who.domain}") & File.added_by.is_(None)) | (File.added_by == who.id),
        File.created_at > since).group_by(File.wiki_id)).all())
    found.pictures = [(w, counted[w.id]) for w in wikis.local_wikis(db) if w.id in counted]
    return found


def _look_at(db: Session, found: Plan, page: Page, who: User, since: datetime) -> None:
    """Newest first: how many versions on top are theirs, and what's under them."""
    rows = db.execute(select(Revision.id, written_by(who).label("by_them"), Revision.published_at, Revision.restored_from, Revision.digest)
                      .where(Revision.page_id == page.id).order_by(Revision.number.desc())).all()
    theirs = [r.by_them and r.restored_from is None and r.published_at > since for r in rows]
    first = len(rows) - 1 - theirs[::-1].index(True)                      # the oldest one that's theirs
    if not theirs[0]:
        if rows[0].digest not in {r.digest for r in rows[first + 1:]}:     # or someone has put it back already
            found.look.append(page)
        return
    under = theirs.index(False) if False in theirs else None
    if under is None:
        (found.look if page.title_key == title_key(HOME) else found.delete).append(page)
        return
    target = db.get(Revision, rows[under].id)
    if target.hidden or not target.source:
        found.look.append(page)
    else:
        found.back.append((page, target))


@dataclass
class Done:
    back: int = 0
    deleted: int = 0
    comments: int = 0
    edits: int = 0
    left: int = 0


def carry_out(db: Session, user: User, who: User, wiki: Wiki | None, days: str, stop: bool = False, wikis_too: bool = False,
              note: str = "") -> Done:
    """`stop`: suspend their account (an admin, for someone here), or else ban them. `wikis_too`: delete those they started."""
    check(db, user, who, wiki)
    found, done, note = plan(db, who, wiki, days), Done(), clean_line(note, 300)
    if stop:                                                          # first, so that they can't go on meanwhile
        _stop(db, user, who, wiki, found, note)
    for page, target in found.back:
        with editing.LOCK:
            db.refresh(page)
            base = page.revision
            by_them = db.scalar(select(Revision.id).where(Revision.id == base.id, written_by(who)))
            if by_them is None or page.deleted:              # someone was quicker
                done.left += 1
                continue
            try:
                edit = editing.propose(db, user, page.wiki, page, target.title, target.source,
                                       tr_in(page.wiki.language, "Put back version {number}", number=target.number),
                                       base=base, revert_to=target)
            except ServiceError:
                db.rollback()
                done.left += 1
                continue
        if edit.status == "accepted":
            done.back += 1
        else:
            done.left += 1
    for page in found.delete:
        editing.set_deleted(db, user, page, True, note)
        done.deleted += 1
    for comment in found.comments:
        if comment.status == "held":
            comments.reject(db, user, comment, note)
        elif comment.status == "shown":
            comments.remove(db, user, comment, note)
        done.comments += 1
    for edit in found.edits:
        db.refresh(edit)
        if edit.status == "held":
            editing.reject(db, user, edit, note)
            done.edits += 1
    for version in found.forks:
        forks.set_status(db, user, version, False)
    if wikis_too and user.is_admin:
        for each in found.started:
            wikis.set_deleted(db, user, each, True)
    touched = [wiki] if wiki else [None]
    if found.total:
        for each in touched:
            wikis.log(db, each, user, "cleaned up after", who.handle + (f": {note}" if note else ""))
    db.commit()
    return done


def _stop(db: Session, user: User, who: User, wiki: Wiki | None, found: Plan, note: str) -> None:
    if user.is_admin and who.local:
        if not who.suspended:
            who.suspended = True
            wikis.log(db, None, user, "suspended an account", who.handle)
            db.commit()
        return
    for each in [wiki] if wiki else places(db, user, who):
        if wikis.role_of(db, each, who) != "banned":
            try:
                wikis.set_role(db, user, each, who, "banned", note)
            except ServiceError:
                if wiki is not None:
                    raise
