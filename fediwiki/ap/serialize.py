"""Turning what this server holds into ActivityPub objects."""

from __future__ import annotations

import html

from sqlalchemy.orm import Session

from .. import pages, urls
from ..accounts import wikibot
from ..models import Comment, Edit, Page, Revision, User, Wiki
from . import CONTEXT, PUBLIC, iso

MARKDOWN = "text/markdown"


def with_context(obj: dict) -> dict:
    return {"@context": CONTEXT, **obj}


def _key(ap_id: str, pem: str | None) -> dict:
    return {"id": f"{ap_id}#main-key", "owner": ap_id, "publicKeyPem": pem}


def user_actor(user: User) -> dict:
    return {
        "id": user.ap_id,
        "type": "Service" if user.is_bot else "Person",
        "preferredUsername": user.username,
        "name": user.display_name or user.username,
        "summary": html.escape(user.bio),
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
        "license": wiki.license,
        "maxSourceBytes": wiki.max_source_bytes,
        "pages": wiki.pages_url,
        "files": wiki.files_url,
        "commentPolicy": wiki.comment_policy,
        "accent": wiki.accent or None,
        "menu": source_of(wiki.menu) if wiki.menu else None,
        "icon": {"type": "Image", "mediaType": "image/png", "url": wiki.logo_url} if wiki.logo_url else None,
    }
    return {k: v for k, v in actor.items() if v is not None}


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
        "name": revision.title,
        "source": source_of(revision.source) if with_source else None,
        "sourceDigest": revision.digest,
        "summary": revision.summary or None,
        "license": revision.license,
        "restoredFrom": revision.restored_from,
        "published": iso(revision.published_at),
    }
    return {k: v for k, v in obj.items() if v is not None}


def page_object(db: Session, page: Page) -> dict:
    wiki, revision = page.wiki, page.revision
    return {
        "id": page.ap_id,
        "type": "Article",
        "name": page.title,
        "attributedTo": wikibot(db).ap_id,
        "audience": wiki.ap_id,
        "to": [wiki.ap_id, PUBLIC],
        "cc": [wiki.followers_url],
        "url": pages.home_url(page),
        "content": pages.rendered(db, wiki, revision.source, absolute=True).html,
        "mediaType": "text/html",
        "source": source_of(revision.source),
        "license": revision.license,
        # The whole revision, but for its text, which is the page's.
        "currentRevision": revision_object(revision, with_source=False),
        "revisionNumber": page.revision_number,
        "revisions": f"{page.ap_id}/revisions",
        "protected": page.protected,
        "replies": f"{page.ap_id}/comments",
        "commentsEnabled": wiki.comment_policy == "anyone",
        "published": iso(page.created_at),
        "updated": iso(page.updated_at),
    }


def edit_object(edit: Edit) -> dict:
    obj = {
        "id": edit.ap_id,
        "type": "Edit",
        "attributedTo": edit.author.ap_id,
        "audience": edit.wiki.ap_id,
        "page": edit.page_ap_id,
        "baseRevision": edit.base_ap_id,
        "name": edit.title,
        "source": source_of(edit.source),
        "sourceDigest": edit.digest,
        "summary": edit.summary or None,
        "license": edit.license,
        "revertTo": edit.revert_to,
        "replaces": edit.replaces,
        "published": iso(edit.published_at),
    }
    return {k: v for k, v in obj.items() if v is not None}


def note_object(db: Session, comment: Comment) -> dict:
    page, wiki = comment.page, comment.page.wiki
    obj = {
        "id": comment.ap_id,
        "type": "Note",
        "attributedTo": comment.author.ap_id,
        "audience": wiki.ap_id,
        "page": page.ap_id,
        "inReplyTo": comment.topic.ap_id if comment.topic else page.ap_id,
        "to": [wiki.ap_id, PUBLIC],
        "cc": [wiki.followers_url],
        "name": comment.title or None,
        "content": pages.rendered(db, wiki, comment.source, absolute=True, category_lines=False).html,
        "mediaType": "text/html",
        "source": source_of(comment.source),
        "license": comment.license or None,
        # False: someone's post on other software, which the subwiki took as a comment.
        "wikiComment": not comment.outside,
        "published": iso(comment.published_at),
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
