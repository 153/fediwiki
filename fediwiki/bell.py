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
from .lang import many, tr
from .models import Adoption, Import, Report, Signup, User, Wiki, utcnow


@dataclass
class Waiting:
    """Things of one kind. `fresh`: how many came since the person last looked."""
    kind: str
    path: str
    total: int
    fresh: int

    @property
    def text(self) -> str:
        """What the list of alerts says."""
        n = self.total
        return {"signups": lambda: many("{n} person who'd like an account", "{n} people who'd like an account", n),
                "reports": lambda: many("{n} report about messages", "{n} reports about messages", n),
                "imports": lambda: many("{n} subwiki to import", "{n} subwikis to import", n),
                "adoptions": lambda: many("{n} offer to run a subwiki", "{n} offers to run a subwiki", n),
                "review": lambda: many("{n} edit, comment or fork to review", "{n} edits, comments and forks to review", n),
                }[self.kind]()

    @property
    def short(self) -> str:
        """What the bell says."""
        n = self.fresh
        return {"signups": lambda: tr("{n} to let in", n=n), "reports": lambda: tr("{n} reported", n=n), "imports": lambda: tr("{n} to import", n=n),
                "adoptions": lambda: tr("{n} to adopt", n=n), "review": lambda: tr("{n} to review", n=n)}[self.kind]()


def _admins(db: Session, since: datetime) -> list[Waiting]:
    """For the admins of the server."""
    found = []
    for kind, table, where in (
            ("signups", Signup, (Signup.status == "waiting",)),
            ("reports", Report, ()), ("imports", Import, (Import.status == "waiting",)),
            ("adoptions", Adoption, (Adoption.status == "waiting", Adoption.wiki_id.in_(
                select(Wiki.id).where(Wiki.deleted.is_(False)))))):
        total, fresh = db.execute(select(func.count(), func.count().filter(table.created_at > since)).where(*where)
                                  .select_from(table)).one()
        found.append(Waiting(kind, f"/admin#{kind}", total, fresh))
    return found


def waiting(db: Session, user: User) -> list[Waiting]:
    since = user.alerts_seen_at or datetime.min
    held = wikis.held_count(db, user)
    found = [Waiting("review", "/review", held, wikis.held_count(db, user, since) if held else 0)]
    if user.is_admin:
        found += _admins(db, since)
    return [w for w in found if w.total]


def ring(db: Session, user: User, found: list[Waiting] | None = None) -> tuple[int, str]:
    """The number on the bell, and what it's made of."""
    news = alerts.unseen(db, user)
    parts = [(news, tr("{n} about pages", n=news))] if news else []
    parts += [(w.fresh, w.short) for w in (waiting(db, user) if found is None else found) if w.fresh]
    return sum(n for n, _ in parts), ", ".join(text for _, text in parts)


def look(db: Session, user: User) -> None:
    """They've opened their alerts."""
    user.alerts_seen_at = utcnow()
    alerts.mark_seen(db, user)
