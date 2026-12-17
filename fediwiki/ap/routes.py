"""Addresses other servers use. Those shared with people's browsers (/w/…, /u/…) are in web/routes.py."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .. import __version__, directory, forks, pages, signups, urls, wikis
from ..accounts import instance_keys
from ..config import settings
from ..db import SessionLocal
from ..models import Comment, Edit, Follow, Page, Revision, User, Wiki

from . import CONTENT_TYPE, id_of, iso, outbound, serialize
from .inbox import Ignored, handle
from .remote import FetchError, fetch, find_actor, get_actor, heard_from, is_blocked
from .signatures import SignatureError, verify_request

log = logging.getLogger("fediwiki.inbox")
router = APIRouter()

MAX_BODY = 4_000_000
PAGE_SIZE = 100


class APResponse(JSONResponse):
    media_type = CONTENT_TYPE


def ap(obj: dict, status: int = 200) -> APResponse:
    return APResponse(serialize.with_context(obj), status_code=status, headers={"Vary": "Accept"})


def tombstone(ap_id: str) -> APResponse:
    return ap({"id": ap_id, "type": "Tombstone"}, 410)


# ---- finding things ---------------------------------------------------------------------------------


@router.get("/.well-known/webfinger")
def webfinger(resource: str = ""):
    name = ""
    if resource.startswith("acct:"):
        name, _, domain = resource[5:].lstrip("@!").rpartition("@")
        if domain.lower() != settings.domain:
            raise HTTPException(404, "Not on this server")
    elif urls.is_local(resource):
        name = resource.rstrip("/").rsplit("/", 1)[-1]
    name = name.lower()
    with SessionLocal() as db:
        if name == "actor":                   # the server itself. Mastodon looks it up before it answers what we ask
            ap_id = urls.instance_actor()
        else:
            target = (db.scalar(select(User).where(User.local, User.username == name, User.deleted.is_(False)))
                      or db.scalar(select(Wiki).where(Wiki.local, Wiki.name == name, Wiki.deleted.is_(False))))
            if target is None:
                raise HTTPException(404, "Nobody here by that name")
            ap_id = target.ap_id
        return JSONResponse({
            "subject": f"acct:{name}@{settings.domain}", "aliases": [ap_id],
            "links": [{"rel": "http://webfinger.net/rel/profile-page", "type": "text/html", "href": ap_id},
                      {"rel": "self", "type": CONTENT_TYPE, "href": ap_id}],
        }, media_type="application/jrd+json")


@router.get("/.well-known/nodeinfo")
def nodeinfo_links():
    return {"links": [{"rel": "http://nodeinfo.diaspora.software/ns/schema/2.1", "href": f"{urls.base()}/nodeinfo/2.1"}]}


@router.get("/nodeinfo/2.1")
def nodeinfo():
    with SessionLocal() as db:
        def count(*where):
            return db.scalar(select(func.count()).where(*where)) or 0
        users = count(User.local, User.is_bot.is_(False), User.deleted.is_(False))
        here = select(Wiki.id).where(Wiki.local, Wiki.deleted.is_(False))
        n_pages = count(Page.wiki_id.in_(here), Page.deleted.is_(False))
        n_wikis = count(Wiki.local, Wiki.deleted.is_(False))
    return {"version": "2.1", "software": {"name": "fediwiki", "version": __version__}, "protocols": ["activitypub"],
            "services": {"inbound": [], "outbound": []}, "openRegistrations": signups.mode(db) != "closed",
            "usage": {"users": {"total": users}, "localPosts": n_pages},
            "metadata": {"nodeName": settings.name, "subwikis": n_wikis}}


@router.get("/actor")
def server_actor():
    with SessionLocal() as db:
        return ap(serialize.instance_actor(instance_keys(db)[1]))


@router.get("/ap/directory")
def server_directory(page: int | None = None):
    """The subwikis here that may be listed."""
    with SessionLocal() as db:
        rows, start = directory.here(db), PAGE_SIZE * (max(page or 1, 1) - 1)
        items = [serialize.listing(*row) for row in rows[start:start + PAGE_SIZE]] if page else []
        return APResponse(serialize.collection(f"{urls.base()}/ap/directory", items, len(rows), page, PAGE_SIZE))


# ---- subwikis -----------------------------------------------------------------------------------------------


def _wiki(db, name: str) -> Wiki:
    wiki = db.scalar(select(Wiki).where(Wiki.local, Wiki.name == name))
    if wiki is None:
        raise HTTPException(404, "There's no such subwiki here")
    if wiki.deleted:
        raise HTTPException(410, "This subwiki has been deleted")
    return wiki


@router.get("/ap/w/{name}/pages")
def wiki_pages(name: str, title: str | None = None, page: int | None = None):
    """All pages, or with ?title=, the one with that title (or that used to have it)."""
    with SessionLocal() as db:
        wiki = _wiki(db, name)
        if title is not None:
            found = pages.find(db, wiki, title)
            if found is None:
                raise HTTPException(404, "There's no such page")
            return ap(serialize.page_object(db, found))
        where = (Page.wiki_id == wiki.id, Page.deleted.is_(False))
        rows = db.scalars(select(Page).where(*where).order_by(Page.id).limit(PAGE_SIZE)
                          .offset(PAGE_SIZE * (max(page or 1, 1) - 1)))
        items = [{"id": p.ap_id, "type": "Article", "name": p.title, "url": pages.home_url(p),
                  "revisionNumber": p.revision_number, "updated": iso(p.updated_at)} for p in rows]
        total = db.scalar(select(func.count()).select_from(Page).where(*where)) or 0
        return APResponse(serialize.collection(wiki.pages_url, items, total, page, PAGE_SIZE))


@router.get("/ap/w/{name}/outbox")
def wiki_outbox(name: str, page: int | None = None):
    """The latest pages, as the activities that announced them."""
    with SessionLocal() as db:
        wiki = _wiki(db, name)
        where = (Page.wiki_id == wiki.id, Page.deleted.is_(False))
        total = db.scalar(select(func.count()).select_from(Page).where(*where)) or 0
        items, size = [], 20
        for p in db.scalars(select(Page).where(*where).order_by(Page.id.desc()).limit(size)
                            .offset(size * (max(page or 1, 1) - 1))):
            create = outbound.page_activity(db, p, "Create")
            create["id"] = f"{p.ap_id}#create"
            items.append({"id": f"{p.ap_id}#announce", "type": "Announce", "actor": wiki.ap_id,
                          "published": iso(p.created_at), "object": create})
        return APResponse(serialize.collection(f"{urls.base()}/ap/w/{name}/outbox", items, total, page, size))


@router.get("/ap/w/{name}/followers")
def wiki_followers(name: str):
    """How many, but not who."""
    with SessionLocal() as db:
        wiki = _wiki(db, name)
        n = db.scalar(select(func.count()).select_from(Follow).where(Follow.wiki_id == wiki.id, Follow.accepted)) or 0
        return ap({"id": wiki.followers_url, "type": "OrderedCollection", "totalItems": n, "orderedItems": []})


@router.get("/ap/u/{name}/outbox")
def user_outbox(name: str):
    return ap({"id": f"{urls.base()}/ap/u/{name}/outbox", "type": "OrderedCollection", "totalItems": 0,
               "orderedItems": []})


# ---- pages, revisions and edits -------------------------------------------------------------------------------


def page_response(db, page: Page | None) -> Response:
    if page is None or not page.wiki.local or page.revision is None:
        raise HTTPException(404, "There's no such page")
    if page.deleted or page.wiki.deleted:
        return tombstone(page.ap_id)
    return ap(serialize.page_object(db, page))


@router.get("/page/{page_id}/revisions")
def page_revisions(page_id: int, page: int | None = None):
    with SessionLocal() as db:
        found = db.get(Page, page_id)
        if found is None or not found.wiki.local:
            raise HTTPException(404, "There's no such page")
        if found.deleted or found.wiki.deleted:
            return tombstone(f"{found.ap_id}/revisions")
        rows = db.scalars(select(Revision).where(Revision.page_id == found.id).order_by(Revision.number.desc())
                          .limit(PAGE_SIZE).offset(PAGE_SIZE * (max(page or 1, 1) - 1)))
        items = [serialize.revision_object(r, with_source=False) for r in rows] if page else []
        return APResponse(serialize.collection(f"{found.ap_id}/revisions", items, found.revision_number, page, PAGE_SIZE))


def revision_response(db, revision: Revision | None) -> Response:
    if revision is None or not revision.page.wiki.local:
        raise HTTPException(404, "There's no such revision")
    if revision.page.deleted or revision.page.wiki.deleted:
        return tombstone(revision.ap_id)
    return ap(serialize.revision_object(revision))


@router.get("/page/{page_id}/comments")
def page_comments(page_id: int, page: int | None = None):
    """What's on a page's talk page, oldest first."""
    with SessionLocal() as db:
        found = db.get(Page, page_id)
        if found is None or not found.wiki.local:
            raise HTTPException(404, "There's no such page")
        if found.deleted or found.wiki.deleted:
            return tombstone(f"{found.ap_id}/comments")
        where = (Comment.page_id == found.id, Comment.status == "shown")
        rows = db.scalars(select(Comment).where(*where).order_by(Comment.published_at, Comment.id).limit(PAGE_SIZE)
                          .offset(PAGE_SIZE * (max(page or 1, 1) - 1)))
        items = [serialize.note_object(db, c) for c in rows] if page else []
        total = db.scalar(select(func.count()).select_from(Comment).where(*where)) or 0
        return APResponse(serialize.collection(f"{found.ap_id}/comments", items, total, page, PAGE_SIZE))


@router.get("/page/{page_id}/forks")
def page_forks(page_id: int, page: int | None = None):
    """The forks of a page that its moderators let it list."""
    with SessionLocal() as db:
        found = db.get(Page, page_id)
        if found is None or not found.wiki.local:
            raise HTTPException(404, "There's no such page")
        if found.deleted or found.wiki.deleted:
            return tombstone(f"{found.ap_id}/forks")
        rows = forks.shown(db, found)
        start = PAGE_SIZE * (max(page or 1, 1) - 1)
        items = [serialize.fork_item(v) for v in rows[start:start + PAGE_SIZE]] if page else []
        return APResponse(serialize.collection(f"{found.ap_id}/forks", items, len(rows), page, PAGE_SIZE))


@router.get("/files/{name}/")
def wiki_files(name: str, page: int | None = None):
    """A subwiki's pictures, with their credits."""
    with SessionLocal() as db:
        wiki = _wiki(db, name)
        rows, start = wikis.files(db, wiki), PAGE_SIZE * (max(page or 1, 1) - 1)
        items = [serialize.picture_object(wiki, f) for f in rows[start:start + PAGE_SIZE]] if page else []
        return APResponse(serialize.collection(wiki.files_url, items, len(rows), page, PAGE_SIZE))


