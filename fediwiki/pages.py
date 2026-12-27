"""Pages as this server holds them: its own, and its copies of other servers'."""

from __future__ import annotations

import unicodedata
from typing import Iterable

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from . import search
from .config import settings
from .models import Alias, Category, File, Link, Page, Revision, User, Wiki
from .wikitext import (_REDIRECT_RE, HOME, Rendered, Target, category_of, file_key, is_category, is_picture, is_template, parse_target,
                       render, title_key)


def find(db: Session, wiki: Wiki, title: str) -> Page | None:
    """The page with this title, or that used to have it."""
    key = title_key(title)
    page = db.scalar(select(Page).where(Page.wiki_id == wiki.id, Page.title_key == key, Page.deleted.is_(False))
                     .order_by(Page.updated_at.desc()).limit(1))
    if page is None and (alias := db.get(Alias, (wiki.id, key))):
        page = db.get(Page, alias.page_id)
        if page is not None and page.deleted:
            return None
    return page


def missing(db: Session, targets: Iterable[Target]) -> set[Target]:
    """The links to pages that don't exist. Only known for subwikis here."""
    out: set[Target] = set()
    groups: dict[str, list[Target]] = {}
    for t in targets:
        if t.local:
            groups.setdefault(t.name, []).append(t)
    for name, group in groups.items():
        wiki = db.scalar(select(Wiki).where(Wiki.local, Wiki.name == name, Wiki.deleted.is_(False)))
        if wiki is None:
            out.update(group)
            continue
        keys = {t.key for t in group}
        known = set(db.scalars(select(Page.title_key).where(Page.wiki_id == wiki.id, Page.deleted.is_(False),
                                                            Page.title_key.in_(keys))))
        known |= set(db.scalars(select(Alias.title_key).join(Page, Page.id == Alias.page_id).where(
            Alias.wiki_id == wiki.id, Alias.title_key.in_(keys), Page.deleted.is_(False))))
        if any(is_category(k) for k in keys):               # a category needs no text to be worth a visit
            known |= {f"category:{k}" for k in db.scalars(select(Category.name_key).where(Category.wiki_id == wiki.id))}
        if any(is_picture(k) for k in keys):
            known |= {f"file:{file_key(name)}" for name in db.scalars(select(File.name).where(File.wiki_id == wiki.id))}
        out.update(t for t in group if t.key not in known)
    return out


def rendered(db: Session, wiki: Wiki, source: str, absolute: bool = False, edit: str = "",
             section_links: bool = False, category_lines: bool = True, title: str = "", people=None) -> Rendered:
    """Without `category_lines`, it isn't a page's text, and can't use templates either. `title` is the page's own."""
    return render(source, wiki.name, wiki.domain, files=wiki.files_url or "", absolute=absolute, edit=edit,
                  section_links=section_links, category_lines=category_lines, title=title, people=people,
                  template=(lambda name: template_text(db, wiki, name)) if category_lines else None,
                  missing=lambda targets: missing(db, targets))


def template_text(db: Session, wiki: Wiki, title: str, again: bool = True) -> str | None:
    page = find(db, wiki, title)
    if page is None or page.revision is None or page.revision.source is None:
        return None
    if again and (m := _REDIRECT_RE.match(page.revision.source)):
        target = parse_target(m[1], wiki.name, wiki.domain)
        if target and target.title and is_template(target.title) and target.wiki == f"{wiki.name}@{wiki.domain}":
            return template_text(db, wiki, target.title, again=False)
    return page.revision.source


def using(db: Session, wiki: Wiki, keys: list[str]) -> list[int]:
    """The ids of the subwiki's pages that use templates with these title keys."""
    return list(db.scalars(select(func.distinct(Link.page_id)).join(Page, Page.id == Link.page_id).where(
        Link.wiki == f"{wiki.name}@{wiki.domain}", Link.title_key.in_(keys), Page.wiki_id == wiki.id)))


def template_pages(db: Session, page: Page) -> list[Page]:
    """The templates that a page uses, also those inside others."""
    here = f"{page.wiki.name}@{page.wiki.domain}"
    keys = select(Link.title_key).where(Link.page_id == page.id, Link.wiki == here, Link.title_key.startswith("template:"))
    old = select(Alias.page_id).where(Alias.wiki_id == page.wiki_id, Alias.title_key.in_(keys))
    return list(db.scalars(select(Page).where(Page.wiki_id == page.wiki_id, Page.deleted.is_(False), Page.id != page.id,
                                              Page.title_key.in_(keys) | Page.id.in_(old), Page.title_key.startswith("template:"))
                           .order_by(Page.title_key).limit(200)))


