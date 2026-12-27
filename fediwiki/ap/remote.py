"""Fetching things from other servers, and keeping copies of their people, subwikis and pages.

An object is only ever believed if it came from the server its id is on: either fetched from
there, or in a message signed by the subwiki that owns it.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import logging
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import alerts, pages, urls, wikis
from ..accounts import find_handle, instance_keys
from ..config import settings
from ..db import SessionLocal
from ..lang import written_in
from ..models import BlockedServer, Comment, Edit, Follow, Page, Revision, User, Wiki, utcnow
from ..wikitext import (DOMAIN_RE, WIKI_NAME_RE, TitleError, block_text, clean_line, clean_lines, clean_title, digest,
                        is_template, parse_wiki_address, plain_text, title_key)
from . import ACCEPT, as_list, id_of, parse_time, text_of
from .signatures import sign_request

log = logging.getLogger("fediwiki.remote")

MAX_RESPONSE = 3_000_000
MAX_WAIT = 60                       # seconds
MAX_SOURCE = 2_000_000              # the most text we'll keep for one page, whatever its server allows
ACTOR_REFRESH = timedelta(days=1)
PAGE_REFRESH = timedelta(minutes=5)          # for subwikis nobody here follows
FOLLOWED_REFRESH = timedelta(days=1)         # those we follow tell us about changes
USER_TYPES = {"Person", "Service", "Application", "Organization"}
MAX_BACKFILL = 1000
MAX_COMMENTS = 5000


class FetchError(Exception):
    """`gone`: the server answered that it has no such thing."""

    def __init__(self, message: str, gone: bool = False):
        super().__init__(message)
        self.gone = gone


def _retried(work):
    """Two people may open the same new thing at once. Whoever stores it second looks again."""
    @functools.wraps(work)
    def wrapper(db: Session, *args, **kwargs):
        for _ in range(4):
            try:
                return work(db, *args, **kwargs)
            except IntegrityError:
                db.rollback()
        raise FetchError("too many people are opening this at once")
    return wrapper


# ---- safety ----------------------------------------------------------------------------------


def is_blocked(db: Session, url_or_domain: str) -> bool:
    host = url_or_domain if "://" not in url_or_domain else urls.host_of(url_or_domain)
    host = host.lower().split(":")[0]
    return any(host == d or host.endswith("." + d) for d in db.scalars(select(BlockedServer.domain)))


def _check_url(request: httpx.Request) -> None:
    """Refuse addresses inside our own network. Runs for every request, redirects included."""
    parts = urlsplit(str(request.url))
    if settings.allow_private:
        return
    if parts.scheme != "https":
        raise FetchError(f"refusing an address that isn't https: {request.url}")
    try:
        infos = socket.getaddrinfo(parts.hostname or "", parts.port or 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as e:
        raise httpx.ConnectError(f"can't find {parts.hostname}: {e}") from None
    if any(not ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in infos):
        raise FetchError(f"refusing to connect to a private address ({parts.hostname})")


_client: httpx.Client | None = None
_client_lock = threading.Lock()


def client() -> httpx.Client:
    global _client
    with _client_lock:
        if _client is None:
            from .. import __version__
            _client = httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=True, max_redirects=3,
                                   headers={"User-Agent": f"fediwiki/{__version__} (+{settings.base_url})"},
                                   event_hooks={"request": [_check_url]})
        return _client


# Servers that just couldn't be reached, and until when not to make another reader wait for them.
_down: dict[str, float] = {}


def reachable(domain: str) -> bool:
    return _down.get(domain, 0) < time.monotonic()


def heard_from(url: str) -> None:
    _down.pop(urls.host_of(url), None)


def _get(url: str, headers: dict, params: dict | None = None, limit: int = MAX_RESPONSE) -> tuple[httpx.Response, bytes]:
    """GET, reading no more than `limit` bytes, for no longer than MAX_WAIT."""
    end = time.monotonic() + MAX_WAIT
    try:
        with client().stream("GET", url, headers=headers, params=params) as resp:
            heard_from(url)
            if resp.status_code >= 400:
                raise FetchError(f"{url}: HTTP {resp.status_code}", gone=resp.status_code in (404, 410))
            body = b""
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > limit:
                    raise FetchError(f"{url}: the answer is too large")
                if time.monotonic() > end:
                    raise FetchError(f"{urls.host_of(url)} is too slow")
            return resp, body
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        log.info("couldn't get %s: %s: %s", url, type(e).__name__, e)
        _down[urls.host_of(url)] = time.monotonic() + 60
        raise FetchError(f"{urls.host_of(url)} couldn't be reached") from None


def _json(url: str, body: bytes) -> dict:
    try:
        data = json.loads(body)
    except ValueError:
        raise FetchError(f"{url}: not JSON") from None
    if not isinstance(data, dict):
        raise FetchError(f"{url}: not an object")
    return data


def fetch(db: Session, url: str) -> dict:
    """Get an ActivityPub object. Ends the caller's transaction, so nothing's locked while we wait."""
    if urls.is_local(url):
        raise FetchError(f"{url} is on this server")
    if is_blocked(db, url):
        raise FetchError(f"{urls.host_of(url)} is blocked here")
    private, _ = instance_keys(db)
    db.commit()
    headers = sign_request("GET", url, f"{urls.instance_actor()}#main-key", private, extra_headers={"Accept": ACCEPT})
    resp, body = _get(url, headers)
    data = _json(url, body)
    if data.get("id") is not None and (not isinstance(data["id"], str)
                                       or urls.host_of(data["id"]) != urls.host_of(str(resp.url))):
        raise FetchError(f"{url}: its id is on another server")
    return data


def webfinger(db: Session, name: str, domain: str) -> str:
    """The id of name@domain."""
    if is_blocked(db, domain):
        raise FetchError(f"{domain} is blocked here")
    db.commit()
    error = FetchError(f"can't find {name}@{domain}")
    # In testing, http goes first: a failed https attempt would mark the server as down for everyone.
    for scheme in ("http", "https") if settings.allow_private else ("https",):
        url = f"{scheme}://{domain}/.well-known/webfinger"
        try:
            _, body = _get(url, {"Accept": "application/jrd+json, application/json"},
                           {"resource": f"acct:{name}@{domain}"})
            for link in as_list(_json(url, body).get("links")):
                if isinstance(link, dict) and link.get("rel") == "self" and "json" in text_of(link.get("type")) \
                        and isinstance(link.get("href"), str):
                    return link["href"]
        except FetchError as e:
            error = e
    raise error


# ---- people and subwikis ---------------------------------------------------------------------------


def _pem(data: dict) -> str | None:
    key = data.get("publicKey")
    key = key[0] if isinstance(key, list) and key else key
    pem = key.get("publicKeyPem") if isinstance(key, dict) else None
    return pem if isinstance(pem, str) else None


def _shared_inbox(data: dict) -> str | None:
    endpoints = data.get("endpoints")
    return _same_host(data, endpoints.get("sharedInbox")) if isinstance(endpoints, dict) else None


def _same_host(data: dict, value) -> str | None:
    """An address of the object's, if it's on the object's own server."""
    value = id_of(value)
    return value if value and urls.host_of(value) == urls.host_of(data["id"]) else None


