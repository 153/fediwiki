"""Handling activities from other servers. Their signature has been checked: `signer` sent this.

Everything here asks one question first: may this signer say this? Nothing is believed because of
a name or address written inside the message.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import accounts, comments, editing, forks, messages, pictures, ratelimit, spam, urls, wikis
from ..models import Comment, Edit, Follow, Page, PictureOffer, Revision, SeenActivity, User, Wiki, utcnow
from ..wikitext import TitleError, block_text, clean_line, clean_lines, clean_title, digest, parse_wiki_address
from . import PUBLIC, as_list, id_of, outbound, parse_time, remote, text_of
from .remote import FetchError

log = logging.getLogger("fediwiki.inbox")

TOO_OLD = timedelta(days=30)


class Ignored(Exception):
    """A message we won't act on. `status` is the HTTP answer."""

    def __init__(self, message: str, status: int = 202):
        super().__init__(message)
        self.status = status


def handle(db: Session, activity: dict, signer: User | Wiki) -> None:
    if id_of(activity.get("actor")) != signer.ap_id:
        raise Ignored("signed by someone else", 403)
    kind = activity.get("type")
    if kind == "Offer":
        return _on_offer(db, activity, signer)
    if kind == "Create":
        return _on_comment(db, activity, signer)
    if kind in ("Accept", "TentativeAccept", "Reject"):
        _on_answer(db, activity, signer)
    elif kind == "Follow":
        _on_follow(db, activity, signer)
    elif kind == "Undo":
        _on_undo(db, activity, signer)
    elif kind == "Announce":
        _on_announce(db, activity, signer)
    elif kind == "Move":
        if isinstance(signer, Wiki) and id_of(activity.get("object")) == signer.ap_id and id_of(activity.get("target")):
            remote.note_move(db, signer, id_of(activity.get("target")))
    elif kind == "Delete" and isinstance(signer, User) and id_of(activity.get("object")) == signer.ap_id:
        comments.remove_outside(db, signer)
        accounts.forget(db, signer)
    elif kind == "Delete" and isinstance(signer, User):
        _on_comment_removal(db, activity, signer)
    elif kind == "Update" and isinstance(signer, User):
        _on_own_update(db, activity, signer)
    # Anything else (likes, for example) changes nothing here.
    db.commit()
    outbound.wake()


def _wiki_here(db: Session, ap_id: str | None) -> Wiki | None:
    return db.scalar(select(Wiki).where(Wiki.ap_id == ap_id, Wiki.local)) if ap_id else None


# ---- edits offered to subwikis here ------------------------------------------------------------------


