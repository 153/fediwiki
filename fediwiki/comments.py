"""Talk pages (PROTOCOL.md, section 14).

A comment takes the same path as an edit. Someone here writes one with post(). If the subwiki lives here,
decide() settles it at once; if not, it's sent to the subwiki's server, whose answer arrives in ap/inbox.py.
Comments that arrive from other servers go through decide() too.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import accounts, alerts, pages, spam, urls, wikis
from .config import settings
from .editing import LOCK, MAX_HELD
from .errors import ServiceError
from .lang import tr
from .models import Comment, Page, User, Wiki, utcnow
from .wikitext import Rendered, clean_line, normalize_text

MAX_BYTES = 20_000
MAX_MENTIONS = 10                # people one comment can alert
POLICIES = {
    "wikis": "People on Fediwiki servers",
    "anyone": "Anyone on the Fediverse: public replies from Mastodon and other software show here too",
}
REASONS = {
    "not-permitted": "This account can't comment here.",
    "banned": "This account is banned from this subwiki.",
    "rejected-by-moderator": "A moderator turned this comment down.",
    "license-mismatch": "The subwiki's licence isn't the one this comment was made under.",
    "page-deleted": "The page has been deleted.",
    "topic-gone": "The topic this replies to has been removed.",
    "too-large": "The comment is too long.",
    "rate-limited": "Too many comments in a short time. Wait a few minutes, then try again.",
    "expired": "The comment was made too long ago.",
    "invalid": "The comment couldn't be understood.",
}


# ---- reading ----------------------------------------------------------------------------------


@dataclass
class Topic:
    start: Comment
    replies: list[Comment] = field(default_factory=list)

    @property
    def latest(self) -> Comment:
        return self.replies[-1] if self.replies else self.start


def topics(db: Session, page: Page, user: User | None) -> list[Topic]:
    """What this person sees: the comments shown to all, and their own that aren't yet. Newest activity first."""
    rows = list(db.scalars(select(Comment).where(Comment.page_id == page.id).order_by(Comment.published_at, Comment.id)))
    found = {c.id: Topic(c) for c in rows if c.topic_id is None}

    def visible(c: Comment) -> bool:
        return c.status == "shown" or (user is not None and c.author_id == user.id and c.status != "removed")
    for c in rows:
        if c.topic_id in found and visible(c):
            found[c.topic_id].replies.append(c)
    return sorted((t for t in found.values() if visible(t.start) or (t.start.status == "removed" and t.replies)),
                  key=lambda t: (t.latest.published_at, t.latest.id), reverse=True)


def rendered(db: Session, comment: Comment, absolute: bool = False) -> Rendered:
    """What it says, with the people it mentions. @name is someone on its author's server, wherever it's read."""
    author = comment.author

    def person(name: str, domain: str) -> User | None:
        who = accounts.find_handle(db, f"{name}@{domain or author.domain}")
        return None if who is None or who.deleted or who.anonymous or who.is_bot else who
    return pages.rendered(db, comment.page.wiki, comment.source, absolute=absolute, category_lines=False,
                          people=None if comment.outside or author is None else person)


def mentioned(db: Session, comment: Comment) -> list[User]:
    """The people to tell. Naming many at once doesn't reach them all."""
    if "@" not in comment.source:
        return []
    return [who for who in rendered(db, comment).mentions if who.id != comment.author_id][:MAX_MENTIONS]


def count(db: Session, page: Page) -> int:
    return db.scalar(select(func.count()).select_from(Comment).where(Comment.page_id == page.id,
                                                                    Comment.status == "shown")) or 0


def recent(db: Session, wiki: Wiki, limit: int = 20) -> list[Comment]:
    return list(db.scalars(select(Comment).join(Page, Comment.page_id == Page.id).where(
        Page.wiki_id == wiki.id, Page.deleted.is_(False), Comment.status == "shown")
        .order_by(Comment.published_at.desc(), Comment.id.desc()).limit(limit)))


def held(db: Session, wiki_list: list[Wiki]) -> list[Comment]:
    return list(db.scalars(select(Comment).join(Page, Comment.page_id == Page.id).where(
        Page.wiki_id.in_([w.id for w in wiki_list]), Comment.status == "held").order_by(Comment.id)))