def _web_url(data: dict, value) -> str | None:
    for v in as_list(value):
        v = v.get("href") if isinstance(v, dict) else v
        if isinstance(v, str) and v.startswith(("https://", "http://")) and len(v) < 2000:
            return v
    return data["id"]


def store_actor(db: Session, data: dict) -> User | Wiki:
    ap_id = data.get("id")
    if not isinstance(ap_id, str) or urls.is_local(ap_id) or not ap_id.startswith(("https://", "http://")):
        raise FetchError("not a usable actor")
    domain = urls.host_of(ap_id)
    name = clean_line(text_of(data.get("preferredUsername")) or ap_id.rstrip("/").rsplit("/", 1)[-1], 64)

    if data.get("type") == "Group":
        if not isinstance(data.get("wikiProtocol"), int):
            raise FetchError(f"!{name}@{domain} is a group on other software, not a subwiki")
        name = name.lower()
        license = data.get("license")
        if not WIKI_NAME_RE.fullmatch(name) or not DOMAIN_RE.fullmatch(domain) or not isinstance(license, str) \
                or not license.startswith(("https://", "http://")) or not _same_host(data, data.get("inbox")):
            raise FetchError(f"!{name}@{domain} isn't a subwiki this server can use")
        wiki = db.scalar(select(Wiki).where(Wiki.ap_id == ap_id))
        if wiki is None:
            if db.scalar(select(Wiki.id).where(Wiki.name == name, Wiki.domain == domain, Wiki.ap_id != ap_id)):
                raise FetchError(f"!{name}@{domain} isn't at the address it used to have")
            wiki = Wiki(ap_id=ap_id, name=name, domain=domain, local=False)
            db.add(wiki)
        wiki.title = clean_line(text_of(data.get("name")), 100) or name
        wiki.description = plain_text(text_of(data.get("summary")), 500)
        wiki.language = written_in(data.get("contentLanguage"))
        wiki.url, wiki.license = _web_url(data, data.get("url")), license
        wiki.protocol = data["wikiProtocol"]
        policy = data.get("editPolicy")
        wiki.edit_policy = policy if policy in wikis.POLICIES else "reviewNewcomers"
        policy = data.get("renamePolicy")
        wiki.rename_policy = policy if policy in wikis.RENAMERS else "editors"
        size = data.get("maxPictureBytes")
        wiki.max_picture_bytes = min(size, 1_000_000_000) if type(size) is int and size > 0 else None
        size = data.get("maxSourceBytes")
        wiki.max_source_bytes = min(size, MAX_SOURCE) if isinstance(size, int) and size > 0 else 500_000
        wiki.inbox, wiki.shared_inbox = data["inbox"], _shared_inbox(data)
        wiki.followers_url, wiki.pages_url = id_of(data.get("followers")), _same_host(data, data.get("pages"))
        wiki.files_url, wiki.directory_url = _same_host(data, data.get("files")), _same_host(data, data.get("directory"))
        if not data.get("movedTo"):
            wiki.moved_to = None                     # where it has moved is only believed once checked: see note_move
        wiki.comment_policy = {"wikis": "wikis", "anyone": "anyone"}.get(text_of(data.get("commentPolicy")))
        wiki.anonymous_edits = data.get("anonymousEdits") is True
        accent, menu, icon = text_of(data.get("accent")), _source({"source": data.get("menu")}) or "", data.get("icon")
        wiki.accent = accent if accent in wikis.ACCENTS else ""
        wiki.menu = menu if len(menu.encode("utf-8", "replace")) <= wikis.MAX_MENU else ""
        css = text_of(data.get("css"))
        wiki.css = css if wikis.safe_css(css) else ""
        wiki.logo_url = _same_host(data, icon.get("url")) if isinstance(icon, dict) else None
        wiki.public_key_pem, wiki.fetched_at, wiki.deleted = _pem(data), utcnow(), False
        db.flush()
        return wiki

    if data.get("type") in USER_TYPES:
        user = db.scalar(select(User).where(User.ap_id == ap_id))
        if user is None:
            clash = db.scalar(select(User).where(User.username == name, User.domain == domain))
            if clash is not None:              # an older account of that name, with another id
                clash.username = f"{clash.username}~{clash.id}"[:80]
                db.flush()
            user = User(ap_id=ap_id, username=name, domain=domain, local=False)
            db.add(user)
        user.username = name
        user.display_name = clean_line(text_of(data.get("name")), 80) or None
        user.bio = clean_lines(block_text(text_of(data.get("summary"))), 500)
        user.url, user.inbox = _web_url(data, data.get("url")), _same_host(data, data.get("inbox"))
        user.shared_inbox, user.public_key_pem = _shared_inbox(data), _pem(data)
        user.is_bot, user.anonymous, user.fetched_at = data["type"] != "Person", data.get("anonymous") is True, utcnow()
        db.flush()
        return user
    raise FetchError(f"{ap_id} is neither a person nor a subwiki")


