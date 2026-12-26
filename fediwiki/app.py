"""The web application."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, imports
from .accounts import anonymous, instance_keys, wikibot
from .ap import wants_activitypub
from .ap.routes import router as ap_router
from .ap.worker import worker
from .config import settings
from .db import SessionLocal, init_db
from .errors import ServiceError
from .lang import tr
from .web.account_routes import router as account_router
from .web.message_routes import router as message_router
from .web.deps import HERE, Language, LoginRequired, current_user, render, slow_guests
from .web.routes import router as web_router
from .web.subdomains import Subdomains

log = logging.getLogger("fediwiki")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with SessionLocal() as db:
        instance_keys(db)
        wikibot(db)
        anonymous(db)
        imports.tidy(db)
    if settings.secret_is_random:
        log.warning("No secret is set in config.toml, so everyone will be logged out when the server restarts.")
    if settings.delivery:
        worker.start()
    log.info("fediwiki %s is serving %s", __version__, settings.base_url)
    yield
    if settings.delivery:
        worker.stop()


def _set_up_logging() -> None:
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False


def _user(request: Request):
    with SessionLocal() as db:
        return current_user(request, db)


def _for_software(request: Request) -> bool:
    """Whether to answer with JSON rather than a page."""
    return (wants_activitypub(request.headers.get("accept")) or request.url.path.endswith("/inbox")
            or request.url.path.startswith(("/.well-known", "/nodeinfo", "/ap/", "/api/")))


def create_app() -> FastAPI:
    _set_up_logging()
    app = FastAPI(title="fediwiki", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.add_middleware(Language)                             # inside the next one, whose session it reads
    app.add_middleware(SessionMiddleware, secret_key=settings.secret, session_cookie="fediwiki_session",
                       same_site="lax", https_only=settings.secure_cookies, max_age=90 * 86400)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'none'; img-src * data:; style-src 'self'; font-src 'self'; script-src 'self'; "
                                       "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        }.items():
            response.headers.setdefault(name, value)
        return response

    app.add_middleware(Subdomains)                           # outside the rest: it changes the address they see

    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    app.include_router(ap_router)
    app.include_router(account_router, dependencies=[Depends(slow_guests)])
    app.include_router(message_router)
    app.include_router(web_router, dependencies=[Depends(slow_guests)])

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        back = request.url.path if request.method == "GET" else "/"
        if back != "/" and request.url.query:
            back += f"?{request.url.query}"
        return RedirectResponse(f"/login?next={quote(back, safe='')}", status_code=303)

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):
        response = render(request, "error.html", _user(request), status=exc.status, message=exc.message)
        if exc.wait:
            response.headers["Retry-After"] = str(exc.wait)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if _for_software(request):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        message = {"Not Found": tr("There's nothing at this address."),
                   "Method Not Allowed": tr("This address can't be opened like that.")}.get(exc.detail, exc.detail)
        return render(request, "error.html", _user(request), status=exc.status_code, message=message)

    return app


app = create_app()