def _on_offer(db: Session, activity: dict, signer: User | Wiki) -> None:
    data = activity.get("object")
    if isinstance(signer, User) and isinstance(data, dict) and data.get("type") == "Article":
        return _on_fork(db, data, signer)
    if isinstance(signer, User) and isinstance(data, dict) and data.get("type") == "Image":
        return _on_picture(db, activity, data, signer)
    if not isinstance(signer, User) or not isinstance(data, dict) or data.get("type") != "Edit":
        raise Ignored("not an edit")
    edit_id, offer_id, host = data.get("id"), activity.get("id"), urls.host_of(signer.ap_id)
    if not isinstance(edit_id, str) or not isinstance(offer_id, str) or max(len(edit_id), len(offer_id)) > 1000 \
            or urls.host_of(edit_id) != host or urls.host_of(offer_id) != host:
        raise Ignored("the edit isn't on its author's server", 403)
    if id_of(data.get("attributedTo")) != signer.ap_id:
        raise Ignored("the edit is someone else's", 403)
    wiki = _wiki_here(db, id_of(activity.get("target")))
    if wiki is None or id_of(data.get("audience")) != wiki.ap_id:
        raise Ignored("there's no such subwiki here", 404)

    known = db.scalar(select(Edit).where(Edit.ap_id == edit_id))
    if known is not None:                                       # sent again: give the same answer
        if known.author_id == signer.id and known.wiki_id == wiki.id:
            outbound.repeat_answer(db, known)
            db.commit()
            outbound.wake()
        return

    source = data.get("source")
    text = source.get("content") if isinstance(source, dict) else None
    published = parse_time(data.get("published"))
    page_id, base_id = id_of(data.get("page")), id_of(data.get("baseRevision"))
    problem = None
    try:
        title = clean_title(text_of(data.get("name")))
    except TitleError:
        title, problem = clean_line(text_of(data.get("name")), 200), "invalid"
    if not isinstance(text, str) or not text.strip() or "\r" in text or not _encodable(text) \
            or digest(text) != data.get("sourceDigest") or published is None or bool(page_id) != bool(base_id) \
            or (isinstance(source, dict) and source.get("mediaType") != "text/markdown"):
        problem = "invalid"
    elif len(text.encode()) > wiki.max_source_bytes:
        problem = "too-large"
    elif published < utcnow() - TOO_OLD:
        problem = "expired"
    edit = Edit(ap_id=edit_id, offer_id=offer_id, author_id=signer.id, wiki_id=wiki.id, page_ap_id=page_id,
                base_ap_id=base_id, title=title, source="" if problem else text,
                digest=text_of(data.get("sourceDigest"))[:100], summary=clean_line(text_of(data.get("summary")), 300),
                license=text_of(data.get("license"))[:300], revert_to=id_of(data.get("revertTo")),
                replaces=id_of(data.get("replaces")), minor=data.get("minor") is True and bool(page_id),
                published_at=published or utcnow(), status="sending")
    edit.author, edit.wiki = signer, wiki
    withdrawn = db.get(SeenActivity, f"undone {offer_id}")
    db.add(edit)
    if withdrawn is not None:                                  # the withdrawal overtook it
        edit.status = "withdrawn"
        db.commit()
    elif problem:
        editing.refuse_unread(db, edit, problem)
    else:
        editing.decide(db, edit)


def _on_picture(db: Session, activity: dict, data: dict, signer: User) -> None:
    """Someone on another server would like to add a picture to a subwiki here. It's fetched from there soon."""
    picture_id, offer_id, url, host = data.get("id"), activity.get("id"), data.get("url"), urls.host_of(signer.ap_id)
    if not all(isinstance(a, str) and len(a) <= 1000 and urls.host_of(a) == host for a in (picture_id, offer_id, url)) \
            or id_of(data.get("attributedTo")) != signer.ap_id:
        raise Ignored("the picture isn't on its author's server", 403)
    wiki = _wiki_here(db, id_of(activity.get("target")))
    if wiki is None or id_of(data.get("audience")) != wiki.ap_id:
        raise Ignored("there's no such subwiki here", 404)
    known = db.scalar(select(PictureOffer).where(PictureOffer.ap_id == picture_id))
    if known is not None:                                       # sent again: give the same answer, if there is one yet
        if known.author_id == signer.id and known.wiki_id == wiki.id:
            outbound.repeat_picture_answer(db, known)
    else:
        published = parse_time(data.get("published"))
        problem = "invalid" if published is None else "expired" if published < utcnow() - TOO_OLD else ""
        offer = PictureOffer(ap_id=picture_id, offer_id=offer_id, author_id=signer.id, wiki_id=wiki.id, url=url,
                             name=clean_line(text_of(data.get("name")), 100), media_type=clean_line(text_of(data.get("mediaType")), 50),
                             digest=clean_line(text_of(data.get("pictureDigest")), 100), credit=clean_line(text_of(data.get("credit")), 300),
                             replaces=(id_of(data.get("replaces")) or "")[:1000] or None, published_at=published or utcnow(),
                             status="fetching")
        offer.author, offer.wiki = signer, wiki
        db.add(offer)
        db.flush()
        pictures.receive(db, offer, problem)
    db.commit()
    outbound.wake()