INDEX_AT_ONCE = 30


def _template_changed(db: Session, page: Page) -> None:
    """Pages that use a template are in its categories too. The first few follow at once, and the worker does the rest."""
    keys = [page.title_key, *db.scalars(select(Alias.title_key).where(Alias.page_id == page.id))]
    ids = [i for i in using(db, page.wiki, keys) if i != page.id]
    for start in range(0, len(ids), 500):
        db.execute(update(Page).where(Page.id.in_(ids[start:start + 500])).values(index_again=True))
    for i in ids[:INDEX_AT_ONCE]:
        _index_text(db, db.get(Page, i))


def index_waiting(db: Session, limit: int = 20) -> int:
    """For the worker: pages whose templates have changed."""
    ids = db.scalars(select(Page.id).where(Page.index_again).limit(limit)).all()
    for i in ids:
        _index_text(db, db.get(Page, i))
        db.commit()
    return len(ids)


def index(db: Session, page: Page, source: str) -> None:
    """Note the page's links, categories and words."""
    _index_text(db, page, source)
    if page.deleted:
        search.remove(db, page.id)
    else:
        search.store(db, page.id, page.title, source)
    if is_template(page.title):
        _template_changed(db, page)


def _index_text(db: Session, page: Page, source: str | None = None) -> None:
    db.execute(delete(Link).where(Link.page_id == page.id))
    db.execute(delete(Category).where(Category.page_id == page.id))
    db.execute(update(Page).where(Page.id == page.id).values(index_again=False))
    if source is None:
        source = page.revision.source if page.revision else None
    if page.deleted or source is None:
        return
    out = render(source, page.wiki.name, page.wiki.domain)
    here = f"{page.wiki.name}@{page.wiki.domain}"
    if "{{" in source:
        # The links in a template are the template's, or each page in a navbox would be linked from all the others.
        full = render(source, page.wiki.name, page.wiki.domain, title=page.title,
                      template=lambda name: template_text(db, page.wiki, name))
        out.categories = full.categories
        linked = {t.key for t in out.links if t.wiki == here}
        for title in full.templates:
            if title_key(title) not in linked:
                db.add(Link(page_id=page.id, wiki=here, title_key=title_key(title), title=title))
    for wiki, key, title in {(t.wiki, t.key): (t.wiki, t.key, t.title or HOME) for t in out.links}.values():
        db.add(Link(page_id=page.id, wiki=wiki, title_key=key, title=title))
    for key, name in {file_key(f): f for f in out.files}.items():
        db.add(Link(page_id=page.id, wiki=f"{page.wiki.name}@{page.wiki.domain}", title_key=f"file:{key}", title=f"File:{name}"))
    for name in out.categories:
        db.add(Category(page_id=page.id, wiki_id=page.wiki_id, name_key=title_key(name), name=name))
    db.flush()


def set_title(db: Session, page: Page, title: str) -> None:
    """Rename a page, so that its old title still leads to it."""
    key = title_key(title)
    if key != page.title_key:
        db.merge(Alias(wiki_id=page.wiki_id, title_key=page.title_key, page_id=page.id, title=page.title))
        db.flush()
        if back := db.get(Alias, (page.wiki_id, key)):
            db.delete(back)
    page.title, page.title_key = title, key


def old_titles(db: Session, page: Page) -> list[Alias]:
    """The titles it used to have that still lead to it."""
    return list(db.scalars(select(Alias).where(Alias.page_id == page.id).order_by(Alias.title_key)))


def keep_old_titles(db: Session, page: Page, titles: list[str]) -> None:
    """Make these the old titles that lead to it. For copies, whose own server decides."""
    wanted = {title_key(t): t for t in titles}
    for alias in old_titles(db, page):
        if wanted.pop(alias.title_key, None) is None:
            db.delete(alias)
    db.flush()
    for key, title in wanted.items():
        if key != page.title_key and find(db, page.wiki, title) is None:
            db.merge(Alias(wiki_id=page.wiki_id, title_key=key, page_id=page.id, title=title))
            db.flush()


def linking_to(db: Session, wiki: Wiki, title: str) -> int:
    """How many of the subwiki's pages link to this title."""
    return db.scalar(select(func.count(func.distinct(Link.page_id))).join(Page, Page.id == Link.page_id).where(
        Link.wiki == f"{wiki.name}@{wiki.domain}", Link.title_key == title_key(title), Page.wiki_id == wiki.id,
        Page.deleted.is_(False))) or 0


