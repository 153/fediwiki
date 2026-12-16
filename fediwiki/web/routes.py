"""Subwikis, pages, edits and review."""

from __future__ import annotations

import os
import tempfile
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from .. import accounts, alerts, archive, comments, editing, imports, pages, ratelimit, search, urls, wikis
from ..ap import remote, wants_activitypub
from ..ap.routes import ap, comment_response, edit_response, page_response, revision_response, tombstone
from ..ap.serialize import wiki_actor
from ..config import settings
from ..db import get_db
from ..errors import ServiceError
from ..merge import diff_rows
from ..models import Comment, Edit, LogEntry, Logo, Page, Revision, User, Wiki, utcnow
from ..wikitext import (HOME, Section, TitleError, clean_title, find_section, footnote_names, normalize_text, title_key,
                        with_definitions)
from ..wikitext import render as render_text
from .account_routes import FORM, go
from .deps import address, current_user, flash, render, require_user, safe_path
from .feeds import atom

router = APIRouter()


# ---- getting things from other servers, for someone waiting -----------------------------------------

def _may_fetch(request: Request, user: User | None) -> None:
    limiter, key = ((ratelimit.fetches_member, (user.id,)) if user else (ratelimit.fetches_guest, (address(request),)))
    if not limiter.allow(key):
        raise ServiceError("You've opened many pages from other servers. " +
                           ("Try again later." if user else "Log in, or try again later."), 429)


def find_wiki(request: Request, db: Session, handle: str, user: User | None) -> Wiki:
    name, _, domain = handle.lower().lstrip("!").partition("@")
    wiki = wikis.find(db, handle)
    if not domain or domain == settings.domain:
        if wiki is None:
            raise HTTPException(404, f"There's no subwiki called !{name} on this server.")
    elif wiki is None or (wiki.fetched_at and (utcnow() - wiki.fetched_at) > remote.ACTOR_REFRESH and remote.reachable(domain)):
        if wiki is None:
            if not remote.reachable(domain):
                raise ServiceError(f"{domain} couldn't be reached. Try again in a minute.", 502)
            _may_fetch(request, user)
        try:
            wiki = remote.get_wiki(db, name, domain)
        except remote.FetchError as e:
            raise ServiceError(f"!{name}@{domain} couldn't be opened: {e}.", 404 if e.gone else 502) from None
    if remote.is_blocked(db, wiki.domain):
        raise HTTPException(403, "This server doesn't connect to that one.")
    if wiki.deleted:
        raise HTTPException(410, "This subwiki has been deleted.")
    return wiki


def wiki_context(db: Session, wiki: Wiki, user: User | None, page: Page | None = None) -> dict:
    """What the frame around a subwiki's pages needs, and with a `page`, its tabs."""
    ctx = {"wiki": wiki, "moderator": wikis.can_moderate(db, user, wiki), "follow": wikis.follow_of(db, wiki, user),
           "indexable": wiki.local and wikis.established(db, wiki),
           "menu_html": pages.rendered(db, wiki, wiki.menu, category_lines=False).html if wiki.menu else ""}
    if page is not None:
        ctx.update(watching=alerts.watching(db, user, page), talk_count=comments.count(db, page))
    return ctx


def _page(db: Session, page_id: int) -> Page:
    page = db.get(Page, page_id)
    if page is None or page.revision is None or page.wiki.deleted or remote.is_blocked(db, page.wiki.domain):
        raise HTTPException(404, "There's no such page.")
    return page


def _live_page(db: Session, page_id: int) -> Page:
    page = _page(db, page_id)
    if page.deleted:
        raise HTTPException(410, "This page has been deleted.")
    return page


# ---- the server's own pages ---------------------------------------------------------------------------


