"""Edits by people who'd rather not be named.

Every server has one account that stands in for all of them: accounts.anonymous(). What's shown and sent names that
account, and only the Edit knows who it really was. So whatever isn't asked here leaves the name out by itself.
"""

from __future__ import annotations

from typing import Iterable

from sqlalchemy import ColumnElement, select
from sqlalchemy.orm import Session

from . import wikis
from .models import Edit, File, FileVersion, Revision, User, Wiki

NOT_HERE = "This subwiki doesn't take anonymous edits."


def may_know(db: Session, viewer: User | None, edit: Edit) -> bool:
    """Themselves, this server's admins, and moderators of the subwiki the edit was made in. That's not always the one it's
    shown in: anyone can fork a page into a subwiki of their own, and they'd moderate that."""
    if viewer is None or viewer.suspended or viewer.deleted:
        return False
    return viewer.id == edit.author_id or viewer.is_admin or wikis.can_moderate(db, viewer, edit.wiki)


def reveal(db: Session, viewer: User | None, revisions: Iterable[Revision]) -> None:
    """Set `writer` on those whose real author this person may know."""
    if viewer is None:
        return
    found = {r.edit_ap_id: None for r in revisions if r.author.anonymous and r.author.local}
    if not found:
        return
    for edit in db.scalars(select(Edit).where(Edit.ap_id.in_(found), Edit.anonymous)):
        found[edit.ap_id] = edit.author if may_know(db, viewer, edit) else None
    for r in revisions:
        r.writer = found.get(r.edit_ap_id)


def reveal_edits(db: Session, viewer: User | None, edits: Iterable[Edit]) -> None:
    for edit in edits:
        edit.writer = edit.author if edit.anonymous and may_know(db, viewer, edit) else None


def written_by(who: User) -> ColumnElement[bool]:
    """Of revisions: those this person wrote, also the ones that don't name them. For moderating, not for showing."""
    return (Revision.author_id == who.id) | Revision.edit_ap_id.in_(
        select(Edit.ap_id).where(Edit.author_id == who.id, Edit.anonymous))


def real_author_id(db: Session, revision: Revision) -> int:
    """For what must not tell them about their own edit."""
    return db.scalar(select(Edit.author_id).where(Edit.ap_id == revision.edit_ap_id, Edit.anonymous)) or revision.author_id


def reveal_pictures(db: Session, viewer: User | None, wiki: Wiki, pictures: Iterable[File | FileVersion]) -> None:
    """Set `adder` on those added anonymously whose real uploader this person may know: themselves, admins and the
    subwiki's moderators, as for edits."""
    hidden = [p for p in pictures if getattr(p, "added_by", None)]
    if not hidden or viewer is None or viewer.suspended or viewer.deleted:
        return
    everyone = viewer.is_admin or wikis.can_moderate(db, viewer, wiki)
    for p in hidden:
        p.adder = db.get(User, p.added_by) if everyone or p.added_by == viewer.id else None


def allowed(user: User | None, wiki: Wiki) -> bool:
    """Whether what this person does here by pressing one button is anonymous."""
    return user is not None and user.hides_name and wiki.anonymous_edits
