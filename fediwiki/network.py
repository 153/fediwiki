"""Network addresses: those an admin has banned, and how fast visitors may go through pages."""

from __future__ import annotations

import ipaddress

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ratelimit
from .config import settings
from .errors import ServiceError
from .lang import tr
from .models import AddressBan, User, utcnow
from .wikitext import clean_line

WIDEST = {4: 16, 6: 32}                              # the widest range that can be banned


def parsed(address: str):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def group(address: str) -> str:
    """What counts as one visitor: an IPv6 customer has a whole /64 to pick addresses from."""
    ip = parsed(address)
    return str(ipaddress.ip_network((ip, 64), strict=False)) if ip is not None and ip.version == 6 else address


# ---- bans ----------------------------------------------------------------------------------------


def bans(db: Session) -> list[AddressBan]:
    """Those in force."""
    return [b for b in db.scalars(select(AddressBan).order_by(AddressBan.id.desc())) if b.until is None or b.until > utcnow()]


def ban_for(db: Session, address: str) -> AddressBan | None:
    ip = parsed(address)
    return next((b for b in bans(db) if ip in ipaddress.ip_network(b.network)), None) if ip is not None else None


def check(db: Session, address: str) -> None:
    if ban := ban_for(db, address):
        raise ServiceError(tr("Your network address is banned from signing up, logging in and writing here.")
                           + (f" {ban.note}" if ban.note else ""), 403)


def ban(db: Session, admin: User, text: str, note: str, days: str, own: str) -> AddressBan:
    from . import wikis
    try:
        net = ipaddress.ip_network(text.strip(), strict=False)
    except ValueError:
        raise ServiceError(tr("That isn't a network address or a range of them, like 203.0.113.7 or 203.0.113.0/24.")) from None
    if net.prefixlen < WIDEST[net.version]:
        raise ServiceError(tr("That range is too wide: at most /{n4}, or /{n6} for IPv6.", n4=WIDEST[4], n6=WIDEST[6]))
    if (mine := parsed(own)) is not None and mine in net:
        raise ServiceError(tr("That would ban your own address."))
    until = wikis.end_of(days)
    row = db.scalar(select(AddressBan).where(AddressBan.network == str(net)))
    if row is None:
        row = AddressBan(network=str(net))
        db.add(row)
    row.note, row.until, row.created_at = clean_line(note, 300), until, utcnow()
    wikis.log(db, None, admin, "banned a network address")           # which one isn't for everyone to see
    db.commit()
    return row


def unban(db: Session, admin: User, ban_id: int) -> None:
    from . import wikis
    if (row := db.get(AddressBan, ban_id)) is not None:
        db.delete(row)
        wikis.log(db, None, admin, "unbanned a network address")
        db.commit()


def note_address(db: Session, user: User, address: str) -> None:
    """The last one someone here wrote from. Only admins see it."""
    if parsed(address) is not None and user.last_address != address:
        user.last_address = address
        db.commit()


# ---- visitors --------------------------------------------------------------------------------------

_PAGES = ("/w/", "/wiki/", "/page/", "/rev/", "/u/", "/versions/", "/search", "/directory")
_NOT_PAGES = ("/feed", "/download", "/style.css")


def counts(method: str, path: str) -> bool:
    """Whether this is a page that programs going through the whole wiki would ask for."""
    return method == "GET" and (path in ("/", "/log") or path.startswith(_PAGES)) and not path.endswith(_NOT_PAGES)


def guest_wait(address: str) -> int:
    """Count a page for someone who isn't logged in. Seconds to wait, if it's too many."""
    ip = parsed(address)
    if not settings.guest_pages_per_minute or ip is None or ip.is_private:      # our own reverse proxy, or network
        return 0
    key = (str(ipaddress.ip_network((ip, 24 if ip.version == 4 else 64), strict=False)),)
    ratelimit.guest_pages.limit = settings.guest_pages_per_minute
    if not (wait := ratelimit.guest_pages.wait(key)):
        ratelimit.guest_pages.count(key)
    return wait