def find_actor(db: Session, ap_id: str) -> User | Wiki | None:
    return (db.scalar(select(User).where(User.ap_id == ap_id))
            or db.scalar(select(Wiki).where(Wiki.ap_id == ap_id)))


def get_actor(db: Session, ap_id: str, refresh: bool = False) -> User | Wiki:
    actor = find_actor(db, ap_id)
    if actor is not None and (actor.local or (isinstance(actor, User) and actor.deleted)):
        return actor
    if actor is not None and not refresh and actor.fetched_at and utcnow() - actor.fetched_at < ACTOR_REFRESH:
        return actor
    try:
        data = fetch(db, ap_id)
        actor = store_actor(db, data)
        if isinstance(actor, Wiki) and (target := id_of(data.get("movedTo"))):
            try:
                note_move(db, actor, target)
            except FetchError as e:
                log.info("%s says it moved to %s, but %s", ap_id, target, e)
        return actor
    except FetchError:
        if actor is not None and not refresh:
            return actor                  # their server may just be down
        raise


def note_move(db: Session, old: Wiki, target: str) -> None:
    """A subwiki says another one replaces it. If that one agrees, people here who follow the old one follow it instead."""
    if old.local or old.moved_to == target or target == old.ap_id:
        return
    db.commit()
    data = fetch(db, target)
    if data.get("id") != target or old.ap_id not in [id_of(a) for a in as_list(data.get("alsoKnownAs"))]:
        raise FetchError("that subwiki doesn't say it replaces this one")
    new = store_actor(db, data)
    if not isinstance(new, Wiki):
        raise FetchError("that isn't a subwiki")
    if data.get("movedTo"):
        raise FetchError("that one has moved on itself")
    old.moved_to = new.ap_id
    db.commit()
    for row in list(db.scalars(select(Follow).join(User, Follow.user_id == User.id).where(Follow.wiki_id == old.id, User.local))):
        wikis.follow(db, row.user, new)
        wikis.unfollow(db, row.user, old)


def user_or_stub(db: Session, ap_id: str) -> User:
    """Someone credited with an edit, even if their server can't be asked about them."""
    user = db.scalar(select(User).where(User.ap_id == ap_id))
    if user is not None:
        return user
    try:
        actor = get_actor(db, ap_id)
        if isinstance(actor, User):
            return actor
    except FetchError:
        pass
    return stub_user(db, ap_id)


def stub_user(db: Session, ap_id: str, name: str = "") -> User:
    """A record of someone by their id alone."""
    domain = urls.host_of(ap_id)
    name = clean_line(name, 64) or clean_line(ap_id.rstrip("/").rsplit("/", 1)[-1], 64) or "unknown"
    if db.scalar(select(User.id).where(User.username == name, User.domain == domain)):
        name = f"{name[:50]}~{digest(ap_id)[8:16]}"
    user = User(ap_id=ap_id, username=name, domain=domain, local=False, url=ap_id)
    db.add(user)
    db.flush()
    return user


