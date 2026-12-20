"""Subwikis people ask to import from a download. A server admin has to approve each one.

Until an admin looks inside, the file is only stored: nothing in it is opened or read.
"""

from __future__ import annotations

import logging
import secrets
import shutil
from collections import Counter
from pathlib import Path
from typing import IO

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import archive, urls, wikis
from .ap import text_of
from .config import settings
from .errors import ServiceError
from .lang import tr
from .models import Import, User, Wiki
from .security import valid_name
from .wikitext import clean_line

log = logging.getLogger("fediwiki.imports")
FOLDER = Path(f"{settings.db}.imports")


def path(row: Import) -> Path:
    return FOLDER / row.file


def of(db: Session, user: User) -> Import | None:
    return db.scalar(select(Import).where(Import.user_id == user.id))


def waiting(db: Session) -> list[Import]:
    return list(db.scalars(select(Import).where(Import.status != "refused").order_by(Import.id)))


def waiting_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(Import).where(Import.status == "waiting")) or 0


def drop(db: Session, row: Import) -> None:
    """Doesn't commit."""
    path(row).unlink(missing_ok=True)
    db.delete(row)


def ask(db: Session, user: User, data: IO[bytes], size: int, name: str, license: str = "") -> Import:
    """Keep the file until an admin has decided. Each person can have one waiting. `license`: of a MediaWiki export."""
    from .accounts import check_name_free
    wikis.check_can_create(db, user)
    name = wikis.short_name(name)
    if not valid_name(name):
        raise ServiceError(tr("A subwiki needs a short name, not a web address: 2 to 32 letters (a-z), digits or _, such as “baking”."))
    check_name_free(db, name)
    old = of(db, user)
    if old is not None and old.status != "refused":
        raise ServiceError(tr("You already have an import waiting for an admin. Withdraw it first to send another."))
    if db.scalar(select(Import.id).where(Import.name == name, Import.status != "refused")) is not None:
        raise ServiceError(tr("Someone is already waiting to import a subwiki as {name}.", name=name))
    stored = db.scalar(select(func.sum(Import.size)).where(Import.status != "refused")) or 0
    if stored + size > settings.restore_max_mb * 5_000_000:
        raise ServiceError(tr("Too many imports are waiting for an admin. Try again when they've been looked at."), 429)
    if old is not None:
        drop(db, old)
        db.flush()
    row = Import(user_id=user.id, name=name, file=f"{secrets.token_hex(16)}{'.xml' if license else '.zip'}", size=size, license=license)
    db.add(row)
    try:
        db.flush()
        FOLDER.mkdir(parents=True, exist_ok=True)
        data.seek(0)
        with open(path(row), "xb") as f:
            shutil.copyfileobj(data, f)
        db.commit()
    except BaseException as e:
        db.rollback()
        (FOLDER / row.file).unlink(missing_ok=True)
        if isinstance(e, IntegrityError):
            raise ServiceError(tr("You already have an import waiting for an admin.")) from None
        raise
    return row


def withdraw(db: Session, user: User) -> None:
    row = of(db, user)
    if row is None:
        return
    if row.status == "working":
        raise ServiceError(tr("An admin has just approved it."))
    drop(db, row)
    db.commit()


# ---- for admins ---------------------------------------------------------------------------------


def get(db: Session, admin: User, import_id: int) -> Import:
    if not admin.is_admin:
        raise ServiceError(tr("Only an admin can do that."), 403)
    row = db.get(Import, import_id)
    if row is None or row.status == "refused":
        raise ServiceError(tr("That import isn't waiting any more."), 404)
    return row


def look(db: Session, admin: User, import_id: int) -> tuple[Import, dict | None, str]:
    """The request, what its file says is inside, and what's wrong with the file if it can't be used."""
    row = get(db, admin, import_id)
    try:
        with open(path(row), "rb") as f:
            d = archive.opened(f, row.license, quick=True)
            titles, people, versions = [], Counter(), 0
            for _, revisions in d.each_page():
                titles.append(revisions[-1]["name"])
                versions += len(revisions)
                people.update(r["attributedTo"]["id"] for r in revisions)
    except FileNotFoundError:
        return row, None, "The file is missing from this server."
    except ServiceError as e:
        return row, None, e.message
    authors = [{"id": clean_line(who, 200), "versions": n, "here": urls.is_local(who)}
               for who, n in people.most_common()]
    authors.sort(key=lambda a: not a["here"])       # words put in our own people's mouths are what to check first
    more = {"missing": sorted(there for there, _ in d.pictures.values()), "left_out": d.left_out.most_common(),
            "templates": sorted(((name, len(on)) for name, on in d.templates.items()), key=lambda t: (-t[1], t[0])),
            "renamed": d.renamed} if row.license else {}
    return row, more | {"title": clean_line(text_of(d.wiki.get("name")), 100), "address": clean_line(text_of(d.wiki.get("address")), 200),
                 "description": clean_line(text_of(d.wiki.get("summary")), 500), "license": d.license,
                 "titles": titles, "versions": versions, "authors": authors,
                 "pictures": [clean_line(entry["name"], 200) for entry in d.files]}, ""


def approve(db: Session, admin: User, import_id: int) -> Wiki:
    row = get(db, admin, import_id)
    user = db.get(User, row.user_id)
    if user.suspended or user.deleted:
        raise ServiceError(tr("The person who asked for this can't have a subwiki: their account is suspended or deleted."))
    # Only one approval can win, even if two admins press the button together.
    won = db.execute(update(Import).where(Import.id == row.id, Import.status == "waiting").values(status="working"))
    db.commit()
    if not won.rowcount:
        raise ServiceError(tr("Another admin is already importing this."))
    try:
        with open(path(row), "rb") as f:
            wiki = archive.restore(db, user, f, row.name, row.license)
    except BaseException as e:
        db.rollback()
        db.execute(update(Import).where(Import.id == import_id).values(status="waiting"))
        db.commit()
        if isinstance(e, FileNotFoundError):
            raise ServiceError(tr("The file is missing from this server.")) from None
        raise
    wikis.log(db, None, admin, "approved an import", f"{wiki.address} for {user.handle}")
    drop(db, db.get(Import, import_id))
    db.commit()
    return wiki


def refuse(db: Session, admin: User, import_id: int, reason: str) -> Import:
    """The file goes at once. The answer stays until the person has seen it."""
    row = get(db, admin, import_id)
    reason = clean_line(reason, 300)
    done = db.execute(update(Import).where(Import.id == row.id, Import.status == "waiting")
                      .values(status="refused", reason=reason))
    if not done.rowcount:
        raise ServiceError(tr("Another admin is already importing this."))
    wikis.log(db, None, admin, "turned down an import", f"!{row.name} for {db.get(User, row.user_id).handle}"
              + (f": {reason}" if reason else ""))
    db.commit()
    path(row).unlink(missing_ok=True)
    return row


def tidy(db: Session) -> None:
    """When the server starts: an import it was stopped in the middle of waits again, and stray files go."""
    db.execute(update(Import).where(Import.status == "working").values(status="waiting"))
    db.commit()
    if FOLDER.is_dir():
        known = set(db.scalars(select(Import.file).where(Import.status != "refused")))
        for f in (*FOLDER.glob("*.zip"), *FOLDER.glob("*.xml")):
            if f.name not in known:
                log.info("removing %s, which belongs to no import", f)
                f.unlink(missing_ok=True)
