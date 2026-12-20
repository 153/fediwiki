"""Signing up, logging in, settings, people's pages and the admin page."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import (accounts, adoption, alerts, anonymity, bell, captcha, cleanup, imports, messages, network, pages, ratelimit, signups, spam,
                wikis)
from ..ap import wants_activitypub
from ..ap.outbound import wake
from ..ap.routes import ap, tombstone
from ..ap.serialize import user_actor
from ..config import settings
from ..db import SessionLocal, get_db
from ..errors import ServiceError
from ..lang import Table, catalogs, current, joined, many, tr
from ..models import BlockedServer, Delivery, Page, User, Wiki, utcnow
from ..wikitext import DOMAIN_RE, clean_line
from .deps import FORM, MODES, THEMES, address, current_user, flash, render, require_user, safe_path, start_session

router = APIRouter()


def go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


# ---- in and out -------------------------------------------------------------------------------


def _signup_page(request: Request, status: int = 200, error: str = "", username: str = "", display_name: str = "",
                 note: str = ""):
    with SessionLocal() as db:
        how = "open" if signups.nobody_yet(db) else signups.mode(db)
    challenge = None
    if settings.captcha and how != "closed":
        challenge = request.session["captcha"] = captcha.new_challenge()
    return render(request, "register.html", None, status=status, error=error, username=username,
                  display_name=display_name, note=note, challenge=challenge, how=how, max_note=signups.MAX_NOTE)


@router.get("/register")
def register_page(request: Request, user: User | None = Depends(current_user)):
    return go("/") if user else _signup_page(request)


@router.post("/register", dependencies=FORM)
def register(request: Request, username: str = Form(""), password: str = Form(""), display_name: str = Form(""),
             note: str = Form(""), answer: str = Form("", alias="captcha"), db: Session = Depends(get_db)):
    where = network.group(address(request))
    values = {"username": username[:100], "display_name": display_name[:100], "note": note[:signups.MAX_NOTE]}
    if settings.captcha and not captcha.check(request.session.pop("captcha", None), answer):
        return _signup_page(request, 400, tr("Those weren't the characters in the picture. Here's another one."), **values)
    if wait := ratelimit.signups.wait((where,)):
        return _signup_page(request, 429, tr("Too many new accounts from your network. Try again in {time}.",
                                             time=ratelimit.minutes(wait)), **values)
    try:
        user = signups.sign_up(db, username, password, display_name, note, address(request)[:45])
    except ServiceError as e:
        return _signup_page(request, e.status, e.message, **values)
    ratelimit.signups.count((where,))
    if user is None:
        flash(request, tr("An admin will look at your request. Come back later and log in here to see whether you have an account."))
        return go("/login")
    network.note_address(db, user, address(request))
    start_session(request, user)
    flash(request, tr("Welcome! You're @{name}@{server}.", name=user.username, server=settings.domain))
    return go("/")


@router.get("/captcha/{challenge}.png")
def captcha_image(challenge: str):
    image = captcha.image_png(challenge)
    if image is None:
        raise HTTPException(404)
    return Response(image, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/login")
def login_page(request: Request, next: str = "/", user: User | None = Depends(current_user)):
    return go(safe_path(next)) if user else render(request, "login.html", None, next=safe_path(next))


@router.post("/login", dependencies=FORM)
def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/"),
          db: Session = Depends(get_db)):
    where = network.group(address(request))
    one, everyone = (username.strip().lower()[:100], where), (where,)

    def again(message: str, status: int):
        return render(request, "login.html", None, status=status, error=message, username=username[:100],
                      next=safe_path(next))
    wait = max(ratelimit.wrong_passwords_account.wait(one), ratelimit.wrong_passwords_address.wait(everyone))
    if wait:
        return again(tr("Too many wrong passwords. Try again in {time}.", time=ratelimit.minutes(wait)), 429)
    try:
        user = accounts.log_in(db, username, password)
    except ServiceError as e:
        return again(e.message, e.status)
    if user is None:
        ratelimit.wrong_passwords_account.count(one)
        ratelimit.wrong_passwords_address.count(everyone)
        return again(tr("That username and password don't match."), 403)
    ratelimit.wrong_passwords_account.clear(one)
    network.note_address(db, user, address(request))
    start_session(request, user)
    return go(safe_path(next))


@router.get("/reset/{token}")
def reset_page(request: Request, token: str, db: Session = Depends(get_db)):
    return _reset_page(request, accounts.who_resets(db, token))


def _reset_page(request: Request, who: User, status: int = 200, error: str = ""):
    response = render(request, "reset.html", None, status=status, who=who, error=error)
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    return response


@router.post("/reset/{token}", dependencies=FORM)
def reset_password(request: Request, token: str, new: str = Form(""), db: Session = Depends(get_db)):
    who = accounts.who_resets(db, token)
    try:
        accounts.reset_password(db, token, new)
    except ServiceError as e:
        return _reset_page(request, who, e.status, e.message)
    request.session.clear()
    flash(request, tr("Your password is changed. Log in with the new one."))
    return go("/login")


@router.post("/logout", dependencies=FORM)
def logout(request: Request):
    language = request.session.get("language")
    request.session.clear()
    if language:
        request.session["language"] = language
    return go("/")


@router.post("/theme", dependencies=FORM)
def set_theme(request: Request, theme: str = Form(""), mode: str = Form(""), language: str = Form(""), back: str = Form("/"),
              user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """Each can be changed on its own. The language goes with the account, and the others with the browser."""
    if language in catalogs() and language != current():
        request.session["language"] = language
        if user is not None:
            user.language = language
            db.commit()
    response = go(safe_path(back))
    for name, value, known in (("theme", theme, THEMES), ("mode", mode, MODES)):
        if value in known:
            response.set_cookie(name, value, max_age=365 * 86400, samesite="lax", secure=settings.secure_cookies)
    return response


@router.post("/welcome/close", dependencies=FORM)
def close_welcome():
    """The notice for newcomers on the front page isn't shown again in this browser."""
    response = go("/")
    response.set_cookie("welcomed", "1", max_age=400 * 86400, samesite="lax", secure=settings.secure_cookies)  # the longest browsers allow
    return response