@_retried
def get_wiki(db: Session, name: str, domain: str, refresh: bool = False) -> Wiki:
    """The subwiki !name@domain, asking its server if we don't know it or may be out of date."""
    wiki = db.scalar(select(Wiki).where(Wiki.name == name, Wiki.domain == domain))
    if domain == settings.domain:
        if wiki is None:
            raise FetchError(f"There's no subwiki called !{name} here.", gone=True)
        return wiki
    actor = get_actor(db, wiki.ap_id if wiki else webfinger(db, name, domain), refresh=refresh)
    if not isinstance(actor, Wiki):
        raise FetchError(f"{name}@{domain} is a person, not a subwiki")
    db.commit()
    return actor


@_retried
def find_person(db: Session, text: str) -> User:
    """Someone by their address, name@server, or that of their page."""
    text = text.strip()
    if text.startswith(("https://", "http://")):
        ap_id = text
    else:
        name, _, domain = text.lstrip("@").partition("@")
        domain = domain.lower()
        known = find_handle(db, text)
        if known is not None:
            ap_id = known.ap_id
        elif not domain or domain == settings.domain:
            raise FetchError("there's nobody by that name on this server", gone=True)
        elif not DOMAIN_RE.fullmatch(domain) or not name or len(text) > 300:
            raise FetchError("an address looks like name@example.com", gone=True)
        else:
            ap_id = webfinger(db, name, domain)
    if urls.is_local(ap_id):
        actor = find_actor(db, ap_id)
        if actor is None:
            raise FetchError("there's nobody by that name on this server", gone=True)
    else:
        actor = get_actor(db, ap_id)
    if not isinstance(actor, User):
        raise FetchError("that's a subwiki, not a person", gone=True)
    db.commit()
    return actor


@_retried
def find_by_text(db: Session, text: str) -> Wiki | Page | None:
    """What someone typed or pasted: !name@server, or the address of a subwiki or page."""
    text = text.strip()
    if text.startswith("!") and (address := parse_wiki_address(text)):
        return get_wiki(db, *address)
    if not text.startswith(("https://", "http://")) or urls.is_local(text):
        return None
    data = fetch(db, text.split("#")[0])
    if data.get("type") == "Article":
        wiki = get_actor(db, id_of(data.get("audience")) or "")
        if isinstance(wiki, Wiki):
            page = store_page(db, wiki, data)
            db.commit()
            return page
    elif data.get("type") == "Group":
        wiki = store_actor(db, data)
        db.commit()
        return wiki                                                                        # type: ignore[return-value]
    raise FetchError("That address isn't a subwiki or one of its pages")


# ---- pages and revisions ----------------------------------------------------------------------------


def _owned(wiki: Wiki, data) -> bool:
    """Whether an object says it's this subwiki's, and is on its server."""
    return (isinstance(data, dict) and isinstance(data.get("id"), str)
            and urls.host_of(data["id"]) == urls.host_of(wiki.ap_id) and id_of(data.get("audience")) == wiki.ap_id)


def _source(data: dict) -> str | None:
    source = data.get("source")
    text = source.get("content") if isinstance(source, dict) else None
    if not isinstance(text, str) or len(text.encode("utf-8", "replace")) > MAX_SOURCE:
        return None
    return text


def store_revision(db: Session, wiki: Wiki, data: dict, page: Page | None = None, text: str | None = None) -> Revision:
    """Keep a revision that came from the subwiki's server. `text`, if its source was given elsewhere."""
    if not _owned(wiki, data) or data.get("type") != "Revision":
        raise FetchError("that isn't one of the subwiki's revisions")
    page_id, number, author_id = id_of(data.get("page")), data.get("revisionNumber"), id_of(data.get("attributedTo"))
    if page is not None and page.ap_id != page_id:
        raise FetchError("the revision is another page's")
    source = _source(data) if text is None else text
    claimed = text_of(data.get("sourceDigest"))
    if source is not None and digest(source) != claimed:
        raise FetchError("the revision's text doesn't match its digest")
    revision, hidden = db.scalar(select(Revision).where(Revision.ap_id == data["id"])), data.get("hidden") is True
    if revision is not None:
        if hidden != revision.hidden:
            hide(revision, hidden)
        if revision.source is None and source is not None and revision.digest == claimed:
            revision.source = source
        return revision
    if not isinstance(number, int) or number < 1 or not author_id or not page_id:
        raise FetchError("the revision is incomplete")
    title = _title(data)
    if page is None:
        page = db.scalar(select(Page).where(Page.ap_id == page_id))
        if page is not None and page.wiki_id != wiki.id:
            raise FetchError("the revision's page is another subwiki's")
    author = user_or_stub(db, author_id)
    published = parse_time(data.get("published")) or utcnow()
    if page is None:
        page = Page(wiki_id=wiki.id, ap_id=page_id, title=title, title_key=title_key(title), created_at=published,
                    updated_at=published)
        page.wiki = wiki
        db.add(page)
        db.flush()
    restored = id_of(data.get("restoredFrom"))
    edit_id = id_of(data.get("edit")) or ""
    revision = Revision(page_id=page.id, ap_id=data["id"], number=number, previous_ap_id=id_of(data.get("previousRevision")),
                        author_id=author.id, accepted_by=id_of(data.get("acceptedBy")) or wiki.ap_id,
                        edit_ap_id=edit_id, minor=data.get("minor") is True, merged=data.get("merged") is True, title=title, source=source,
                        digest=claimed, summary=clean_line(text_of(data.get("summary")), 300),
                        license=text_of(data.get("license"), wiki.license), restored_from=restored,
                        published_at=min(published, utcnow()), hidden=hidden,
                        # Its own people are the subwiki's server's to speak for. Others are asked about later.
                        confirmed=True if urls.host_of(author.ap_id) == urls.host_of(wiki.ap_id) else
                        False if restored else None)
    revision.page, revision.author = page, author
    db.add(revision)
    db.flush()
    return revision


