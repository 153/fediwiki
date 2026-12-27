"""Sending activities. These queue messages in the caller's transaction; call wake() after committing."""

from __future__ import annotations

import json
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import urls
from ..accounts import wikibot
from ..models import Comment, Delivery, Edit, File, Follow, Message, Page, PictureOffer, Revision, User, Wiki, utcnow
from ..wikitext import is_template, lines_html
from . import PUBLIC, iso, serialize


def wake() -> None:
    from .worker import worker
    worker.wake()


def enqueue(db: Session, activity: dict, signer: User | Wiki, inboxes: Iterable[str | None],
            message_id: int | None = None) -> None:
    from .remote import is_blocked
    payload = json.dumps(serialize.with_context(activity))
    for inbox in dict.fromkeys(i for i in inboxes if i):
        if not urls.is_local(inbox) and not is_blocked(db, inbox):
            db.add(Delivery(inbox=inbox, payload=payload, signer=signer.ap_id, message_id=message_id))


def _activity(kind: str, actor: str, to: list[str], obj, **more) -> dict:
    return {"id": urls.new_activity(kind.lower()), "type": kind, "actor": actor, "to": to, "object": obj, **more}


# ---- from people here --------------------------------------------------------------------------


def offer_activity(edit: Edit) -> dict:
    return {"id": edit.offer_id, "type": "Offer", "actor": edit.credited.ap_id, "to": [edit.wiki.ap_id],
            "target": edit.wiki.ap_id, "published": iso(edit.published_at), "object": serialize.edit_object(edit)}


def send_offer(db: Session, edit: Edit) -> None:
    """Also used to send it again: the ids stay the same, so it can't be applied twice."""
    edit.sent_at, edit.sends = utcnow(), (edit.sends or 0) + 1
    enqueue(db, offer_activity(edit), edit.credited, [edit.wiki.inbox])


def send_withdrawal(db: Session, edit: Edit) -> None:
    by = edit.credited
    undo = _activity("Undo", by.ap_id, [edit.wiki.ap_id],
                     {"id": edit.offer_id, "type": "Offer", "actor": by.ap_id, "object": edit.ap_id})
    enqueue(db, undo, by, [edit.wiki.inbox])


def send_picture(db: Session, offer: PictureOffer) -> None:
    """As with an edit, sending it again can't add it twice."""
    offer.sent_at, offer.sends = utcnow(), (offer.sends or 0) + 1
    enqueue(db, {"id": offer.offer_id, "type": "Offer", "actor": offer.author.ap_id, "to": [offer.wiki.ap_id],
                 "target": offer.wiki.ap_id, "published": iso(offer.published_at), "object": serialize.offered_picture(offer)},
            offer.author, [offer.wiki.inbox])


def _create_comment(db: Session, comment: Comment) -> dict:
    wiki, note = comment.page.wiki, serialize.note_object(db, comment)
    return {"id": comment.activity_id or f"{comment.ap_id}#create", "type": "Create", "actor": comment.author.ap_id,
            "to": note["to"], "cc": note["cc"], "audience": wiki.ap_id,
            "published": iso(comment.published_at), "object": note}


def tell_outside(db: Session, comment: Comment, removed: bool = False) -> None:
    """Send a comment by someone here, now that it's shown, to the people from other software in its topic.
    Mastodon doesn't read what subwikis announce, and a post has to come from its author."""
    if comment.author is None or not comment.author.local or comment.author.is_bot:
        return
    if people := serialize.people_outside(db, comment):
        activity = (_activity("Delete", comment.author.ap_id, [PUBLIC], {"id": comment.ap_id, "type": "Tombstone"}) if removed
                    else _create_comment(db, comment))
        enqueue(db, activity, comment.author, [p.shared_inbox or p.inbox for p in people])


def send_comment(db: Session, comment: Comment) -> None:
    """As with an offer, sending it again can't make a second one."""
    comment.sent_at, comment.sends = utcnow(), (comment.sends or 0) + 1
    enqueue(db, _create_comment(db, comment), comment.author, [comment.page.wiki.inbox])


