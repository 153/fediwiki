"""Who can have an account here: anyone, people an admin has said yes to, or nobody new.

Someone who asks has no account until an admin says yes. Until then nothing about them is public, and other servers
can't see them. They find out by logging in, because this server doesn't send email.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import accounts, spam
from .config import settings
from .errors import ServiceError
from .lang import tr
from .models import KeyValue, Signup, User, utcnow
from .security import hash_password, verify_password
from .wikitext import clean_line, clean_lines

MODES = {"open": "Anyone can sign up", "ask": "An admin says yes to each person", "closed": "Nobody new"}
KEY = "signups"
MAX_WAITING = 200
MAX_NOTE = 500
REFUSED_DAYS = 30             # how long someone can see that they were turned down


def mode(db: Session) -> str:
    if not settings.open_signups:
        return "closed"
    row = db.get(KeyValue, KEY)
    return row.value if row and row.value in MODES else "open"


def set_mode(db: Session, admin: User, value: str) -> None:
    from . import wikis
    if value not in MODES:
        raise ServiceError(tr("That can't be done."))
    if value != mode(db):
        db.merge(KeyValue(key=KEY, value=value))
        wikis.log(db, None, admin, "changed who can sign up", MODES[value])
        db.commit()


def nobody_yet(db: Session) -> bool:
    return db.scalar(select(User.id).where(User.local, User.is_bot.is_(False)).limit(1)) is None


def sign_up(db: Session, name: str, password: str, display_name: str = "", note: str = "",
            address: str = "") -> User | None:
    """None: they have to wait for an admin."""
    how = "open" if nobody_yet(db) else mode(db)
    if how == "closed":
        raise ServiceError(tr("This server isn't taking new accounts."), 403)
    spam.check(db, None, f"{name}\n{display_name}\n{note}")
    if how == "open":
        return accounts.register(db, name, password, display_name)
    name = accounts.check_new(db, name, password)
    note = clean_lines(note, MAX_NOTE)
    if not note:
        raise ServiceError(tr("Say in a few words why you'd like to join."))
    if (db.scalar(select(func.count()).select_from(Signup).where(Signup.status == "waiting")) or 0) >= MAX_WAITING:
        raise ServiceError(tr("Too many people are waiting for an account already. Try again in a few days."), 429)
    db.execute(delete(Signup).where(Signup.status == "refused", (Signup.username == name)
                                    | (Signup.created_at < utcnow() - timedelta(days=REFUSED_DAYS))))
    db.add(Signup(username=name, password_hash=hash_password(password), display_name=clean_line(display_name, 80), note=note,
                  address=address))
    db.commit()
    return None


def check_waiting(db: Session, name: str, password: str) -> None:
    """Tell someone who tries to log in how it stands."""
    row = db.scalar(select(Signup).where(Signup.username == name.strip().lower().lstrip("@")))
    if row is None or not verify_password(password, row.password_hash):
        return
    if row.status == "waiting":
        raise ServiceError(tr("An admin hasn't looked at your request for an account yet. Try again later."), 403)
    if row.reason:
        raise ServiceError(tr("An admin turned down your request for an account: {reason}", reason=row.reason), 403)
    raise ServiceError(tr("An admin turned down your request for an account."), 403)


def waiting(db: Session) -> list[Signup]:
    return list(db.scalars(select(Signup).where(Signup.status == "waiting").order_by(Signup.id)))


def approve(db: Session, admin: User, signup_id: int) -> User:
    row = _get(db, signup_id)
    db.delete(row)
    db.flush()                                                     # or its name would count as taken
    user = accounts.add(db, row.username, row.password_hash, row.display_name)
    user.last_address = row.address
    _log(db, admin, "let someone sign up", user.handle)
    return user


def refuse(db: Session, admin: User, signup_id: int, reason: str = "") -> Signup:
    row = _get(db, signup_id)
    row.status, row.reason, row.note = "refused", clean_line(reason, 300), ""
    row.address = ""
    _log(db, admin, "turned down a new account")
    return row


def refuse_all(db: Session, admin: User, last: int) -> int:
    """Everyone who was on the admin's screen: those up to `last`."""
    rows = [row for row in waiting(db) if row.id <= last]
    for row in rows:
        row.status, row.note, row.address = "refused", "", ""
    if rows:
        _log(db, admin, "turned down new accounts", str(len(rows)))
    return len(rows)


def _get(db: Session, signup_id: int) -> Signup:
    row = db.get(Signup, signup_id)
    if row is None or row.status != "waiting":
        raise ServiceError(tr("Another admin has settled this already."), 404)
    return row


def _log(db: Session, admin: User, action: str, detail: str = "") -> None:
    """The log is public, so it doesn't name those who were turned down."""
    from . import wikis
    wikis.log(db, None, admin, action, detail)
    db.commit()
