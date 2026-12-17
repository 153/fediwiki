"""Private messages between two people (PROTOCOL.md, section 19).

Each person has their own copy of every message, so deleting one side leaves the other alone. A message is an
ordinary private Note, the same as Mastodon and other software use. It's never shown on a talk page.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from . import ratelimit, spam, urls
from .errors import ServiceError
from .lang import tr
from .models import Block, Message, Report, User, utcnow
from .wikitext import clean_lines

MAX_LENGTH = 10_000             # characters, for messages written here
MAX_RECEIVED = 20_000
REPORTED = 10                   # how many messages a report shows the admins
POLICIES = {
    "anyone": "Anyone on the Fediverse",
    "here": "People on this server, and people you've written to",
    "known": "Only people you've written to",
}


@dataclass
class Conversation:
    other: User
    latest: Message
    unread: int


# ---- reading ----------------------------------------------------------------------------------


def conversations(db: Session, user: User) -> list[Conversation]:
    """Newest first."""
    latest = select(func.max(Message.id)).where(Message.owner_id == user.id).group_by(Message.other_id)
    unread = dict(db.execute(select(Message.other_id, func.count()).where(
        Message.owner_id == user.id, Message.seen.is_(False)).group_by(Message.other_id)).all())
    return [Conversation(m.other, m, unread.get(m.other_id, 0)) for m in db.scalars(
        select(Message).where(Message.id.in_(latest)).order_by(Message.id.desc()).limit(500))]


def between(db: Session, user: User, other: User, before: int = 0, limit: int = 50) -> tuple[list[Message], bool]:
    """Some of their messages, oldest first, and whether there are earlier ones."""
    query = select(Message).where(Message.owner_id == user.id, Message.other_id == other.id)
    if before:
        query = query.where(Message.id < before)
    rows = list(db.scalars(query.order_by(Message.id.desc()).limit(limit + 1)))
    return rows[:limit][::-1], len(rows) > limit


def unread(db: Session, user: User) -> int:
    return db.scalar(select(func.count()).select_from(Message).where(
        Message.owner_id == user.id, Message.seen.is_(False))) or 0


def mark_seen(db: Session, user: User, other: User) -> None:
    db.execute(update(Message).where(Message.owner_id == user.id, Message.other_id == other.id, Message.seen.is_(False))
               .values(seen=True).execution_options(synchronize_session=False))
    db.commit()


# ---- who may write to whom -------------------------------------------------------------------------


def has_blocked(db: Session, user: User, other: User) -> bool:
    return db.get(Block, (user.id, other.id)) is not None


def blocked_by(db: Session, user: User) -> list[User]:
    return list(db.scalars(select(User).join(Block, Block.other_id == User.id).where(Block.user_id == user.id)
                           .order_by(User.username)))


def set_blocked(db: Session, user: User, other: User, on: bool) -> None:
    row = db.get(Block, (user.id, other.id))
    if on and row is None:
        if other.id == user.id:
            raise ServiceError(tr("You can't block yourself."))
        db.add(Block(user_id=user.id, other_id=other.id))
    elif not on and row is not None:
        db.delete(row)
    db.commit()


def set_policy(db: Session, user: User, policy: str) -> None:
    if policy not in POLICIES:
        raise ServiceError(tr("Choose who can send you messages."))
    user.message_policy = policy
    db.commit()


def _has_written(db: Session, user: User, other: User) -> bool:
    return db.scalar(select(Message.id).where(Message.owner_id == user.id, Message.other_id == other.id,
                                              Message.outgoing).limit(1)) is not None


def has_met(db: Session, user: User, other: User) -> bool:
    """Whether there's anything between them already."""
    return db.scalar(select(Message.id).where(Message.owner_id == user.id, Message.other_id == other.id).limit(1)) is not None


def takes(db: Session, owner: User, sender: User) -> bool:
    """Whether someone here takes messages from this person."""
    if owner.suspended or owner.deleted or owner.is_bot or has_blocked(db, owner, sender):
        return False
    return (owner.message_policy == "anyone" or (owner.message_policy == "here" and sender.local)
            or _has_written(db, owner, sender))


# ---- sending --------------------------------------------------------------------------------------------


