"""Subwikis, pages, edits and review."""

from __future__ import annotations

import os
import re
import tempfile
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from .. import (accounts, adoption, alerts, anonymity, archive, comments, directory, drafts, editing, forks, imports, network, pages, pictures,
                presence, ratelimit, search, transclude, urls, wikis)
from ..ap import remote, wants_activitypub
from ..ap.routes import ap, comment_response, edit_response, page_response, revision_response, tombstone
from ..ap.serialize import wiki_actor
from ..config import settings
from ..db import get_db
from ..errors import ServiceError
from ..lang import WRITTEN, Table, joined, many, say, tr, tr_in
from ..merge import diff_rows
from ..models import Comment, Draft, Edit, FileVersion, LogEntry, Logo, Page, PictureOffer, Revision, User, Version, Wiki, utcnow
from ..models import File as Picture
from ..wikitext import (HOME, Section, TitleError, category_of, clean_title, find_section, footnote_names, is_category, is_picture, is_template, picture_of,
                        normalize_text, template_of, title_key, with_definitions)
from ..wikitext import render as render_text
from .account_routes import FORM, go
from .deps import address, current_user, flash, render, require_user, safe_path
from .feeds import atom
from .subdomains import link_wikis

router = APIRouter()


# ---- getting things from other servers, for someone waiting -----------------------------------------

def _may_fetch(request: Request, user: User | None) -> None:
    limiter, key = ((ratelimit.fetches_member, (user.id,)) if user else (ratelimit.fetches_guest, (network.group(address(request)),)))
    if not limiter.allow(key):
        raise ServiceError(tr("You've opened many pages from other servers.") + " " +
                           (tr("Try again later.") if user else tr("Log in, or try again later.")), 429)


def _can_fetch(request: Request, user: User | None) -> bool:
    """For what a page can do without."""
    try:
        _may_fetch(request, user)
    except ServiceError:
        return False
    return True


def find_wiki(request: Request, db: Session, handle: str, user: User | None) -> Wiki:
    name, _, domain = handle.lower().lstrip("!").partition("@")
    wiki = wikis.find(db, handle)
    if not domain or domain == settings.domain:
        if wiki is None:
            raise HTTPException(404, tr("There's no subwiki called !{name} on this server.", name=name))
    elif wiki is None or (wiki.fetched_at and (utcnow() - wiki.fetched_at) > remote.ACTOR_REFRESH and remote.reachable(domain)):
        if wiki is None:
            if not remote.reachable(domain):
                raise ServiceError(tr("{server} couldn't be reached. Try again in a minute.", server=domain), 502)
            _may_fetch(request, user)
        try:
            wiki = remote.get_wiki(db, name, domain)
        except remote.FetchError as e:
            raise ServiceError(tr("!{name}@{server} couldn't be opened: {why}.", name=name, server=domain, why=say(str(e))), 404 if e.gone else 502) from None
    if remote.is_blocked(db, wiki.domain):
        raise HTTPException(403, tr("This server doesn't connect to that one."))
    if wiki.deleted:
        raise HTTPException(410, tr("This subwiki has been deleted."))
    return wiki


def wiki_context(db: Session, wiki: Wiki, user: User | None, page: Page | None = None) -> dict:
    """What the frame around a subwiki's pages needs, and with a `page`, its tabs."""
    ctx = {"wiki": wiki, "moderator": wikis.can_moderate(db, user, wiki), "moved": wikis.replacement(db, wiki),
           "follow": wikis.follow_of(db, wiki, user),
           "indexable": wiki.local and wikis.established(db, wiki),
           "css_url": wikis.css_url(wiki), "menu_html": pages.rendered(db, wiki, wiki.menu, category_lines=False).html if wiki.menu else ""}
    if page is not None:
        ctx.update(watching=alerts.watching(db, user, page), talk_count=comments.count(db, page))
    return ctx


def _page(db: Session, page_id: int) -> Page:
    page = db.get(Page, page_id)
    if page is None or page.revision is None or page.wiki.deleted or remote.is_blocked(db, page.wiki.domain):
        raise HTTPException(404, tr("There's no such page."))
    return page


def _live_page(db: Session, page_id: int) -> Page:
    page = _page(db, page_id)
    if page.deleted:
        raise HTTPException(410, tr("This page has been deleted."))
    return page


# ---- the server's own pages ---------------------------------------------------------------------------


