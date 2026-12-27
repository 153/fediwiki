"""Turning what this server holds into ActivityPub objects."""

from __future__ import annotations

import html
from datetime import datetime
from urllib.parse import quote

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import comments, pages, urls
from ..accounts import wikibot
from ..config import settings
from ..lang import using
from ..models import Comment, Edit, File, Message, Page, PictureOffer, Revision, User, Version, Wiki
from ..wikitext import is_template, lines_html
from . import CONTEXT, PUBLIC, iso

MARKDOWN = "text/markdown"


def with_context(obj: dict) -> dict:
    return {"@context": CONTEXT, **obj}


def _key(ap_id: str, pem: str | None) -> dict:
    return {"id": f"{ap_id}#main-key", "owner": ap_id, "publicKeyPem": pem}


def user_actor(user: User) -> dict:
    return {
        **({"anonymous": True} if user.anonymous else {}),
        "id": user.ap_id,
        "type": "Service" if user.is_bot else "Person",
        "preferredUsername": user.username,
        "name": user.display_name or user.username,
        "summary": lines_html(user.bio),
        "url": user.url,
        "inbox": user.inbox,
        "outbox": f"{urls.base()}/ap/u/{user.username}/outbox",
        "endpoints": {"sharedInbox": user.shared_inbox},
        "published": iso(user.created_at),
        "publicKey": _key(user.ap_id, user.public_key_pem),
    }


def instance_actor(public_key: str) -> dict:
    ap_id = urls.instance_actor()
    return {"id": ap_id, "type": "Application", "preferredUsername": "actor", "inbox": urls.shared_inbox(),
            "outbox": f"{urls.base()}/ap/u/actor/outbox", "url": urls.base(), "publicKey": _key(ap_id, public_key)}


def wiki_actor(wiki: Wiki) -> dict:
    actor = {
        "id": wiki.ap_id,
        "type": "Group",
        "preferredUsername": wiki.name,
        "name": wiki.title,
        "summary": html.escape(wiki.description),
        "contentLanguage": wiki.language or None,
        "url": wiki.url,
        "inbox": wiki.inbox,
        "outbox": f"{urls.base()}/ap/w/{wiki.name}/outbox",
        "followers": wiki.followers_url,
        "endpoints": {"sharedInbox": wiki.shared_inbox},
        "published": iso(wiki.created_at),
        "publicKey": _key(wiki.ap_id, wiki.public_key_pem),
        "postingRestrictedToMods": True,
        "wikiProtocol": wiki.protocol,
        "editPolicy": wiki.edit_policy,
        "renamePolicy": wiki.rename_policy,
        "license": wiki.license,
        "maxSourceBytes": wiki.max_source_bytes,
        "pages": wiki.pages_url,
        "files": wiki.files_url,
        "maxPictureBytes": settings.upload_max_mb * 1_000_000 or None,
        "commentPolicy": wiki.comment_policy,
        "anonymousEdits": wiki.anonymous_edits,
        "accent": wiki.accent or None,
        "menu": source_of(wiki.menu) if wiki.menu else None,
        "css": wiki.css or None,
        "directory": f"{urls.base()}/ap/directory",
        "movedTo": wiki.moved_to,
        "icon": {"type": "Image", "mediaType": "image/png", "url": wiki.logo_url} if wiki.logo_url else None,
    }
    return {k: v for k, v in actor.items() if v is not None}


def listing(wiki: Wiki, count: int, updated: datetime) -> dict:
    """A subwiki in the directory."""
    return {"id": wiki.ap_id, "type": "Group", "preferredUsername": wiki.name, "name": wiki.title,
            "summary": html.escape(wiki.description), "url": wiki.url, "pageCount": count, "updated": iso(updated),
            **({"contentLanguage": wiki.language} if wiki.language else {})}


def source_of(text: str | None) -> dict:
    return {"content": text, "mediaType": MARKDOWN}