@router.get("/")
def front(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    main = wikis.find(db, settings.main_wiki) if settings.main_wiki else None
    home = pages.find(db, main, HOME) if main and main.local and not main.deleted else None
    follows = wikis.following(db, user) if user else []
    followed = [f.wiki_id for f in follows]
    known = db.scalars(select(Wiki).where(Wiki.local.is_(False), Wiki.deleted.is_(False)).order_by(Wiki.name).limit(50))
    return render(request, "front.html", user, here_wikis=wikis.local_wikis(db), counts=wikis.page_counts(db),
                  known=[w for w in known if not remote.is_blocked(db, w.domain)], follows=follows, main=main, home=home,
                  home_html=pages.rendered(db, main, home.revision.source).html if home else "",
                  followed=pages.recent(db, followed, limit=15) if followed else [],
                  revisions=pages.recent(db, limit=15))


@router.get("/about")
def about(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    admins = db.scalars(select(User).where(User.local, User.is_admin, User.deleted.is_(False)).order_by(User.id))
    return render(request, "about.html", user, admins=list(admins))


@router.get("/help")
def help_page(request: Request, user: User | None = Depends(current_user)):
    return render(request, "help.html", user)


@router.get("/log")
def server_log(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    entries = db.scalars(select(LogEntry).order_by(LogEntry.id.desc()).limit(200))
    return render(request, "log.html", user, wiki=None, entries=list(entries))


@router.get("/robots.txt")
def robots():
    return PlainTextResponse("User-agent: *\nDisallow: /page/\nDisallow: /rev/\nDisallow: /edits\nDisallow: /search\n"
                             "Disallow: /wiki/\nDisallow: /login\nDisallow: /register\nDisallow: /reset/\n")


@router.get("/search")
def search_page(request: Request, q: str = "", wiki: str = "", user: User | None = Depends(current_user),
                db: Session = Depends(get_db)):
    q = q.strip()[:500]
    error = ""
    if q.startswith(("!", "https://", "http://")):
        if q.startswith(settings.base_url + "/"):
            return go(safe_path(q.removeprefix(settings.base_url)))
        _may_fetch(request, user)
        try:
            found = remote.find_by_text(db, q)
            if found is not None:
                return go(found.path)
        except remote.FetchError as e:
            error = f"Couldn't open {q}: {e}."
    inside = wikis.find(db, wiki) if wiki else None
    hits = [(db.get(Page, i), snippet) for i, snippet in search.find(db, q, inside.id if inside else None)] \
        if not error else []
    return render(request, "search.html", user, q=q, hits=hits, inside=inside, error=error)


# ---- starting subwikis ----------------------------------------------------------------------------------


@router.get("/new-wiki")
def new_wiki_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    wikis.check_can_create(db, user)
    return render(request, "new_wiki.html", user, form={}, licenses=wikis.LICENSES, error="",
                  asked=imports.of(db, user))


@router.post("/new-wiki", dependencies=FORM)
def new_wiki(request: Request, name: str = Form(""), title: str = Form(""), description: str = Form(""),
             license: str = Form(""), policy: str = Form("reviewNewcomers"), user: User = Depends(require_user),
             db: Session = Depends(get_db)):
    try:
        wiki = wikis.create(db, user, name, title, description, license, policy)
    except ServiceError as e:
        db.rollback()
        form = {"name": name, "title": title, "description": description, "license": license, "policy": policy}
        return render(request, "new_wiki.html", user, status=e.status, form=form, licenses=wikis.LICENSES,
                      error=e.message, asked=imports.of(db, user))
    flash(request, f"{wiki.title} is ready. This is its front page.")
    return go(wiki.path)


@router.post("/restore", dependencies=FORM)
def restore(request: Request, name: str = Form(""), download: UploadFile = File(...), user: User = Depends(require_user),
            db: Session = Depends(get_db)):
    if (download.size or 0) > settings.restore_max_mb * 1_000_000:
        raise ServiceError(f"A download can be at most {settings.restore_max_mb} MB here.", 413)
    if not user.is_admin:
        imports.ask(db, user, download.file, download.size or 0, name)
        flash(request, "Sent. An admin of this server will look at it before it's imported.")
        return go("/new-wiki")
    wikis.check_can_create(db, user)
    wiki = archive.restore(db, user, download.file, name)
    flash(request, f"{wiki.title} is imported, with its history and credits.")
    return go(wiki.path)


@router.post("/restore/withdraw", dependencies=FORM)
def withdraw_import(user: User = Depends(require_user), db: Session = Depends(get_db)):
    imports.withdraw(db, user)
    return go("/new-wiki")


# ---- subwikis and their pages --------------------------------------------------------------------------------


@router.get("/w/{handle}")
def wiki_home(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    if wants_activitypub(request.headers.get("accept")):
        wiki = wikis.find(db, handle)
        if wiki is None or not wiki.local:
            raise HTTPException(404, "There's no such subwiki here")
        return tombstone(wiki.ap_id) if wiki.deleted else ap(wiki_actor(wiki))
    return show_page(request, db, find_wiki(request, db, handle, user), HOME, user)


@router.get("/w/{handle}/{title:path}")
def wiki_page(request: Request, handle: str, title: str, redirect: str = "", user: User | None = Depends(current_user),
              db: Session = Depends(get_db)):
    if wants_activitypub(request.headers.get("accept")):
        wiki = wikis.find(db, handle)
        return page_response(db, pages.find(db, wiki, title) if wiki and wiki.local else None)
    wiki = find_wiki(request, db, handle, user)
    kind, _, name = title.partition(":")
    if kind.strip().lower() == "category" and name.strip():          # where MediaWiki has them
        return RedirectResponse(urls.category_path(wiki.handle, name.strip()), status_code=302)
    try:
        title = clean_title(title)
    except TitleError as e:
        raise HTTPException(404, str(e)) from None
    return show_page(request, db, wiki, title, user, follow_redirect=redirect != "no")


def show_page(request: Request, db: Session, wiki: Wiki, title: str, user: User | None, follow_redirect: bool = True):
    page, unreachable = pages.find(db, wiki, title), False
    if not wiki.local and (page is None or remote.is_stale(db, page)):
        if page is None:
            _may_fetch(request, user)
        try:
            if not remote.reachable(wiki.domain):
                raise remote.FetchError("it was down a moment ago")
            if page is None:
                page = remote.look_up(db, wiki, title)
            else:
                remote.refresh(db, page)
                page = pages.find(db, wiki, title)
        except remote.FetchError:
            db.rollback()
            unreachable = True
    ctx = wiki_context(db, wiki, user)
    if page is None:
        return render(request, "missing.html", user, status=502 if unreachable else 404, title=title,
                      unreachable=unreachable, close=pages.suggest(db, wiki, title[:20]), **ctx)
    ctx = wiki_context(db, wiki, user, page)
    may_edit = ctx["moderator"] or not page.protected
    out = pages.rendered(db, wiki, page.revision.source, section_links=True,
                         edit=f"/page/{page.id}/edit" if may_edit else "")
    came_from = request.query_params.get("from")
    if out.redirect and follow_redirect and not came_from:
        return RedirectResponse(f"{out.redirect.path().split('#')[0]}?from={quote(page.title)}", status_code=302)
    if title_key(title) != page.title_key and not came_from:
        return RedirectResponse(f"{page.path}?from={quote(title)}", status_code=301 if wiki.local else 302)
    mine = []
    if user:
        mine = list(db.scalars(select(Edit).where(Edit.author_id == user.id, Edit.page_id == page.id,
                                                  Edit.status.in_(("sending", "held")))))
    return render(request, "page.html", user, page=page, out=out, unreachable=unreachable, came_from=came_from,
                  categories=pages.categories_of(db, page), writers=pages.contributors(db, page)[:6], mine=mine,
                  is_home=page.title_key == title_key(HOME), **ctx)


@router.get("/wiki/{handle}/pages")
def list_pages(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    ctx = wiki_context(db, wiki, user)
    return render(request, "pages.html", user, pages=pages.all_pages(db, wiki), categories=pages.categories(db, wiki),
                  wanted=pages.wanted(db, wiki) if wiki.local else [],
                  deleted=pages.deleted_pages(db, wiki) if ctx["moderator"] else [], **ctx)


@router.get("/wiki/{handle}/category/{name:path}")
def category(request: Request, handle: str, name: str, user: User | None = Depends(current_user),
             db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    found = pages.in_category(db, wiki, name)
    return render(request, "category.html", user, category=pages.category_name(db, wiki, name), count=len(found),
                  letters=pages.by_letter(found), **wiki_context(db, wiki, user))


@router.get("/wiki/{handle}/recent")
def recent(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    return render(request, "recent.html", user, revisions=pages.recent(db, [wiki.id], limit=100),
                  comments=comments.recent(db, wiki),
                  **wiki_context(db, wiki, user))


@router.get("/wiki/{handle}/feed")
def wiki_feed(request: Request, handle: str, db: Session = Depends(get_db)):
    """A copy's feed has what this server has been told. It never asks another server."""
    wiki = wikis.find(db, handle)
    if wiki is None or wiki.deleted or remote.is_blocked(db, wiki.domain):
        raise HTTPException(404, "There's no such subwiki here.")
    return atom(request, f"Changes in {wiki.title}", wiki.path, pages.recent(db, [wiki.id], limit=50))


@router.get("/page/{page_id}/feed")
def page_feed(request: Request, page_id: int, db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    return atom(request, f"Changes to {page.title}, in {page.wiki.title}", page.path, pages.history(db, page)[:50])


@router.get("/wiki/{handle}/log")
def wiki_log(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    entries = db.scalars(select(LogEntry).where(LogEntry.wiki_id == wiki.id).order_by(LogEntry.id.desc()).limit(200))
    return render(request, "log.html", user, entries=list(entries), **wiki_context(db, wiki, user))


@router.post("/wiki/{handle}/follow", dependencies=FORM)
def follow(request: Request, handle: str, stop: str = Form(""), back: str = Form(""), user: User = Depends(require_user),
           db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    if stop:
        wikis.unfollow(db, user, wiki)
    else:
        wikis.follow(db, user, wiki)
    return go(safe_path(back or wiki.path))


# ---- pictures ---------------------------------------------------------------------------------------------------


@router.get("/files/{name}/{filename}")
def picture(name: str, filename: str, db: Session = Depends(get_db)):
    wiki = wikis.find(db, name)
    file = wikis.find_file(db, wiki, filename) if wiki and wiki.local and not wiki.deleted else None
    if file is None:
        raise HTTPException(404, "There's no such picture.")
    return Response(file.data, media_type=file.media_type, headers={"Cache-Control": "public, max-age=86400"})


@router.get("/wiki/{handle}/files")
def list_files(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    if not wiki.local:
        raise HTTPException(404, f"This subwiki's pictures are listed on {wiki.domain}.")
    return render(request, "files.html", user, files=wikis.files(db, wiki), **wiki_context(db, wiki, user))


@router.post("/wiki/{handle}/files", dependencies=FORM)
def add_file(request: Request, handle: str, name: str = Form(""), credit: str = Form(""), picture: UploadFile = File(...),
             user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    data = picture.file.read(settings.upload_max_mb * 1_000_000 + 1)
    file = wikis.add_file(db, user, wiki, name or picture.filename or "", data, credit)
    flash(request, f"Added. Put [[File:{file.name}|A caption]] in a page to show it.")
    return go(f"/wiki/{wiki.handle}/files")


@router.post("/wiki/{handle}/files/delete", dependencies=FORM)
def delete_file(request: Request, handle: str, name: str = Form(""), user: User = Depends(require_user),
                db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    file = wikis.find_file(db, wiki, name)
    if file is None:
        raise HTTPException(404, "There's no such picture.")
    wikis.delete_file(db, user, wiki, file)
    flash(request, f"{name} is deleted.")
    return go(f"/wiki/{wiki.handle}/files")


# ---- running a subwiki -------------------------------------------------------------------------------------------------


@router.get("/wiki/{handle}/settings")
def wiki_settings(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    wikis.require_moderator(db, user, wiki)
    return render(request, "wiki_settings.html", user, roles=wikis.roles(db, wiki), **wiki_context(db, wiki, user))


@router.post("/wiki/{handle}/settings", dependencies=FORM)
def save_wiki_settings(request: Request, handle: str, title: str = Form(""), description: str = Form(""),
                       policy: str = Form(""), talk: str = Form("wikis"), user: User = Depends(require_user),
                       db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    wikis.update(db, user, wiki, title, description, policy, talk)
    flash(request, "Saved.")
    return go(f"/wiki/{wiki.handle}/settings")


@router.post("/wiki/{handle}/look", dependencies=FORM)
def save_look(request: Request, handle: str, accent: str = Form(""), menu: str = Form(""), no_logo: str = Form(""),
              logo: UploadFile | None = File(None), user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    data = b"" if logo is None else logo.file.read(settings.upload_max_mb * 1_000_000 + 1)
    wikis.set_look(db, user, wiki, accent, menu, data, bool(no_logo))
    flash(request, "Saved.")
    return go(f"/wiki/{wiki.handle}/settings#look")


@router.get("/logo/{name}.png")
def logo(name: str, db: Session = Depends(get_db)):
    wiki = wikis.find(db, name)
    picture = db.get(Logo, wiki.id) if wiki and wiki.local and not wiki.deleted else None
    if picture is None:
        raise HTTPException(404, "There's no such picture.")
    return Response(picture.data, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@router.post("/wiki/{handle}/role", dependencies=FORM)
def set_role(request: Request, handle: str, who: str = Form(""), role: str = Form(""), note: str = Form(""),
             user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    target = accounts.find_handle(db, who)
    if target is None:
        raise ServiceError(f"Nobody called {who} is known here. For someone on another server, use name@server; "
                           "they're known once they've edited something here.", 404)
    wikis.set_role(db, user, wiki, target, role, note)
    flash(request, "Saved.")
    return go(f"/wiki/{wiki.handle}/settings")


@router.get("/wiki/{handle}/download")
def download(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    wikis.require_moderator(db, user, wiki)
    fd, path = tempfile.mkstemp(suffix=".zip", prefix="fediwiki-")
    try:
        with os.fdopen(fd, "wb") as out:
            archive.download(db, wiki, out)
    except BaseException:
        os.unlink(path)
        raise
    return FileResponse(path, media_type="application/zip", filename=f"{wiki.name}-{utcnow():%Y-%m-%d}.zip",
                        background=BackgroundTask(os.unlink, path))


# ---- pages by number ----------------------------------------------------------------------------------------------------


@router.get("/page/{page_id}")
def page_by_id(request: Request, page_id: int, db: Session = Depends(get_db)):
    if wants_activitypub(request.headers.get("accept")):
        return page_response(db, db.get(Page, page_id))
    return go(_live_page(db, page_id).path)


@router.get("/page/{page_id}/history")
def history(request: Request, page_id: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    page = _page(db, page_id)
    ctx = wiki_context(db, page.wiki, user, page)
    if page.deleted and not ctx["moderator"]:
        raise HTTPException(410, "This page has been deleted.")
    incomplete = False
    if not page.wiki.local:
        try:
            if remote.reachable(page.wiki.domain):
                remote.fetch_history(db, page)
        except remote.FetchError:
            db.rollback()
        incomplete = len(pages.history(db, page)) < page.revision_number
    return render(request, "history.html", user, page=page, revisions=pages.history(db, page), incomplete=incomplete,
                  writers=pages.contributors(db, page), **ctx)


@router.get("/page/{page_id}/links")
def what_links_here(request: Request, page_id: int, user: User | None = Depends(current_user),
                    db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    return render(request, "links.html", user, page=page, pages=pages.links_here(db, page),
                  **wiki_context(db, page.wiki, user, page))


def _source(db: Session, revision: Revision) -> str:
    if revision.source is None:
        try:
            remote.fetch_source(db, revision)
        except remote.FetchError as e:
            raise ServiceError(f"That version's text couldn't be fetched: {e}.", 502) from None
    return revision.source or ""


@router.get("/rev/{revision_id}")
def revision_page(request: Request, revision_id: int, user: User | None = Depends(current_user),
                  db: Session = Depends(get_db)):
    revision = db.get(Revision, revision_id)
    if wants_activitypub(request.headers.get("accept")):
        return revision_response(db, revision)
    if revision is None:
        raise HTTPException(404, "There's no such version.")
    page = _page(db, revision.page_id)
    ctx = wiki_context(db, page.wiki, user, page)
    if page.deleted and not ctx["moderator"]:
        raise HTTPException(410, "This page has been deleted.")
    source = _source(db, revision)
    return render(request, "revision.html", user, page=page, revision=revision, source=source,
                  out=pages.rendered(db, page.wiki, source), **ctx)


@router.get("/page/{page_id}/diff")
def diff(request: Request, page_id: int, new: int, old: int | None = None, user: User | None = Depends(current_user),
         db: Session = Depends(get_db)):
    """What changed between two versions, by number. Without `old`, from the one before."""
    page = _page(db, page_id)
    ctx = wiki_context(db, page.wiki, user, page)
    if page.deleted and not ctx["moderator"]:
        raise HTTPException(410, "This page has been deleted.")
    old = new - 1 if old is None else old
    if old > new:
        old, new = new, old

    def get(number: int) -> Revision | None:
        return db.scalar(select(Revision).where(Revision.page_id == page.id, Revision.number == number))
    after, before = get(new), get(old) if old else None
    if (after is None or (old and before is None)) and not page.wiki.local:
        try:
            remote.fetch_history(db, page)
        except remote.FetchError:
            db.rollback()
        after, before = get(new), get(old) if old else None
    if after is None or (old and before is None):
        raise HTTPException(404, "There's no such version.")
    rows = diff_rows(_source(db, before) if before else "", _source(db, after))
    return render(request, "diff.html", user, page=page, before=before, after=after, rows=rows, **ctx)


# ---- editing -----------------------------------------------------------------------------------------------------------------


def _editor(request: Request, db: Session, user: User, wiki: Wiki, page: Page | None, *, title: str, source: str,
            summary: str = "", base: Revision | None = None, replaces: Edit | None = None, error: str = "",
            status: int = 200, fixing: bool = False, section: Section | None = None):
    """With a `section`, `source` is only that section's text."""
    review = wikis.needs_review(db, wiki, user) if wiki.local else (
        wiki.edit_policy != "open" and wikis.accepted_edits(db, wiki, user) < settings.newcomer_edits)
    return render(request, "edit.html", user, status=status, page=page, title=title, source=source, summary=summary,
                  base=base, replaces=replaces, error=error, review=review, fixing=fixing,
                  section=section, notes=footnote_names(section.rest) if section else [],
                  keep_title=page is not None and page.title_key == title_key(HOME),
                  **wiki_context(db, wiki, user, page))


def _submit(request: Request, db: Session, user: User, wiki: Wiki, page: Page | None, title: str, source: str,
            summary: str, base: Revision | None = None, revert_to: Revision | None = None, replaces: Edit | None = None,
            section: Section | None = None):
    whole, note = source, summary
    if section:
        whole = section.replaced(source)
        note = f"In “{section.title}”" + (f": {summary.strip()}" if summary.strip() else "")
    try:
        edit = editing.propose(db, user, wiki, page, title, whole, note, base, revert_to, replaces)
    except ServiceError as e:
        db.rollback()
        return _editor(request, db, user, wiki, page, title=title, source=source, summary=summary, base=base,
                       replaces=replaces, error=e.message, status=e.status, section=section)
    if edit.status == "accepted":
        flash(request, "Saved. Someone else had changed the page meanwhile, so your changes were combined with theirs."
              if edit.revision.merged else "Saved.")
        return go(edit.page.path + (_back_to(section, source, edit.revision.source or "") if section else ""))
    return go(f"/edits/{edit.id}")


def _back_to(section: Section, text: str, page: str) -> str:
    """Where the section is now. Its heading may have been changed."""
    first = render_text(text, "page", settings.domain).toc[:1]
    for anchor in [section.anchor] if first and first[0][2] == section.title else [a for _, a, _ in first]:
        if find_section(page, anchor):
            return f"#{quote(anchor)}"
    return ""


def _replaced(db: Session, user: User, edit_id: str) -> Edit | None:
    edit = db.get(Edit, int(edit_id)) if edit_id.isdigit() else None
    return edit if edit and edit.author_id == user.id else None


@router.get("/wiki/{handle}/new")
def new_page_form(request: Request, handle: str, title: str = "", user: User = Depends(require_user),
                  db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    if title and (page := pages.find(db, wiki, title)):
        return go(f"/page/{page.id}/edit")
    return _editor(request, db, user, wiki, None, title=title[:200], source="")


@router.post("/wiki/{handle}/new", dependencies=FORM)
def new_page(request: Request, handle: str, title: str = Form(""), source: str = Form(""), summary: str = Form(""),
             replaces: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    return _submit(request, db, user, wiki, None, title, source, summary, replaces=_replaced(db, user, replaces))


@router.get("/page/{page_id}/edit")
def edit_form(request: Request, page_id: int, section: str = "", user: User = Depends(require_user),
              db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    if not page.wiki.local and remote.reachable(page.wiki.domain):
        try:                                   # start from the newest version, to avoid a conflict later
            remote.refresh(db, page)
        except remote.FetchError:
            db.rollback()
        page = _live_page(db, page_id)
    source = page.revision.source or ""
    part = find_section(source, section) if section else None
    if section and part is None:
        flash(request, "That section isn't in the page any more, so this is the whole page.")
    return _editor(request, db, user, page.wiki, page, title=page.title, source=part.text if part else source,
                   base=page.revision, section=part)


@router.post("/page/{page_id}/edit", dependencies=FORM)
def edit_page(request: Request, page_id: int, base: int = Form(0), title: str = Form(""), source: str = Form(""),
              summary: str = Form(""), replaces: str = Form(""), section: str = Form(""),
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _page(db, page_id)
    start = db.get(Revision, base)
    if start is not None and start.page_id != page.id:
        start = None
    part = find_section(_source(db, start), section) if section and start else None
    if section and part is None:                # never take a section's text for the whole page
        raise ServiceError("The section this edit was for can't be found. Go back, copy your text, and edit the page again.")
    return _submit(request, db, user, page.wiki, page, title or page.title, source, summary, base=start,
                   replaces=_replaced(db, user, replaces), section=part)


@router.post("/page/{page_id}/revert", dependencies=FORM)
def revert(request: Request, page_id: int, number: int = Form(...), user: User = Depends(require_user),
           db: Session = Depends(get_db)):
    """Put an older version back, as a new one."""
    page = _live_page(db, page_id)
    target = db.scalar(select(Revision).where(Revision.page_id == page.id, Revision.number == number))
    if target is None:
        raise HTTPException(404, "There's no such version.")
    return _submit(request, db, user, page.wiki, page, page.title, _source(db, target), f"Put back version {number}",
                   base=page.revision, revert_to=target)


@router.post("/preview", dependencies=FORM)
def preview(handle: str = Form(""), source: str = Form(""), base: int = Form(0), section: str = Form(""),
            user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = wikis.find(db, handle)
    if wiki is None or len(source) > wiki.max_source_bytes * 2:
        raise ServiceError("This can't be previewed.")
    source = normalize_text(source)
    start = db.get(Revision, base) if section else None
    if start and start.page.wiki_id == wiki.id and not start.page.deleted and (part := find_section(start.source or "", section)):
        source = with_definitions(source, part.rest)
    out = pages.rendered(db, wiki, source)
    return JSONResponse({"html": out.html, "categories": out.categories})


@router.get("/api/titles")
def titles(q: str = "", wiki: str = "", db: Session = Depends(get_db)):
    """For completing [[links]]. `q` may name another subwiki this server knows: !name/Bre"""
    found = wikis.find(db, wiki)
    prefix = ""
    if q.startswith("!") and "/" in q:
        address_, q = q.split("/", 1)
        other = address_ if "@" in address_ or found is None or found.local else f"{address_}@{found.domain}"
        found, prefix = wikis.find(db, other), f"{address_}/"
    if found is None or found.deleted or not q.strip():
        return []
    kind, colon, rest = q.partition(":")
    if colon and kind.strip().lower() in ("file", "category"):
        names = wikis.suggest_files if kind.strip().lower() == "file" else pages.suggest_categories
        return [f"{kind.strip().capitalize()}:{name}" for name in names(db, found, rest[:100])]
    return [prefix + t for t in pages.suggest(db, found, q[:100])]


# ---- edits and their answers ------------------------------------------------------------------------------------------------------


def _edit(db: Session, edit_id: int, user: User) -> Edit:
    edit = db.get(Edit, edit_id)
    if edit is None or not (edit.author_id == user.id or wikis.can_moderate(db, user, edit.wiki)):
        raise HTTPException(404, "There's no such edit.")
    return edit


@router.get("/edit/{token}")
def edit_by_token(request: Request, token: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    if wants_activitypub(request.headers.get("accept")):
        return edit_response(db, token)
    edit = db.scalar(select(Edit).where(Edit.ap_id == f"{urls.base()}/edit/{token}"))
    if edit is None or user is None or edit.author_id != user.id:
        raise HTTPException(404, "There's no such edit.")
    return go(f"/edits/{edit.id}")


@router.get("/edits")
def my_edits(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    edits = db.scalars(select(Edit).where(Edit.author_id == user.id).order_by(Edit.id.desc()).limit(100))
    return render(request, "edits.html", user, edits=list(edits))


@router.get("/edits/{edit_id}")
def edit_status(request: Request, edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    edit = _edit(db, edit_id, user)
    before = edit.base_source
    if before is None and edit.base_ap_id:
        base = db.scalar(select(Revision).where(Revision.ap_id == edit.base_ap_id))
        before = base.source if base else None
    return render(request, "edit_status.html", user, edit=edit, rows=diff_rows(before or "", edit.source),
                  mine=edit.author_id == user.id, held_here=edit.status == "held" and edit.wiki.local,
                  **wiki_context(db, edit.wiki, user))


@router.get("/edits/{edit_id}/status")
def edit_status_json(edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return JSONResponse({"status": _edit(db, edit_id, user).status})


@router.post("/edits/{edit_id}/withdraw", dependencies=FORM)
def withdraw(request: Request, edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    editing.withdraw(db, user, _edit(db, edit_id, user))
    flash(request, "The edit is withdrawn. Its text is still here if you want it.")
    return go(f"/edits/{edit_id}")


@router.get("/edits/{edit_id}/fix")
def fix_edit(request: Request, edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Open an edit that didn't go through in the editor again."""
    edit = _edit(db, edit_id, user)
    if edit.author_id != user.id or edit.status not in ("refused", "unanswered", "withdrawn"):
        raise ServiceError("This edit can't be sent again.")
    source, title = edit.source, edit.title
    base = db.scalar(select(Revision).where(Revision.ap_id == edit.base_ap_id)) if edit.base_ap_id else None
    merged = editing.conflict_of(edit)
    if merged is not None:
        source, base = merged.marked(), edit.revision
        if title == edit.base_title:
            title = edit.revision.title
    return _editor(request, db, user, edit.wiki, edit.page, title=title, source=source, summary=edit.summary, base=base,
                   replaces=edit, fixing=merged is not None)


@router.get("/review")
def review(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    mine = wikis.moderated_by(db, user)
    edits = wikis.held_edits(db, mine)
    return render(request, "review.html", user, edits=edits, moderates=bool(mine),
                  comments=[(c, pages.rendered(db, c.page.wiki, c.source, category_lines=False).html) for c in comments.held(db, mine)],
                  known={e.id: wikis.accepted_edits(db, e.wiki, e.author) for e in edits})


@router.post("/edits/{edit_id}/approve", dependencies=FORM)
def approve(request: Request, edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    edit = _edit(db, edit_id, user)
    editing.approve(db, user, edit)
    if edit.status == "accepted":
        flash(request, f"Approved: {edit.page.title} is updated.")
    else:
        flash(request, f"It couldn't be applied, and {edit.author.handle} has been told why: "
                       f"{editing.REASONS.get(edit.reason or '', edit.reason)}", "error")
    return go("/review")


@router.post("/edits/{edit_id}/reject", dependencies=FORM)
def reject(request: Request, edit_id: int, note: str = Form(""), user: User = Depends(require_user),
           db: Session = Depends(get_db)):
    edit = _edit(db, edit_id, user)
    editing.reject(db, user, edit, note)
    flash(request, f"Turned down. {edit.author.handle} has been told.")
    return go("/review")


# ---- talk pages --------------------------------------------------------------------------------------------------------------------------


def _talk(request: Request, db: Session, page: Page, user: User | None, status: int = 200, error: str = "",
          draft: str = "", title: str = "", topic: int = 0):
    wiki, unreachable = page.wiki, False
    if wiki.comment_policy and not error and remote.talk_is_stale(db, page):
        page_id = page.id
        try:
            if not remote.reachable(wiki.domain):
                raise remote.FetchError("it was down a moment ago")
            remote.refresh_talk(db, page)
        except remote.FetchError:
            db.rollback()
            unreachable = True
        page = _live_page(db, page_id)
    found = comments.topics(db, page, user)
    html = {c.id: pages.rendered(db, wiki, c.source, category_lines=False).html for t in found for c in (t.start, *t.replies) if c.status != "removed"}
    return render(request, "talk.html", user, status=status, page=page, topics=found, html=html, error=error, draft=draft,
                  title=title, answering=topic, unreachable=unreachable,
                  review=user is not None and wiki.local and comments.needs_review(db, wiki, user),
                  **wiki_context(db, wiki, user, page))


@router.get("/page/{page_id}/talk")
def talk(request: Request, page_id: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    return _talk(request, db, _live_page(db, page_id), user)


@router.post("/page/{page_id}/talk", dependencies=FORM)
def add_comment(request: Request, page_id: int, source: str = Form(""), title: str = Form(""), topic: int = Form(0),
                user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    about = db.get(Comment, topic) if topic else None
    try:
        if topic and about is None:
            raise ServiceError("The topic you're replying to has been removed.")
        comment = comments.post(db, user, page, source, title, about)
    except ServiceError as e:
        db.rollback()
        return _talk(request, db, _live_page(db, page_id), user, e.status, e.message, source, title, topic)
    if comment.status == "held":
        flash(request, "Sent. A moderator looks at people's first few comments here before others can see them.")
    return go(comment.path)


def _comment(db: Session, comment_id: int) -> Comment:
    comment = db.get(Comment, comment_id)
    if comment is None or comment.author is None:
        raise HTTPException(404, "There's no such comment.")
    return comment


@router.get("/comment/{token}")
def comment_by_token(request: Request, token: str, db: Session = Depends(get_db)):
    comment = db.scalar(select(Comment).where(Comment.ap_id == f"{urls.base()}/comment/{token}"))
    if wants_activitypub(request.headers.get("accept")):
        return comment_response(db, comment)
    if comment is None or comment.status != "shown":
        raise HTTPException(404, "There's no such comment.")
    return go(comment.path)


@router.get("/comments/{comment_id}/status")
def comment_status(comment_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    comment = _comment(db, comment_id)
    if comment.author_id != user.id:
        raise HTTPException(404, "There's no such comment.")
    return JSONResponse({"status": comment.status})


@router.post("/comments/{comment_id}/remove", dependencies=FORM)
def remove_comment(request: Request, comment_id: int, note: str = Form(""), user: User = Depends(require_user),
                   db: Session = Depends(get_db)):
    comment = _comment(db, comment_id)
    comments.remove(db, user, comment, note)
    flash(request, "The comment is removed.")
    return go(f"/page/{comment.page_id}/talk")


@router.post("/comments/{comment_id}/approve", dependencies=FORM)
def approve_comment(request: Request, comment_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    comment = _comment(db, comment_id)
    comments.approve(db, user, comment)
    if comment.status == "shown":
        flash(request, "Approved. Everyone can see the comment now.")
    else:
        flash(request, f"It couldn't be shown. {comments.REASONS.get(comment.reason or '', '')}", "error")
    return go("/review")


@router.post("/comments/{comment_id}/reject", dependencies=FORM)
def reject_comment(request: Request, comment_id: int, note: str = Form(""), user: User = Depends(require_user),
                   db: Session = Depends(get_db)):
    comments.reject(db, user, _comment(db, comment_id), note)
    flash(request, "Turned down.")
    return go("/review")


# ---- moderating pages -----------------------------------------------------------------------------------------------------------------


@router.post("/page/{page_id}/protect", dependencies=FORM)
def protect(request: Request, page_id: int, on: str = Form(""), user: User = Depends(require_user),
            db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    editing.set_protected(db, user, page, bool(on))
    flash(request, "Locked. Only moderators can edit this page now." if on else "Unlocked. Others can edit this page again.")
    return go(page.path)


@router.post("/page/{page_id}/rename", dependencies=FORM)
def rename_page(request: Request, page_id: int, title: str = Form(""), note: str = Form(""),
                user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    wikis.require_moderator(db, user, page.wiki)
    try:
        editing.rename(db, user, page, title, note)
        flash(request, f"Renamed to {page.title}. The old address leads here too.")
    except ServiceError as e:
        db.rollback()
        flash(request, e.message, "error")
    return go(page.path)


@router.post("/page/{page_id}/delete", dependencies=FORM)
def delete_page(request: Request, page_id: int, note: str = Form(""), undo: str = Form(""),
                user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _page(db, page_id)
    editing.set_deleted(db, user, page, not undo, note)
    flash(request, f"{page.title} is {'back' if undo else 'deleted. Moderators can bring it back from All pages'}.")
    return go(page.path if undo else f"/wiki/{page.wiki.handle}/pages")