@router.get("/")
def front(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    main = wikis.find(db, settings.main_wiki) if settings.main_wiki else None
    home = pages.find(db, main, HOME) if main and main.local and not main.deleted else None
    follows = wikis.following(db, user) if user else []
    followed = [f.wiki_id for f in follows]
    known = db.scalars(select(Wiki).where(Wiki.local.is_(False), Wiki.deleted.is_(False)).order_by(Wiki.name).limit(50))
    local = wikis.local_wikis(db)
    news, latest = pages.recent(db, followed, limit=15) if followed else [], pages.recent(db, limit=15)
    anonymity.reveal(db, user, [*news, *latest])
    return render(request, "front.html", user, show_welcome=user is None and "welcomed" not in request.cookies, here_wikis=[w for w in local if w.listed], counts=wikis.page_counts(db),
                  known=[w for w in known if not remote.is_blocked(db, w.domain)], follows=follows, main=main, home=home,
                  home_html=link_wikis(pages.rendered(db, main, home.revision.source, title=home.title).html, local) if home else "",
                  followed=news, revisions=latest)


@router.get("/about")
def about(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    admins = db.scalars(select(User).where(User.local, User.is_admin, User.deleted.is_(False)).order_by(User.id))
    return render(request, "about.html", user, admins=list(admins))


@router.get("/directory")
def directory_page(request: Request, find: str = "", order: str = "recent", language: str = "", user: User | None = Depends(current_user),
                   db: Session = Depends(get_db)):
    find, order = find.strip()[:200], order if order in directory.ORDERS else "recent"
    found = directory.entries(db, find, order)
    languages = sorted({(e.language, WRITTEN[e.language]) for e in found if e.language}, key=lambda row: row[1])
    found = [e for e in found if not language or e.language == language]
    return render(request, "directory.html", user, entries=found[:500], count=len(found), find=find, order=order,
                  abandoned=[w for w in adoption.abandoned(db) if w.listed] if not find else [],
                  ORDERS=Table(directory.ORDERS), written=language, languages=languages)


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
            error = tr("Couldn't open {address}: {why}.", address=q, why=say(str(e)))
    inside = wikis.find(db, wiki) if wiki else None
    hits = [(db.get(Page, i), snippet) for i, snippet in search.find(db, q, inside.id if inside else None)] \
        if not error else []
    return render(request, "search.html", user, q=q, hits=hits, inside=inside, error=error)


# ---- starting subwikis ----------------------------------------------------------------------------------


@router.get("/new-wiki")
def new_wiki_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    wikis.check_can_create(db, user)
    return render(request, "new_wiki.html", user, form={}, licenses=wikis.LICENSES, import_licenses=wikis.IMPORT_LICENSES, error="",
                  asked=imports.of(db, user))


@router.post("/new-wiki", dependencies=FORM)
def new_wiki(request: Request, name: str = Form(""), title: str = Form(""), description: str = Form(""),
             license: str = Form(""), policy: str = Form("reviewNewcomers"), language: str = Form(""), user: User = Depends(require_user),
             db: Session = Depends(get_db)):
    try:
        wiki = wikis.create(db, user, name, title, description, license, policy, language)
    except ServiceError as e:
        db.rollback()
        form = {"name": name, "title": title, "description": description, "license": license, "policy": policy, "language": language}
        return render(request, "new_wiki.html", user, status=e.status, form=form, licenses=wikis.LICENSES, import_licenses=wikis.IMPORT_LICENSES,
                      error=e.message, asked=imports.of(db, user))
    flash(request, tr("{title} is ready. This is its front page.", title=wiki.title))
    return go(wiki.path)


@router.post("/restore", dependencies=FORM)
def restore(request: Request, name: str = Form(""), kind: str = Form(""), license: str = Form(""), download: UploadFile = File(...),
            user: User = Depends(require_user), db: Session = Depends(get_db)):
    if kind != "mediawiki":
        license = ""
    elif license not in wikis.IMPORT_LICENSES:
        raise ServiceError(tr("Say which licence the wiki's text is under. It's usually at the bottom of its pages."))
    if (download.size or 0) > settings.restore_max_mb * 1_000_000:
        raise ServiceError(tr("A download can be at most {n} MB here.", n=settings.restore_max_mb), 413)
    if not user.is_admin:
        imports.ask(db, user, download.file, download.size or 0, name, license)
        flash(request, tr("Sent. An admin of this server will look at it before it's imported."))
        return go("/new-wiki")
    wikis.check_can_create(db, user)
    wiki = archive.restore(db, user, download.file, name, license)
    flash(request, tr("{title} is imported, with its history and credits.", title=wiki.title))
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
            raise HTTPException(404, tr("There's no such subwiki here"))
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
    if is_picture(title.strip()) and name.strip():
        return RedirectResponse(urls.picture_path(wiki.handle, picture_of(title.strip())), status_code=302)
    try:
        title = clean_title(title)
    except TitleError as e:
        raise HTTPException(404, str(e)) from None
    return show_page(request, db, wiki, title, user, follow_redirect=redirect != "no")


def show_page(request: Request, db: Session, wiki: Wiki, title: str, user: User | None, follow_redirect: bool = True,
              listing: dict | None = None):
    """`listing`: for a page about a category, what's in it, which is shown below its text. For one about a picture, the
    picture and what can be done with it."""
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
    if page is None and listing and listing.get("file"):       # its text has just been deleted
        return render(request, "file.html", user, **listing, **ctx)
    if page is None:
        return render(request, "missing.html", user, status=502 if unreachable else 404, title=title,
                      unreachable=unreachable, close=pages.suggest(db, wiki, title[:20]),
                      origins=[a for a in (forks.origins(db, wiki) if wiki.local else [])
                               if not remote.is_blocked(db, a.partition("@")[2])], **ctx)
    ctx = wiki_context(db, wiki, user, page)
    may_edit = ctx["moderator"] or not page.protected
    def rendered():
        return pages.rendered(db, wiki, page.revision.source, section_links=True, title=page.title,
                              edit=f"/page/{page.id}/edit" if may_edit else "")
    out = rendered()
    if not wiki.local:
        for _ in range(3):                                   # what comes may use others
            lacking = remote.lacking_templates(db, wiki, out.templates)
            if not lacking or not _can_fetch(request, user) or not remote.find_templates(db, wiki, lacking):
                break
            out = rendered()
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
                  version_count=len(forks.shown(db, page)), categories=pages.categories_of(db, page), writers=pages.contributors(db, page)[:6], mine=mine,
                  old_titles=[(a, pages.linking_to(db, wiki, a.title)) for a in pages.old_titles(db, page)] if ctx["moderator"] else [],
                  is_home=page.title_key == title_key(HOME), usage=_usage(page) if is_template(page.title) else "", **(listing or {}),
                  abandoned=page.title_key == title_key(HOME) and adoption.is_abandoned(db, wiki), **ctx)


def _usage(page: Page) -> str:
    """What to write in a page to show this template."""
    names = transclude.blanks(page.revision.source or "")
    return "{{" + "|".join([template_of(page.title), *(n if n.isdigit() else f"{n}=" for n in names)]) + "}}"


@router.get("/wiki/{handle}/random")
def random_page(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    page = pages.random_page(db, wiki)
    return RedirectResponse(page.path if page else wiki.path, status_code=302, headers={"Cache-Control": "no-store"})


@router.get("/wiki/{handle}/pages")
def list_pages(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    ctx = wiki_context(db, wiki, user)
    found = pages.all_pages(db, wiki)
    return render(request, "pages.html", user, pages=[p for p in found if not (is_category(p.title) or is_template(p.title) or is_picture(p.title))],
                  templates=[p for p in found if is_template(p.title)],
                  unlinked=pages.unlinked(db, wiki) if wiki.local else [], categories=pages.categories(db, wiki),
                  wanted=pages.wanted(db, wiki) if wiki.local else [],
                  deleted=pages.deleted_pages(db, wiki) if ctx["moderator"] else [], **ctx)


@router.get("/wiki/{handle}/category/{name:path}")
def category(request: Request, handle: str, name: str, user: User | None = Depends(current_user),
             db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    try:
        title = clean_title(f"Category:{name}")
    except TitleError as e:
        raise HTTPException(404, str(e)) from None
    about = pages.find(db, wiki, title)
    if about is None and not wiki.local and remote.reachable(wiki.domain) \
            and ratelimit.category_checks.allow((wiki.id, title_key(title))):
        _may_fetch(request, user)
        try:
            about = remote.look_up(db, wiki, title)
        except remote.FetchError:
            db.rollback()
    found = pages.in_category(db, wiki, name)
    there = {f.name.lower() for f in wikis.files(db, wiki)} if wiki.local else None      # elsewhere, only its server knows
    shown = [p for p in found if is_picture(p.title) and (there is None or picture_of(p.title).lower() in there)]
    inside = [p for p in found if not is_category(p.title) and p not in shown]
    listing = {"category": category_of(about.title) if about else pages.category_name(db, wiki, name), "count": len(inside),
               "letters": pages.by_letter(inside), "within": [category_of(p.title) for p in found if is_category(p.title)],
               "pictures": [picture_of(p.title) for p in shown]}
    if about is not None:
        return show_page(request, db, wiki, title, user, listing=listing)
    return render(request, "category.html", user, **listing, **wiki_context(db, wiki, user))


@router.get("/wiki/{handle}/recent")
def recent(request: Request, handle: str, minor: str = "", user: User | None = Depends(current_user),
           db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    revisions = pages.recent(db, [wiki.id], limit=100, minor=minor != "no")
    anonymity.reveal(db, user, revisions)
    return render(request, "recent.html", user, revisions=revisions,
                  no_minor=minor == "no",
                  comments=comments.recent(db, wiki),
                  **wiki_context(db, wiki, user))


@router.get("/wiki/{handle}/feed")
def wiki_feed(request: Request, handle: str, db: Session = Depends(get_db)):
    """A copy's feed has what this server has been told. It never asks another server."""
    wiki = wikis.find(db, handle)
    if wiki is None or wiki.deleted or remote.is_blocked(db, wiki.domain):
        raise HTTPException(404, tr("There's no such subwiki here."))
    return atom(request, tr("Changes in {title}", title=wiki.title), wiki.path, pages.recent(db, [wiki.id], limit=50))


@router.get("/page/{page_id}/feed")
def page_feed(request: Request, page_id: int, db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    return atom(request, tr("Changes to {page}, in {title}", page=page.title, title=page.wiki.title), page.path, pages.history(db, page)[:50])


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
def picture(request: Request, name: str, filename: str, width: int = 0, version: int = 0, db: Session = Depends(get_db)):
    """With `width`, a copy that's smaller but at least this wide. `version`: what it was before it was replaced."""
    wiki = wikis.find(db, name)
    file = wikis.find_file(db, wiki, filename) if wiki and wiki.local and not wiki.deleted else None
    old = db.get(FileVersion, version) if version else None
    if file is None or (version and (old is None or old.file_id != file.id)):
        raise HTTPException(404, tr("There's no such picture."))
    # It may be replaced at any time, so browsers ask now and then whether it's still the same.
    tag = f'"{file.id}-{version}-{file.created_at:%Y%m%d%H%M%S%f}-{max(width, 0)}"'
    headers = {"Cache-Control": "public, max-age=600", "ETag": tag}
    if request.headers.get("if-none-match", "").removeprefix("W/") == tag:
        return Response(status_code=304, headers=headers)
    media_type = file.media_type
    data = old.data if old else wikis.sized(db, file, width) if width > 0 else file.data
    return Response(data, media_type=media_type, headers=headers)


@router.get("/wiki/{handle}/files")
def list_files(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    files = wikis.files(db, wiki) if wiki.local else _pictures_elsewhere(request, db, wiki, user)
    anonymity.reveal_pictures(db, user, wiki, files or [])
    return render(request, "files.html", user, files=files, unreachable=files is None,
                  more=not wiki.local and len(files or []) >= remote.MAX_LISTED, offers=pictures.unsettled(db, user, wiki),
                  **wiki_context(db, wiki, user))


def _pictures_elsewhere(request: Request, db: Session, wiki: Wiki, user: User | None) -> list[remote.Listed] | None:
    """The pictures of a subwiki on another server. None if it can't be asked and hasn't been lately."""
    if remote.known_pictures(wiki, fresh=True) is None and remote.reachable(wiki.domain):
        _may_fetch(request, user)
        try:
            if user and wiki.max_picture_bytes is None and ratelimit.picture_checks.allow((wiki.id,)):
                remote.get_wiki(db, wiki.name, wiki.domain, refresh=True)     # it may have been upgraded since
            remote.list_pictures(db, wiki)
            db.commit()
        except remote.FetchError:
            db.rollback()
    return remote.known_pictures(wiki)


MAX_PICTURES = 20          # added at once


@router.post("/wiki/{handle}/files", dependencies=FORM)
def add_file(request: Request, handle: str, name: str = Form(""), credit: str = Form(""), anonymous: bool = Form(False),
             picture: list[UploadFile] = File(...), user: User = Depends(require_user), db: Session = Depends(get_db)):
    """One picture or several, with the same credit. A name given for several is numbered."""
    wiki = find_wiki(request, db, handle, user)
    uploads = [p for p in picture if p.filename or p.size]
    if not uploads:
        raise ServiceError(tr("Choose a picture to add."))
    if len(uploads) > MAX_PICTURES:
        raise ServiceError(tr("You can add up to {n} pictures at once.", n=MAX_PICTURES))
    credit = wikis.picture_credit(user, wiki, credit, anonymous)
    stem = name.strip().rsplit(".", 1)[0] if re.search(r"\.(jpe?g|png|gif|webp)$", name.strip(), re.I) else name.strip()
    added, problems = [], []
    for n, upload in enumerate(uploads, 1):
        data = upload.file.read(settings.upload_max_mb * 1_000_000 + 1)
        called = (f"{stem}_{n}" if len(uploads) > 1 else stem) if stem else upload.filename or ""
        try:
            if wiki.local:
                added.append(wikis.add_file(db, user, wiki, called, data, credit, anonymous=anonymous).name)
            else:
                added.append(pictures.offer(db, user, wiki, called, data, credit).name)
        except ServiceError as e:
            if len(uploads) == 1:
                raise
            db.rollback()
            problems.append(f"{upload.filename or called}: {e.message}")
    if not wiki.local and added:
        flash(request, many("{names} is on its way to {server}.", "{names} are on its way to {server}.", len(added),
                            names=joined(added), server=wiki.domain))
    elif len(added) == 1:
        flash(request, tr("Added. Put [[File:{name}|A caption]] in a page to show it.", name=added[0]))
    elif added:
        flash(request, tr("Added {names}. Put [[File:{name}|A caption]] in a page to show one.", names=joined(added), name=added[0]))
    for problem in problems:
        flash(request, tr("Not added: {problem}", problem=problem), "error")
    return go(f"/wiki/{wiki.handle}/files" + ("#yours" if not wiki.local and added else ""))


def _picture(db: Session, wiki: Wiki, name: str) -> Picture:
    file = wikis.find_file(db, wiki, name) if wiki.local else None
    if file is None:
        raise HTTPException(404, tr("There's no such picture."))
    return file


def _picture_elsewhere(request: Request, db: Session, wiki: Wiki, name: str, user: User | None) -> remote.Listed:
    rows = _pictures_elsewhere(request, db, wiki, user)
    if rows is None:
        raise ServiceError(tr("{server} can't be reached right now. Try again in a minute.", server=wiki.domain), 502)
    file = next((f for f in rows if f.name.lower() == name.lower()), None)
    if file is None:
        raise HTTPException(404, tr("There's no such picture."))
    return file


@router.get("/picture/{token}")
def offered_picture(token: str, db: Session = Depends(get_db)):
    """One that someone here sends to a subwiki elsewhere, for that server to fetch."""
    offer = db.scalar(select(PictureOffer).where(PictureOffer.ap_id == f"{urls.base()}/picture/{token}"))
    if offer is None or offer.data is None:
        raise HTTPException(404, tr("There's no such picture."))
    return Response(offer.data, media_type=offer.media_type, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


def _offer(db: Session, offer_id: int, user: User) -> PictureOffer:
    offer = db.get(PictureOffer, offer_id)
    if offer is None or offer.author_id != user.id:
        raise HTTPException(404, tr("There's no such picture."))
    return offer


@router.get("/pictures/{offer_id}/status")
def offer_status(offer_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return JSONResponse({"status": _offer(db, offer_id, user).status})


@router.post("/pictures/{offer_id}/dismiss", dependencies=FORM)
def dismiss_offer(offer_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    offer = _offer(db, offer_id, user)
    back = f"/wiki/{offer.wiki.handle}/files"
    pictures.dismiss(db, user, offer)
    return go(back)


@router.get("/wiki/{handle}/file/{name}")
def one_file(request: Request, handle: str, name: str, user: User | None = Depends(current_user),
             db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    about, title = _about_picture(request, db, wiki, name, user), f"File:{name}"
    file, versions, can_replace = None, [], False
    try:
        if wiki.local:
            file = _picture(db, wiki, name)
            versions, can_replace = wikis.file_versions(db, file), wikis.can_replace(db, user, wiki, file)
            anonymity.reveal_pictures(db, user, wiki, [file, *versions])
        else:
            file = _picture_elsewhere(request, db, wiki, name, user)
            can_replace = user is not None and bool(wiki.max_picture_bytes)        # its server knows who may
    except HTTPException:
        if about is None:
            raise
    listing = {"picture": file.name if file else picture_of(about.title), "file": file, "versions": versions, "can_replace": can_replace,
               "added": file is not None and wikis.added_it(user, file),
               "shown_on": [p for p in pages.showing(db, wiki, name) if about is None or p.id != about.id]}
    if about is not None:
        return show_page(request, db, wiki, title, user, listing=listing)
    return render(request, "file.html", user, **listing, **wiki_context(db, wiki, user))


def _about_picture(request: Request, db: Session, wiki: Wiki, name: str, user: User | None) -> Page | None:
    """The page with a picture's description, if someone has written it."""
    try:
        title = clean_title(f"File:{name}")
    except TitleError:
        return None
    about = pages.find(db, wiki, title)
    if about is None and not wiki.local and remote.reachable(wiki.domain) \
            and ratelimit.category_checks.allow((wiki.id, title_key(title))):
        _may_fetch(request, user)
        try:
            about = remote.look_up(db, wiki, title)
        except remote.FetchError:
            db.rollback()
    return about


@router.get("/wiki/{handle}/file/{name}/talk")
def picture_talk(request: Request, handle: str, name: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """Where a picture's talk page is, or how to start it."""
    wiki = find_wiki(request, db, handle, user)
    if (about := _about_picture(request, db, wiki, name, user)) is not None:
        return go(f"/page/{about.id}/talk")
    file = _picture(db, wiki, name) if wiki.local else _picture_elsewhere(request, db, wiki, name, user)
    return _picture_talk(request, db, wiki, file.name, user)


def _picture_talk(request: Request, db: Session, wiki: Wiki, picture: str, user: User | None, status: int = 200, **form):
    return render(request, "file_talk.html", user, status=status, picture=picture, **{"error": "", "title": "", "draft": "", **form},
                  review=user is not None and wiki.local and comments.needs_review(db, wiki, user), **wiki_context(db, wiki, user))


@router.post("/wiki/{handle}/file/{name}/talk", dependencies=FORM)
def start_picture_talk(request: Request, handle: str, name: str, source: str = Form(""), title: str = Form(""),
                       user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    if not wiki.local:                                       # only its own server can start the page
        return go(f"/wiki/{wiki.handle}/file/{quote(name, safe='')}/talk")
    name = _picture(db, wiki, name).name
    try:
        comment = comments.post(db, user, editing.open_picture_page(db, user, wiki, name), source, title)
    except ServiceError as e:
        db.rollback()
        return _picture_talk(request, db, wiki, name, user, e.status, error=e.message, title=title, draft=source)
    if comment.status == "held":
        flash(request, tr("Sent. A moderator looks at people's first few comments here before others can see them."))
    return go(comment.path)


@router.post("/wiki/{handle}/file/{name}/credit", dependencies=FORM)
def change_credit(request: Request, handle: str, name: str, credit: str = Form(""), user: User = Depends(require_user),
                  db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    if wiki.local:
        file = _picture(db, wiki, name)
        wikis.change_credit(db, user, wiki, file, credit)
        flash(request, tr("Saved."))
        return go(urls.picture_path(wiki.handle, file.name))
    file = _picture_elsewhere(request, db, wiki, name, user)
    if wikis.new_credit(credit) != file.credit:
        try:
            data = remote.fetch_picture(db, wiki, file.name)
        except remote.FetchError:
            raise ServiceError(tr("{server} can't be reached right now. Try again in a minute.", server=wiki.domain), 502) from None
        pictures.offer(db, user, wiki, "", data, credit, replaces=file.name, media_type=file.media_type)
        flash(request, tr("The new credit is on its way to {server}.", server=wiki.domain))
    return go(f"/wiki/{wiki.handle}/files#yours")


@router.post("/wiki/{handle}/file/{name}", dependencies=FORM)
def replace_file(request: Request, handle: str, name: str, credit: str = Form(""), anonymous: bool = Form(False),
                 picture: UploadFile = File(...), user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    data = picture.file.read(settings.upload_max_mb * 1_000_000 + 1)
    credit = wikis.picture_credit(user, wiki, credit, anonymous)
    if not wiki.local:
        file = _picture_elsewhere(request, db, wiki, name, user)
        pictures.offer(db, user, wiki, "", data, credit, replaces=file.name)
        flash(request, tr("The new {name} is on its way to {server}.", name=file.name, server=wiki.domain))
        return go(f"/wiki/{wiki.handle}/files#yours")
    file = _picture(db, wiki, name)
    wikis.replace_file(db, user, wiki, file, data, credit, anonymous=anonymous)
    flash(request, tr("Replaced, on every page that shows it. Browsers may show the old one for a few minutes more."))
    return go(f"/wiki/{wiki.handle}/file/{quote(file.name)}")


@router.post("/wiki/{handle}/file/{name}/versions/{version_id}", dependencies=FORM)
def change_file_version(request: Request, handle: str, name: str, version_id: int, action: str = Form(""),
                        user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    file, version = _picture(db, wiki, name), db.get(FileVersion, version_id)
    if version is None or version.file_id != file.id or action not in ("back", "delete"):
        raise HTTPException(404, tr("There's no such version of the picture."))
    if action == "back":
        wikis.put_back_file(db, user, wiki, version)
        flash(request, tr("That version is back. The one it took the place of is kept below."))
    else:
        wikis.delete_file_version(db, user, wiki, version)
        flash(request, tr("That version is deleted."))
    return go(f"/wiki/{wiki.handle}/file/{quote(file.name)}")


@router.post("/wiki/{handle}/files/delete", dependencies=FORM)
def delete_file(request: Request, handle: str, name: str = Form(""), user: User = Depends(require_user),
                db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    file = wikis.find_file(db, wiki, name)
    if file is None:
        raise HTTPException(404, tr("There's no such picture."))
    about = pages.find(db, wiki, f"File:{file.name}")
    wikis.delete_file(db, user, wiki, file)
    if about is not None:
        editing.set_deleted(db, user, about, True, tr_in(wiki.language, "The picture was deleted"))
    flash(request, tr("{name} is deleted.", name=name))
    return go(f"/wiki/{wiki.handle}/files")


# ---- adopting a subwiki whose moderators have left -------------------------------------------------------------------


@router.get("/wiki/{handle}/adopt")
def adopt_form(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    if not wiki.local:
        raise ServiceError(tr("This subwiki is on {server}, so only someone with an account there can run it.",
                              server=wiki.domain))
    return render(request, "adopt.html", user, abandoned=adoption.is_abandoned(db, wiki), last_seen=adoption.last_seen(db, wiki),
                  offer=adoption.offer_of(db, user, wiki), **wiki_context(db, wiki, user))


@router.post("/wiki/{handle}/adopt", dependencies=FORM)
def adopt(request: Request, handle: str, note: str = Form(""), withdraw: str = Form(""),
          user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    if withdraw:
        adoption.withdraw(db, user, wiki)
        flash(request, tr("Your offer is withdrawn."))
    else:
        adoption.offer(db, user, wiki, note)
        flash(request, tr("Sent. An admin of this server will look at it, and you'll get an alert with the answer."))
    return go(f"/wiki/{wiki.handle}/adopt")


# ---- running a subwiki -------------------------------------------------------------------------------------------------


@router.get("/wiki/{handle}/settings")
def wiki_settings(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    wikis.require_moderator(db, user, wiki)
    return render(request, "wiki_settings.html", user, roles=wikis.roles(db, wiki), rules=wikis.server_rules(db, wiki),
                  **wiki_context(db, wiki, user))


@router.post("/wiki/{handle}/settings", dependencies=FORM)
def save_wiki_settings(request: Request, handle: str, title: str = Form(""), description: str = Form(""),
                       policy: str = Form(""), talk: str = Form("wikis"), rename: str = Form(""), unlisted: str = Form(""), named: str = Form(""), language: str = Form(""),
                       user: User = Depends(require_user),
                       db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    wikis.update(db, user, wiki, title, description, policy, talk, not unlisted, rename, language, not named)
    flash(request, tr("Saved."))
    return go(f"/wiki/{wiki.handle}/settings")


@router.post("/wiki/{handle}/look", dependencies=FORM)
def save_look(request: Request, handle: str, accent: str = Form(""), menu: str = Form(""), css: str = Form(""), no_logo: str = Form(""),
              logo: UploadFile | None = File(None), user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    data = b"" if logo is None else logo.file.read(settings.upload_max_mb * 1_000_000 + 1)
    wikis.set_look(db, user, wiki, accent, menu, data, bool(no_logo), css)
    flash(request, tr("Saved."))
    return go(f"/wiki/{wiki.handle}/settings#look")


@router.get("/wiki/{handle}/style.css")
def wiki_css(handle: str, db: Session = Depends(get_db)):
    """Like the feed, it never asks another server."""
    wiki = wikis.find(db, handle)
    if wiki is None or wiki.deleted or not wiki.css or remote.is_blocked(db, wiki.domain):
        raise HTTPException(404, tr("There's no such subwiki here."))
    return Response(wiki.css, media_type="text/css", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/logo/{name}.png")
def logo(name: str, db: Session = Depends(get_db)):
    wiki = wikis.find(db, name)
    picture = db.get(Logo, wiki.id) if wiki and wiki.local and not wiki.deleted else None
    if picture is None:
        raise HTTPException(404, tr("There's no such picture."))
    return Response(picture.data, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@router.post("/wiki/{handle}/role", dependencies=FORM)
def set_role(request: Request, handle: str, who: str = Form(""), role: str = Form(""), note: str = Form(""),
             days: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    target = accounts.find_handle(db, who)
    if target is None:
        raise ServiceError(tr("Nobody called {who} is known here. For someone on another server, use name@server; "
                           "they're known once they've edited something here.", who=who), 404)
    wikis.set_role(db, user, wiki, target, role, note, days)
    flash(request, tr("Saved."))
    return go(f"/wiki/{wiki.handle}/settings#people")


@router.post("/wiki/{handle}/server", dependencies=FORM)
def set_server_rule(request: Request, handle: str, domain: str = Form(""), rule: str = Form(""), note: str = Form(""),
                    user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    wikis.set_server_rule(db, user, wiki, domain, rule, note)
    flash(request, tr("Saved."))
    return go(f"/wiki/{wiki.handle}/settings#servers")


@router.post("/wiki/{handle}/filters", dependencies=FORM)
def set_filters(request: Request, handle: str, filters: str = Form(""), link_limit: str = Form(""),
                user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    limit = link_limit.strip()[:6] or "0"
    if not limit.isdecimal():
        raise ServiceError(tr("Give the number of links as a number."))
    wikis.set_filters(db, user, wiki, filters[:100_000], int(limit))
    flash(request, tr("Saved."))
    return go(f"/wiki/{wiki.handle}/settings#spam")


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
        raise HTTPException(410, tr("This page has been deleted."))
    incomplete = False
    if not page.wiki.local:
        try:
            if remote.reachable(page.wiki.domain):
                remote.fetch_history(db, page)
        except remote.FetchError:
            db.rollback()
        incomplete = len(pages.history(db, page)) < page.revision_number
    revisions = pages.history(db, page)
    anonymity.reveal(db, user, revisions)
    return render(request, "history.html", user, page=page, revisions=revisions, incomplete=incomplete,
                  writers=pages.contributors(db, page), **ctx)


@router.get("/page/{page_id}/links")
def what_links_here(request: Request, page_id: int, user: User | None = Depends(current_user),
                    db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    return render(request, "links.html", user, page=page, pages=pages.links_here(db, page),
                  **wiki_context(db, page.wiki, user, page))


def _source(db: Session, revision: Revision) -> str:
    if revision.source is None and not revision.hidden:
        try:
            if revision.page.wiki.local:            # a fork's old version, whose text hasn't come yet
                remote.fetch_copied_text(db, revision)
            else:
                remote.fetch_source(db, revision)
        except remote.FetchError as e:
            raise ServiceError(tr("That version's text couldn't be fetched: {why}.", why=say(str(e))), 502) from None
    return revision.source or ""


def _may_see(revision: Revision | None, moderator: bool) -> None:
    if revision is not None and revision.hidden and not (moderator and revision.source is not None):
        raise ServiceError(tr("A moderator has hidden what version {number} of this page said.", number=revision.number), 403)


@router.get("/rev/{revision_id}")
def revision_page(request: Request, revision_id: int, user: User | None = Depends(current_user),
                  db: Session = Depends(get_db)):
    revision = db.get(Revision, revision_id)
    if wants_activitypub(request.headers.get("accept")):
        return revision_response(db, revision)
    if revision is None:
        raise HTTPException(404, tr("There's no such version."))
    page = _page(db, revision.page_id)
    ctx = wiki_context(db, page.wiki, user, page)
    if page.deleted and not ctx["moderator"]:
        raise HTTPException(410, tr("This page has been deleted."))
    _may_see(revision, ctx["moderator"])
    source = _source(db, revision)
    anonymity.reveal(db, user, [revision])
    return render(request, "revision.html", user, page=page, revision=revision, source=source,
                  out=pages.rendered(db, page.wiki, source, title=page.title), **ctx)


@router.get("/page/{page_id}/diff")
def diff(request: Request, page_id: int, new: int, old: int | None = None, user: User | None = Depends(current_user),
         db: Session = Depends(get_db)):
    """What changed between two versions, by number. Without `old`, from the one before."""
    page = _page(db, page_id)
    ctx = wiki_context(db, page.wiki, user, page)
    if page.deleted and not ctx["moderator"]:
        raise HTTPException(410, tr("This page has been deleted."))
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
        raise HTTPException(404, tr("There's no such version."))
    _may_see(before, ctx["moderator"])
    _may_see(after, ctx["moderator"])
    rows = diff_rows(_source(db, before) if before else "", _source(db, after))
    anonymity.reveal(db, user, [after])
    return render(request, "diff.html", user, page=page, before=before, after=after, rows=rows, **ctx)


# ---- editing -----------------------------------------------------------------------------------------------------------------


def _editor(request: Request, db: Session, user: User, wiki: Wiki, page: Page | None, *, title: str, source: str,
            summary: str = "", minor: bool = False, base: Revision | None = None, replaces: Edit | None = None, error: str = "",
            status: int = 200, fixing: bool = False, section: Section | None = None, draft: Draft | None = None,
            bringing: Page | None = None, anonymous: bool | None = None):
    """With a `section`, `source` is only that section's text. `draft`: the one being written, if it's saved.
    `anonymous`: whether that's ticked. None: as they last had it."""
    if anonymous is None:
        anonymous = user.hides_name or (draft is not None and draft.anonymous)
    hides = anonymous and wiki.anonymous_edits
    review = wikis.needs_review(db, wiki, user) if wiki.local else (
        wiki.edit_policy != "open" and wikis.accepted_edits(db, wiki, user) < settings.newcomer_edits)
    keep_title = page is not None and (page.title_key == title_key(HOME) or is_picture(page.title))
    if page is not None:
        if hides:
            presence.leave(page.id, user.id)
        else:
            presence.touch(page.id, user.id)
        if not wikis.can_rename(db, user, wiki):
            title, keep_title = base.title if base else page.title, True
    return render(request, "edit.html", user, status=status, page=page, title=title, source=source, summary=summary,
                  minor=minor, anonymous=anonymous, also_editing=_also_editing(db, page, user),
                  base=base, replaces=replaces, error=error, review=review, fixing=fixing,
                  section=section, notes=footnote_names(section.rest) if section else [],
                  keep_title=keep_title, draft=draft, bringing=bringing,
                  other_drafts=[d for d in drafts.of(db, user, wiki, page) if draft is None or d.id != draft.id],
                  **wiki_context(db, wiki, user, page))


def _also_editing(db: Session, page: Page | None, user: User) -> str:
    """Who else on this server is, in words. Empty if nobody."""
    ids = presence.others(page.id, user.id) if page is not None else []
    names = list(db.scalars(select(User.username).where(User.id.in_(ids), User.deleted.is_(False)).order_by(User.username)))
    if len(names) > 3:
        names = [*names[:2], tr("{n} others", n=len(names) - 2)]
    if not names:
        return ""
    return many("{names} is editing this page right now.", "{names} are editing this page right now.", len(names), names=joined(names))


def _submit(request: Request, db: Session, user: User, wiki: Wiki, page: Page | None, title: str, source: str,
            summary: str, base: Revision | None = None, revert_to: Revision | None = None, replaces: Edit | None = None,
            section: Section | None = None, draft: Draft | None = None, minor: bool = False, anonymous: bool | None = None):
    """`anonymous`: whether that was ticked, which then stays so. None: it wasn't asked, so as they last had it."""
    whole, note = source, summary
    unnamed = anonymity.allowed(user, wiki) if anonymous is None else anonymous
    if section:
        whole = section.replaced(source)
        note = tr_in(wiki.language, "In “{section}”", section=section.title) + (f": {summary.strip()}" if summary.strip() else "")
    try:
        edit = editing.propose(db, user, wiki, page, title, whole, note, base, revert_to, replaces, minor, unnamed)
    except ServiceError as e:
        db.rollback()
        return _editor(request, db, user, wiki, page, title=title, source=source, summary=summary, minor=minor, base=base,
                       replaces=replaces, error=e.message, status=e.status, section=section, draft=draft, anonymous=unnamed)
    if anonymous is not None and wiki.anonymous_edits and user.hides_name != anonymous:
        user.hides_name = anonymous
        db.commit()
    drafts.drop(db, draft)
    if page is not None:
        presence.leave(page.id, user.id)
    if edit.status == "accepted":
        flash(request, tr("Saved. Someone else had changed the page meanwhile, so your changes were combined with theirs.")
              if edit.revision.merged else tr("Saved."))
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


@router.get("/wiki/{handle}/talk")
def talk_by_title(request: Request, handle: str, title: str = "", user: User | None = Depends(current_user),
                  db: Session = Depends(get_db)):
    """The talk page of the page with this title, as navboxes link to it."""
    wiki = find_wiki(request, db, handle, user)
    page = pages.find(db, wiki, title) if title else None
    return go(f"/page/{page.id}/talk" if page else urls.page_path(wiki.handle, title) if title else urls.wiki_path(wiki.handle))


@router.post("/wiki/{handle}/new", dependencies=FORM)
def new_page(request: Request, handle: str, title: str = Form(""), source: str = Form(""), summary: str = Form(""),
             replaces: str = Form(""), draft: str = Form(""), anonymous: str = Form(""), user: User = Depends(require_user),
             db: Session = Depends(get_db)):
    wiki = find_wiki(request, db, handle, user)
    return _submit(request, db, user, wiki, None, title, source, summary, replaces=_replaced(db, user, replaces),
                   draft=drafts.behind(db, user, draft, wiki, None), anonymous=bool(anonymous))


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
        flash(request, tr("That section isn't in the page any more, so this is the whole page."))
    return _editor(request, db, user, page.wiki, page, title=page.title, source=part.text if part else source,
                   base=page.revision, section=part)


@router.post("/page/{page_id}/edit", dependencies=FORM)
def edit_page(request: Request, page_id: int, base: int = Form(0), title: str = Form(""), source: str = Form(""),
              summary: str = Form(""), replaces: str = Form(""), section: str = Form(""), draft: str = Form(""),
              minor: str = Form(""), anonymous: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _page(db, page_id)
    start = db.get(Revision, base)
    if start is not None and start.page_id != page.id:
        start = None
    part = find_section(_source(db, start), section) if section and start else None
    if section and part is None:                # never take a section's text for the whole page
        raise ServiceError(tr("The section this edit was for can't be found. Go back, copy your text, and edit the page again."))
    return _submit(request, db, user, page.wiki, page, title or page.title, source, summary, base=start,
                   replaces=_replaced(db, user, replaces), section=part, minor=bool(minor),
                   draft=drafts.behind(db, user, draft, page.wiki, page), anonymous=bool(anonymous))


@router.post("/page/{page_id}/editing", dependencies=FORM)
def still_editing(page_id: int, typed: str = Form(""), leave: str = Form(""), anonymous: str = Form(""), user: User = Depends(require_user),
                  db: Session = Depends(get_db)):
    """From the editor's script, now and then: whether they've typed, and who else is editing."""
    page = _live_page(db, page_id)
    if leave or anonymous:
        presence.leave(page.id, user.id)
    elif typed:
        presence.touch(page.id, user.id)
    return JSONResponse({"others": _also_editing(db, page, user)})


# ---- drafts ---------------------------------------------------------------------------------------------------------------


@router.post("/drafts", dependencies=FORM)
def save_draft(request: Request, handle: str = Form(""), page: str = Form(""), draft: str = Form(""), base: int = Form(0),
               title: str = Form(""), source: str = Form(""), summary: str = Form(""), section: str = Form(""), minor: str = Form(""),
               anonymous: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    """From the editor's button, or every now and then from its script, which wants to know the draft's number."""
    wiki = wikis.find(db, handle)
    about = db.get(Page, int(page)) if page.isdecimal() else None
    start = db.get(Revision, base) if base and about else None
    if wiki is None or (page and (about is None or about.wiki_id != wiki.id)) or (start and start.page_id != about.id):
        raise ServiceError(tr("This can't be kept as a draft."))
    kept = drafts.save(db, user, wiki, about, title, source, summary, start, section,
                       drafts.behind(db, user, draft, wiki, about), bool(minor), bool(anonymous))
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"draft": kept.id})
    flash(request, tr("Your draft is saved. Only you can see it, and you'll find it under Your edits."))
    return go(f"/drafts/{kept.id}")


@router.get("/drafts/{draft_id}")
def open_draft(request: Request, draft_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    draft = drafts.get(db, user, draft_id)
    if draft is None:
        raise HTTPException(404, tr("There's no such draft."))
    page = draft.page if draft.page and not draft.page.deleted else None
    base, section = db.get(Revision, draft.base_id) if page and draft.base_id else None, None
    if draft.section and base is not None:
        _may_see(base, wikis.can_moderate(db, user, draft.wiki))
        section = find_section(_source(db, base), draft.section)
    return _editor(request, db, user, draft.wiki, page, title=draft.title or (page.title if page else ""),
                   source=draft.source, summary=draft.summary, minor=draft.minor, base=base, section=section, draft=draft)


@router.post("/drafts/{draft_id}/delete", dependencies=FORM)
def delete_draft(request: Request, draft_id: int, back: str = Form(""), user: User = Depends(require_user),
                 db: Session = Depends(get_db)):
    drafts.drop(db, drafts.get(db, user, draft_id))
    flash(request, tr("The draft is gone."))
    return go(safe_path(back or "/edits"))


# ---- forks ------------------------------------------------------------------------------------------------------------------


def _fresh(db: Session, page_id: int) -> Page:
    """The page as its own server has it now, if that can be reached."""
    page = _live_page(db, page_id)
    if not page.wiki.local and remote.reachable(page.wiki.domain):
        try:
            remote.refresh(db, page)
        except remote.FetchError:
            db.rollback()
        page = _live_page(db, page_id)
    return page


def _other(request: Request, db: Session, user: User | None, address: str) -> Page:
    """The page with this id, from its server if need be."""
    known = db.scalar(select(Page).where(Page.ap_id == address))
    if known is not None:
        if not known.wiki.local:
            _may_fetch(request, user)
        return _fresh(db, known.id)
    _may_fetch(request, user)
    try:
        found = remote.find_by_text(db, address)
    except remote.FetchError as e:
        raise ServiceError(tr("That version couldn't be opened: {why}.", why=say(str(e))), 404 if e.gone else 502) from None
    if not isinstance(found, Page):
        raise HTTPException(404, tr("There's no such page."))
    return found


@router.get("/page/{page_id}/fork")
def fork_form(request: Request, page_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    return render(request, "fork.html", user, page=page, places=forks.destinations(db, user, page), error="", into="",
                  title=page.wiki.title if page.title_key == title_key(HOME) else page.title,
                  **wiki_context(db, page.wiki, user, page))


@router.post("/page/{page_id}/fork", dependencies=FORM)
def fork_page(request: Request, page_id: int, into: str = Form(""), title: str = Form(""),
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    page, wiki = _fresh(db, page_id), wikis.find(db, into)
    try:
        if wiki is None:
            raise ServiceError(tr("Pick a subwiki to put it in."))
        copy, missing = forks.fork(db, user, page, wiki, title)
    except ServiceError as e:
        db.rollback()
        page = _live_page(db, page_id)
        return render(request, "fork.html", user, status=e.status, page=page, places=forks.destinations(db, user, page),
                      error=e.message, title=title, into=into, **wiki_context(db, page.wiki, user, page))
    flash(request, tr("This is your fork. It's a page of its own now, so change it as you like.") +
          (" " + tr("This couldn't be copied: {what}.", what=joined(missing)) if missing else ""))
    return go(copy.path)


@router.get("/page/{page_id}/versions")
def other_versions(request: Request, page_id: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    if not page.wiki.local:
        _may_fetch(request, user)
    ctx = wiki_context(db, page.wiki, user, page)
    return render(request, "versions.html", user, page=page, others=forks.others(db, page, ctx["moderator"]), **ctx)


@router.get("/page/{page_id}/original")
def original(request: Request, page_id: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """The page this one was forked from, wherever it is now."""
    page = _live_page(db, page_id)
    if not page.fork_of:
        raise HTTPException(404, tr("This page isn't a fork."))
    known = db.scalar(select(Page).where(Page.ap_id == page.fork_of))
    return go((known if known and not known.deleted else _other(request, db, user, page.fork_of)).path)


@router.post("/versions/{version_id}", dependencies=FORM)
def decide_version(version_id: int, show: str = Form(""), back: str = Form(""), user: User = Depends(require_user),
                   db: Session = Depends(get_db)):
    version = db.get(Version, version_id)
    if version is None:
        raise HTTPException(404, tr("There's no such fork."))
    forks.set_status(db, user, version, bool(show))
    return go(safe_path(back or f"/page/{version.page_id}/versions"))


@router.get("/page/{page_id}/compare")
def compare(request: Request, page_id: int, to: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    other = _other(request, db, user, to)
    page = _live_page(db, page_id)
    return render(request, "compare.html", user, page=page, other=other, related=forks.related(page, other),
                  rows=diff_rows(other.revision.source or "", page.revision.source or ""),
                  **wiki_context(db, page.wiki, user, page))


@router.get("/page/{page_id}/bring")
def bring(request: Request, page_id: int, to: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """The editor, with changes from another version of the page combined into this one's text."""
    other = _other(request, db, user, to)
    page = _fresh(db, page_id)
    merged = forks.bring(db, page, other)
    text = merged.marked()
    if text == page.revision.source:
        flash(request, tr("There's nothing to bring over: this page already has all of the other one's changes."))
        return go(f"/page/{page.id}/compare?to={quote(to, safe='')}")
    return _editor(request, db, user, page.wiki, page, title=page.title, source=text, base=page.revision,
                   summary=tr_in(page.wiki.language, "With changes from {page}",
                                                                page=f"!{other.wiki.name}@{other.wiki.domain}/{other.title}"),
                   fixing=not merged.clean, bringing=other)


@router.post("/page/{page_id}/revert", dependencies=FORM)
def revert(request: Request, page_id: int, number: int = Form(...), user: User = Depends(require_user),
           db: Session = Depends(get_db)):
    """Put an older version back, as a new one."""
    page = _live_page(db, page_id)
    target = db.scalar(select(Revision).where(Revision.page_id == page.id, Revision.number == number))
    if target is None:
        raise HTTPException(404, tr("There's no such version."))
    _may_see(target, wikis.can_moderate(db, user, page.wiki))
    return _submit(request, db, user, page.wiki, page, page.title, _source(db, target), tr_in(page.wiki.language, "Put back version {number}", number=number),
                   base=page.revision, revert_to=target)


@router.post("/preview", dependencies=FORM)
def preview(handle: str = Form(""), title: str = Form(""), source: str = Form(""), base: int = Form(0), section: str = Form(""),
            user: User = Depends(require_user), db: Session = Depends(get_db)):
    wiki = wikis.find(db, handle)
    if wiki is None or len(source) > wiki.max_source_bytes * 2:
        raise ServiceError(tr("This can't be previewed."))
    source = normalize_text(source)
    start = db.get(Revision, base) if section else None
    if start and start.page.wiki_id == wiki.id and not start.page.deleted and (part := find_section(start.source or "", section)):
        source = with_definitions(source, part.rest)
    try:
        title = clean_title(title)
    except TitleError:
        title = ""                                           # it isn't finished yet
    out = pages.rendered(db, wiki, source, title=title)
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
    if edit is None or not (edit.author_id == user.id or wikis.can_review(db, user, edit.wiki)):
        raise HTTPException(404, tr("There's no such edit."))
    return edit


@router.get("/edit/{token}")
def edit_by_token(request: Request, token: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    if wants_activitypub(request.headers.get("accept")):
        return edit_response(db, token)
    edit = db.scalar(select(Edit).where(Edit.ap_id == f"{urls.base()}/edit/{token}"))
    if edit is None or user is None or edit.author_id != user.id:
        raise HTTPException(404, tr("There's no such edit."))
    return go(f"/edits/{edit.id}")


@router.get("/edits")
def my_edits(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    edits = db.scalars(select(Edit).where(Edit.author_id == user.id).order_by(Edit.id.desc()).limit(100))
    return render(request, "edits.html", user, edits=list(edits), drafts=drafts.of(db, user))


@router.get("/edits/{edit_id}")
def edit_status(request: Request, edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    edit = _edit(db, edit_id, user)
    before = edit.base_source
    base = db.scalar(select(Revision).where(Revision.ap_id == edit.base_ap_id)) if edit.base_ap_id else None
    if before is None and base is not None:
        before = base.source
    if base is not None and base.hidden and not wikis.can_moderate(db, user, edit.wiki):
        before = ""
    anonymity.reveal_edits(db, user, [edit])
    return render(request, "edit_status.html", user, edit=edit, rows=diff_rows(before or "", edit.source),
                  mine=edit.author_id == user.id,
                  held_here=edit.status == "held" and wikis.can_review(db, user, edit.wiki),
                  **wiki_context(db, edit.wiki, user))


@router.get("/edits/{edit_id}/status")
def edit_status_json(edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return JSONResponse({"status": _edit(db, edit_id, user).status})


@router.post("/edits/{edit_id}/withdraw", dependencies=FORM)
def withdraw(request: Request, edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    editing.withdraw(db, user, _edit(db, edit_id, user))
    flash(request, tr("The edit is withdrawn. Its text is still here if you want it."))
    return go(f"/edits/{edit_id}")


@router.get("/edits/{edit_id}/fix")
def fix_edit(request: Request, edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Open an edit that didn't go through in the editor again."""
    edit = _edit(db, edit_id, user)
    if edit.author_id != user.id or edit.status not in ("refused", "unanswered", "withdrawn"):
        raise ServiceError(tr("This edit can't be sent again."))
    source, title = edit.source, edit.title
    base = db.scalar(select(Revision).where(Revision.ap_id == edit.base_ap_id)) if edit.base_ap_id else None
    merged = editing.conflict_of(edit)
    if merged is not None:
        source, base = merged.marked(), edit.revision
        if title == edit.base_title:
            title = edit.revision.title
    return _editor(request, db, user, edit.wiki, edit.page, title=title, source=source, summary=edit.summary, minor=edit.minor, base=base,
                   replaces=edit, fixing=merged is not None)


@router.get("/review")
def review(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    mine = wikis.reviewed_by(db, user)
    edits = wikis.held_edits(db, mine)
    anonymity.reveal_edits(db, user, edits)
    return render(request, "review.html", user, edits=edits, moderates=bool(mine),
                  comments=[(c, pages.rendered(db, c.page.wiki, c.source, category_lines=False).html) for c in comments.held(db, mine)],
                  forks=forks.held(db, wikis.moderated_by(db, user)),
                  known={e.id: wikis.accepted_edits(db, e.wiki, e.author) for e in edits if not e.credited.anonymous or e.writer})


@router.post("/edits/{edit_id}/approve", dependencies=FORM)
def approve(request: Request, edit_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    edit = _edit(db, edit_id, user)
    editing.approve(db, user, edit)
    if edit.status == "accepted":
        flash(request, tr("Approved: {title} is updated.", title=edit.page.title))
    else:
        flash(request, tr("It couldn't be applied, and {name} has been told why: {why}", name=edit.credited.label,
                          why=tr(editing.REASONS.get(edit.reason or '', edit.reason))), "error")
    return go("/review")


@router.post("/edits/{edit_id}/reject", dependencies=FORM)
def reject(request: Request, edit_id: int, note: str = Form(""), user: User = Depends(require_user),
           db: Session = Depends(get_db)):
    edit = _edit(db, edit_id, user)
    editing.reject(db, user, edit, note)
    flash(request, tr("Turned down. {name} has been told.", name=edit.credited.label))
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
            raise ServiceError(tr("The topic you're replying to has been removed."))
        comment = comments.post(db, user, page, source, title, about)
    except ServiceError as e:
        db.rollback()
        return _talk(request, db, _live_page(db, page_id), user, e.status, e.message, source, title, topic)
    if comment.status == "held":
        flash(request, tr("Sent. A moderator looks at people's first few comments here before others can see them."))
    return go(comment.path)


def _comment(db: Session, comment_id: int) -> Comment:
    comment = db.get(Comment, comment_id)
    if comment is None or comment.author is None:
        raise HTTPException(404, tr("There's no such comment."))
    return comment


@router.get("/comment/{token}")
def comment_by_token(request: Request, token: str, db: Session = Depends(get_db)):
    comment = db.scalar(select(Comment).where(Comment.ap_id == f"{urls.base()}/comment/{token}"))
    if wants_activitypub(request.headers.get("accept")):
        return comment_response(db, comment)
    if comment is None or comment.status != "shown":
        raise HTTPException(404, tr("There's no such comment."))
    return go(comment.path)


@router.get("/comments/{comment_id}/status")
def comment_status(comment_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    comment = _comment(db, comment_id)
    if comment.author_id != user.id:
        raise HTTPException(404, tr("There's no such comment."))
    return JSONResponse({"status": comment.status})


@router.post("/comments/{comment_id}/remove", dependencies=FORM)
def remove_comment(request: Request, comment_id: int, note: str = Form(""), user: User = Depends(require_user),
                   db: Session = Depends(get_db)):
    comment = _comment(db, comment_id)
    comments.remove(db, user, comment, note)
    flash(request, tr("The comment is removed."))
    return go(f"/page/{comment.page_id}/talk")


@router.post("/comments/{comment_id}/approve", dependencies=FORM)
def approve_comment(request: Request, comment_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    comment = _comment(db, comment_id)
    comments.approve(db, user, comment)
    if comment.status == "shown":
        flash(request, tr("Approved. Everyone can see the comment now."))
    else:
        flash(request, tr("It couldn't be shown. {why}", why=tr(comments.REASONS.get(comment.reason or '', ''))), "error")
    return go("/review")


@router.post("/comments/{comment_id}/reject", dependencies=FORM)
def reject_comment(request: Request, comment_id: int, note: str = Form(""), user: User = Depends(require_user),
                   db: Session = Depends(get_db)):
    comments.reject(db, user, _comment(db, comment_id), note)
    flash(request, tr("Turned down."))
    return go("/review")


# ---- moderating pages -----------------------------------------------------------------------------------------------------------------


@router.post("/page/{page_id}/protect", dependencies=FORM)
def protect(request: Request, page_id: int, on: str = Form(""), days: str = Form(""),
            user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    editing.set_protected(db, user, page, bool(on), days)
    flash(request, tr("Locked. Only moderators can edit this page now.") if on else tr("Unlocked. Others can edit this page again."))
    return go(page.path)


@router.post("/rev/{revision_id}/hide", dependencies=FORM)
def hide_revision(request: Request, revision_id: int, note: str = Form(""), undo: str = Form(""),
                  user: User = Depends(require_user), db: Session = Depends(get_db)):
    revision = db.get(Revision, revision_id)
    if revision is None:
        raise HTTPException(404, tr("There's no such version."))
    editing.set_hidden(db, user, revision, not undo, note)
    flash(request, tr("Version {number} can be read again.", number=revision.number) if undo else
          tr("Version {number} is hidden. Only moderators can read it, and other servers are told to remove it.",
             number=revision.number))
    return go(f"/rev/{revision.id}")


@router.post("/page/{page_id}/rename", dependencies=FORM)
def rename_page(request: Request, page_id: int, title: str = Form(""), note: str = Form(""),
                user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    wikis.require_moderator(db, user, page.wiki)
    try:
        editing.rename(db, user, page, title, note)
        flash(request, tr("Renamed to {title}. The old address leads here too.", title=page.title))
    except ServiceError as e:
        db.rollback()
        flash(request, e.message, "error")
    return go(page.path)


@router.post("/page/{page_id}/old-title", dependencies=FORM)
def remove_old_title(request: Request, page_id: int, title: str = Form(""), user: User = Depends(require_user),
                     db: Session = Depends(get_db)):
    page = _live_page(db, page_id)
    editing.remove_old_title(db, user, page, title)
    flash(request, tr("“{title}” doesn't lead here any more.", title=title))
    return go(page.path)


@router.post("/page/{page_id}/delete", dependencies=FORM)
def delete_page(request: Request, page_id: int, note: str = Form(""), undo: str = Form(""),
                user: User = Depends(require_user), db: Session = Depends(get_db)):
    page = _page(db, page_id)
    editing.set_deleted(db, user, page, not undo, note)
    flash(request, tr("{name} is back.", name=page.title) if undo else
          tr("{name} is deleted. Moderators can bring it back from All pages.", name=page.title))
    return go(page.path if undo else f"/wiki/{page.wiki.handle}/pages")
