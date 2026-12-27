"""Adding pictures to subwikis on other servers (PROTOCOL.md, section 18).

Someone here sends one with offer(). This server keeps it until the subwiki's server has fetched it and answered.
There, receive() looks at the offer, fetch_waiting() fetches the picture, and the same checks apply as to people on
that server.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import urls, wikis
from .config import settings
from .db import SessionLocal
from .errors import ServiceError
from .lang import decimal, tr
from .models import File, PictureOffer, User, Wiki, utcnow

log = logging.getLogger("fediwiki.pictures")

MAX_WAITING = 10                  # pictures one person can have on their way to one subwiki
TRIES = 5                         # at fetching one
REASONS = {
    "not-permitted": "This account can't add pictures here.",
    "banned": "This account is banned from this subwiki.",
    "name-taken": "There's already a picture with this name.",
    "unavailable": "The picture couldn't be fetched from the server it was sent from.",
    "rate-limited": "Too many pictures in a short time. Wait a few minutes, then try again.",
    "expired": "The picture was sent too long ago.",
    "invalid": "The picture couldn't be read.",
}


def picture_digest(data: bytes) -> str:
    return f"sha-256:{hashlib.sha256(data).hexdigest()}"


def limit(wiki: Wiki) -> str:
    """The largest picture someone here can add to it, in words."""
    most = settings.upload_max_mb * 1_000_000
    return f"{decimal((most if wiki.local else min(most, wiki.max_picture_bytes or 0)) / 1_000_000)} MB"


# ---- from people here, to subwikis elsewhere ------------------------------------------------------


def offer(db: Session, user: User, wiki: Wiki, name: str, data: bytes, credit: str, replaces: str = "",
          media_type: str = "") -> PictureOffer:
    """Send a picture. `replaces`: the name of the one whose place it takes. `media_type`: it's that same one with another
    credit, so it's sent as it is. Saved again, it would be a new picture."""
    from .ap import outbound
    if user.suspended or user.deleted:
        raise ServiceError(tr("This account is suspended."), 403)
    wikis.check_not_moved(wiki)
    if wiki.protocol != wikis.PROTOCOL or not wiki.max_picture_bytes:
        raise ServiceError(tr("{server} doesn't take pictures from other servers.", server=wiki.domain), 403)
    waiting = db.scalar(select(func.count()).select_from(PictureOffer).where(
        PictureOffer.author_id == user.id, PictureOffer.wiki_id == wiki.id, PictureOffer.status == "sending")) or 0
    if waiting >= MAX_WAITING:
        raise ServiceError(tr("You have many pictures on their way there already. Wait until they've been answered."), 429)
    if media_type:
        credit, ext = wikis.new_credit(credit), ""
    else:
        data, media_type, ext, credit = wikis.read_picture(data, credit)
    if len(data) > wiki.max_picture_bytes:
        raise ServiceError(tr("{server} takes pictures of up to {n} MB.",
                              server=wiki.domain, n=decimal(wiki.max_picture_bytes / 1_000_000)), 413)
    if replaces:
        old = {e: m for m, e in wikis.IMAGE_TYPES.values()}.get(replaces.rsplit(".", 1)[-1].lower(), media_type)
        wikis.check_same_kind(replaces, old, media_type)
        name = replaces
    else:
        name = wikis.file_name(name, ext)
    ap_id = urls.new_picture()
    row = PictureOffer(ap_id=ap_id, offer_id=ap_id.replace("/picture/", "/activities/offer/"), author_id=user.id,
                       wiki_id=wiki.id, name=name, url=ap_id, media_type=media_type, digest=picture_digest(data),
                       credit=credit, replaces=f"{wiki.files_url}{quote(replaces, safe='')}" if replaces else None,
                       data=data, status="sending", published_at=utcnow())
    row.author, row.wiki = user, wiki
    db.add(row)
    db.flush()
    outbound.send_picture(db, row)
    db.commit()
    outbound.wake()
    return row


def unsettled(db: Session, user: User | None, wiki: Wiki) -> list[PictureOffer]:
    """Those this person sent there that aren't there: on their way, or not taken."""
    if user is None or wiki.local:
        return []
    return list(db.scalars(select(PictureOffer).where(
        PictureOffer.author_id == user.id, PictureOffer.wiki_id == wiki.id,
        PictureOffer.status != "accepted").order_by(PictureOffer.id.desc())))


def answered(row: PictureOffer, accepted: bool, name: str, reason: str, note: str) -> None:
    from .ap import remote
    if row.status == "accepted" or (not accepted and row.status == "refused"):
        return
    row.status, row.reason = ("accepted", None) if accepted else ("refused", reason)
    row.note, row.data = note, None
    if accepted:
        row.name = name[:200] or row.name
        remote.forget_pictures(row.wiki_id)


def give_up(row: PictureOffer, note: str) -> None:
    row.status, row.note, row.data = "unanswered", note, None


