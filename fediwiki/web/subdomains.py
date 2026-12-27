"""Each subwiki at its own address, like philosophy.example.org, if wiki_subdomains is on.

Only for reading and using the site: ActivityPub ids stay on base_url, so nothing changes for other servers. A browser
that opens one of its pages on base_url is sent on to the subwiki's address.
On a subwiki's address, / is its front page and /Some_page one of its pages; every other address of the site
works there too. Links in the pages it sends are shortened to match, and cookies are shared with the main
address, so people stay logged in.
"""

from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

from sqlalchemy import select

from ..ap import wants_activitypub
from ..config import settings
from ..db import SessionLocal
from ..models import Wiki

SESSION_COOKIE = "fediwiki_session"
_taken: set[str] = set()                        # first parts of the site's own addresses, found at the first request


def root_host() -> str:
    """The site's host, without the port."""
    return urlsplit(settings.base_url).hostname or ""


def cookie_domain() -> str | None:
    """Where cookies are shared: the site and all its subdomains. None where browsers won't take it."""
    host = root_host()
    return host if settings.wiki_subdomains and "." in host and not host.replace(".", "").isdigit() else None


def own_address(wiki) -> str:
    """A subwiki's own host, like philosophy.example.org, or "" if it has none."""
    if not settings.wiki_subdomains or wiki is None or not getattr(wiki, "local", False) or wiki.deleted \
            or "_" in wiki.name:                     # not allowed in host names
        return ""
    return f"{wiki.name}.{urlsplit(settings.base_url).netloc}"


def wiki_link(wiki, path: str = "") -> str:
    """Where to link to a subwiki, or to a path of the site that's about it: at its own address if it has one."""
    host, path = own_address(wiki), path or wiki.path
    return f"{urlsplit(settings.base_url).scheme}://{host}{_short_location(path, wiki.name, _taken)}" if host else path


def link_wikis(html: str, wikis) -> str:
    """Rendered text with its links to these subwikis at their own addresses, where they have them."""
    named = {w.name: w for w in wikis if own_address(w)}

    def link(m: re.Match) -> str:
        wiki = named.get(m[2])
        return f'href="{wiki_link(wiki, m[1])}"' if wiki else m[0]
    return re.sub(r'\bhref="(/(?:w|wiki)/([^/"?#]+)[^"]*)"', link, html) if named else html


def _name_in(host: str) -> str | None:
    """The subwiki a host names, if it's one of the site's subdomains."""
    site = urlsplit(settings.base_url).netloc.lower()
    host = host.lower().rstrip(".")
    if not host.endswith("." + site):
        return None
    name = host[:-len(site) - 1]
    return name if re.fullmatch(r"[a-z0-9_]{2,32}", name) else None


def _is_subwiki(name: str) -> bool:
    with SessionLocal() as db:
        return db.scalar(select(Wiki.id).where(Wiki.name == name, Wiki.local.is_(True), Wiki.deleted.is_(False))) is not None


def _first_segments(app) -> set[str]:
    found = set()
    for route in getattr(app, "routes", []):
        inner = getattr(route, "original_router", None)     # a router included in the app
        if inner is not None:
            found |= _first_segments(inner)
        else:
            found.add(getattr(route, "path", "").lstrip("/").split("/", 1)[0])
    return found


