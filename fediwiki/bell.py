"""The bell at the top of each page: what's new, and what's waiting for someone.

Looking at the alerts quiets the bell, even if edits are still waiting there. Otherwise, with a long queue, nobody
would notice when something new arrives. Private messages aren't here: they have the envelope beside the bell.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import alerts, wikis
from .models import Adoption, Import, Report, User, Wiki, utcnow


@dataclass
class Waiting:
    """Things of one kind. `fresh`: how many came since the person last looked."""
    kind: str
    path: str
    total: int
    fresh: int
    short: str                 # what the bell says after the number
    one: str                   # what the list of alerts says
    many: str

    @property
    def text(self) -> str:
        return f"{self.total} {self.one if self.total == 1 else self.many}"


def _admins(db: Session, since: datetime) -> list[Waiting]:
    """For the admins of the server."""
    found = []
    for kind, table, where, short, one, many in (
            ("reports", Report, (), "reported", "report about messages", "reports about messages"),
            ("imports", Import, (Import.status == "waiting",), "to import", "subwiki to import", "subwikis to import"),
            ("adoptions", Adoption, (Adoption.status == "waiting", Adoption.wiki_id.in_(
                select(Wiki.id).where(Wiki.deleted.is_(False)))), "to adopt", "offer to run a subwiki", "offers to run a subwiki")):
        total, fresh = db.execute(select(func.count(), func.count().filter(table.created_at > since)).where(*where)
                                  .select_from(table)).one()
        found.append(Waiting(kind, f"/admin#{kind}", total, fresh, short, one, many))
    return found


def waiting(db: Session, user: User) -> list[Waiting]:
    since = user.alerts_seen_at or datetime.min
    held = wikis.held_count(db, user)
    found = [Waiting("review", "/review", held, wikis.held_count(db, user, since) if held else 0, "to review",
                     "edit, comment or fork to review", "edits, comments and forks to review")]
    if user.is_admin:
        found += _admins(db, since)
    return [w for w in found if w.total]


def ring(db: Session, user: User, found: list[Waiting] | None = None) -> tuple[int, str]:
    """The number on the bell, and what it's made of."""
    news = alerts.unseen(db, user)
    parts = [(news, "about pages")] if news else []
    parts += [(w.fresh, w.short) for w in (waiting(db, user) if found is None else found) if w.fresh]
    return sum(n for n, _ in parts), ", ".join(f"{n} {what}" for n, what in parts)


def look(db: Session, user: User) -> None:
    """They've opened their alerts."""
    user.alerts_seen_at = utcnow()
    alerts.mark_seen(db, user)