def hide(revision: Revision, hidden: bool) -> None:
    """Its server hid what it says, or stopped hiding it. While it's hidden, no copy is kept."""
    revision.hidden = hidden
    if hidden:
        revision.source, revision.summary = None, ""


def _title(data: dict) -> str:
    try:
        return clean_title(text_of(data.get("name")))
    except TitleError as e:
        raise FetchError(f"the page's title can't be used: {e}") from None


def _titles(values: list) -> list[str]:
    out = []
    for v in values:
        try:
            out.append(clean_title(text_of(v)))
        except TitleError:
            continue
    return out


def set_current(db: Session, page: Page, revision: Revision) -> None:
    """Show this revision as the page, unless a newer one is already shown."""
    if revision.source is None or revision.number <= page.revision_number and page.revision_id:
        return
    old = page.revision_number if page.revision_id else 0
    pages.set_title(db, page, revision.title)
    page.revision, page.revision_number, page.updated_at = revision, revision.number, revision.published_at
    page.deleted = False
    db.flush()
    pages.index(db, page, revision.source)
    if old:
        alerts.page_changed(db, page, revision, old)


def store_page(db: Session, wiki: Wiki, data: dict) -> Page:
    """Keep a page that came from the subwiki's server."""
    from .. import forks
    if not _owned(wiki, data) or data.get("type") != "Article":
        raise FetchError("that isn't one of the subwiki's pages")
    source, current = _source(data), data.get("currentRevision")
    if source is None:
        raise FetchError("the page's text is missing or too long")
    if isinstance(current, str):
        if urls.host_of(current) != urls.host_of(wiki.ap_id):
            raise FetchError("the page's revision is on another server")
        current = fetch(db, current)
    if not isinstance(current, dict) or id_of(current.get("page")) != data["id"]:
        raise FetchError("the page's current revision is missing")
    revision = store_revision(db, wiki, current, text=source)
    page = revision.page
    if page.wiki_id != wiki.id:
        raise FetchError("the page is another subwiki's")
    set_current(db, page, revision)
    if revision.number >= page.revision_number:
        page.url, page.protected = _web_url(data, data.get("url")), data.get("protected") is True
        page.comments_url = _same_host(data, data.get("replies"))
        if isinstance(data.get("oldTitles"), list):
            pages.keep_old_titles(db, page, _titles(data["oldTitles"][:500]))
        if page.fork_of is None:
            for column, value in forks.origin_of(data).items():
                setattr(page, column, value)
        if page.deleted:                    # brought back without a new revision
            page.deleted = False
            pages.index(db, page, source)
    page.fetched_at = utcnow()
    db.flush()
    return page


MAX_TEMPLATES = 50                           # fetched for one page
TEMPLATE_PAUSE = 600                         # seconds before asking again for one that a server didn't have
_no_template: dict[tuple[int, str], float] = {}


def _store_templates(db: Session, wiki: Wiki, data: dict) -> None:
    """Get the templates that a page from another server says it uses, if ours are missing or out of date."""
    items = as_list(data.get("templates"))[:MAX_TEMPLATES]
    if page := db.scalar(select(Page).where(Page.ap_id == id_of(data))):
        listed = {id_of(i) for i in items}                   # it doesn't name those that have been deleted
        for old in pages.template_pages(db, page)[:MAX_TEMPLATES]:
            if old.ap_id not in listed and is_stale(db, old):
                items.append({"id": old.ap_id})
    for item in items:
        ap_id = id_of(item)
        if not isinstance(item, dict) or not ap_id or urls.host_of(ap_id) != urls.host_of(wiki.ap_id):
            continue
        page = db.scalar(select(Page).where(Page.ap_id == ap_id))
        if page is not None and not page.deleted and page.revision and page.revision.ap_id == id_of(item.get("currentRevision")):
            continue
        try:
            found = fetch(db, ap_id)
            if not is_template(text_of(found.get("name"))):
                continue
            store_page(db, wiki, found)
            db.commit()
        except FetchError as e:
            db.rollback()
            log.info("couldn't get a template: %s", e)
            if not e.gone:
                return                                       # the page still shows, without them
            if page is not None:
                mark_deleted(db, page)
                db.commit()