def dismiss(db: Session, user: User, row: PictureOffer) -> None:
    """Take one that wasn't accepted off the list."""
    if row.author_id != user.id or row.status not in ("refused", "unanswered"):
        raise ServiceError(tr("That picture is still on its way."))
    db.delete(row)
    db.commit()


def forget(db: Session, user: User) -> None:
    db.execute(delete(PictureOffer).where(PictureOffer.author_id == user.id))


# ---- from people elsewhere, to subwikis here ---------------------------------------------------------


def _replaced(db: Session, row: PictureOffer) -> File | None:
    """The picture it says it takes the place of."""
    folder = row.wiki.files_url or ""
    return next((f for f in wikis.files(db, row.wiki) if row.replaces == folder + quote(f.name, safe="")), None)


def _why_not(db: Session, row: PictureOffer) -> tuple[str, str] | None:
    """The reason to refuse it, and words for its sender where the reason needs them."""
    user, wiki = row.author, row.wiki
    if wiki.deleted or user.deleted or not settings.upload_max_mb:
        return "not-permitted", ""
    if user.suspended or wikis.is_banned(db, wiki, user):
        return "banned", ""
    if wikis.needs_review(db, wiki, user):
        return "not-permitted", "You can add pictures once your first edits here have been approved."
    if not row.credit:
        return "invalid", "It doesn't say who made the picture, and why it can be shared."
    if row.replaces:
        file = _replaced(db, row)
        if file is None:
            return "invalid", "The picture it would replace isn't here any more."
        if not wikis.can_replace(db, user, wiki, file):
            return "not-permitted", "Only the person who added a picture, or someone with a role in this subwiki, can replace it."
    elif wikis.find_file(db, wiki, row.name):
        return "name-taken", ""
    return None


def receive(db: Session, row: PictureOffer, problem: str = "") -> None:
    """A new offer. It's refused at once if it can be, and otherwise waits to be fetched."""
    recent = db.scalar(select(func.count()).select_from(PictureOffer).where(
        PictureOffer.author_id == row.author_id, PictureOffer.wiki_id == row.wiki_id, PictureOffer.id != row.id,
        PictureOffer.updated_at > utcnow() - timedelta(minutes=10))) or 0
    if problem:
        _refuse(db, row, problem)
    elif why := _why_not(db, row):
        _refuse(db, row, *why)
    elif recent >= settings.edits_per_10_minutes:
        _refuse(db, row, "rate-limited")


def _refuse(db: Session, row: PictureOffer, reason: str, note: str = "") -> None:
    from .ap import outbound
    row.status, row.reason, row.note = "refused", reason, note or REASONS[reason]
    outbound.answer_picture(db, row)


def fetch_waiting(at_once: int = 3) -> None:
    """Fetch pictures that were offered to subwikis here, and add them."""
    from .ap import outbound
    with SessionLocal() as db:
        ids = db.scalars(select(PictureOffer.id).where(PictureOffer.status == "fetching", PictureOffer.next_at <= utcnow())
                         .order_by(PictureOffer.next_at).limit(at_once)).all()
        for i in ids:
            try:
                if (row := db.get(PictureOffer, i)) is not None:
                    _settle(db, row)
            except Exception:
                log.exception("couldn't settle picture offer %s", i)
                db.rollback()
                if (row := db.get(PictureOffer, i)) is not None:
                    _later(db, row)
            db.commit()
        if ids:
            outbound.wake()


def _later(db: Session, row: PictureOffer) -> None:
    row.tries += 1
    row.next_at = utcnow() + timedelta(seconds=settings.retry_base * 4 ** (row.tries - 1))
    if row.tries >= TRIES:
        _refuse(db, row, "unavailable")


def _settle(db: Session, row: PictureOffer) -> None:
    from .ap import outbound, remote
    if why := _why_not(db, row):
        return _refuse(db, row, *why)
    file = _replaced(db, row) if row.replaces else None
    if file is not None and picture_digest(file.data) == row.digest:        # the same picture, with another credit
        try:
            wikis.change_credit(db, row.author, row.wiki, file, row.credit, commit=False)
        except ServiceError as e:
            return _refuse(db, row, "invalid", e.message)
        row.status = "accepted"
        return outbound.answer_picture(db, row, file)
    try:
        data = remote.fetch_picture_at(db, row.url)
    except remote.FetchError as e:
        log.info("couldn't fetch an offered picture: %s", e)
        return _refuse(db, row, "unavailable") if e.gone else _later(db, row)
    if picture_digest(data) != row.digest:
        return _refuse(db, row, "invalid")
    db.expire_all()                          # others may have changed things while it was being fetched
    if why := _why_not(db, row):
        return _refuse(db, row, *why)
    try:
        if row.replaces:
            file = _replaced(db, row)
            wikis.replace_file(db, row.author, row.wiki, file, data, row.credit, commit=False)
        else:
            file = wikis.add_file(db, row.author, row.wiki, row.name, data, row.credit, commit=False)
    except ServiceError as e:
        return _refuse(db, row, "invalid", e.message)
    row.status, row.name = "accepted", file.name
    outbound.answer_picture(db, row, file)