def comment_response(db, comment: Comment | None) -> Response:
    """A comment with its address here. Public once the subwiki shows it."""
    if comment is None or comment.status not in ("shown", "removed"):
        raise HTTPException(404, "There's no such comment")
    if comment.status == "removed" or comment.page.deleted:
        return tombstone(comment.ap_id)
    return ap(serialize.note_object(db, comment))


def edit_response(db, token: str) -> Response:
    """An edit made here. Public once it's been accepted, so others can check who made it."""
    edit = db.scalar(select(Edit).where(Edit.ap_id == f"{urls.base()}/edit/{token}"))
    if edit is None or edit.status != "accepted":
        raise HTTPException(404, "There's no such edit")
    if edit.revision is not None and edit.revision.hidden:
        return tombstone(edit.ap_id)
    return ap(serialize.edit_object(edit))


# ---- inboxes ----------------------------------------------------------------------------------------------------


def _key_owner(db, key_id: str, refresh: bool) -> User | Wiki:
    ap_id = key_id.split("#", 1)[0]
    actor = find_actor(db, ap_id)
    if actor is not None and actor.public_key_pem and not refresh:
        return actor
    try:
        return get_actor(db, ap_id, refresh=True)
    except FetchError:
        owner = id_of(fetch(db, key_id).get("owner"))        # some servers give keys an address of their own
        if not owner or urls.host_of(owner) != urls.host_of(key_id):
            raise
        return get_actor(db, owner, refresh=True)