def _on_fork(db: Session, data: dict, signer: User) -> None:
    """Someone forked a page here into a subwiki on their own server."""
    ap_id, address = id_of(data), parse_wiki_address(text_of(data.get("wikiAddress")))
    host = urls.host_of(signer.ap_id)
    if not ap_id or len(ap_id) > 1000 or address is None or urls.host_of(ap_id) != host or address[1] != host:
        raise Ignored("the fork isn't on its author's server", 403)
    page = db.scalar(select(Page).where(Page.ap_id == id_of(data.get("forkedFrom"))))
    if page is None or not page.wiki.local or page.wiki.deleted or page.deleted:
        raise Ignored("there's no such page here", 404)
    try:
        title = clean_title(text_of(data.get("name")))
    except TitleError:
        raise Ignored("the fork's title can't be used") from None
    with editing.LOCK:
        forks.note(db, page, ap_id, "@".join(address), title, signer)
        db.commit()


# ---- comments on pages here -----------------------------------------------------------------------------


def _is_public(note: dict) -> bool:
    return any(a in (PUBLIC, "as:Public", "Public") for a in as_list(note.get("to")) + as_list(note.get("cc")))


def _on_comment(db: Session, activity: dict, signer: User | Wiki) -> None:
    """A comment from another Fediwiki server, or a reply from other software where the subwiki takes those."""
    data = activity.get("object")
    if not isinstance(signer, User) or not isinstance(data, dict) or data.get("type") not in ("Note", "ChatMessage"):
        raise Ignored("not a comment")
    note_id, activity_id, host = data.get("id"), activity.get("id"), urls.host_of(signer.ap_id)
    if not isinstance(note_id, str) or not isinstance(activity_id, str) or max(len(note_id), len(activity_id)) > 1000 \
            or urls.host_of(note_id) != host or urls.host_of(activity_id) != host \
            or id_of(data.get("attributedTo")) != signer.ap_id:
        raise Ignored("the comment isn't on its author's server", 403)
    if people := _meant_for(db, activity, data):
        return _on_message(db, data, signer, *people)
    if data["type"] != "Note":
        raise Ignored("not a comment")
    known = db.scalar(select(Comment).where(Comment.ap_id == note_id))
    if known is not None:                                       # sent again: give the same answer
        if known.author_id == signer.id and known.page.wiki.local and not known.outside:
            outbound.answer_comment(db, known)
            db.commit()
            outbound.wake()
        return

    ours, parent_id = data.get("wikiComment") is True, id_of(data.get("inReplyTo"))
    parent = db.scalar(select(Comment).where(Comment.ap_id == parent_id)) if parent_id else None
    page = parent.page if parent else db.scalar(select(Page).where(Page.ap_id == parent_id)) if parent_id else None
    if page is None and ours:                                   # the topic was removed and forgotten
        page = db.scalar(select(Page).where(Page.ap_id == id_of(data.get("page"))))
    if page is None or not page.wiki.local:
        raise Ignored("it isn't about a page here", 404 if ours else 202)
    wiki = page.wiki
    # A reply only goes on a talk page if its author meant it for everyone.
    if not _is_public(data) or (not ours and wiki.comment_policy != "anyone"):
        raise Ignored("this subwiki doesn't take that")
    if ours and id_of(data.get("audience")) != wiki.ap_id:
        raise Ignored("the comment is for another subwiki", 403)
    if db.get(SeenActivity, f"undone {note_id}") is not None:    # the removal overtook it
        raise Ignored("it has been removed")

    text, published = remote.comment_text(data), parse_time(data.get("published"))
    if not ours:
        text = re.sub(r"^(?:@\S+\s+)+", "", text)                # whom it was addressed to
    title = clean_line(text_of(data.get("name")), 200)
    topic = (parent.topic or parent) if parent else None
    problem = None
    if not text.strip() or not _encodable(text) or "\r" in text or published is None or (ours and not topic and not title):
        problem = "invalid"
    elif topic is None and parent_id != page.ap_id:
        problem = "topic-gone"
    elif published < utcnow() - TOO_OLD:
        problem = "expired"
    comment = Comment(ap_id=note_id, activity_id=activity_id, page_id=page.id, topic_id=topic.id if topic else None,
                      author_id=signer.id, title="" if topic or not ours else title, source="" if problem else text,
                      license=text_of(data.get("license"))[:300] if ours else "", outside=not ours, confirmed=True,
                      published_at=min(published or utcnow(), utcnow()))
    comment.author, comment.page, comment.topic = signer, page, topic
    db.add(comment)
    if problem:
        comment.status, comment.reason = "refused", problem
        db.flush()
        if ours:
            outbound.answer_comment(db, comment)
    else:
        comments.decide(db, comment)
    if comment.status == "refused" and not ours:                # nobody is waiting to hear why
        db.delete(comment)
    db.commit()
    outbound.wake()