def send_comment_removal(db: Session, comment: Comment) -> None:
    wiki = comment.page.wiki
    enqueue(db, _activity("Delete", comment.author.ap_id, [wiki.ap_id, PUBLIC], comment.ap_id, audience=wiki.ap_id),
            comment.author, [wiki.inbox])


def send_message(db: Session, message: Message, reply_to: str | None) -> None:
    activity = _activity("Create", message.owner.ap_id, [message.other.ap_id], serialize.message_object(message, reply_to),
                         published=iso(message.published_at))
    enqueue(db, activity, message.owner, [message.other.inbox], message.id)


def other_form(payload: str) -> str | None:
    """A message that a server couldn't read, as Lemmy writes them. None if it's in that form already."""
    activity = json.loads(payload)
    note = activity.get("object")
    if not isinstance(note, dict) or note.get("type") != "Note":
        return None
    text = note["source"]["content"]
    activity["object"] = {k: v for k, v in note.items() if k not in ("tag", "inReplyTo")} | {
        "type": "ChatMessage", "content": lines_html(text), "source": {"content": text, "mediaType": "text/markdown"}}
    return json.dumps(activity)


def announce_profile(db: Session, user: User) -> None:
    """To the servers of people they've written with and subwikis they follow. Others look again within a day or so."""
    people = db.execute(select(User.shared_inbox, User.inbox).join(Message, Message.other_id == User.id)
                        .where(Message.owner_id == user.id, User.local.is_(False)).distinct())
    subwikis = db.execute(select(Wiki.shared_inbox, Wiki.inbox).join(Follow, Follow.wiki_id == Wiki.id)
                          .where(Follow.user_id == user.id, Wiki.local.is_(False), Wiki.deleted.is_(False)))
    enqueue(db, _activity("Update", user.ap_id, [PUBLIC], serialize.user_actor(user)), user,
            [shared or own for shared, own in [*people, *subwikis]])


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


def send_fork(db: Session, author: User, fork: Page, original: Wiki) -> None:
    """Tell the original's subwiki that a page of its was forked, for its list of other versions."""
    obj = {"id": fork.ap_id, "type": "Article", "name": fork.title, "audience": fork.wiki.ap_id, "url": fork.wiki.url and
           urls.base() + fork.path, "wikiAddress": fork.wiki.address, **serialize.origin(fork)}
    enqueue(db, _activity("Offer", author.ap_id, [original.ap_id], obj, target=original.ap_id), author, [original.inbox])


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


def answer_picture(db: Session, offer: PictureOffer, file: File | None = None) -> None:
    """Say whether a picture from another server was added. `file`: what it is here now."""
    wiki = offer.wiki
    if file is not None:
        answer = _activity("Accept", wiki.ap_id, [offer.author.ap_id], offer.offer_id, result=serialize.picture_object(wiki, file))
    else:
        answer = _activity("Reject", wiki.ap_id, [offer.author.ap_id], offer.offer_id, reason=offer.reason, summary=offer.note)
    offer.answer = json.dumps(answer)
    repeat_picture_answer(db, offer)


def repeat_picture_answer(db: Session, offer: PictureOffer) -> None:
    if offer.answer:
        enqueue(db, json.loads(offer.answer), offer.wiki, [offer.author.inbox])


def answer_comment(db: Session, comment: Comment) -> None:
    """Show, hold or refuse a comment from another server. Also used to say it again."""
    from ..comments import REASONS
    kind = {"shown": "Accept", "held": "TentativeAccept", "refused": "Reject"}.get(comment.status)
    if kind is None or not comment.activity_id:
        return
    more = {"summary": comment.note or REASONS.get(comment.reason or "", "")} if kind != "Accept" else {}
    if kind == "Reject":
        more["reason"] = comment.reason
    wiki = comment.page.wiki
    enqueue(db, _activity(kind, wiki.ap_id, [comment.author.ap_id], comment.activity_id, **more), wiki,
            [comment.author.inbox])