def accepted(db: Session, wiki: Wiki, user: User) -> int:
    return db.scalar(select(func.count()).select_from(Comment).join(Page, Comment.page_id == Page.id).where(
        Page.wiki_id == wiki.id, Comment.author_id == user.id, Comment.status == "shown")) or 0


def needs_review(db: Session, wiki: Wiki, user: User) -> bool:
    """Newcomers' comments wait, as their edits do. Where only approved editors may edit, others can still talk."""
    if wikis.is_trusted(db, wiki, user):
        return False
    if wikis.server_rule(db, wiki, user) == "hold":
        return True
    if wiki.edit_policy == "open":
        return False
    return max(wikis.accepted_edits(db, wiki, user), accepted(db, wiki, user)) < settings.newcomer_edits


# ---- writing -------------------------------------------------------------------------------------


def post(db: Session, author: User, page: Page, source: str, title: str = "", topic: Comment | None = None) -> Comment:
    """A comment made here. It's settled on return if the subwiki is here; otherwise it's on its way."""
    from .ap import outbound
    wiki = page.wiki
    if author.suspended or author.deleted:
        raise ServiceError(tr("This account is suspended."), 403)
    if page.deleted or wiki.deleted:
        raise ServiceError(tr("This page has been deleted."), 410)
    wikis.check_not_moved(wiki)
    if not wiki.comment_policy:
        raise ServiceError(tr("{server} doesn't have talk pages yet.", server=wiki.domain))
    if topic is not None and (topic.page_id != page.id or topic.topic_id is not None or topic.status != "shown"):
        raise ServiceError(tr("The topic you're replying to has been removed."))
    source, title = normalize_text(source), clean_line(title, 200)
    if not source.strip():
        raise ServiceError(tr("The comment is empty."))
    if topic is None and not title:
        raise ServiceError(tr("Say in a few words what the topic is."))
    if len(source.encode()) > MAX_BYTES:
        raise ServiceError(tr("A comment can be at most {n} KB.", n=MAX_BYTES // 1000), 413)
    spam.check(db, author, f"{title}\n{source}")
    ap_id = urls.new_comment()
    comment = Comment(ap_id=ap_id, activity_id=ap_id.replace("/comment/", "/activities/create/"), page_id=page.id,
                      topic_id=topic.id if topic else None, author_id=author.id, title="" if topic else title,
                      source=source, license=wiki.license, status="sending", confirmed=True, published_at=utcnow())
    comment.page, comment.author, comment.topic = page, author, topic
    db.add(comment)
    if wiki.local:
        decide(db, comment)
        if comment.status == "refused":                  # said at once, so there's no need to keep it
            reason = comment.reason or ""
            db.delete(comment)
            db.commit()
            raise ServiceError(tr(REASONS[reason]), 403)
    else:
        db.flush()
        outbound.send_comment(db, comment)
        _finish(db)
    return comment


# ---- settling (subwikis here) -----------------------------------------------------------------------


def _finish(db: Session) -> None:
    from .ap import outbound
    db.commit()
    outbound.wake()


def problem_with(db: Session, comment: Comment, again: bool = False) -> str | None:
    """Why this person may not make this comment. `again`: it was held, and is being approved."""
    page, wiki, author = comment.page, comment.page.wiki, comment.author
    if wiki.deleted or author.deleted or (comment.outside and wiki.comment_policy != "anyone"):
        return "not-permitted"
    if author.suspended or wikis.is_banned(db, wiki, author):
        return "banned"
    if page.deleted:
        return "page-deleted"
    if comment.topic is not None and (comment.topic.status != "shown" or comment.topic.page_id != page.id):
        return "topic-gone"
    if len(comment.source.encode()) > MAX_BYTES:
        return "too-large"
    if not comment.outside and comment.license != wiki.license:
        return "license-mismatch"
    if not again and not author.local and spam.refused(db, author, f"{comment.title}\n{comment.source}"):
        return "not-permitted"
    if not again and not wikis.can_moderate(db, author, wiki):
        mine = select(func.count()).select_from(Comment).where(Comment.author_id == author.id, Comment.id != comment.id)
        if (db.scalar(mine.where(Comment.updated_at > utcnow() - timedelta(minutes=10))) or 0) >= settings.edits_per_10_minutes \
                or (db.scalar(mine.where(Comment.status == "held")) or 0) >= MAX_HELD:
            return "rate-limited"
    return None


def decide(db: Session, comment: Comment) -> None:
    """Show, hold or refuse a new comment, and tell its author."""
    with LOCK:
        db.flush()
        if reason := problem_with(db, comment):
            _refuse(db, comment, reason)
        elif why := _why_held(db, comment):
            comment.status, comment.note = "held", why
            _answer(db, comment)
        else:
            _show(db, comment)
        _finish(db)


def _why_held(db: Session, comment: Comment) -> str:
    wiki, author = comment.page.wiki, comment.author
    comment.flag = wikis.spam_found(db, wiki, author, f"{comment.title}\n{comment.source}")
    if needs_review(db, wiki, author):
        return (f"Every comment from {author.domain} waits for a moderator here." if wikis.server_rule(db, wiki, author)
                else "A moderator looks at people's first few comments here.")
    return "The subwiki's spam filter stopped this comment." if comment.flag else ""


def approve(db: Session, moderator: User, comment: Comment) -> None:
    wikis.require_reviewer(db, moderator, comment.page.wiki)
    with LOCK:
        _reload_held(db, comment)
        if reason := problem_with(db, comment, again=True):
            _refuse(db, comment, reason)
        else:
            wikis.log(db, comment.page.wiki, moderator, "approved a comment", _about(comment))
            _show(db, comment)
        _finish(db)


def reject(db: Session, moderator: User, comment: Comment, note: str = "") -> None:
    wikis.require_reviewer(db, moderator, comment.page.wiki)
    with LOCK:
        _reload_held(db, comment)
        wikis.log(db, comment.page.wiki, moderator, "turned down a comment", _about(comment))
        _refuse(db, comment, "rejected-by-moderator", clean_line(note, 500))
        _finish(db)


def erase(comment: Comment) -> None:
    """Its place is kept, for the replies to it. Its words aren't."""
    comment.status, comment.title, comment.source = "removed", "", ""


def remove(db: Session, user: User, comment: Comment, note: str = "") -> None:
    """By its author, from wherever they are, or by a moderator."""
    from .ap import outbound
    wiki = comment.page.wiki
    mine = comment.author_id == user.id
    if not mine:
        wikis.require_moderator(db, user, wiki)
    with LOCK:
        db.refresh(comment)
        if comment.status == "removed":
            return
        was = comment.status
        erase(comment)
        if not mine:
            note = clean_line(note, 300)
            wikis.log(db, wiki, user, "removed a comment", _about(comment) + (f": {note}" if note else ""))
        db.flush()
        if was == "shown":
            outbound.tell_outside(db, comment, removed=True)
        if wiki.local and was == "shown":
            outbound.announce_comment_removal(db, comment)
        elif not wiki.local and was in ("sending", "held", "shown", "unanswered"):
            outbound.send_comment_removal(db, comment)
        _finish(db)


def remove_outside(db: Session, author: User) -> None:
    """Someone on other software deleted their account, and expects their posts to go with it."""
    for comment in list(db.scalars(select(Comment).where(Comment.author_id == author.id, Comment.outside))):
        if comment.page.wiki.local:
            remove(db, author, comment)


def _about(comment: Comment) -> str:
    return f"{comment.page.title}, by {comment.author.handle if comment.author else 'someone'}"


def _reload_held(db: Session, comment: Comment) -> None:
    db.refresh(comment)
    if comment.status != "held":
        raise ServiceError(tr("This comment has already been settled."))


def _show(db: Session, comment: Comment) -> None:
    from .ap import outbound
    comment.status, comment.reason, comment.note = "shown", None, ""
    db.flush()
    _answer(db, comment)
    alerts.commented(db, comment)
    outbound.announce_comment(db, comment)
    outbound.tell_outside(db, comment)


def _refuse(db: Session, comment: Comment, reason: str, note: str = "") -> None:
    comment.status, comment.reason, comment.note = "refused", reason, note
    _answer(db, comment)


def _answer(db: Session, comment: Comment) -> None:
    """Other software wouldn't know what to do with an answer."""
    from .ap import outbound
    db.flush()
    if not comment.author.local and not comment.outside:
        outbound.answer_comment(db, comment)
