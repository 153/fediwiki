"""Logging in, form checks, and drawing pages."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from jinja2 import Environment
from markupsafe import Markup
from sqlalchemy.orm import Session

from .subdomains import own_address, wiki_link
from .. import __version__, adoption, bell, cleanup, comments, editing, lang, messages, network, pages, pictures, ratelimit, signups, urls, wikis
from ..ap import wants_activitypub
from ..config import settings
from ..db import SessionLocal, get_db
from ..lang import Table, many, tr
from ..errors import ServiceError
from ..models import User, utcnow
from ..phrases import Loader, script_texts
from ..wikitext import lines_html

HERE = Path(__file__).resolve().parent.parent
templates = {code: Jinja2Templates(env=Environment(loader=Loader(HERE / "templates", code), autoescape=True))
             for code in lang.catalogs()}
THEMES = {"moss": "Moss", "classic": "Classic", "paper": "Paper", "ocean": "Ocean", "plum": "Plum",
          "terminal": "Terminal", "contrast": "High contrast"}          # their colours are in style.css
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
MODES = ("auto", "light", "dark")

SCRIPT_TEXTS = script_texts()


class LoginRequired(Exception):
    pass


class Language:
    """What's shown is in the language the person chose, or else the one their browser asks for."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        chosen = scope.get("session", {}).get("language")
        if chosen not in lang.catalogs():
            chosen = lang.preferred(next((v.decode("latin-1") for k, v in scope["headers"] if k == b"accept-language"), ""))
        with lang.using(chosen):
            await self.app(scope, receive, send)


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
    language = user.language or request.session.get("language")
    request.session.clear()
    request.session.update(uid=user.id, sv=user.session_version, **({"language": language} if language else {}))


def csrf_token(request: Request) -> str:
    if not request.session.get("csrf"):
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


async def verify_csrf(request: Request) -> None:
    sent = str((await request.form()).get("csrf") or "")
    expected = request.session.get("csrf") or ""
    if not expected or not hmac.compare_digest(sent.encode(), expected.encode()):
        raise HTTPException(403, tr("This form has expired. Go back, reload the page and try again."))


def check_address(request: Request, db: Session = Depends(get_db)) -> None:
    """Forms aren't taken from banned addresses. Logging out, choosing a theme or language, and closing the welcome always work."""
    if request.url.path in ("/logout", "/theme", "/welcome/close"):
        return
    network.check(db, address(request))
    if (user := current_user(request, db)) is not None:
        network.note_address(db, user, address(request))


FORM = [Depends(verify_csrf), Depends(check_address)]


def slow_guests(request: Request) -> None:
    """Programs that copy whole wikis can slow a small server to a crawl."""
    if request.session.get("uid") or not network.counts(request.method, request.url.path) \
            or wants_activitypub(request.headers.get("accept")):
        return
    if wait := network.guest_wait(address(request)):
        raise ServiceError(tr("That's many pages in a short time. Try again in {time}, or log in.", time=ratelimit.minutes(wait)), 429, wait)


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
    if seconds >= 31536000:
        return many("{n} year ago", "{n} years ago", seconds // 31536000)
    if seconds >= 2592000:
        return many("{n} month ago", "{n} months ago", seconds // 2592000)
    if seconds >= 86400:
        return many("{n} day ago", "{n} days ago", seconds // 86400)
    if seconds >= 3600:
        return many("{n} hour ago", "{n} hours ago", seconds // 3600)
    if seconds >= 60:
        return many("{n} minute ago", "{n} minutes ago", seconds // 60)
    return tr("just now")


def full_time(dt: datetime | None) -> str:
    return f"{dt:%Y-%m-%d %H:%M} UTC" if dt else ""


def day(dt: datetime | None) -> str:
    return tr("{day} {month} {year}", day=dt.day, month=tr(MONTHS[dt.month - 1]), year=dt.year) if dt else ""


def size(n: int) -> str:
    return f"{lang.decimal(n / 1_000_000, 1)} MB" if n >= 1_000_000 else f"{max(1, round(n / 1000))} KB"


def accepted_by(revision) -> str:
    """Who approved a revision, or "" if it was accepted automatically."""
    ap_id = revision.accepted_by
    if ap_id == revision.page.wiki.ap_id or revision.restored_from or "/u/" not in ap_id:
        return ""
    name = ap_id.rstrip("/").rsplit("/", 1)[-1]
    return name if urls.is_local(ap_id) else f"{name}@{urls.host_of(ap_id)}"


def written_in(wiki) -> Markup:
    """For the tag around a subwiki's text, so that it's read out, hyphenated and spelled in its own language."""
    code = wiki.language if wiki is not None else ""
    return Markup(f' lang="{code}"' + (' dir="rtl"' if code in lang.RIGHT_TO_LEFT else "")) if code in lang.WRITTEN else Markup("")


FILTERS = dict(ago=ago, full_time=full_time, day=day, size=size, license_name=wikis.license_name, say=lang.say,
               lines=lambda text: Markup(lines_html(text)))
GLOBALS = dict(tr=lang.tr, many=lang.many, WRITTEN=lang.WRITTEN, LANGUAGES=list(lang.catalogs().values()), static_url=static_url, settings=settings, version=__version__, home_url=pages.home_url,
                             page_path=urls.page_path, own_address=own_address, wiki_link=wiki_link, title_path=urls.title_path, accepted_by=accepted_by,
                             REASONS=Table(editing.REASONS), POLICIES=Table(wikis.POLICIES),
                             COMMENT_REASONS=Table(comments.REASONS), TALK_POLICIES=Table(comments.POLICIES),
               MESSAGE_POLICIES=Table(messages.POLICIES), ACCENTS=Table(wikis.ACCENTS),
                             ROLES=Table(wikis.ROLES), RENAMERS=Table(wikis.RENAMERS), PICTURE_REASONS=Table(pictures.REASONS), picture_limit=pictures.limit, SERVER_RULES=Table(wikis.SERVER_RULES), SIGNUP_MODES=Table(signups.MODES), SINCE=Table(cleanup.SINCE), DURATIONS=Table(wikis.DURATIONS))
for each in templates.values():
    each.env.filters.update(FILTERS)
    each.env.globals.update(GLOBALS)


def render(request: Request, name: str, user: User | None, status: int = 200, **ctx):
    mail, rings, about, found, can_join = 0, 0, "", [], False
    with SessionLocal() as db:
        if user is None:
            can_join = signups.mode(db) != "closed"
        else:
            mail, found = messages.unread(db, user), bell.waiting(db, user)
            rings, about = bell.ring(db, user, found)
    theme, mode = request.cookies.get("theme"), request.cookies.get("mode")
    if theme in MODES and mode is None:         # from when these were one setting
        mode = theme
    ctx.update(user=user, can_join=can_join, csrf=csrf_token(request), flashes=request.session.pop("flash", []), mail=mail, rings=rings,
               rings_about=about, waits={w.kind: w.total for w in found},
               theme=theme if theme in THEMES else "moss", mode=mode if mode in MODES else "auto", THEMES=Table(THEMES), language=lang.current(), written_in=written_in(ctx.get("wiki")),
               script_words={} if lang.current() == "en" else {text: tr(text) for text in SCRIPT_TEXTS},
               here=request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    response = templates[lang.current()].TemplateResponse(request, name, ctx, status_code=status)
    response.headers["Vary"] = "Accept, Accept-Language, Cookie"
    return response