def _receive(method: str, path: str, headers, body: bytes, activity: dict) -> int:
    actor_id = id_of(activity.get("actor"))
    if not actor_id:
        return 400
    for attempt in range(3):
        with SessionLocal() as db:
            try:
                return _receive_once(db, method, path, headers, body, activity, actor_id)
            except IntegrityError:
                # The same thing arrived twice at once, and the other one was first. Look again.
                db.rollback()
                if attempt == 2:
                    raise
    return 500


def _receive_once(db, method: str, path: str, headers, body: bytes, activity: dict, actor_id: str) -> int:
    if is_blocked(db, actor_id):
        return 403
    if activity.get("type") == "Delete" and id_of(activity.get("object")) == actor_id and find_actor(db, actor_id) is None:
        return 202                        # an account we never heard of; its key is gone too
    owner: list[User | Wiki] = []

    def key(key_id: str, refresh: bool) -> str | None:
        try:
            owner[:] = [_key_owner(db, key_id, refresh)]
            db.commit()
            return owner[0].public_key_pem
        except FetchError as e:
            log.info("can't get the key %s: %s", key_id, e)
            return None
    try:
        verify_request(method, path, headers, body, key)
    except SignatureError as e:
        log.info("turned away a message from %s: %s", actor_id, e)
        return 401
    if owner[0].local:
        return 400
    heard_from(actor_id)
    try:
        handle(db, activity, owner[0])
    except Ignored as e:
        db.rollback()
        log.info("ignored %s from %s: %s", activity.get("type"), actor_id, e)
        return e.status
    except FetchError as e:
        db.rollback()
        log.info("couldn't use %s from %s: %s", activity.get("type"), actor_id, e)
    return 202


async def inbox(request: Request) -> Response:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return Response(status_code=413)
    try:
        activity = json.loads(body)
    except ValueError:
        return Response("not JSON", status_code=400)
    if not isinstance(activity, dict):
        return Response("not an object", status_code=400)
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return Response(status_code=await run_in_threadpool(_receive, request.method, path, request.headers, body, activity))


for _path in ("/inbox", "/ap/u/{name}/inbox", "/ap/w/{name}/inbox"):
    router.add_api_route(_path, inbox, methods=["POST"])
