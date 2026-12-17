"""The directory of subwikis: those here, and those other servers say they have (PROTOCOL.md, section 16)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import urls
from .config import settings
from .lang import written_in
from .models import KeyValue, Listing, Page, Wiki, utcnow
from .wikitext import WIKI_NAME_RE, clean_line, plain_text

MIN_PAGES = 2                    # one that only has the front page it started with isn't worth a visit yet
MAX_ENTRIES = 1000               # taken from one server
REFRESH = timedelta(days=1)
ORDERS = {"recent": "Latest changes first", "pages": "Most pages first", "title": "By title"}


@dataclass
class Entry:
    name: str
    domain: str
    title: str
    description: str
    pages: int | None            # None: its server doesn't say
    updated_at: datetime | None
    language: str = ""

    @property
    def path(self) -> str:
        return urls.wiki_path(self.name if self.domain == settings.domain else f"{self.name}@{self.domain}")


def here(db: Session) -> list[tuple[Wiki, int, datetime]]:
    """The subwikis on this server that can be listed, with how many pages they have and when one last changed."""
    rows = db.execute(select(Wiki, func.count(), func.max(Page.updated_at)).join(Page, Page.wiki_id == Wiki.id)
                      .where(Wiki.local, Wiki.listed, Wiki.deleted.is_(False), Wiki.moved_to.is_(None), Page.deleted.is_(False))
                      .group_by(Wiki.id).having(func.count() >= MIN_PAGES).order_by(Wiki.name))
    return [(wiki, n, updated) for wiki, n, updated in rows]


def entries(db: Session, text: str = "", order: str = "recent") -> list[Entry]:
    from .ap.remote import is_blocked
    found = [Entry(w.name, w.domain, w.title, w.description, n, updated, w.language) for w, n, updated in here(db)]
    gone = {f"{name}@{domain}" for name, domain in db.execute(select(Wiki.name, Wiki.domain).where(
        Wiki.local.is_(False), Wiki.deleted | Wiki.moved_to.is_not(None)))}
    away = [Entry(r.name, r.domain, r.title, r.description, r.pages, r.updated_at, r.language)
            for r in db.scalars(select(Listing).where(Listing.pages >= MIN_PAGES)) if f"{r.name}@{r.domain}" not in gone]
    # Servers from before there was a directory can't say what's in theirs.
    away += [Entry(w.name, w.domain, w.title, w.description, None, None, w.language) for w in db.scalars(select(Wiki).where(
        Wiki.local.is_(False), Wiki.deleted.is_(False), Wiki.moved_to.is_(None), Wiki.directory_url.is_(None)))]
    blocked = {d for d in {e.domain for e in away} if is_blocked(db, d)}
    found += [e for e in away if e.domain not in blocked]
    words = text.casefold().split()
    found = [e for e in found if all(w in f"{e.title} {e.description} !{e.name}@{e.domain}".casefold() for w in words)]
    found.sort(key=lambda e: e.title.casefold())
    if order == "pages":
        found.sort(key=lambda e: e.pages or 0, reverse=True)
    elif order != "title":
        found.sort(key=lambda e: e.updated_at or datetime.min, reverse=True)
    return found


# ---- other servers' ------------------------------------------------------------------------------


def due(db: Session, limit: int = 5) -> list[str]:
    """The directories of servers we know that it's time to ask for again."""
    known = db.scalars(select(Wiki.directory_url).where(Wiki.local.is_(False), Wiki.directory_url.is_not(None)).distinct())
    old = (utcnow() - REFRESH).isoformat()
    return [url for url in known if (asked := db.get(KeyValue, f"directory {urls.host_of(url)}")) is None
            or asked.value < old][:limit]


def refresh(db: Session, url: str) -> None:
    """Ask a server which subwikis it lists. If it doesn't answer, what it said before is kept for another day."""
    from .ap import parse_time, text_of
    from .ap.remote import FetchError, _walk
    domain = urls.host_of(url)
    db.merge(KeyValue(key=f"directory {domain}", value=utcnow().isoformat()))
    db.commit()
    rows: dict[str, Listing] = {}
    try:
        for item in list(_walk(db, url, MAX_ENTRIES)):
            name = text_of(item.get("preferredUsername")).lower() if isinstance(item, dict) else ""
            if not WIKI_NAME_RE.fullmatch(name) or urls.host_of(text_of(item.get("id"))) != domain:
                continue
            count, updated = item.get("pageCount"), parse_time(item.get("updated"))
            rows[name] = Listing(name=name, domain=domain, title=clean_line(text_of(item.get("name")), 100) or name,
                                 description=plain_text(text_of(item.get("summary")), 500),
                                 language=written_in(item.get("contentLanguage")),
                                 pages=max(0, min(count, 10**9)) if isinstance(count, int) else 0,
                                 updated_at=min(updated, utcnow()) if updated else None)
    except FetchError:
        db.rollback()
        return
    db.execute(delete(Listing).where(Listing.domain == domain))
    db.add_all(rows.values())
    db.commit()
