"""Finding someone new to run a subwiki whose moderators have left. People offer; a server admin decides."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import pages, wikis
from .config import settings
from .errors import ServiceError
from .lang import tr
from .models import Adoption, Alert, Follow, Role, User, Wiki, utcnow
from .wikitext import HOME, clean_line

SEEN_EVERY = timedelta(hours=6)         # how exactly we note when someone was here
AGAIN = timedelta(days=30)              # before someone who was turned down can offer again
MAX_OFFERS = 5                          # waiting at once, from one person
MAX_NOTE = 1000


def seen(db: Session, user: User) -> None:
    """Note that someone is using the site. Commits."""
    now = utcnow()
    if user.last_seen_at is None or now - user.last_seen_at > SEEN_EVERY:
        user.last_seen_at = now
        db.commit()


def last_seen(db: Session, wiki: Wiki) -> datetime | None:
    """When any of its moderators was last here. None: it has none."""
    when = [u.last_seen_at or u.created_at for u in wikis.moderators(db, wiki) if not u.deleted and not u.suspended]
    return max(when, default=None)


def is_abandoned(db: Session, wiki: Wiki) -> bool:
    if not settings.adoption_days or not wiki.local or wiki.deleted or wiki.moved_to:
        return False
    when = last_seen(db, wiki)
    return when is None or when < utcnow() - timedelta(days=settings.adoption_days)


def abandoned(db: Session) -> list[Wiki]:
    return [w for w in wikis.local_wikis(db) if is_abandoned(db, w)]


def offer_of(db: Session, user: User | None, wiki: Wiki) -> Adoption | None:
    if user is None:
        return None
    return db.scalar(select(Adoption).where(Adoption.user_id == user.id, Adoption.wiki_id == wiki.id))


def waiting(db: Session) -> list[Adoption]:
    return list(db.scalars(select(Adoption).join(Wiki, Adoption.wiki_id == Wiki.id)
                           .where(Adoption.status == "waiting", Wiki.deleted.is_(False)).order_by(Adoption.id)))


def waiting_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(Adoption).join(Wiki, Adoption.wiki_id == Wiki.id)
                     .where(Adoption.status == "waiting", Wiki.deleted.is_(False))) or 0


def _alert(db: Session, wiki: Wiki, user: User, actor: User, kind: str) -> None:
    if (home := pages.find(db, wiki, HOME)) is not None:
        db.add(Alert(user_id=user.id, page_id=home.id, actor_id=actor.id, kind=kind))


def offer(db: Session, user: User, wiki: Wiki, note: str) -> Adoption:
    if not is_abandoned(db, wiki):
        raise ServiceError(tr("This subwiki has a moderator who still comes here. Ask them on a talk page instead."))
    if wikis.is_banned(db, wiki, user):
        raise ServiceError(tr("You're banned from this subwiki."), 403)
    if wikis.role_of(db, wiki, user) == "moderator":
        raise ServiceError(tr("You're a moderator of it already."))
    note = note.strip()[:MAX_NOTE]
    if not note:
        raise ServiceError(tr("Say what you'd like to do with the subwiki."))
    old = offer_of(db, user, wiki)
    if old is not None and old.status == "waiting":
        raise ServiceError(tr("You've offered already. An admin will look at it."))
    if old is not None and old.created_at > utcnow() - AGAIN:
        raise ServiceError(tr("An admin turned your offer down. You can offer again after a month."))
    count = db.scalar(select(func.count()).select_from(Adoption).where(Adoption.user_id == user.id,
                                                                       Adoption.status == "waiting")) or 0
    if count >= MAX_OFFERS:
        raise ServiceError(tr("You've offered to run {n} subwikis already. Wait for an answer first.", n=MAX_OFFERS))
    if old is not None:
        db.delete(old)
        db.flush()
    row = Adoption(user_id=user.id, wiki_id=wiki.id, note=note)
    db.add(row)
    for moderator in wikis.moderators(db, wiki):          # if one comes back, they should know
        _alert(db, wiki, moderator, user, "asks")
    db.commit()
    return row


def withdraw(db: Session, user: User, wiki: Wiki) -> None:
    """One that was turned down stays, so that offering again has to wait."""
    if (row := offer_of(db, user, wiki)) is not None and row.status == "waiting":
        db.delete(row)
        db.commit()


def _decline(db: Session, admin: User, row: Adoption, reason: str) -> None:
    row.status, row.reason = "declined", clean_line(reason, 300)
    _alert(db, row.wiki, row.user, admin, "declined")


def decide(db: Session, admin: User, offer_id: int, accept: bool, reason: str = "") -> Adoption:
    """Whoever's chosen becomes a moderator. Those who were stay moderators too; the new one can change that."""
    if not admin.is_admin:
        raise ServiceError(tr("Only an admin can do that."), 403)
    row = db.get(Adoption, offer_id)
    if row is None or row.status != "waiting" or row.wiki.deleted:
        raise ServiceError(tr("That offer isn't waiting any more."), 404)
    wiki, user = row.wiki, row.user
    if not accept:
        _decline(db, admin, row, reason)
        db.commit()
        return row
    if not is_abandoned(db, wiki):
        raise ServiceError(tr("One of the subwiki's moderators is back, so it doesn't need a new one. Turn the offer down, "
                           "or ask them to share the work."))
    if user.deleted or user.suspended or wikis.is_banned(db, wiki, user):
        raise ServiceError(tr("This person can't run the subwiki: their account is suspended, or banned there."))
    db.delete(row)
    role = db.get(Role, (wiki.id, user.id))
    if role is None:
        db.add(Role(wiki_id=wiki.id, user_id=user.id, role="moderator"))
    else:
        role.role, role.until, role.created_at = "moderator", None, utcnow()
    if db.scalar(select(Follow.id).where(Follow.wiki_id == wiki.id, Follow.user_id == user.id)) is None:
        db.add(Follow(wiki_id=wiki.id, user_id=user.id, accepted=True))
    _alert(db, wiki, user, admin, "chosen")
    wikis.log(db, wiki, admin, "gave an abandoned subwiki a new moderator", user.handle)
    for other in db.scalars(select(Adoption).where(Adoption.wiki_id == wiki.id, Adoption.status == "waiting",
                                                   Adoption.id != offer_id)):
        _decline(db, admin, other, "Someone else runs it now.")
    db.commit()
    return row


def forget(db: Session, user: User) -> None:
    db.execute(delete(Adoption).where(Adoption.user_id == user.id))