def revision_object(revision: Revision, with_source: bool = True) -> dict:
    page = revision.page
    obj = {
        "id": revision.ap_id,
        "type": "Revision",
        "page": page.ap_id,
        "audience": page.wiki.ap_id,
        "revisionNumber": revision.number,
        "previousRevision": revision.previous_ap_id,
        "attributedTo": revision.author.ap_id,
        "acceptedBy": revision.accepted_by,
        "edit": revision.edit_ap_id,
        "merged": revision.merged,
        "name": page.title if revision.hidden else revision.title,
        "source": source_of(revision.source) if with_source and revision.source is not None and not revision.hidden else None,
        "sourceDigest": revision.digest,
        "summary": None if revision.hidden else revision.summary or None,
        "minor": revision.minor or None,
        "hidden": revision.hidden or None,
        "license": revision.license,
        "restoredFrom": revision.restored_from,
        "published": iso(revision.published_at),
    }
    return {k: v for k, v in obj.items() if v is not None}


def origin(page: Page) -> dict:
    """What a fork says about the page it was made from."""
    if not page.fork_of:
        return {}
    return {"forkedFrom": {"id": page.fork_of, "type": "Article", "name": page.fork_title,
                           "wikiAddress": f"!{page.fork_wiki}", "revisionNumber": page.fork_number},
            "forkedRevision": page.fork_revision}


def fork_item(version: Version) -> dict:
    return {"id": version.ap_id, "type": "Article", "name": version.title, "wikiAddress": f"!{version.wiki}"}


def picture_object(wiki: Wiki, file: File) -> dict:
    return {"type": "Image", "name": file.name, "url": f"{wiki.files_url}{quote(file.name)}", "mediaType": file.media_type,
            "credit": file.credit, "uploader": file.uploader, "published": iso(file.created_at)}


def offered_picture(offer: PictureOffer) -> dict:
    """A picture that someone here sends to a subwiki on another server."""
    obj = {
        "id": offer.ap_id,
        "type": "Image",
        "attributedTo": offer.author.ap_id,
        "audience": offer.wiki.ap_id,
        "name": offer.name,
        "url": offer.url,
        "mediaType": offer.media_type,
        "pictureDigest": offer.digest,
        "credit": offer.credit,
        "replaces": offer.replaces,
        "published": iso(offer.published_at),
    }
    return {k: v for k, v in obj.items() if v is not None}


def page_object(db: Session, page: Page) -> dict:
    wiki, revision = page.wiki, page.revision
    with using(wiki.language):
        content = pages.rendered(db, wiki, revision.source, absolute=True, title=page.title).html
    templates = [{"id": t.ap_id, "type": "Article", "name": t.title, "currentRevision": t.revision.ap_id}
                 for t in pages.template_pages(db, page) if t.revision]
    return {
        **origin(page),
        **({"templates": templates} if templates else {}),
        **({"nameMap": {wiki.language: page.title}} if wiki.language else {}),       # says the language, also to other software
        "id": page.ap_id,
        "type": "Article",
        "name": page.title,
        "attributedTo": wikibot(db).ap_id,
        "audience": wiki.ap_id,
        # A template is nothing to read by itself. Lemmy would make a post of it if it were addressed to everyone.
        "to": [wiki.ap_id] if is_template(page.title) else [wiki.ap_id, PUBLIC],
        "cc": [wiki.followers_url],
        "url": pages.home_url(page),
        "content": content,
        "mediaType": "text/html",
        "source": source_of(revision.source),
        "license": revision.license,
        # The whole revision, but for its text, which is the page's.
        "currentRevision": revision_object(revision, with_source=False),
        "revisionNumber": page.revision_number,
        "revisions": f"{page.ap_id}/revisions",
        "protected": page.protected,
        "oldTitles": [a.title for a in pages.old_titles(db, page)],
        "replies": f"{page.ap_id}/comments",
        "forks": f"{page.ap_id}/forks",
        "commentsEnabled": wiki.comment_policy == "anyone",
        "published": iso(page.created_at),
        "updated": iso(page.updated_at),
    }


