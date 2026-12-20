"""Edits people are still writing. They're kept on their own server, and only they can see them."""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .errors import ServiceError
from .lang import tr
from .models import Draft, Page, Revision, User, Wiki, utcnow
from .wikitext import clean_line, normalize_text

MAX_DRAFTS = 100


def get(db: Session, user: User, draft_id: int | str) -> Draft | None:
    draft = db.get(Draft, int(draft_id)) if str(draft_id).isdecimal() else None
    return draft if draft and draft.user_id == user.id else None


def behind(db: Session, user: User, draft_id: str, wiki: Wiki, page: Page | None) -> Draft | None:
    """The draft an edit was written as. Numbers get used again, so it has to be of the same page."""
    draft = get(db, user, draft_id)
    return draft if draft and draft.wiki_id == wiki.id and draft.page_id == (page.id if page else None) else None


def save(db: Session, user: User, wiki: Wiki, page: Page | None, title: str, source: str, summary: str = "",
         base: Revision | None = None, section: str = "", draft: Draft | None = None,
         minor: bool = False, anonymous: bool = False) -> Draft:
    """Keep the text as it is now: in `draft`, or as a new one."""
    source = normalize_text(source)
    if not source and not title.strip():
        raise ServiceError(tr("There's nothing to save yet."))
    if len(source.encode("utf-8", "replace")) > wiki.max_source_bytes * 2:
        raise ServiceError(tr("The text is too long to keep as a draft."), 413)
    if draft is None:
        if (db.scalar(select(func.count()).select_from(Draft).where(Draft.user_id == user.id)) or 0) >= MAX_DRAFTS:
            raise ServiceError(tr("You have {n} drafts already. Finish some or throw them away first.", n=MAX_DRAFTS))
        draft = Draft(user_id=user.id, wiki_id=wiki.id, page_id=page.id if page else None)
        db.add(draft)
    draft.base_id, draft.section = base.id if base else None, section[:300]
    draft.title, draft.source, draft.summary = clean_line(title, 200), source, clean_line(summary, 300)
    draft.minor, draft.anonymous, draft.updated_at = minor, anonymous, utcnow()
    db.commit()
    return draft


def drop(db: Session, draft: Draft | None) -> None:
    if draft is not None:
        db.delete(draft)
        db.commit()


def of(db: Session, user: User, wiki: Wiki | None = None, page: Page | None = None) -> list[Draft]:
    """All of someone's drafts; or of a page, or with only a `wiki`, of new pages there."""
    query = select(Draft).where(Draft.user_id == user.id)
    if wiki is not None:
        query = query.where(Draft.wiki_id == wiki.id, Draft.page_id == page.id if page else Draft.page_id.is_(None))
    return list(db.scalars(query.order_by(Draft.updated_at.desc())))


def forget(db: Session, user: User) -> None:
    db.execute(delete(Draft).where(Draft.user_id == user.id))
