"""Logging in, form checks, and drawing pages."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy.orm import Session

from .. import __version__, adoption, alerts, comments, editing, imports, messages, pages, pictures, urls, wikis
from ..config import settings
from ..db import SessionLocal, get_db
from ..models import User, utcnow
from ..wikitext import lines_html

HERE = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
THEMES = {"moss": "Moss", "classic": "Classic", "paper": "Paper", "ocean": "Ocean", "plum": "Plum",
          "terminal": "Terminal", "contrast": "High contrast"}          # their colours are in style.css
MODES = ("auto", "light", "dark")


class LoginRequired(Exception):
    pass


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if user is None or not user.local or user.deleted or user.suspended \
            or request.session.get("sv") != user.session_version:
        request.session.pop("uid", None)
        return None
    adoption.seen(db, user)
    return user


def require_user(user: User | None = Depends(current_user)) -> User:
    if user is None:
        raise LoginRequired()
    return user


def start_session(request: Request, user: User) -> None:
    request.session.clear()
    request.session.update(uid=user.id, sv=user.session_version)


def csrf_token(request: Request) -> str:
    if not request.session.get("csrf"):
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


async def verify_csrf(request: Request) -> None:
    sent = str((await request.form()).get("csrf") or "")
    expected = request.session.get("csrf") or ""
    if not expected or not hmac.compare_digest(sent.encode(), expected.encode()):
        raise HTTPException(403, "This form has expired. Go back, reload the page and try again.")


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session["flash"] = [*request.session.get("flash", []), [kind, message]]


def address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def safe_path(path: str | None) -> str:
    """Somewhere on this site to go back to."""
    path = path or "/"
    return path if path.startswith("/") and not path.startswith(("//", "/\\")) and "\n" not in path else "/"


# ---- templates ------------------------------------------------------------------------------------

_versions: dict[str, str] = {}


def static_url(name: str) -> str:
    if name not in _versions:
        _versions[name] = hashlib.sha256((HERE / "static" / name).read_bytes()).hexdigest()[:10]
    return f"/static/{name}?v={_versions[name]}"


def ago(dt: datetime | None) -> str:
    if dt is None:
        return ""
    seconds = int((utcnow() - dt).total_seconds())
    for unit, size in (("year", 31536000), ("month", 2592000), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def full_time(dt: datetime | None) -> str:
    return f"{dt:%Y-%m-%d %H:%M} UTC" if dt else ""


def day(dt: datetime | None) -> str:
    return f"{dt.day} {dt:%B %Y}" if dt else ""


def size(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB" if n >= 1_000_000 else f"{max(1, round(n / 1000))} KB"


def accepted_by(revision) -> str:
    """Who approved a revision, or "" if it was accepted automatically."""
    ap_id = revision.accepted_by
    if ap_id == revision.page.wiki.ap_id or revision.restored_from or "/u/" not in ap_id:
        return ""
    name = ap_id.rstrip("/").rsplit("/", 1)[-1]
    return name if urls.is_local(ap_id) else f"{name}@{urls.host_of(ap_id)}"


templates.env.filters.update(ago=ago, full_time=full_time, day=day, size=size, license_name=wikis.license_name,
                             lines=lambda text: Markup(lines_html(text)))
templates.env.globals.update(static_url=static_url, settings=settings, version=__version__, home_url=pages.home_url,
                             page_path=urls.page_path, title_path=urls.title_path, accepted_by=accepted_by,
                             REASONS=editing.REASONS, POLICIES=wikis.POLICIES,
                             COMMENT_REASONS=comments.REASONS, TALK_POLICIES=comments.POLICIES, MESSAGE_POLICIES=messages.POLICIES, ACCENTS=wikis.ACCENTS,
                             ROLES=wikis.ROLES, RENAMERS=wikis.RENAMERS, PICTURE_REASONS=pictures.REASONS, picture_limit=pictures.limit, SERVER_RULES=wikis.SERVER_RULES, DURATIONS=wikis.DURATIONS)


def render(request: Request, name: str, user: User | None, status: int = 200, **ctx):
    waiting = to_import = to_adopt = news = mail = reported = 0
    if user is not None:
        with SessionLocal() as db:
            waiting, news, mail = wikis.held_count(db, user), alerts.unseen(db, user), messages.unread(db, user)
            if user.is_admin:
                to_import, to_adopt = imports.waiting_count(db), adoption.waiting_count(db)
                reported = messages.report_count(db)
    theme, mode = request.cookies.get("theme"), request.cookies.get("mode")
    if theme in MODES and mode is None:         # from when these were one setting
        mode = theme
    ctx.update(user=user, csrf=csrf_token(request), flashes=request.session.pop("flash", []), waiting=waiting,
               to_import=to_import, to_adopt=to_adopt, news=news, mail=mail, reported=reported,
               theme=theme if theme in THEMES else "moss", mode=mode if mode in MODES else "auto", THEMES=THEMES,
               here=request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    return templates.TemplateResponse(request, name, ctx, status_code=status)