def lacking_templates(db: Session, wiki: Wiki, titles: list[str]) -> list[str]:
    """The ones we don't have, and haven't just asked for. At most ten."""
    now = time.monotonic()
    for key in [k for k, until in _no_template.items() if until < now]:
        _no_template.pop(key, None)
    if not titles or not reachable(wiki.domain):
        return []
    return [t for t in titles if (wiki.id, title_key(t)) not in _no_template and pages.find(db, wiki, t) is None][:10]


def find_templates(db: Session, wiki: Wiki, titles: list[str]) -> bool:
    """Ask for these. True if any came."""
    came = False
    for title in titles:
        key = wiki.id, title_key(title)
        if len(_no_template) < 50_000:
            _no_template[key] = time.monotonic() + TEMPLATE_PAUSE
        try:
            if look_up(db, wiki, title) is not None:
                came = True
                _no_template.pop(key, None)
        except FetchError:
            db.rollback()
            if not reachable(wiki.domain):
                break
    return came


def mark_deleted(db: Session, page: Page) -> None:
    page.deleted, page.fetched_at = True, utcnow()
    pages.index(db, page, "")


@_retried
def look_up(db: Session, wiki: Wiki, title: str) -> Page | None:
    """Ask a subwiki's server for a page by title. None if it has none."""
    if not wiki.pages_url:
        raise FetchError("the subwiki doesn't say where its pages are")
    joiner = "&" if "?" in wiki.pages_url else "?"
    try:
        data = fetch(db, f"{wiki.pages_url}{joiner}title={quote(title, safe='')}")
    except FetchError as e:
        if e.gone:
            return None
        raise
    page = store_page(db, wiki, data)
    db.commit()
    _store_templates(db, wiki, data)
    return page


def is_stale(db: Session, page: Page) -> bool:
    if page.wiki.local:
        return False
    limit = FOLLOWED_REFRESH if wikis.has_local_followers(db, page.wiki) else PAGE_REFRESH
    return page.fetched_at is None or utcnow() - page.fetched_at > limit


@_retried
def refresh(db: Session, page: Page) -> None:
    data: dict = {}
    try:
        data = fetch(db, page.ap_id or "")
        store_page(db, page.wiki, data)
    except FetchError as e:
        if not e.gone:
            raise
        mark_deleted(db, page)
    db.commit()
    _store_templates(db, page.wiki, data)


def _walk(db: Session, url: str | None, limit: int):
    """The items of a collection on another server, page by page."""
    host, seen, n = urls.host_of(url), set(), 0
    while url and url not in seen and urls.host_of(url) == host:
        seen.add(url)
        data = fetch(db, url)
        for item in as_list(data.get("orderedItems") or data.get("items")):
            yield item
            n += 1
            if n >= limit:
                return
        url = id_of(data.get("next") or data.get("first"))


@_retried
def fetch_history(db: Session, page: Page) -> None:
    """Fill in the revisions we don't have. Their texts come when someone opens them."""
    have = set(db.scalars(select(Revision.number).where(Revision.page_id == page.id)))
    if len(have) >= page.revision_number:
        return
    for item in _walk(db, f"{page.ap_id}/revisions", 5000):
        if isinstance(item, dict) and item.get("revisionNumber") not in have:
            store_revision(db, page.wiki, item, page)
    db.commit()


@_retried
def fetch_source(db: Session, revision: Revision) -> None:
    if revision.source is None and not revision.hidden:
        data = fetch(db, revision.ap_id or "")
        if data.get("id") != revision.ap_id:
            raise FetchError("the server sent another revision")
        store_revision(db, revision.page.wiki, data, revision.page)
        db.commit()


def fetch_copied_text(db: Session, revision: Revision) -> None:
    """The text of an old version in a fork here, from the page it was forked from."""
    if revision.source is not None or revision.hidden or not revision.restored_from or urls.is_local(revision.restored_from):
        return
    data = fetch(db, revision.restored_from)
    source = _source(data)
    if data.get("id") != revision.restored_from or source is None or digest(source) != revision.digest:
        raise FetchError("the original's server doesn't have it any more")
    revision.source = source
    db.commit()


def fetch_forks(db: Session, page: Page) -> list[tuple[str, str, str]]:
    """The forks of a page that its own server lists: their ids, subwikis (name@domain) and titles."""
    out = []
    for item in list(_walk(db, f"{page.ap_id}/forks", 200)):
        ap_id, address = id_of(item), parse_wiki_address(text_of(item.get("wikiAddress"))) if isinstance(item, dict) else None
        if ap_id and address and urls.host_of(ap_id) == address[1]:
            try:
                out.append((ap_id, "@".join(address), clean_title(text_of(item.get("name")))))
            except TitleError:
                continue
    return out


def picture_credits(db: Session, wiki: Wiki) -> dict[str, tuple[str, str]]:
    """Who made each of a subwiki's pictures and who added it, by file name. Older servers don't say."""
    try:
        return {text_of(i.get("name")).lower(): (clean_line(text_of(i.get("credit")), 300), clean_line(text_of(i.get("uploader")), 200))
                for i in list(_walk(db, wiki.files_url, 5000)) if isinstance(i, dict)}
    except FetchError:
        return {}


@dataclass
class Listed:
    """A picture in a subwiki on another server, as that server lists it."""
    name: str
    credit: str
    uploader: str
    created_at: datetime | None
    media_type: str