def home_url(page: Page) -> str:
    """The page's address on its home server."""
    if page.wiki.local:
        return settings.base_url + page.path
    return page.url or page.ap_id or ""


# ---- lists ---------------------------------------------------------------------------------------


def all_pages(db: Session, wiki: Wiki) -> list[Page]:
    return list(db.scalars(select(Page).where(Page.wiki_id == wiki.id, Page.deleted.is_(False))
                           .order_by(Page.title_key)))


def deleted_pages(db: Session, wiki: Wiki) -> list[Page]:
    return list(db.scalars(select(Page).where(Page.wiki_id == wiki.id, Page.deleted, Page.revision_id.is_not(None))
                           .order_by(Page.updated_at.desc()).limit(200)))


def categories(db: Session, wiki: Wiki) -> list[tuple[str, int]]:
    """Each with how many pages it has. Those with only a page of their own count too."""
    found = {key: (name, n) for key, name, n in db.execute(
        select(Category.name_key, func.min(Category.name), func.count()).where(Category.wiki_id == wiki.id)
        .group_by(Category.name_key))}
    for title in db.scalars(select(Page.title).where(Page.wiki_id == wiki.id, Page.deleted.is_(False),
                                                     Page.title_key.startswith("category:"))):
        found.setdefault(title_key(category_of(title)), (category_of(title), 0))
    return [found[key] for key in sorted(found)]


def in_category(db: Session, wiki: Wiki, name: str) -> list[Page]:
    return list(db.scalars(select(Page).join(Category, Category.page_id == Page.id)
                           .where(Category.wiki_id == wiki.id, Category.name_key == title_key(name),
                                  Page.deleted.is_(False)).order_by(Page.title_key)))


def unlinked(db: Session, wiki: Wiki, limit: int = 200) -> list[Page]:
    """Pages that no other page or the menu links to. Not the front page, redirects or pages about categories or pictures."""
    here = f"{wiki.name}@{wiki.domain}"
    linked: dict[str, set[int]] = {}
    for key, page_id in db.execute(select(Link.title_key, Link.page_id).join(Page, Link.page_id == Page.id)
                                   .where(Link.wiki == here, Page.deleted.is_(False))):
        linked.setdefault(key, set()).add(page_id)
    for t in rendered(db, wiki, wiki.menu, category_lines=False).links if wiki.menu else []:
        if t.wiki == here:
            linked.setdefault(t.key, set()).add(0)
    keys: dict[int, list[str]] = {}
    for key, page_id in db.execute(select(Alias.title_key, Alias.page_id).where(Alias.wiki_id == wiki.id)):
        keys.setdefault(page_id, []).append(key)
    out = []
    for page in all_pages(db, wiki):
        if page.title_key == title_key(HOME) or is_category(page.title) or is_template(page.title) \
                or is_picture(page.title):
            continue
        if any(linked.get(key, set()) - {page.id} for key in [page.title_key, *keys.get(page.id, [])]):
            continue
        m = _REDIRECT_RE.match(page.revision.source or "") if page.revision else None
        if m and parse_target(m[1], wiki.name, wiki.domain):
            continue
        out.append(page)
        if len(out) == limit:
            break
    return out


def showing(db: Session, wiki: Wiki, file: str) -> list[Page]:
    """The pages that show a picture."""
    ids = select(Link.page_id).where(Link.wiki == f"{wiki.name}@{wiki.domain}", Link.title_key == f"file:{file_key(file)}")
    return list(db.scalars(select(Page).where(Page.id.in_(ids), Page.deleted.is_(False), Page.wiki_id == wiki.id)
                           .order_by(Page.title_key).limit(500)))


def by_letter(found: list[Page]) -> list[tuple[str, list[Page]]]:
    """For an index. Accents don't count, and numbers and signs come first."""
    def plain(page: Page) -> str:
        return "".join(c for c in unicodedata.normalize("NFD", page.title_key) if not unicodedata.combining(c))
    out: dict[str, list[Page]] = {}
    for page in sorted(found, key=lambda p: (plain(p)[:1].isalpha(), plain(p))):
        first = plain(page)[:1]
        out.setdefault(first.upper() if first.isalpha() else "0–9", []).append(page)
    return list(out.items())


def category_name(db: Session, wiki: Wiki, name: str) -> str:
    """As its pages write it."""
    return db.scalar(select(func.min(Category.name)).where(
        Category.wiki_id == wiki.id, Category.name_key == title_key(name))) or " ".join(name.replace("_", " ").split())


def categories_of(db: Session, page: Page) -> list[str]:
    return list(db.scalars(select(Category.name).where(Category.page_id == page.id).order_by(Category.name_key)))