def accept_follow(db: Session, wiki: Wiki, user: User, follow: dict) -> None:
    enqueue(db, _activity("Accept", wiki.ap_id, [user.ap_id], follow), wiki, [user.inbox])


def _announce(db: Session, wiki: Wiki, obj, also: Iterable[str | None] = ()) -> None:
    inboxes = db.execute(select(User.shared_inbox, User.inbox).join(Follow, Follow.user_id == User.id)
                         .where(Follow.wiki_id == wiki.id, Follow.accepted, User.local.is_(False)))
    enqueue(db, _activity("Announce", wiki.ap_id, [PUBLIC], obj, cc=[wiki.followers_url], published=iso(utcnow())),
            wiki, [*(shared or own for shared, own in inboxes), *also])


def page_activity(db: Session, page: Page, kind: str) -> dict:
    """The bot credited with the page is also the one who posts it: other software expects them to match."""
    wiki, bot = page.wiki, wikibot(db)
    return _activity(kind, bot.ap_id, [wiki.ap_id, PUBLIC], serialize.page_object(db, page),
                     cc=[wiki.followers_url], audience=wiki.ap_id)


def announce_page(db: Session, page: Page, created: bool = False) -> None:
    if not has_remote_followers(db, page.wiki):
        return
    _announce(db, page.wiki, page_activity(db, page, "Create" if created else "Update"))
    if created and not is_template(page.title) and page.revision.source:       # something to read by itself
        _announce(db, page.wiki, page.ap_id)      # Mastodon only understands this plainer form


def announce_page_deletion(db: Session, page: Page) -> None:
    wiki = page.wiki
    _announce(db, wiki, _activity("Delete", wikibot(db).ap_id, [wiki.ap_id, PUBLIC], page.ap_id, audience=wiki.ap_id))


def announce_revision(db: Session, revision: Revision) -> None:
    """A moderator hid what it says, or stopped hiding it. Its author's server has a copy too."""
    wiki, author = revision.page.wiki, revision.author
    obj = revision.ap_id if revision.hidden else serialize.revision_object(revision)
    _announce(db, wiki, _activity("Delete" if revision.hidden else "Update", wiki.ap_id, [wiki.ap_id, PUBLIC], obj,
                                  audience=wiki.ap_id), [] if author.local else [author.shared_inbox or author.inbox])


def announce_comment(db: Session, comment: Comment) -> None:
    """Also to the servers of people it mentions, which may not follow the subwiki. Its author's hears in the answer."""
    from ..comments import mentioned
    also = [who.shared_inbox or who.inbox for who in mentioned(db, comment)
            if not who.local and who.domain != comment.author.domain]
    if also or has_remote_followers(db, comment.page.wiki):
        _announce(db, comment.page.wiki, _create_comment(db, comment), also)


def announce_comment_removal(db: Session, comment: Comment) -> None:
    """Also told to its author's server, which may not follow the subwiki."""
    wiki, author = comment.page.wiki, comment.author
    # Lemmy only takes it from a person. We don't speak for those on other software, though.
    actor = author.ap_id if author and not comment.outside else wiki.ap_id
    removal = _activity("Delete", actor, [wiki.ap_id, PUBLIC], comment.ap_id, audience=wiki.ap_id)
    also = [author.shared_inbox or author.inbox] if author and not author.local and not comment.outside else []
    _announce(db, wiki, removal, also)


def announce_wiki(db: Session, wiki: Wiki) -> None:
    """Its details changed, or it was deleted."""
    if wiki.deleted:
        _announce(db, wiki, _activity("Delete", wiki.ap_id, [PUBLIC], wiki.ap_id))
    else:
        _announce(db, wiki, _activity("Update", wiki.ap_id, [PUBLIC], serialize.wiki_actor(wiki)))


def has_remote_followers(db: Session, wiki: Wiki) -> bool:
    return db.scalar(select(Follow.id).join(User, Follow.user_id == User.id)
                     .where(Follow.wiki_id == wiki.id, Follow.accepted, User.local.is_(False)).limit(1)) is not None