MAX_LISTED = 500
LIST_KEPT = 120                                              # seconds
_listed: dict[int, tuple[float, list[Listed]]] = {}


def known_pictures(wiki: Wiki, fresh: bool = False) -> list[Listed] | None:
    """The last list we had. `fresh`: only if it's recent."""
    at, rows = _listed.get(wiki.id, (0.0, None))
    return None if fresh and time.monotonic() - at > LIST_KEPT else rows


def forget_pictures(wiki_id: int) -> None:
    _listed.pop(wiki_id, None)


def list_pictures(db: Session, wiki: Wiki) -> list[Listed]:
    """A subwiki's pictures, asking its server if we haven't just now. At most MAX_LISTED."""
    if (rows := known_pictures(wiki, fresh=True)) is not None:
        return rows
    if not wiki.files_url:
        raise FetchError("the subwiki doesn't say where its pictures are")
    rows = []
    for item in list(_walk(db, wiki.files_url, MAX_LISTED)):
        if isinstance(item, dict) and (name := text_of(item.get("name"))) and not set(name) & set("/\\?#"):
            rows.append(Listed(clean_line(name, 200), clean_line(text_of(item.get("credit")), 300),
                               clean_line(text_of(item.get("uploader")), 200), parse_time(item.get("published")),
                               clean_line(text_of(item.get("mediaType")), 50)))
    if len(_listed) > 200:
        _listed.clear()
    _listed[wiki.id] = (time.monotonic(), rows)
    return rows


def fetch_picture(db: Session, wiki: Wiki, name: str) -> bytes:
    return fetch_picture_at(db, f"{wiki.files_url}{quote(name, safe='')}")


def fetch_picture_at(db: Session, url: str) -> bytes:
    if is_blocked(db, url):
        raise FetchError(f"{urls.host_of(url)} is blocked here")
    db.commit()
    if not settings.upload_max_mb:
        raise FetchError("this server doesn't take pictures")
    return _get(url, {"Accept": "image/*"}, limit=settings.upload_max_mb * 1_000_000)[1]


def backfill(wiki_id: int) -> None:
    """Copy a newly followed subwiki's pages."""
    with SessionLocal() as db:
        wiki = db.get(Wiki, wiki_id)
        if wiki is None or wiki.local or not wiki.pages_url:
            return
        try:
            for item in list(_walk(db, wiki.pages_url, MAX_BACKFILL)):
                ap_id = id_of(item)
                if not ap_id or urls.host_of(ap_id) != urls.host_of(wiki.ap_id):
                    continue
                page = db.scalar(select(Page).where(Page.ap_id == ap_id))
                if page and isinstance(item, dict) and item.get("revisionNumber") == page.revision_number \
                        and not page.deleted:
                    continue
                try:
                    store_page(db, wiki, fetch(db, ap_id))
                    db.commit()
                except IntegrityError:
                    db.rollback()             # it arrived some other way meanwhile
        except FetchError as e:
            db.rollback()
            log.info("stopped copying the pages of %s: %s", wiki.address, e)


def start_backfill(wiki_id: int) -> None:
    threading.Thread(target=backfill, args=(wiki_id,), name="fediwiki-backfill", daemon=True).start()


# ---- comments ---------------------------------------------------------------------------------------------


def comment_text(data: dict) -> str:
    """What a Note says: its wiki text, or the words of a post from other software."""
    source = data.get("source")
    if isinstance(source, dict) and source.get("mediaType") == "text/markdown" and isinstance(source.get("content"), str):
        return source["content"]
    return block_text(text_of(data.get("content")))


def mark_shown(db: Session, comment: Comment) -> None:
    """The subwiki's server shows it. One that was removed stays that way, even if old news of it comes late."""
    from . import outbound
    if comment.status not in ("shown", "removed"):
        comment.status, comment.reason, comment.note = "shown", None, ""
        db.flush()
        alerts.commented(db, comment)
        outbound.tell_outside(db, comment)


def _mentions_us(data: dict) -> bool:
    """Whether a comment is for someone here. Who it is, and whether they're told, is decided from its text."""
    return any(isinstance(tag, dict) and tag.get("type") == "Mention" and urls.is_local(text_of(tag.get("href")))
               for tag in as_list(data.get("tag"))[:50])