class Subdomains:
    """ASGI middleware, outside all the others."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not settings.wiki_subdomains:
            return await self.app(scope, receive, send)
        if not _taken:
            _taken.update(_first_segments(scope.get("app") or self.app))
        headers = dict(scope["headers"])
        name = _name_in(headers.get(b"host", b"").decode("latin-1"))
        if name is None:
            if there := _elsewhere(scope, headers):
                return await _redirect(send, there)
            return await self.app(scope, receive, _sharing_cookies(send))
        if not _is_subwiki(name):
            return await _redirect(send, settings.base_url + scope["path"] + _query(scope))
        path = scope["path"]
        if path == "/" or path.lstrip("/").split("/", 1)[0] not in _taken:
            path = f"/w/{name}" + ("" if path == "/" else path)
            scope = dict(scope, path=path, raw_path=path.encode())
        await self.app(scope, receive, _shortening(_sharing_cookies(send), name, _taken))


def _elsewhere(scope, headers: dict[bytes, bytes]) -> str:
    """Where to send a browser that opens a subwiki's page on the site's main address, or "". Only browsers, which ask for
    HTML: for other servers these addresses are ids, and what they ask for is here."""
    accept = headers.get(b"accept", b"").decode("latin-1")
    if scope["method"] not in ("GET", "HEAD") or "text/html" not in accept.lower() or wants_activitypub(accept) \
            or headers.get(b"host", b"").decode("latin-1").lower() != urlsplit(settings.base_url).netloc.lower():
        return ""
    path = (scope.get("raw_path") or quote(scope["path"]).encode()).decode("latin-1").split("?", 1)[0]
    m = re.match(r"/w/([a-z0-9]{2,32})(?=/|$)|/wiki/([a-z0-9]{2,32})/(?:category|file)/", path)     # none with "_": see own_address
    if not m or not _is_subwiki(name := m[1] or m[2]):
        return ""
    site = urlsplit(settings.base_url)
    return f"{site.scheme}://{name}.{site.netloc}{_short_location(path, name, _taken)}{_query(scope)}"


def _query(scope) -> str:
    query = scope.get("query_string", b"").decode("latin-1")
    return f"?{query}" if query else ""


async def _redirect(send, location: str) -> None:
    await send({"type": "http.response.start", "status": 307,
                "headers": [(b"location", location.encode()), (b"content-length", b"0"), (b"vary", b"Accept")]})
    await send({"type": "http.response.body", "body": b""})


def _sharing_cookies(send):
    """Cookies set for the whole site and its subdomains, not just the address they came from."""
    domain = cookie_domain()
    if domain is None:
        return send

    async def sending(message):
        if message["type"] == "http.response.start":
            out = []
            for key, value in message["headers"]:
                if key.lower() == b"set-cookie" and b"domain=" not in value.lower():
                    if value.startswith(SESSION_COOKIE.encode() + b"="):     # gone, so an older one can't come back
                        out.append((key, f'{SESSION_COOKIE}=""; Max-Age=0; Path=/'.encode()))
                    value += f"; Domain={domain}".encode()
                out.append((key, value))
            message = dict(message, headers=out)
        await send(message)
    return sending


def shorten(html: str, name: str, taken: set[str]) -> str:
    """Links on a subwiki's own address: its pages without /w/name, and the site's front page at its own address."""
    def link(m: re.Match) -> str:
        attr, path = m.group(1), m.group(2)
        if path == "/":
            return f'{attr}="{settings.base_url}/"'
        prefix = f"/w/{name}"
        if path == prefix:
            return f'{attr}="/"'
        if path.startswith(prefix + "/"):
            rest = path[len(prefix):]
            if rest.lstrip("/").split("/", 1)[0].split("#", 1)[0].split("?", 1)[0] not in taken:
                return f'{attr}="{rest}"'
        return m.group(0)
    return re.sub(r'\b(href|action)="(/[^"]*)"', link, html)


def _shortening(send, name: str, taken: set[str]):
    start: dict | None = None
    chunks: list[bytes] = []

    async def sending(message):
        nonlocal start
        if message["type"] == "http.response.start":
            headers = []
            for key, value in message["headers"]:
                if key.lower() == b"location":
                    value = _short_location(value.decode("latin-1"), name, taken).encode("latin-1")
                headers.append((key, value))
            message = dict(message, headers=headers)
            kind = dict((k.lower(), v) for k, v in headers).get(b"content-type", b"")
            if not kind.startswith(b"text/html"):
                return await send(message)
            start = message
            return
        if start is None or message["type"] != "http.response.body":
            return await send(message)
        chunks.append(message.get("body", b""))
        if message.get("more_body"):
            return
        body = shorten(b"".join(chunks).decode("utf-8"), name, taken).encode("utf-8")
        headers = [(k, v) for k, v in start["headers"] if k.lower() != b"content-length"]
        headers.append((b"content-length", str(len(body)).encode()))
        await send(dict(start, headers=headers))
        await send({"type": "http.response.body", "body": body})
    return sending


def _short_location(location: str, name: str, taken: set[str]) -> str:
    if not location.startswith("/") or location.startswith("//"):
        return location
    return shorten(f'href="{location}"', name, taken)[6:-1]