def wanted(db: Session, wiki: Wiki, limit: int = 100) -> list[tuple[str, int]]:
    """Titles that this subwiki's pages link to but that nobody has written."""
    rows = db.execute(
        select(func.min(Link.title), func.count()).join(Page, Page.id == Link.page_id)
        .where(Link.wiki == f"{wiki.name}@{wiki.domain}", Page.wiki_id == wiki.id, Page.deleted.is_(False),
               ~Link.title_key.startswith("file:"), ~Link.title_key.startswith("category:"),
               Link.title_key.not_in(select(Page.title_key).where(Page.wiki_id == wiki.id, Page.deleted.is_(False))),
               Link.title_key.not_in(select(Alias.title_key).where(Alias.wiki_id == wiki.id)))
        .group_by(Link.title_key).order_by(func.count().desc(), Link.title_key).limit(limit))
    return [(title, n) for title, n in rows]


def links_here(db: Session, page: Page) -> list[Page]:
    """Pages this server holds, from any subwiki, that link to this one."""
    keys = [page.title_key, *db.scalars(select(Alias.title_key).where(Alias.page_id == page.id))]
    ids = select(Link.page_id).where(Link.wiki == f"{page.wiki.name}@{page.wiki.domain}", Link.title_key.in_(keys))
    return list(db.scalars(select(Page).where(Page.id.in_(ids), Page.deleted.is_(False), Page.id != page.id)
                           .order_by(Page.title_key).limit(500)))


def history(db: Session, page: Page) -> list[Revision]:
    return list(db.scalars(select(Revision).where(Revision.page_id == page.id).order_by(Revision.number.desc())))


def contributors(db: Session, page: Page) -> list[tuple[User, int]]:
    return [(user, n) for user, n in db.execute(
        select(User, func.count()).join(Revision, Revision.author_id == User.id)
        .where(Revision.page_id == page.id).group_by(User.id).order_by(func.count().desc()))]


def recent(db: Session, wiki_ids: list[int] | None = None, limit: int = 50, author_id: int | None = None,
           minor: bool = True) -> list[Revision]:
    """Newest revisions: in these subwikis, or in all those on this server."""
    query = (select(Revision).join(Page, Revision.page_id == Page.id).join(Wiki, Page.wiki_id == Wiki.id)
             .where(Page.deleted.is_(False), Wiki.deleted.is_(False),
                    # A fork's history from before the fork isn't news, and nobody's edit twice.
                    Page.fork_of.is_(None) | Revision.restored_from.is_(None)))
    if not minor:
        query = query.where(Revision.minor.is_(False))
    if author_id is not None:
        query = query.where(Revision.author_id == author_id)
    elif wiki_ids is None:
        query = query.where(Wiki.local)
    else:
        query = query.where(Page.wiki_id.in_(wiki_ids))
    return list(db.scalars(query.order_by(Revision.published_at.desc(), Revision.id.desc()).limit(limit)))


def random_page(db: Session, wiki: Wiki) -> Page | None:
    """Something to read: no redirect, template, category or picture, and the front page only if there's nothing else."""
    readable = (select(Page).join(Revision, Page.revision_id == Revision.id)
                .where(Page.wiki_id == wiki.id, Page.deleted.is_(False), Revision.source.is_not(None),
                       ~func.ltrim(Revision.source, " \t\r\n").ilike("#redirect%"),
                       *(~Page.title_key.startswith(kind) for kind in ("template:", "category:", "file:"))))
    return db.scalar(readable.order_by(Page.title_key == title_key(HOME), func.random()).limit(1))


def suggest(db: Session, wiki: Wiki, text: str, limit: int = 10) -> list[str]:
    """Titles with a word starting like this, for completing links."""
    key = title_key(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    first = Page.title_key.like(f"{key}%", escape="\\")
    return list(db.scalars(
        select(Page.title).where(Page.wiki_id == wiki.id, Page.deleted.is_(False),
                                 ~Page.title_key.startswith("category:"),      # a link would put the page in it
                                 ~Page.title_key.startswith("file:"),          # or show the picture
                                 or_(first, Page.title_key.like(f"% {key}%", escape="\\")))
        .order_by(first.desc(), func.length(Page.title)).limit(limit)))


def suggest_categories(db: Session, wiki: Wiki, text: str, limit: int = 10) -> list[str]:
    return list(db.scalars(
        select(func.min(Category.name)).where(Category.wiki_id == wiki.id,
                                              Category.name_key.contains(title_key(text), autoescape=True))
        .group_by(Category.name_key).order_by(func.count().desc(), Category.name_key).limit(limit)))