def store_comment(db: Session, wiki: Wiki, data: dict) -> Comment | None:
    """Keep a comment that the subwiki's server shows. It may live on another server: the subwiki's is
    believed for what's on the talk page, and the author's is asked later whether they wrote it."""
    from ..comments import MAX_BYTES
    ap_id, author_id, parent_id = data.get("id"), id_of(data.get("attributedTo")), id_of(data.get("inReplyTo"))
    if not isinstance(ap_id, str) or data.get("type") != "Note" or id_of(data.get("audience")) != wiki.ap_id \
            or not ap_id.startswith(("https://", "http://")) or not author_id or not parent_id \
            or max(map(len, (ap_id, author_id, parent_id))) > 1000:
        raise FetchError("that isn't one of the subwiki's comments")
    known = db.scalar(select(Comment).where(Comment.ap_id == ap_id))
    if known is not None and known.page.wiki_id != wiki.id:
        raise FetchError("the comment is another subwiki's")
    if known is not None and known.author_id is not None:
        mark_shown(db, known)
        return known
    if urls.is_local(ap_id):
        raise FetchError("nobody here wrote that comment")
    page = db.scalar(select(Page).where(Page.ap_id == id_of(data.get("page")), Page.wiki_id == wiki.id))
    if page is None and _mentions_us(data) and urls.host_of(id_of(data.get("page"))) == urls.host_of(wiki.ap_id):
        page = store_page(db, wiki, fetch(db, id_of(data.get("page")) or ""))     # so there's something to show them
    if page is None:
        return None                                      # we don't have the page; its talk page comes with it
    text = comment_text(data)
    if not text.strip() or len(text.encode("utf-8", "replace")) > MAX_BYTES * 2:
        raise FetchError("the comment's text is missing or too long")
    author = user_or_stub(db, author_id)
    topic = None
    if parent_id != page.ap_id:
        topic = db.scalar(select(Comment).where(Comment.ap_id == parent_id))
        if topic is None:                                # its topic was removed, or is still on its way
            topic = Comment(ap_id=parent_id, page_id=page.id, status="removed")
            db.add(topic)
            db.flush()
        topic = topic.topic or topic
        if topic.page_id != page.id:
            raise FetchError("the comment replies to another page")
    comment = known or Comment(ap_id=ap_id, page_id=page.id)
    home, whose = urls.host_of(ap_id), urls.host_of(author_id)
    comment.page, comment.author, comment.topic = page, author, topic
    comment.title = "" if topic else clean_line(text_of(data.get("name")), 200)
    comment.source, comment.license = text, text_of(data.get("license"))[:300]
    comment.outside, comment.status = data.get("wikiComment") is False, "sending"
    comment.published_at = min(parse_time(data.get("published")) or utcnow(), utcnow())
    # As for a revision: the subwiki's server speaks for its own people.
    comment.confirmed = False if home != whose else True if home == urls.host_of(wiki.ap_id) else None
    db.add(comment)
    db.flush()
    mark_shown(db, comment)
    return comment


def talk_is_stale(db: Session, page: Page) -> bool:
    if page.wiki.local:
        return False
    limit = FOLLOWED_REFRESH if wikis.has_local_followers(db, page.wiki) else PAGE_REFRESH
    return page.talk_fetched_at is None or utcnow() - page.talk_fetched_at > limit


@_retried
def refresh_talk(db: Session, page: Page) -> None:
    """Get a page's comments from the subwiki's server, and drop those it no longer shows."""
    from ..comments import erase
    if page.comments_url is None:
        store_page(db, page.wiki, fetch(db, page.ap_id or ""))
    if page.comments_url is None:
        raise FetchError("the subwiki's server has no talk pages")
    before = {c.ap_id: c for c in db.scalars(select(Comment).where(Comment.page_id == page.id, Comment.status == "shown"))}
    items = [i for i in list(_walk(db, page.comments_url, MAX_COMMENTS)) if isinstance(i, dict)]
    for item in items:
        try:
            store_comment(db, page.wiki, item)
        except FetchError as e:
            log.info("skipped a comment on %s: %s", page.ap_id, e)
    if len(items) < MAX_COMMENTS:
        listed = {i.get("id") for i in items}
        for ap_id, comment in before.items():
            if ap_id not in listed:
                erase(comment)
    page.talk_fetched_at = utcnow()
    db.commit()


# ---- did they really write it? ---------------------------------------------------------------------------


def confirm_author(db: Session, revision: Revision) -> bool:
    """Ask the author's server about a revision another server says they wrote (PROTOCOL.md, section 9)."""
    page, author = revision.page, revision.author
    if author.local:
        edit = db.scalar(select(Edit).where(Edit.ap_id == revision.edit_ap_id))
        return (edit is not None and edit.credited.id == author.id and edit.wiki_id == page.wiki_id
                and (revision.merged or edit.digest == revision.digest))
    if not revision.edit_ap_id or urls.host_of(revision.edit_ap_id) != urls.host_of(author.ap_id):
        return False
    data = fetch(db, revision.edit_ap_id)
    return (data.get("id") == revision.edit_ap_id and data.get("type") == "Edit"
            and id_of(data.get("attributedTo")) == author.ap_id and id_of(data.get("audience")) == page.wiki.ap_id
            and id_of(data.get("page")) == (page.ap_id if revision.number > 1 else None)
            and (revision.merged or data.get("sourceDigest") == revision.digest))


def confirm_comment(db: Session, comment: Comment) -> bool:
    data = fetch(db, comment.ap_id)
    parent = comment.topic.ap_id if comment.topic else comment.page.ap_id
    if data.get("id") != comment.ap_id or id_of(data.get("attributedTo")) != comment.author.ap_id:
        return False
    # Posts on other software can be changed there afterwards, and may reply to a reply.
    return comment.outside or (id_of(data.get("inReplyTo")) == parent and comment_text(data) == comment.source)