def edit_object(edit: Edit) -> dict:
    obj = {
        "id": edit.ap_id,
        "type": "Edit",
        "attributedTo": edit.credited.ap_id,
        "audience": edit.wiki.ap_id,
        "page": edit.page_ap_id,
        "baseRevision": edit.base_ap_id,
        "name": edit.title,
        "source": source_of(edit.source),
        "sourceDigest": edit.digest,
        "summary": edit.summary or None,
        "license": edit.license,
        "minor": edit.minor or None,
        "revertTo": edit.revert_to,
        "replaces": edit.replaces,
        "published": iso(edit.published_at),
    }
    return {k: v for k, v in obj.items() if v is not None}


def people_outside(db: Session, comment: Comment) -> list[User]:
    """Those from other software in the same topic. Their servers only show them an answer that mentions them."""
    if comment.topic is None or comment.outside or comment.page.wiki.comment_policy != "anyone":
        return []
    return list(db.scalars(select(User).where(User.id.in_(select(Comment.author_id).where(
        Comment.outside, or_(Comment.id == comment.topic_id, Comment.topic_id == comment.topic_id))),
        User.local.is_(False), User.deleted.is_(False)).order_by(User.id)))


def note_object(db: Session, comment: Comment) -> dict:
    page, wiki, people = comment.page, comment.page.wiki, people_outside(db, comment)
    people += [who for who in comments.mentioned(db, comment) if who not in people]
    obj = {
        "id": comment.ap_id,
        "type": "Note",
        "attributedTo": comment.author.ap_id,
        "audience": wiki.ap_id,
        "page": page.ap_id,
        "inReplyTo": comment.topic.ap_id if comment.topic else page.ap_id,
        "to": [wiki.ap_id, PUBLIC],
        "cc": [wiki.followers_url, *(p.ap_id for p in people)],
        "tag": [{"type": "Mention", "href": p.ap_id, "name": f"@{p.username}@{p.domain}"} for p in people] or None,
        "name": comment.title or None,
        "content": comments.rendered(db, comment, absolute=True).html,
        "mediaType": "text/html",
        "source": source_of(comment.source),
        "license": comment.license or None,
        # False: someone's post on other software, which the subwiki took as a comment.
        "wikiComment": not comment.outside,
        "published": iso(comment.published_at),
    }
    return {k: v for k, v in obj.items() if v is not None}


def message_object(message: Message, reply_to: str | None) -> dict:
    """The plainest private post there is. Other software needs the mention, to see who it's for."""
    to = message.other
    mention = f'<a href="{html.escape(to.url or to.ap_id)}" class="u-url mention">@{html.escape(to.username)}</a> '
    obj = {
        "id": message.ap_id,
        "type": "Note",
        "attributedTo": message.owner.ap_id,
        "to": [to.ap_id],
        "tag": [{"type": "Mention", "href": to.ap_id, "name": f"@{to.username}@{to.domain}"}],
        "inReplyTo": reply_to,
        "content": lines_html(message.text).replace("<p>", f"<p>{mention}", 1),
        "mediaType": "text/html",
        "source": {"content": message.text, "mediaType": "text/plain"},
        "published": iso(message.published_at),
    }
    return {k: v for k, v in obj.items() if v is not None}


def collection(ap_id: str, items: list, total: int, page: int | None, size: int) -> dict:
    """An OrderedCollection, or with `page`, that page of it. `items` are that page's."""
    if page is None:
        return with_context({"id": ap_id, "type": "OrderedCollection", "totalItems": total,
                             "first": f"{ap_id}?page=1"})
    obj = {"id": f"{ap_id}?page={page}", "type": "OrderedCollectionPage", "partOf": ap_id, "totalItems": total,
           "orderedItems": items}
    if page * size < total:
        obj["next"] = f"{ap_id}?page={page + 1}"
    return with_context(obj)