def send(db: Session, sender: User, other: User, text: str) -> Message:
    from .ap import outbound
    from .ap.remote import is_blocked
    text = clean_lines(text)
    if not text:
        raise ServiceError(tr("The message is empty."))
    if len(text) > MAX_LENGTH:
        raise ServiceError(tr("A message can have at most {n} characters.", n=f"{MAX_LENGTH:,}"), 413)
    if sender.suspended or sender.deleted:
        raise ServiceError(tr("This account is suspended."), 403)
    if other.id == sender.id:
        raise ServiceError(tr("You can't send a message to yourself."))
    if has_blocked(db, sender, other):
        raise ServiceError(tr("You've blocked this person. Unblock them first."), 403)
    if other.local and not takes(db, other, sender):             # blocked or not, the answer is the same
        raise ServiceError(tr("{name} doesn't take messages from you.", name=other.label), 403)
    if not other.local and is_blocked(db, other.ap_id):
        raise ServiceError(tr("This server doesn't connect to that one."), 403)
    if other.deleted or not other.inbox:
        raise ServiceError(tr("Messages can't be sent to {name}.", name=other.label))
    spam.check(db, sender, text)
    _check_pace(db, sender, other)

    before = db.scalar(select(Message.ap_id).where(Message.owner_id == sender.id, Message.other_id == other.id)
                       .order_by(Message.id.desc()).limit(1))
    message = Message(owner_id=sender.id, other_id=other.id, ap_id=urls.new_message(), outgoing=True, text=text,
                      status="sent" if other.local else "sending", seen=True, published_at=utcnow())
    message.owner, message.other = sender, other
    db.add(message)
    if other.local:
        db.add(Message(owner_id=other.id, other_id=sender.id, ap_id=message.ap_id, text=text,
                       published_at=message.published_at))
    else:
        db.flush()
        outbound.send_message(db, message, before)
    db.commit()
    outbound.wake()
    return message


def _check_pace(db: Session, sender: User, other: User) -> None:
    """Someone who signs up to send advertising doesn't get far."""
    if wait := ratelimit.messages_sent.wait((sender.id,)):
        raise ServiceError(tr("That's many messages at once. Try again in {time}.", time=ratelimit.minutes(wait)), 429)
    if not has_met(db, sender, other) and not ratelimit.new_conversations.allow((sender.id,)):
        raise ServiceError(tr("You've written to many new people today. Try again tomorrow."), 429)
    ratelimit.messages_sent.count((sender.id,))


def delivered(db: Session, message_id: int, error: str | None) -> None:
    """The other server took it, or never will."""
    message = db.get(Message, message_id)
    if message is None:                                        # its author deleted it meanwhile
        return
    message.status, message.note = "sent", ""
    if error is not None:
        message.status = "failed"
        message.note = (f"{message.other.label} doesn't take messages from you, or their server doesn't." if error == "HTTP 403"
                        else f"{message.other.domain} didn't take it ({error}).")


# ---- receiving --------------------------------------------------------------------------------------------


def receive(db: Session, owner: User, sender: User, ap_id: str, text: str, published, others: int) -> None:
    if db.scalar(select(Message.id).where(Message.owner_id == owner.id, Message.ap_id == ap_id)) is None:
        db.add(Message(owner_id=owner.id, other_id=sender.id, ap_id=ap_id, text=cut(text), others=others,
                       published_at=min(published or utcnow(), utcnow())))


def cut(text: str) -> str:
    return text if len(text) <= MAX_RECEIVED else text[:MAX_RECEIVED] + "…\n\n(The rest was too long.)"


def _received(sender: User, ap_id: str):
    return Message.ap_id == ap_id, Message.other_id == sender.id, Message.outgoing.is_(False)


def change(db: Session, sender: User, ap_id: str, text: str) -> None:
    """Some software lets people edit what they sent."""
    for row in db.scalars(select(Message).where(*_received(sender, ap_id))):
        if row.text != cut(text):
            row.text, row.edited = cut(text), True


def take_back(db: Session, sender: User, ap_id: str) -> None:
    db.execute(delete(Message).where(*_received(sender, ap_id)))


# ---- clearing up --------------------------------------------------------------------------------------------


def delete_conversation(db: Session, user: User, other: User) -> None:
    """Only this person's copy."""
    db.execute(delete(Message).where(Message.owner_id == user.id, Message.other_id == other.id))
    db.commit()


def forget(db: Session, user: User) -> None:
    """Someone deleted their account: their messages go, on both sides."""
    db.execute(delete(Message).where(or_(Message.owner_id == user.id, Message.other_id == user.id)))
    db.execute(delete(Block).where(or_(Block.user_id == user.id, Block.other_id == user.id)))
    db.execute(delete(Report).where(Report.user_id == user.id))


# ---- reports --------------------------------------------------------------------------------------------------


def report(db: Session, user: User, other: User, note: str) -> None:
    """Admins can't read messages. A report shows them the latest ones, as the person reporting them has them."""
    rows, _ = between(db, user, other, limit=REPORTED)
    if not any(not m.outgoing for m in rows):
        raise ServiceError(tr("There's nothing from them to report."))
    row = db.scalar(select(Report).where(Report.user_id == user.id, Report.about_id == other.id))
    if row is None:
        row = Report(user_id=user.id, about_id=other.id)
        db.add(row)
    row.note, row.created_at = clean_lines(note, 1000), utcnow()
    row.messages = json.dumps([{"mine": m.outgoing, "text": m.text, "at": f"{m.published_at:%Y-%m-%d %H:%M} UTC"} for m in rows])
    db.commit()


def reports(db: Session) -> list[tuple[Report, list[dict]]]:
    return [(r, json.loads(r.messages)) for r in db.scalars(select(Report).order_by(Report.id))]


def close_report(db: Session, report_id: int) -> None:
    db.execute(delete(Report).where(Report.id == report_id))
    db.commit()