# ---- private messages to people here ------------------------------------------------------------------------


def _meant_for(db: Session, activity: dict, note: dict) -> tuple[list[User], int] | None:
    """The people here a private note is addressed to, and how many others it went to. A note for everyone, or for
    all of its author's followers, isn't a message."""
    to = {a for a in map(id_of, as_list(note.get("to")) + as_list(note.get("cc"))) if a}
    if note.get("wikiComment") is True or _is_public(note) or _is_public(activity) or len(to) > 100 \
            or any(a.rstrip("/").endswith("/followers") for a in to):
        return None
    people = list(db.scalars(select(User).where(User.ap_id.in_(to), User.local, User.is_bot.is_(False))))
    return (people, len(to) - 1) if people else None


def _message_text(note: dict) -> str:
    source = note.get("source")
    if isinstance(source, dict) and source.get("mediaType") == "text/plain" and isinstance(source.get("content"), str):
        text = source["content"]
    else:
        text = re.sub(r"^(?:@\S+\s+)+", "", block_text(text_of(note.get("content"))))        # whom it was addressed to
        if warning := clean_line(text_of(note.get("summary")), 300):
            text = f"[{warning}]\n\n{text}"
    for file in as_list(note.get("attachment"))[:10]:
        url = file.get("url") if isinstance(file, dict) else None
        if isinstance(url, str) and url.startswith(("https://", "http://")) and len(url) < 1000:
            text += f"\n\nAttached: {url}"
    return clean_lines(text)


def _on_message(db: Session, note: dict, signer: User, people: list[User], others: int) -> None:
    text, published = _message_text(note), parse_time(note.get("published"))
    if not text or (published is not None and published < utcnow() - TOO_OLD):
        raise Ignored("an empty or very old message")
    if spam.refused(db, signer, text):
        raise Ignored("this server's spam filter stopped it", 403)
    wanted = [p for p in people if messages.takes(db, p, signer)]
    if not wanted:
        raise Ignored("they don't take messages from this person", 403)
    if not ratelimit.messages_received.allow((signer.id,)) or (
            not any(messages.has_met(db, p, signer) for p in wanted)
            and not ratelimit.strangers.allow((urls.host_of(signer.ap_id),))):
        raise Ignored("too many messages", 429)
    for person in wanted:
        messages.receive(db, person, signer, note["id"], text, published, others)
    db.commit()


def _on_own_update(db: Session, activity: dict, signer: User) -> None:
    """Someone changed their profile, or a message they sent. Nothing else of theirs can change what's here."""
    data = activity.get("object")
    if not isinstance(data, dict):
        return
    if data.get("id") == signer.ap_id:
        if data.get("type") in remote.USER_TYPES and data.get("preferredUsername") == signer.username:
            remote.store_actor(db, data)
    elif data.get("type") in ("Note", "ChatMessage") and isinstance(data.get("id"), str) and (text := _message_text(data)):
        messages.change(db, signer, data["id"], text)


