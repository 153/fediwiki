"""Watching pages, and telling people here about changes and replies."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from .errors import ServiceError
from .lang import tr
from .models import Alert, Comment, Page, Revision, User, Watch, Wiki

CLOCKS_DIFFER = timedelta(minutes=5)           # between one server and another


def watching(db: Session, user: User | None, page: Page) -> bool:
    return user is not None and db.get(Watch, (user.id, page.id)) is not None


def set_watching(db: Session, user: User, page: Page, on: bool) -> None:
    row = db.get(Watch, (user.id, page.id))
    if on and row is None:
        if page.deleted:
            raise ServiceError(tr("This page has been deleted."), 410)
        db.add(Watch(user_id=user.id, page_id=page.id))
    elif not on and row is not None:
        db.delete(row)
    db.commit()


def watched(db: Session, user: User) -> list[Page]:
    return list(db.scalars(select(Page).join(Watch, Watch.page_id == Page.id).join(Wiki, Page.wiki_id == Wiki.id)
                           .where(Watch.user_id == user.id, Page.deleted.is_(False), Wiki.deleted.is_(False))
                           .order_by(Page.title_key)))


def page_changed(db: Session, page: Page, revision: Revision, old: int) -> None:
    """Several changes someone hasn't looked at yet make one alert. `old` is the version before this one."""
    from .anonymity import real_author_id
    for watch in db.scalars(select(Watch).where(Watch.page_id == page.id, Watch.user_id != real_author_id(db, revision))):
        alert = db.scalar(select(Alert).where(Alert.user_id == watch.user_id, Alert.page_id == page.id,
                                              Alert.kind == "change", Alert.seen.is_(False)))
        if alert is None:
            alert = Alert(user_id=watch.user_id, page_id=page.id, kind="change", old=old)
            db.add(alert)
        alert.new, alert.actor_id, alert.created_at = revision.number, revision.author_id, revision.published_at
    db.flush()


def commented(db: Session, comment: Comment) -> None:
    """Tell those it mentions, those in the topic, and those watching the page. Not about comments from before they were."""
    from .comments import mentioned
    from .messages import has_blocked
    by = comment.published_at + CLOCKS_DIFFER
    told: dict[int, str] = {
        user_id: "comment" for user_id in db.scalars(select(Watch.user_id).where(
            Watch.page_id == comment.page_id, Watch.created_at <= by))}
    if comment.topic_id:
        told.update((user_id, "reply") for user_id in db.scalars(select(Comment.author_id).join(
            User, Comment.author_id == User.id).where(
            (Comment.id == comment.topic_id) | (Comment.topic_id == comment.topic_id), Comment.status == "shown",
            Comment.published_at <= by, User.local, User.deleted.is_(False))))
    # Someone's mentions don't reach those who've blocked them.
    told.update((who.id, "mention") for who in mentioned(db, comment)
                if who.local and who.created_at <= by and not has_blocked(db, who, comment.author))
    told.pop(comment.author_id, None)
    for user_id, kind in told.items():
        db.add(Alert(user_id=user_id, kind=kind, page_id=comment.page_id, actor_id=comment.author_id,
                     comment_id=comment.id, created_at=comment.published_at))
    db.flush()


def _showable(user: User):
    """A removed comment or a deleted page is no longer worth an alert."""
    return (select(Alert).join(Page, Alert.page_id == Page.id).join(Wiki, Page.wiki_id == Wiki.id)
            .outerjoin(Comment, Alert.comment_id == Comment.id)
            .where(Alert.user_id == user.id, Page.deleted.is_(False), Wiki.deleted.is_(False),
                   (Alert.comment_id.is_(None)) | (Comment.status == "shown")))


def unseen(db: Session, user: User) -> int:
    return db.scalar(select(func.count()).select_from(
        _showable(user).where(Alert.seen.is_(False)).with_only_columns(Alert.id).subquery())) or 0


def latest(db: Session, user: User, limit: int = 100) -> list[Alert]:
    return list(db.scalars(_showable(user).order_by(Alert.created_at.desc(), Alert.id.desc()).limit(limit)))


def mark_seen(db: Session, user: User) -> None:
    db.execute(update(Alert).where(Alert.user_id == user.id, Alert.seen.is_(False)).values(seen=True)
               .execution_options(synchronize_session=False))
    db.commit()


def forget(db: Session, user: User) -> None:
    db.execute(delete(Alert).where(Alert.user_id == user.id))
    db.execute(delete(Watch).where(Watch.user_id == user.id))