# ---- settings ------------------------------------------------------------------------------------


@router.get("/settings")
def settings_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return render(request, "settings.html", user, blocked=messages.blocked_by(db, user), max_bio=accounts.MAX_BIO)


@router.post("/settings/profile", dependencies=FORM)
def save_profile(request: Request, display_name: str = Form(""), bio: str = Form(""),
                 user: User = Depends(require_user), db: Session = Depends(get_db)):
    accounts.update_profile(db, user, display_name, bio)
    flash(request, tr("Saved."))
    return go(f"/u/{user.username}")


@router.post("/settings/password", dependencies=FORM)
def save_password(request: Request, old: str = Form(""), new: str = Form(""), user: User = Depends(require_user),
                  db: Session = Depends(get_db)):
    accounts.change_password(db, user, old, new)
    start_session(request, user)
    flash(request, tr("Your password is changed. You've been logged out everywhere else."))
    return go("/settings")


@router.post("/settings/logout", dependencies=FORM)
def log_out_elsewhere(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    accounts.log_out_elsewhere(db, user)
    start_session(request, user)
    flash(request, tr("You've been logged out everywhere else."))
    return go("/settings")


@router.post("/settings/delete", dependencies=FORM)
def delete_account(request: Request, password: str = Form(""), user: User = Depends(require_user),
                   db: Session = Depends(get_db)):
    accounts.delete_account(db, user, password)
    request.session.clear()
    flash(request, tr("Your account is deleted."))
    return go("/")


# ---- alerts ---------------------------------------------------------------------------------------


@router.get("/alerts")
def alerts_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """New ones are marked as new this time, and not the next."""
    rows = alerts.latest(db, user)
    new = {a.id for a in rows if not a.seen}
    found = bell.waiting(db, user)
    if bell.ring(db, user, found)[0]:
        bell.look(db, user)
    return render(request, "alerts.html", user, alerts=rows, new=new, found=found, watched=alerts.watched(db, user))


@router.get("/alerts/count")
def alerts_count(user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """For the envelope and bell on a page that's been open for a while."""
    count, about = bell.ring(db, user) if user else (0, "")
    return JSONResponse({"alerts": count, "about": about, "messages": messages.unread(db, user) if user else 0}, headers={"Cache-Control": "no-store"})


@router.post("/page/{page_id}/watch", dependencies=FORM)
def watch(page_id: int, stop: str = Form(""), back: str = Form(""), user: User = Depends(require_user),
          db: Session = Depends(get_db)):
    page = db.get(Page, page_id)
    if page is None or page.revision is None or page.wiki.deleted:
        raise HTTPException(404, tr("There's no such page."))
    alerts.set_watching(db, user, page, not stop)
    return go(safe_path(back or page.path))


# ---- people ----------------------------------------------------------------------------------------


@router.get("/u/{handle}")
def user_page(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    if wants_activitypub(request.headers.get("accept")):
        who = accounts.find_local(db, handle) if "@" not in handle else None
        if who is None:
            raise HTTPException(404, tr("Nobody here by that name"))
        return tombstone(who.ap_id) if who.deleted else ap(user_actor(who))
    who = accounts.find_handle(db, handle)
    if who is None:
        raise HTTPException(404, tr("Nobody by that name is known here."))
    if who.deleted:
        raise HTTPException(410, tr("This account has been deleted."))
    started = db.scalars(select(Wiki).where(Wiki.creator_id == who.id, Wiki.deleted.is_(False)).order_by(Wiki.name))
    revisions = pages.recent(db, author_id=who.id, limit=50)
    anonymity.reveal(db, user, revisions)
    return render(request, "user.html", user, who=who, revisions=revisions,
                  started=list(started), cleanups=cleanup.places(db, user, who))


@router.get("/u/{handle}/cleanup")
def cleanup_page(request: Request, handle: str, wiki: str = "", days: str = "7", user: User = Depends(require_user),
                 db: Session = Depends(get_db)):
    who, where = _to_clean(db, user, handle, wiki)
    return render(request, "cleanup.html", user, who=who, where=where, days=days, plan=cleanup.plan(db, who, where, days))


@router.post("/u/{handle}/cleanup", dependencies=FORM)
def clean_up(request: Request, handle: str, wiki: str = Form(""), days: str = Form("7"), stop: str = Form(""), started: str = Form(""),
             note: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    who, where = _to_clean(db, user, handle, wiki)
    done = cleanup.carry_out(db, user, who, where, days, bool(stop), bool(started), note)
    parts = [(done.back, many("{n} page put back", "{n} pages put back", done.back)),
             (done.deleted, many("{n} page deleted", "{n} pages deleted", done.deleted)),
             (done.comments, many("{n} comment removed", "{n} comments removed", done.comments)),
             (done.edits, many("{n} waiting edit turned down", "{n} waiting edits turned down", done.edits))]
    parts = [text for n, text in parts if n]
    flash(request, tr("Done: {list}.", list=joined(parts)) if parts else tr("Saved."))
    if done.left:
        flash(request, many("{n} page couldn't be put back. Have a look at it.", "{n} pages couldn't be put back. Have a look at them.", done.left))
    return go(f"/u/{who.handle}/cleanup?" + urlencode({"wiki": wiki, "days": days}))


def _to_clean(db: Session, user: User, handle: str, name: str) -> tuple[User, Wiki | None]:
    """Who to clean up after, and where: a subwiki here, or None for all of them."""
    who, where = accounts.find_handle(db, handle), wikis.find(db, name) if name else None
    if who is None or who.deleted or (name and (where is None or not where.local or where.deleted)):
        raise HTTPException(404, tr("There's nothing at this address."))
    cleanup.check(db, user, who, where)
    return who, where


# ---- admin --------------------------------------------------------------------------------------------


def require_admin(user: User = Depends(require_user)) -> User:
    if not user.is_admin:
        raise ServiceError(tr("Only admins can see this page."), 403)
    return user


@router.get("/admin")
def admin_page(request: Request, q: str = "", admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    here = list(db.scalars(select(Wiki).where(Wiki.local).order_by(Wiki.name)))
    counts = dict(db.execute(select(Delivery.status, func.count()).group_by(Delivery.status)).all())
    problems = db.scalars(select(Delivery).where(Delivery.last_error.is_not(None), Delivery.status != "done")
                          .order_by(Delivery.id.desc()).limit(20))
    return render(request, "admin.html", admin, q=q, imports=imports.waiting(db), reports=messages.reports(db),
                  signups=signups.waiting(db), signup_mode=signups.mode(db), max_filters=spam.MAX_PHRASES,
                  filters=spam.server_filters(db), bans=network.bans(db), DURATIONS=Table(wikis.DURATIONS), my_address=address(request),
                  offers=[(o, adoption.last_seen(db, o.wiki), wikis.accepted_edits(db, o.wiki, o.user)) for o in adoption.waiting(db)],
                  abandoned={w.id for w in adoption.abandoned(db)}, people=accounts.search(db, q), local_wikis=here,
                  page_counts=wikis.page_counts(db), counts=counts, problems=list(problems),
                  blocked=list(db.scalars(select(BlockedServer).order_by(BlockedServer.domain))))


@router.get("/admin/imports/{import_id}")
def import_page(request: Request, import_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    row, inside, problem = imports.look(db, admin, import_id)
    return render(request, "import.html", admin, row=row, inside=inside, problem=problem)


@router.get("/admin/imports/{import_id}/file")
def import_file(import_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    row = imports.get(db, admin, import_id)
    if not imports.path(row).is_file():
        raise ServiceError(tr("The file is missing from this server."), 404)
    return FileResponse(imports.path(row), media_type="application/octet-stream", filename=f"{row.name}{imports.path(row).suffix}")


@router.post("/admin/imports/{import_id}", dependencies=FORM)
def decide_import(request: Request, import_id: int, action: str = Form(""), reason: str = Form(""),
                  admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    if action == "approve":
        wiki = imports.approve(db, admin, import_id)
        flash(request, tr("{title} is imported as !{name}.", title=wiki.title, name=wiki.name))
        return go(wiki.path)
    if action != "refuse":
        raise ServiceError(tr("That can't be done."))
    row = imports.refuse(db, admin, import_id, reason)
    flash(request, tr("The import of !{name} is turned down, and its file is deleted.", name=row.name))
    return go("/admin")


@router.post("/admin/adoptions/{offer_id}", dependencies=FORM)
def decide_adoption(request: Request, offer_id: int, action: str = Form(""), reason: str = Form(""),
                    admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    if action not in ("accept", "decline"):
        raise ServiceError(tr("That can't be done."))
    row = adoption.decide(db, admin, offer_id, action == "accept", reason)
    flash(request, tr("{name} is a moderator of !{name2} now.", name=row.user.username, name2=row.wiki.name) if action == "accept"
          else tr("Turned down. {name} gets an alert.", name=row.user.username))
    return go("/admin")


@router.post("/admin/signups", dependencies=FORM)
def signup_mode(request: Request, mode: str = Form(""), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    signups.set_mode(db, admin, mode)
    flash(request, tr("Saved."))
    return go("/admin#new-accounts")


@router.post("/admin/signups/all", dependencies=FORM)
def refuse_signups(request: Request, last: int = Form(0), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    n = signups.refuse_all(db, admin, last)
    flash(request, many("{n} request is turned down.", "{n} requests are turned down.", n))
    return go("/admin")


@router.post("/admin/signups/{signup_id}", dependencies=FORM)
def decide_signup(request: Request, signup_id: int, action: str = Form(""), reason: str = Form(""),
                  admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    if action == "accept":
        flash(request, tr("{name} has an account now.", name=f"@{signups.approve(db, admin, signup_id).username}"))
    elif action == "decline":
        flash(request, tr("{name} is turned down, and can see that when logging in.", name=signups.refuse(db, admin, signup_id, reason).username))
    else:
        raise ServiceError(tr("That can't be done."))
    return go("/admin")


@router.post("/admin/filters", dependencies=FORM)
def server_filters(request: Request, filters: str = Form(""), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    spam.set_server_filters(db, admin, filters[:100_000])
    flash(request, tr("Saved."))
    return go("/admin#spam")


@router.post("/admin/addresses", dependencies=FORM)
def admin_addresses(request: Request, network_: str = Form("", alias="network"), note: str = Form(""), days: str = Form(""),
                    remove: int = Form(0), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    if remove:
        network.unban(db, admin, remove)
        flash(request, tr("The ban is lifted."))
    else:
        flash(request, tr("{network} is banned.", network=network.ban(db, admin, network_, note, days, address(request)).network))
    return go("/admin#addresses")


@router.post("/admin/reports/{report_id}", dependencies=FORM)
def close_report(request: Request, report_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    messages.close_report(db, report_id)
    flash(request, tr("The report is closed, and its copy of the messages is deleted."))
    return go("/admin")


@router.post("/admin/user", dependencies=FORM)
def admin_user(request: Request, username: str = Form(""), action: str = Form(""),
               admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    who = accounts.find_local(db, username)
    if who is None or who.is_bot or who.deleted:
        raise ServiceError(tr("There's no such account here."), 404)
    if who.id == admin.id:
        raise ServiceError(tr("You can't do that to your own account."))
    actions = {"suspend": (tr("{name} is suspended."), "suspended an account"),
               "unsuspend": (tr("{name} is no longer suspended."), "lifted a suspension"),
               "admin": (tr("{name} is an admin now."), "made an admin"),
               "unadmin": (tr("{name} is no longer an admin."), "removed an admin")}
    if action not in actions:
        raise ServiceError(tr("That can't be done."))
    done, logged = actions[action]
    if action in ("suspend", "unsuspend"):
        who.suspended = action == "suspend"
    else:
        who.is_admin = action == "admin"
    wikis.log(db, None, admin, logged, who.handle)
    db.commit()
    flash(request, done.replace("{name}", f"@{who.username}"))
    return go("/admin")


@router.post("/admin/reset", dependencies=FORM)
def admin_reset(request: Request, username: str = Form(""), admin: User = Depends(require_admin),
                db: Session = Depends(get_db)):
    who = accounts.find_local(db, username)
    if who is None or who.is_bot or who.deleted:
        raise ServiceError(tr("There's no such account here."), 404)
    response = render(request, "reset_link.html", admin, who=who, link=accounts.make_reset_link(db, admin, who),
                      days=accounts.RESET_DAYS)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/admin/server", dependencies=FORM)
def admin_server(request: Request, domain: str = Form(""), note: str = Form(""), remove: str = Form(""),
                 admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").strip("/@").split(":")[0]
    if not domain or not DOMAIN_RE.fullmatch(domain):
        raise ServiceError(tr("Give the server's domain, like example.com."))
    row = db.get(BlockedServer, domain)
    if remove:
        if row:
            db.delete(row)
    elif domain == settings.domain.split(":")[0]:
        raise ServiceError(tr("That's this server."))
    elif row is None:
        db.add(BlockedServer(domain=domain, note=clean_line(note, 300)))
    wikis.log(db, None, admin, "unblocked a server" if remove else "blocked a server", domain)
    db.commit()
    flash(request, tr("{server} is no longer blocked.", server=domain) if remove else tr("{server} is blocked.", server=domain))
    return go("/admin")


@router.post("/admin/wiki", dependencies=FORM)
def admin_wiki(request: Request, name: str = Form(""), action: str = Form(""), admin: User = Depends(require_admin),
               db: Session = Depends(get_db)):
    wiki = wikis.find(db, name)
    if wiki is None or not wiki.local:
        raise ServiceError(tr("There's no such subwiki here."), 404)
    wikis.set_deleted(db, admin, wiki, action == "delete")
    flash(request, tr("{name} is deleted.", name=f"!{wiki.name}") if wiki.deleted else tr("{name} is back.", name=f"!{wiki.name}"))
    return go("/admin")


@router.post("/admin/retry", dependencies=FORM)
def admin_retry(request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    n = 0
    for d in db.scalars(select(Delivery).where(Delivery.status.in_(("pending", "failed")))):
        d.status, d.next_attempt_at, n = "pending", utcnow(), n + 1
    db.commit()
    wake()
    flash(request, many("Trying {n} delivery again.", "Trying {n} deliveries again.", n))
    return go("/admin")