def _on_comment_removal(db: Session, activity: dict, signer: User) -> None:
    note_id = id_of(activity.get("object"))
    if not note_id or len(note_id) > 1000 or urls.host_of(note_id) != urls.host_of(signer.ap_id):
        return
    messages.take_back(db, signer, note_id)
    comment = db.scalar(select(Comment).where(Comment.ap_id == note_id))
    if comment is not None:
        if comment.author_id == signer.id and comment.page.wiki.local:
            comments.remove(db, signer, comment)
    elif any(isinstance(a, str) and _wiki_here(db, a) for a in as_list(activity.get("to"))[:10]):
        db.merge(SeenActivity(ap_id=f"undone {note_id}"))


def _encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _on_undo(db: Session, activity: dict, signer: User | Wiki) -> None:
    obj = activity.get("object")
    if not isinstance(signer, User) or not isinstance(obj, dict):
        return
    if obj.get("type") == "Follow":
        wiki = _wiki_here(db, id_of(obj.get("object")))
        if wiki is not None and (row := wikis.follow_of(db, wiki, signer)):
            db.delete(row)
    elif obj.get("type") == "Offer" and isinstance(obj.get("id"), str) \
            and urls.host_of(obj["id"]) == urls.host_of(signer.ap_id):
        with editing.LOCK:
            edit = db.scalar(select(Edit).where(Edit.offer_id == obj["id"], Edit.author_id == signer.id)
                             .execution_options(populate_existing=True))
            if edit is None:
                db.merge(SeenActivity(ap_id=f"undone {obj['id']}"))
            elif edit.status == "held":
                edit.status, edit.answer = "withdrawn", None
            db.commit()


# ---- following subwikis here -------------------------------------------------------------------------------


def _on_follow(db: Session, activity: dict, signer: User | Wiki) -> None:
    wiki = _wiki_here(db, id_of(activity.get("object")))
    if not isinstance(signer, User) or wiki is None or wiki.deleted:
        raise Ignored("there's no such subwiki here", 404)
    row = wikis.follow_of(db, wiki, signer)
    if row is None:
        row = Follow(wiki_id=wiki.id, user_id=signer.id)
        db.add(row)
    row.accepted, row.activity_id = True, id_of(activity)
    outbound.accept_follow(db, wiki, signer, {k: activity[k] for k in ("id", "type", "actor", "object") if k in activity})


# ---- answers to people here -----------------------------------------------------------------------------------


def _on_answer(db: Session, activity: dict, signer: User | Wiki) -> None:
    if not isinstance(signer, Wiki):
        return
    kind, about = activity["type"], id_of(activity.get("object"))
    follow = db.scalar(select(Follow).where(Follow.activity_id == about, Follow.wiki_id == signer.id)) if about else None
    if follow is not None and follow.user.local:
        if kind == "Accept" and not follow.accepted:
            follow.accepted = True
            db.commit()
            remote.start_backfill(signer.id)
        elif kind == "Reject":
            db.delete(follow)
        return
    comment = db.scalar(select(Comment).where(Comment.activity_id == about)) if about else None
    if comment is not None and comment.author and comment.author.local and comment.page.wiki_id == signer.id:
        return _on_comment_answer(db, activity, comment)
    offer = db.scalar(select(PictureOffer).where(PictureOffer.offer_id == about, PictureOffer.wiki_id == signer.id)) if about else None
    if offer is not None and offer.author.local:
        result = activity.get("result")
        if kind != "TentativeAccept":
            pictures.answered(offer, kind == "Accept", text_of(result.get("name")) if isinstance(result, dict) else "",
                              clean_line(text_of(activity.get("reason"), "not-permitted"), 50),
                              clean_line(text_of(activity.get("summary")), 500))
        return
    edit = db.scalar(select(Edit).where(Edit.offer_id == about, Edit.wiki_id == signer.id)) if about else None
    if edit is None or not edit.author.local or edit.status == "accepted":
        return
    note = clean_line(text_of(activity.get("summary")), 500)
    if kind == "Accept":
        result = activity.get("result")
        if not isinstance(result, dict):
            raise Ignored("the accepted edit has no result")
        revision = remote.store_revision(db, signer, result)
        remote.set_current(db, revision.page, revision)
        edit.status, edit.reason, edit.note = "accepted", None, ""
        edit.page, edit.revision = revision.page, revision
        if revision.edit_ap_id == edit.ap_id:
            revision.confirmed = revision.author_id == edit.credited.id
    elif edit.status == "refused":
        return                                   # an older message, arriving late
    elif kind == "TentativeAccept":
        if edit.status != "withdrawn":
            edit.status, edit.note = "held", note
    else:
        edit.status, edit.note = "refused", note
        edit.reason = clean_line(text_of(activity.get("reason"), "not-permitted"), 50)
        if isinstance(current := activity.get("currentRevision"), dict):
            revision = remote.store_revision(db, signer, current)
            remote.set_current(db, revision.page, revision)
            edit.revision = revision


