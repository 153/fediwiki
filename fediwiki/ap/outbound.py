"""Sending activities. These queue messages in the caller's transaction; call wake() after committing."""

from __future__ import annotations

import json
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import urls
from ..accounts import wikibot
from ..models import Delivery, Edit, Follow, Page, User, Wiki, utcnow
from . import PUBLIC, iso, serialize


def wake() -> None:
    from .worker import worker
    worker.wake()


def enqueue(db: Session, activity: dict, signer: User | Wiki, inboxes: Iterable[str | None]) -> None:
    from .remote import is_blocked
    payload = json.dumps(serialize.with_context(activity))
    for inbox in dict.fromkeys(i for i in inboxes if i):
        if not urls.is_local(inbox) and not is_blocked(db, inbox):
            db.add(Delivery(inbox=inbox, payload=payload, signer=signer.ap_id))


def _activity(kind: str, actor: str, to: list[str], obj, **more) -> dict:
    return {"id": urls.new_activity(kind.lower()), "type": kind, "actor": actor, "to": to, "object": obj, **more}


# ---- from people here --------------------------------------------------------------------------


def offer_activity(edit: Edit) -> dict:
    return {"id": edit.offer_id, "type": "Offer", "actor": edit.author.ap_id, "to": [edit.wiki.ap_id],
            "target": edit.wiki.ap_id, "published": iso(edit.published_at), "object": serialize.edit_object(edit)}


def send_offer(db: Session, edit: Edit) -> None:
    """Also used to send it again: the ids stay the same, so it can't be applied twice."""
    edit.sent_at, edit.sends = utcnow(), (edit.sends or 0) + 1
    enqueue(db, offer_activity(edit), edit.author, [edit.wiki.inbox])


def send_withdrawal(db: Session, edit: Edit) -> None:
    undo = _activity("Undo", edit.author.ap_id, [edit.wiki.ap_id],
                     {"id": edit.offer_id, "type": "Offer", "actor": edit.author.ap_id, "object": edit.ap_id})
    enqueue(db, undo, edit.author, [edit.wiki.inbox])


def _follow(user: User, wiki: Wiki, activity_id: str) -> dict:
    return {"id": activity_id, "type": "Follow", "actor": user.ap_id, "to": [wiki.ap_id], "object": wiki.ap_id}


def send_follow(db: Session, user: User, wiki: Wiki, activity_id: str) -> None:
    enqueue(db, _follow(user, wiki, activity_id), user, [wiki.inbox])


def send_unfollow(db: Session, user: User, wiki: Wiki, activity_id: str) -> None:
    enqueue(db, _activity("Undo", user.ap_id, [wiki.ap_id], _follow(user, wiki, activity_id)), user, [wiki.inbox])


def announce_account_deletion(db: Session, user: User) -> None:
    """Tell every server we know: any of them may hold this person's name."""
    inboxes = set(db.scalars(select(User.shared_inbox).where(User.local.is_(False), User.shared_inbox.is_not(None))))
    inboxes |= set(db.scalars(select(Wiki.shared_inbox).where(Wiki.local.is_(False), Wiki.shared_inbox.is_not(None))))
    enqueue(db, _activity("Delete", user.ap_id, [PUBLIC], user.ap_id), user, sorted(inboxes))


# ---- from subwikis here --------------------------------------------------------------------------


def send_answer(db: Session, edit: Edit) -> None:
    """Accept, hold or refuse an edit from another server."""
    wiki = edit.wiki
    if edit.status == "accepted":
        answer = _activity("Accept", wiki.ap_id, [edit.author.ap_id], edit.offer_id,
                           result=serialize.revision_object(edit.revision))
    elif edit.status == "held":
        answer = _activity("TentativeAccept", wiki.ap_id, [edit.author.ap_id], edit.offer_id, summary=edit.note)
    else:
        from ..editing import REASONS
        answer = _activity("Reject", wiki.ap_id, [edit.author.ap_id], edit.offer_id, reason=edit.reason,
                           summary=edit.note or REASONS.get(edit.reason or "", ""))
        if edit.revision is not None:
            answer["currentRevision"] = serialize.revision_object(edit.revision)
    edit.answer = json.dumps(answer)
    enqueue(db, answer, wiki, [edit.author.inbox])


def repeat_answer(db: Session, edit: Edit) -> None:
    if edit.answer:
        enqueue(db, json.loads(edit.answer), edit.wiki, [edit.author.inbox])


def accept_follow(db: Session, wiki: Wiki, user: User, follow: dict) -> None:
    enqueue(db, _activity("Accept", wiki.ap_id, [user.ap_id], follow), wiki, [user.inbox])


def _announce(db: Session, wiki: Wiki, obj) -> None:
    inboxes = db.execute(select(User.shared_inbox, User.inbox).join(Follow, Follow.user_id == User.id)
                         .where(Follow.wiki_id == wiki.id, Follow.accepted, User.local.is_(False)))
    enqueue(db, _activity("Announce", wiki.ap_id, [PUBLIC], obj, cc=[wiki.followers_url], published=iso(utcnow())),
            wiki, [shared or own for shared, own in inboxes])


def page_activity(db: Session, page: Page, kind: str) -> dict:
    """The bot credited with the page is also the one who posts it: other software expects them to match."""
    wiki, bot = page.wiki, wikibot(db)
    return _activity(kind, bot.ap_id, [wiki.ap_id, PUBLIC], serialize.page_object(db, page),
                     cc=[wiki.followers_url], audience=wiki.ap_id)


def announce_page(db: Session, page: Page, created: bool = False) -> None:
    if not has_remote_followers(db, page.wiki):
        return
    _announce(db, page.wiki, page_activity(db, page, "Create" if created else "Update"))
    if created:
        _announce(db, page.wiki, page.ap_id)      # Mastodon only understands this plainer form


def announce_page_deletion(db: Session, page: Page) -> None:
    wiki = page.wiki
    _announce(db, wiki, _activity("Delete", wikibot(db).ap_id, [wiki.ap_id, PUBLIC], page.ap_id, audience=wiki.ap_id))


def announce_wiki(db: Session, wiki: Wiki) -> None:
    """Its details changed, or it was deleted."""
    if wiki.deleted:
        _announce(db, wiki, _activity("Delete", wiki.ap_id, [PUBLIC], wiki.ap_id))
    else:
        _announce(db, wiki, _activity("Update", wiki.ap_id, [PUBLIC], serialize.wiki_actor(wiki)))


def has_remote_followers(db: Session, wiki: Wiki) -> bool:
    return db.scalar(select(Follow.id).join(User, Follow.user_id == User.id)
                     .where(Follow.wiki_id == wiki.id, Follow.accepted, User.local.is_(False)).limit(1)) is not None