def _on_comment_answer(db: Session, activity: dict, comment: Comment) -> None:
    note = clean_line(text_of(activity.get("summary")), 500)
    if activity["type"] == "Accept":
        remote.mark_shown(db, comment)
    elif comment.status in ("shown", "removed", "refused"):
        return                                   # an older message, arriving late
    elif activity["type"] == "TentativeAccept":
        comment.status, comment.note = "held", note
    else:
        comment.status, comment.note = "refused", note
        comment.reason = clean_line(text_of(activity.get("reason"), "not-permitted"), 50)


# ---- news from subwikis we hold copies of --------------------------------------------------------------------------


def _on_announce(db: Session, activity: dict, signer: User | Wiki) -> None:
    inner = activity.get("object")
    if not isinstance(signer, Wiki) or not isinstance(inner, dict):
        return                                   # a bare address is for other software; the same news came in full
    obj, kind = inner.get("object"), inner.get("type")
    if id_of(obj) == signer.ap_id:
        if kind == "Delete":
            signer.deleted = True
        elif kind == "Update" and isinstance(obj, dict):
            remote.store_actor(db, obj)
        return
    if kind == "Create" and isinstance(obj, dict) and obj.get("type") == "Note":
        try:
            remote.store_comment(db, signer, obj)
        except FetchError as e:
            raise Ignored(f"can't use the comment: {e}") from None
        return
    if kind == "Delete":
        comment = db.scalar(select(Comment).where(Comment.ap_id == id_of(obj)))
        if comment is not None and comment.page.wiki_id == signer.id:
            was = comment.status
            comments.erase(comment)
            if was == "shown":                   # by a moderator there
                outbound.tell_outside(db, comment, removed=True)
            return
    if kind in ("Delete", "Update"):
        revision = db.scalar(select(Revision).where(Revision.ap_id == id_of(obj)))
        if revision is not None:
            if revision.page.wiki_id == signer.id and revision.id != revision.page.revision_id:
                if kind == "Delete":
                    remote.hide(revision, True)
                elif isinstance(obj, dict):
                    remote.store_revision(db, signer, obj)
                    revision.summary = clean_line(text_of(obj.get("summary")), 300)
            return
    page = db.scalar(select(Page).where(Page.ap_id == id_of(obj), Page.wiki_id == signer.id))
    if kind == "Delete" and page is not None:
        remote.mark_deleted(db, page)
    elif kind in ("Create", "Update") and isinstance(obj, dict):
        if page is None and not wikis.has_local_followers(db, signer):
            return                               # nobody here asked for it
        try:
            remote.store_page(db, signer, obj)
        except FetchError as e:
            raise Ignored(f"can't use the page: {e}") from None
