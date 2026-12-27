"""Subwikis: creating them, who may do what in them, following them, and their pictures."""

from __future__ import annotations

import io
import re
import warnings
from datetime import datetime, timedelta

from PIL import Image, ImageOps
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import spam, urls
from .config import settings
from .errors import ServiceError
from .lang import WRITTEN, tr, tr_in
from .models import (Comment, Edit, File, FileVersion, Follow, LogEntry, Logo, Page, Revision, Role, ServerRule, Thumb, User, Version,
                     Wiki, utcnow)
from .security import generate_keypair, valid_name
from .wikitext import DOMAIN_RE, HOME, clean_line, digest, normalize_text

LICENSES = {
    "https://creativecommons.org/licenses/by-sa/4.0/": "CC BY-SA 4.0",
    "https://creativecommons.org/licenses/by/4.0/": "CC BY 4.0",
    "https://creativecommons.org/publicdomain/zero/1.0/": "CC0 1.0 (public domain)",
}
# What text from another wiki may be under. Only an imported subwiki can have the last ones.
IMPORT_LICENSES = LICENSES | {
    "https://creativecommons.org/licenses/by-sa/3.0/": "CC BY-SA 3.0",
    "https://creativecommons.org/licenses/by/3.0/": "CC BY 3.0",
    "https://www.gnu.org/licenses/fdl-1.3.html": "GNU Free Documentation License 1.3",
}
DEFAULT_LICENSE = next(iter(LICENSES))
POLICIES = {
    "reviewNewcomers": "Review newcomers: each person's first few edits wait for a moderator",
    "open": "Open: everyone's edits go live at once",
    "approvedEditors": "Approved editors: everyone else's edits wait for a moderator",
}
RENAMERS = {
    "editors": "Everyone who can edit",
    "trusted": "Moderators, and people with the role of trusted or approved editor",
    "moderators": "Moderators only",
}
RENAME_REFUSED = {
    "editors": "",
    "trusted": "Only moderators and approved editors can rename pages here.",
    "moderators": "Only moderators can rename pages here.",
}
PROTOCOL = 1
ACCENTS = {"": "Each reader's own", "red": "Red", "orange": "Orange", "gold": "Gold", "green": "Green", "teal": "Teal",
           "blue": "Blue", "violet": "Violet", "pink": "Pink", "grey": "Grey"}      # the colours are in style.css
MAX_MENU = 5000
MAX_CSS = 20_000
# What could load something from an address. With a selector like [value^=a], that would tell another server what's
# on a reader's page, such as the token that protects their forms. No backslashes, since u\72l( is url( too.
# Nor halves of characters, which can't be saved.
_CSS_LOADS_RE = re.compile(r"[\\\ud800-\udfff]|@import|(?:url|src|image|image-set)\(", re.I)
ROLES = {"moderator": "Moderator", "reviewer": "Trusted editor", "editor": "Approved editor", "banned": "Banned"}
SERVER_RULES = {"hold": "always review their edits", "ban": "refuse their edits"}
DURATIONS = {"": "until someone changes it", "1": "for a day", "7": "for a week", "30": "for a month", "90": "for three months",
             "365": "for a year"}
LOGO_SIZE = 256


def license_name(url: str) -> str:
    return IMPORT_LICENSES.get(url, url)


def log(db: Session, wiki: Wiki | None, actor: User, action: str, detail: str = "") -> None:
    db.add(LogEntry(wiki_id=wiki.id if wiki else None, actor=actor.handle, action=action, detail=detail[:500]))


# ---- finding ---------------------------------------------------------------------------------


def find(db: Session, handle: str) -> Wiki | None:
    """By name (here) or name@server, among those this server knows."""
    name, _, domain = handle.lower().lstrip("!").partition("@")
    return db.scalar(select(Wiki).where(Wiki.name == name, Wiki.domain == (domain or settings.domain)))


def local_wikis(db: Session) -> list[Wiki]:
    return list(db.scalars(select(Wiki).where(Wiki.local, Wiki.deleted.is_(False)).order_by(func.lower(Wiki.title))))


def page_counts(db: Session) -> dict[int, int]:
    return {wiki_id: n for wiki_id, n in db.execute(
        select(Page.wiki_id, func.count()).where(Page.deleted.is_(False)).group_by(Page.wiki_id))}


def established(db: Session, wiki: Wiki) -> bool:
    """Has enough in it to be worth showing to search engines."""
    return (db.scalar(select(func.count()).select_from(Page).where(Page.wiki_id == wiki.id,
                                                                  Page.deleted.is_(False))) or 0) >= 3


# ---- creating --------------------------------------------------------------------------------


def check_can_create(db: Session, user: User) -> None:
    if user.suspended:
        raise ServiceError(tr("This account is suspended."), 403)
    if user.is_admin:
        return
    if settings.subwiki_creation == "admins":
        raise ServiceError(tr("Only admins can start subwikis on this server."), 403)
    recent = db.scalar(select(func.count()).select_from(Wiki).where(
        Wiki.creator_id == user.id, Wiki.created_at > utcnow() - timedelta(days=1))) or 0
    if recent >= settings.subwikis_per_day:
        raise ServiceError(tr("You can start {n} subwikis a day. Try again tomorrow.", n=settings.subwikis_per_day), 429)


def short_name(text: str) -> str:
    """The name someone means by "!Giko Wiki" or "giko-wiki". valid_name() says whether it can be used."""
    return re.sub(r"[\s\-]+", "_", text.strip().lstrip("!").strip().lower())


def new_wiki(db: Session, user: User, name: str, title: str, description: str, license: str, policy: str) -> Wiki:
    """Make the subwiki, with no pages in it yet. Doesn't commit, or check that they may start one."""
    from .accounts import check_name_free
    name = short_name(name)
    if not valid_name(name):
        raise ServiceError(tr("A subwiki needs a short name, not a web address: 2 to 32 letters (a-z), digits or _, such as “baking”."))
    check_name_free(db, name)
    if policy not in POLICIES:
        raise ServiceError(tr("Pick who can edit."))
    private, public = generate_keypair()
    ap = f"{urls.base()}/ap/w/{name}"
    wiki = Wiki(name=name, domain=settings.domain, local=True, ap_id=urls.wiki(name), url=urls.wiki(name),
                title=clean_line(title, 100) or name, description=clean_line(description, 500),
                license=license, edit_policy=policy, protocol=PROTOCOL, max_source_bytes=settings.max_source_bytes,
                inbox=f"{ap}/inbox", shared_inbox=urls.shared_inbox(), followers_url=f"{ap}/followers",
                pages_url=f"{ap}/pages", files_url=f"{urls.base()}/files/{name}/", comment_policy="wikis",
                private_key_pem=private, public_key_pem=public, creator_id=user.id)
    db.add(wiki)
    db.flush()
    db.add(Role(wiki_id=wiki.id, user_id=user.id, role="moderator"))
    db.add(Follow(wiki_id=wiki.id, user_id=user.id, accepted=True))
    db.flush()
    return wiki


def create(db: Session, user: User, name: str, title: str, description: str = "", license: str = DEFAULT_LICENSE,
           policy: str = "reviewNewcomers", language: str = "") -> Wiki:
    from . import editing
    check_can_create(db, user)
    if license not in LICENSES:
        raise ServiceError(tr("Pick a licence for the text."))
    spam.check(db, user, f"{name}\n{title}\n{description}")
    wiki = new_wiki(db, user, name, title, description, license, policy)
    wiki.language = language if language in WRITTEN else ""
    db.commit()
    about = f" {wiki.description}" if wiki.description else ""
    first = editing.propose(
        db, user, wiki, None, HOME,
        tr_in(wiki.language, "Welcome to **{title}**.", title=wiki.title) + about + "\n\n"
        + tr_in(wiki.language, "This is the front page. Edit it to say what this wiki is about, and link to its first pages:")
        + "\n\n- [[" + tr_in(wiki.language, "About this wiki") + "]]\n", tr_in(wiki.language, "Start the wiki"))
    first.page.protected = True             # everyone's first sight of the wiki; moderators can unlock it
    db.commit()
    return wiki


def update(db: Session, user: User, wiki: Wiki, title: str, description: str, policy: str, talk: str,
           listed: bool = True, rename: str = "", language: str = "", anonymous: bool = True) -> None:
    """`rename`: who can rename pages. Empty: as before."""
    from .ap import outbound
    from .comments import POLICIES as TALK
    require_moderator(db, user, wiki)
    if policy not in POLICIES:
        raise ServiceError(tr("Pick who can edit."))
    if talk not in TALK:
        raise ServiceError(tr("Pick who can comment."))
    spam.check(db, user, f"{title}\n{description}", f"{wiki.title}\n{wiki.description}")
    rename = rename or wiki.rename_policy
    if rename not in RENAMERS:
        raise ServiceError(tr("Pick who can rename pages."))
    if rename != wiki.rename_policy:
        log(db, wiki, user, "changed who can rename pages", RENAMERS[rename])
    wiki.rename_policy = rename
    if talk != wiki.comment_policy:
        log(db, wiki, user, "changed who can comment", TALK[talk].split(":")[0])
    if policy != wiki.edit_policy:
        log(db, wiki, user, "changed who can edit", POLICIES[policy].split(":")[0])
    wiki.title = clean_line(title, 100) or wiki.name
    wiki.description, wiki.edit_policy, wiki.comment_policy = clean_line(description, 500), policy, talk
    if anonymous != wiki.anonymous_edits:
        log(db, wiki, user, "allowed anonymous edits" if anonymous else "stopped anonymous edits")
    wiki.listed, wiki.anonymous_edits = listed, anonymous
    wiki.language = language if language in WRITTEN else wiki.language
    outbound.announce_wiki(db, wiki)
    db.commit()
    outbound.wake()


def safe_css(css: str) -> bool:
    """Whether a stylesheet, from here or another server, can be shown to readers."""
    return len(css.encode("utf-8", "replace")) <= MAX_CSS and not _CSS_LOADS_RE.search(css)


def css_url(wiki: Wiki) -> str:
    """Another address for each version, so browsers can keep it."""
    return f"/wiki/{wiki.handle}/style.css?v={digest(wiki.css)[8:18]}" if wiki.css else ""


def set_look(db: Session, user: User, wiki: Wiki, accent: str, menu: str, logo: bytes = b"", no_logo: bool = False,
             css: str = "") -> None:
    from .ap import outbound
    require_moderator(db, user, wiki)
    if accent not in ACCENTS:
        raise ServiceError(tr("Pick one of the colours."))
    menu = normalize_text(menu)
    if len(menu.encode()) > MAX_MENU:
        raise ServiceError(tr("The menu is too long: at most {n} characters.", n=MAX_MENU), 413)
    css = normalize_text(css)
    if len(css.encode()) > MAX_CSS:
        raise ServiceError(tr("The CSS is too long: at most {n} characters.", n=MAX_CSS), 413)
    if not safe_css(css):
        raise ServiceError(tr("The CSS can't load anything or have backslashes: leave out @import, url(), image() and \\."))
    spam.check(db, user, menu, wiki.menu or "")
    if logo:
        if not settings.upload_max_mb:
            raise ServiceError(tr("This server doesn't take pictures."), 403)
        if len(logo) > settings.upload_max_mb * 1_000_000:
            raise ServiceError(tr("A picture can be at most {n} MB.", n=settings.upload_max_mb), 413)
        store_logo(db, wiki, logo)
    elif no_logo:
        wiki.logo_url = None
        if (old := db.get(Logo, wiki.id)) is not None:
            db.delete(old)
    wiki.accent, wiki.menu, wiki.css = accent, menu, css
    log(db, wiki, user, "changed how the subwiki looks")
    outbound.announce_wiki(db, wiki)
    db.commit()
    outbound.wake()


def store_logo(db: Session, wiki: Wiki, data: bytes) -> None:
    """Keep it as a small PNG, without the details hidden in the file."""
    data, _, _ = clean_image(data)
    img = Image.open(io.BytesIO(data)).convert("RGBA")
    img.thumbnail((LOGO_SIZE, LOGO_SIZE))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    db.merge(Logo(wiki_id=wiki.id, data=out.getvalue()))
    wiki.logo_url = f"{urls.base()}/logo/{wiki.name}.png?v={digest(out.getvalue().hex())[8:18]}"
    db.flush()


def set_deleted(db: Session, admin: User, wiki: Wiki, deleted: bool) -> None:
    """Deleting hides a subwiki and tells its followers. An admin can bring it back."""
    from .ap import outbound
    if not admin.is_admin or not wiki.local:
        raise ServiceError(tr("Only an admin can do that."), 403)
    wiki.deleted = deleted
    log(db, None, admin, "deleted a subwiki" if deleted else "restored a subwiki", wiki.address)
    outbound.announce_wiki(db, wiki)
    db.commit()
    outbound.wake()


# ---- who may do what ---------------------------------------------------------------------------


def role_of(db: Session, wiki: Wiki, user: User | None) -> str | None:
    if user is None:
        return None
    role = db.get(Role, (wiki.id, user.id))
    return role.role if role and not (role.until and role.until <= utcnow()) else None


def end_of(days: str) -> datetime | None:
    """When something that lasts this long ends. None: never."""
    if days not in DURATIONS:
        raise ServiceError(tr("Pick how long it lasts."))
    return utcnow() + timedelta(days=int(days)) if days else None


def can_moderate(db: Session, user: User | None, wiki: Wiki) -> bool:
    if user is None or not wiki.local or not user.local or user.suspended or user.deleted:
        return False
    return user.is_admin or role_of(db, wiki, user) == "moderator"


def require_moderator(db: Session, user: User, wiki: Wiki) -> None:
    if not can_moderate(db, user, wiki):
        raise ServiceError(tr("Only this subwiki's moderators can do that."), 403)


def can_review(db: Session, user: User | None, wiki: Wiki) -> bool:
    """Settle held edits and comments: moderators, and trusted editors."""
    if can_moderate(db, user, wiki):
        return True
    return user is not None and wiki.local and user.local and not user.suspended and not user.deleted \
        and role_of(db, wiki, user) == "reviewer"


def require_reviewer(db: Session, user: User, wiki: Wiki) -> None:
    if not can_review(db, user, wiki):
        raise ServiceError(tr("Only this subwiki's moderators and trusted editors can do that."), 403)


def check_not_moved(wiki: Wiki) -> None:
    if wiki.moved_to:
        raise ServiceError(tr("This subwiki has moved. Open its new address, which is at the top of its pages."), 410)


def replacement(db: Session, wiki: Wiki) -> Wiki | None:
    """Where it moved to."""
    return db.scalar(select(Wiki).where(Wiki.ap_id == wiki.moved_to)) if wiki.moved_to else None


def moderators(db: Session, wiki: Wiki) -> list[User]:
    return list(db.scalars(select(User).join(Role, Role.user_id == User.id)
                           .where(Role.wiki_id == wiki.id, Role.role == "moderator").order_by(Role.created_at)))


def accepted_edits(db: Session, wiki: Wiki, user: User) -> int:
    """Also anonymous ones, if it's a subwiki here: those of the others don't know whose they are. Not the empty text a
    picture's page starts with when someone talks about it."""
    from .anonymity import written_by
    return db.scalar(select(func.count()).select_from(Revision).join(Page, Revision.page_id == Page.id).where(
        Page.wiki_id == wiki.id, written_by(user) if wiki.local else Revision.author_id == user.id, Revision.restored_from.is_(None),
        Revision.digest != digest(""))) or 0


def is_trusted(db: Session, wiki: Wiki, user: User) -> bool:
    """Never reviewed, whatever the subwiki's rules."""
    return role_of(db, wiki, user) in ("moderator", "reviewer", "editor") or can_moderate(db, user, wiki)


def can_rename(db: Session, user: User, wiki: Wiki) -> bool:
    """Whether they may give pages another title. For subwikis elsewhere, as far as this server can tell."""
    if wiki.rename_policy == "editors":
        return True
    if not wiki.local:
        return wiki.rename_policy != "moderators"        # a moderator there has an account there
    return is_trusted(db, wiki, user) if wiki.rename_policy == "trusted" else can_moderate(db, user, wiki)


def server_rule(db: Session, wiki: Wiki, user: User) -> str | None:
    """hold or ban, if the subwiki has a rule for the server they're on."""
    if user.local:
        return None
    host, found = user.domain.split(":")[0], None
    for rule in db.scalars(select(ServerRule).where(ServerRule.wiki_id == wiki.id)):
        if host == rule.domain or host.endswith("." + rule.domain):
            if rule.rule == "ban":
                return "ban"
            found = rule.rule
    return found


def is_banned(db: Session, wiki: Wiki, user: User) -> bool:
    role = role_of(db, wiki, user)
    return role == "banned" or (role is None and server_rule(db, wiki, user) == "ban")


ANONYMOUS_WAIT = "Anonymous edits from other servers always wait for a moderator here, who can't see who made them."


def why_review(db: Session, wiki: Wiki, user: User) -> str:
    """Why this person's edits wait for a moderator, in words for them. Empty if they don't."""
    if user.anonymous:
        return ANONYMOUS_WAIT
    if is_trusted(db, wiki, user):
        return ""
    if server_rule(db, wiki, user) == "hold":
        return f"Every edit from {user.domain} waits for a moderator here."
    if wiki.edit_policy == "approvedEditors":
        return "Only approved editors' changes go live at once here."
    if wiki.edit_policy != "open" and accepted_edits(db, wiki, user) < settings.newcomer_edits:
        return "A moderator looks at people's first few edits here."
    return ""


def needs_review(db: Session, wiki: Wiki, user: User) -> bool:
    return bool(why_review(db, wiki, user))


# ---- the spam filter -----------------------------------------------------------------------------

_WEB_LINK_RE = re.compile(r"https?://[^\s<>()\[\]]+", re.I)


def spam_found(db: Session, wiki: Wiki, user: User, new: str, old: str = "") -> str:
    """What the subwiki's filter finds in what someone adds, in words for its moderators. `old`: what was there before."""
    if is_trusted(db, wiki, user):
        return ""
    if phrase := spam.added(wiki.filters, new, old):
        return f"It adds “{phrase}”."
    if wiki.link_limit and accepted_edits(db, wiki, user) < settings.newcomer_edits:
        added = len(_WEB_LINK_RE.findall(new)) - len(_WEB_LINK_RE.findall(old))
        if added > wiki.link_limit:
            return f"It adds {added} web links."
    return ""


def set_filters(db: Session, moderator: User, wiki: Wiki, filters: str, link_limit: int) -> None:
    require_moderator(db, moderator, wiki)
    wiki.filters, wiki.link_limit = "\n".join(spam.read_phrases(filters)), max(0, min(link_limit, 1000))
    log(db, wiki, moderator, "changed the spam filter")
    db.commit()


def set_server_rule(db: Session, moderator: User, wiki: Wiki, domain: str, rule: str, note: str = "") -> None:
    """`rule`: hold, ban or "" for none."""
    require_moderator(db, moderator, wiki)
    domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").strip("/@").split(":")[0]
    if not domain or not DOMAIN_RE.fullmatch(domain):
        raise ServiceError(tr("Give the server's domain, like example.com."))
    if rule and rule not in SERVER_RULES:
        raise ServiceError(tr("Pick what to do with their edits."))
    if rule and domain == settings.domain.split(":")[0]:
        raise ServiceError(tr("That's this server."))
    current, note = db.get(ServerRule, (wiki.id, domain)), clean_line(note, 300)
    if current:
        db.delete(current)
        db.flush()
    elif not rule:
        return
    if rule:
        db.add(ServerRule(wiki_id=wiki.id, domain=domain, rule=rule, note=note))
    action = {"hold": "started reviewing every edit from", "ban": "banned everyone from"}.get(rule, "lifted the rule for")
    log(db, wiki, moderator, action, domain + (f": {note}" if note else ""))
    db.commit()


def server_rules(db: Session, wiki: Wiki) -> list[ServerRule]:
    return list(db.scalars(select(ServerRule).where(ServerRule.wiki_id == wiki.id).order_by(ServerRule.domain)))


def set_role(db: Session, moderator: User, wiki: Wiki, target: User, role: str, note: str = "", days: str = "") -> None:
    """`role`: one of ROLES or "" for none. `days`: how long a ban lasts."""
    require_moderator(db, moderator, wiki)
    if role and role not in ROLES:
        raise ServiceError(tr("There's no such role."))
    until = end_of(days) if role == "banned" else None
    if target.deleted or (target.is_bot and not (target.anonymous and not target.local and role in ("", "banned"))):
        raise ServiceError(tr("That account can't have a role."))
    if role in ("moderator", "reviewer") and not target.local:
        raise ServiceError(tr("{role}: this takes an account on this server.", role=tr(ROLES[role])))
    if role == "banned" and target.is_admin and target.local:
        raise ServiceError(tr("An admin can't be banned."))
    current = db.get(Role, (wiki.id, target.id))
    if current is None and not role:
        return
    if current and current.role == "moderator" and role != "moderator" and len(moderators(db, wiki)) == 1:
        raise ServiceError(tr("A subwiki needs a moderator. Add another one first."))
    note = clean_line(note, 300)
    if role:
        action = {"moderator": "made a moderator", "reviewer": "made a trusted editor", "editor": "made an approved editor",
                  "banned": f"banned {DURATIONS[days]}" if until else "banned"}[role]
    else:
        action = {"moderator": "removed as moderator", "reviewer": "removed as trusted editor",
                  "editor": "removed as approved editor", "banned": "unbanned"}[current.role]
    log(db, wiki, moderator, action, target.handle + (f": {note}" if note else ""))
    if current:
        db.delete(current)
        db.flush()
    if role:
        db.add(Role(wiki_id=wiki.id, user_id=target.id, role=role, note=note, until=until))
    db.commit()


def roles(db: Session, wiki: Wiki) -> list[Role]:
    order = list(ROLES)
    rows = db.scalars(select(Role).where(Role.wiki_id == wiki.id, Role.until.is_(None) | (Role.until > utcnow()))
                      .order_by(Role.created_at))
    return sorted(rows, key=lambda r: order.index(r.role))


def moderated_by(db: Session, user: User) -> list[Wiki]:
    query = select(Wiki).where(Wiki.local, Wiki.deleted.is_(False))
    if not user.is_admin:
        query = query.join(Role, Role.wiki_id == Wiki.id).where(Role.user_id == user.id, Role.role == "moderator")
    return list(db.scalars(query.order_by(Wiki.name)))


def reviewed_by(db: Session, user: User) -> list[Wiki]:
    """The subwikis whose held edits this person may settle."""
    query = select(Wiki).where(Wiki.local, Wiki.deleted.is_(False))
    if not user.is_admin:
        query = query.join(Role, Role.wiki_id == Wiki.id).where(Role.user_id == user.id,
                                                                Role.role.in_(("moderator", "reviewer")))
    return list(db.scalars(query.order_by(Wiki.name)))


def held_edits(db: Session, wiki_list: list[Wiki]) -> list[Edit]:
    return list(db.scalars(select(Edit).where(Edit.wiki_id.in_([w.id for w in wiki_list]), Edit.status == "held")
                           .order_by(Edit.id)))


def held_count(db: Session, user: User, since: datetime = datetime.min) -> int:
    """Edits and comments that this person may settle, and forks waiting to be listed. `since`: only those that came later."""
    ids = [w.id for w in reviewed_by(db, user)]
    if not ids:
        return 0
    mine = [w.id for w in moderated_by(db, user)]
    forks = db.scalar(select(func.count()).select_from(Version).join(Page, Version.page_id == Page.id)
                      .where(Page.wiki_id.in_(mine), Page.deleted.is_(False), Version.status == "held", Version.created_at > since)) or 0
    edits = db.scalar(select(func.count()).select_from(Edit).where(Edit.wiki_id.in_(ids), Edit.status == "held",
                                                                             Edit.updated_at > since)) or 0
    return forks + edits + (db.scalar(select(func.count()).select_from(Comment).join(Page, Comment.page_id == Page.id)
                              .where(Page.wiki_id.in_(ids), Comment.status == "held", Comment.updated_at > since)) or 0)


# ---- following ---------------------------------------------------------------------------------


def following(db: Session, user: User) -> list[Follow]:
    return list(db.scalars(select(Follow).join(Wiki, Follow.wiki_id == Wiki.id)
                           .where(Follow.user_id == user.id, Wiki.deleted.is_(False)).order_by(func.lower(Wiki.title))))


def follow_of(db: Session, wiki: Wiki, user: User | None) -> Follow | None:
    if user is None:
        return None
    return db.scalar(select(Follow).where(Follow.wiki_id == wiki.id, Follow.user_id == user.id))


def follower_count(db: Session, wiki: Wiki) -> int:
    return db.scalar(select(func.count()).select_from(Follow).where(Follow.wiki_id == wiki.id, Follow.accepted)) or 0


def has_local_followers(db: Session, wiki: Wiki) -> bool:
    return db.scalar(select(Follow.id).join(User, Follow.user_id == User.id)
                     .where(Follow.wiki_id == wiki.id, User.local).limit(1)) is not None


def follow(db: Session, user: User, wiki: Wiki) -> None:
    from .ap import outbound
    if wiki.deleted:
        raise ServiceError(tr("This subwiki has been deleted."), 410)
    check_not_moved(wiki)
    if follow_of(db, wiki, user):
        return
    row = Follow(wiki_id=wiki.id, user_id=user.id, accepted=wiki.local)
    if not wiki.local:
        row.activity_id = urls.new_activity("follow")
        outbound.send_follow(db, user, wiki, row.activity_id)
    db.add(row)
    db.commit()
    outbound.wake()


def unfollow(db: Session, user: User, wiki: Wiki) -> None:
    from .ap import outbound
    row = follow_of(db, wiki, user)
    if row is None:
        return
    if not wiki.local and row.activity_id:
        outbound.send_unfollow(db, user, wiki, row.activity_id)
    db.delete(row)
    db.commit()
    outbound.wake()


# ---- pictures ------------------------------------------------------------------------------------

IMAGE_TYPES = {"JPEG": ("image/jpeg", "jpg"), "PNG": ("image/png", "png"), "GIF": ("image/gif", "gif"),
               "WEBP": ("image/webp", "webp")}


def clean_image(data: bytes) -> tuple[bytes, str, str]:
    """(bytes, media type, extension), saved again without its metadata, which can say where it was taken."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data))
            fmt = img.format
            if fmt not in IMAGE_TYPES:
                raise ServiceError(tr("That isn't a JPEG, PNG, GIF or WebP picture."))
            media_type, ext = IMAGE_TYPES[fmt]
            out = io.BytesIO()
            if getattr(img, "is_animated", False):
                img.save(out, fmt, save_all=True)
            else:
                img = ImageOps.exif_transpose(img)
                img.info = {k: v for k, v in img.info.items() if k in ("transparency", "icc_profile")}
                img.save(out, fmt, **({"quality": 90} if fmt in ("JPEG", "WEBP") else {}))
            return out.getvalue(), media_type, ext
    except ServiceError:
        raise
    except Exception:
        raise ServiceError(tr("That picture can't be read.")) from None


def file_name(name: str, ext: str) -> str:
    stem = re.sub(r"\.(jpe?g|png|gif|webp)$", "", name.replace("\\", "/").rsplit("/", 1)[-1], flags=re.I)
    stem = re.sub(r"[^\w.\-]+", "_", stem).strip("._")[:80]
    if not stem:
        raise ServiceError(tr("Give the picture a name."))
    return f"{stem}.{ext}"


def _take_picture(db: Session, user: User, wiki: Wiki, data: bytes, credit: str) -> tuple[bytes, str, str, str]:
    """Check one that someone sends: (bytes, media type, extension, credit)."""
    if not wiki.local or wiki.deleted:
        raise ServiceError(tr("There's no such subwiki here."), 404)
    if user.suspended or is_banned(db, wiki, user):
        raise ServiceError(tr("You're banned from this subwiki."), 403)
    if needs_review(db, wiki, user):
        raise ServiceError(tr("You can add pictures once your first edits here have been approved."), 403)
    return read_picture(data, credit)


def read_picture(data: bytes, credit: str) -> tuple[bytes, str, str, str]:
    """(bytes, media type, extension, credit), for any subwiki."""
    if not settings.upload_max_mb:
        raise ServiceError(tr("This server doesn't take pictures."), 403)
    if len(data) > settings.upload_max_mb * 1_000_000:
        raise ServiceError(tr("A picture can be at most {n} MB.", n=settings.upload_max_mb), 413)
    return *clean_image(data), new_credit(credit)


def picture_credit(user: User, wiki: Wiki, credit: str, anonymous: bool = False) -> str:
    """What a picture from this person says about who made it. Left empty, they made it themselves and share it under
    the subwiki's licence. With `anonymous` the maker isn't named, and what they wrote, such as where it's from, follows."""
    credit, license = clean_line(credit, 300), license_name(wiki.license)
    if anonymous:
        return clean_line(f"Anonymous, {credit or license}", 300)
    return credit or clean_line(f"{user.display_name or user.username} (@{user.username}@{user.domain}), {license}", 300)


def _added_as(db: Session, user: User, wiki: Wiki, anonymous: bool) -> tuple[str, int | None]:
    """The uploader a picture names, and who it really was if that's someone else: as for edits, the server's anonymous
    account, where the subwiki takes anonymous edits. Not for subwikis elsewhere: they take pictures at once, so they
    don't take them from an account that can't be told apart from everyone else's."""
    if anonymous and wiki.anonymous_edits and wiki.local:
        from .accounts import anonymous as stand_in
        return f"{stand_in(db).username}@{user.domain}", user.id
    return f"{user.username}@{user.domain}", None


def added_it(user: User | None, file: File | FileVersion) -> bool:
    """Whether this person added it, named or not."""
    if user is None:
        return False
    added_by = getattr(file, "added_by", None)              # a picture on another server doesn't say
    return added_by == user.id if added_by else file.uploader == f"{user.username}@{user.domain}"


def add_file(db: Session, user: User, wiki: Wiki, name: str, data: bytes, credit: str, commit: bool = True,
             anonymous: bool = False) -> File:
    data, media_type, ext, credit = _take_picture(db, user, wiki, data, credit)
    name = file_name(name, ext)
    if find_file(db, wiki, name):
        raise ServiceError(tr("There's already a picture called {name}. Pick another name, or open that one to replace it.",
                              name=name))
    uploader, added_by = _added_as(db, user, wiki, anonymous)
    file = File(wiki_id=wiki.id, name=name, media_type=media_type, data=data, size=len(data), credit=credit,
                uploader=uploader, added_by=added_by)
    db.add(file)
    db.flush()
    if commit:
        db.commit()
    return file


def find_file(db: Session, wiki: Wiki, name: str) -> File | None:
    return db.scalar(select(File).where(File.wiki_id == wiki.id, func.lower(File.name) == name.lower()))


def suggest_files(db: Session, wiki: Wiki, text: str, limit: int = 10) -> list[str]:
    text = text.strip().replace(" ", "_")
    if not wiki.local:
        from .ap import remote
        return [p.name for p in remote.known_pictures(wiki) or [] if text.lower() in p.name.lower()][:limit]
    return list(db.scalars(select(File.name).where(File.wiki_id == wiki.id, File.name.icontains(text, autoescape=True))
                           .order_by(File.name).limit(limit)))


def delete_file(db: Session, moderator: User, wiki: Wiki, file: File) -> None:
    require_moderator(db, moderator, wiki)
    log(db, wiki, moderator, "deleted a picture", file.name)
    for table in (Thumb, FileVersion):
        db.execute(delete(table).where(table.file_id == file.id))
    db.delete(file)
    db.commit()


def can_replace(db: Session, user: User | None, wiki: Wiki, file: File) -> bool:
    """Whoever added it, and people with a role here. It may be on a locked page, so not just anyone."""
    if user is None or not wiki.local or user.suspended or is_banned(db, wiki, user):
        return False
    return is_trusted(db, wiki, user) or (added_it(user, file) and not needs_review(db, wiki, user))


def replace_file(db: Session, user: User, wiki: Wiki, file: File, data: bytes, credit: str, commit: bool = True,
                 anonymous: bool = False) -> None:
    """Put another picture in its place, on every page that shows it. The old one is kept."""
    if not can_replace(db, user, wiki, file):
        raise ServiceError(tr("Only the person who added a picture, or someone with a role in this subwiki, can replace it."), 403)
    data, media_type, _, credit = _take_picture(db, user, wiki, data, credit)
    check_same_kind(file.name, file.media_type, media_type)
    if data == file.data:
        raise ServiceError(tr("That's the picture that's there already."))
    uploader, added_by = _added_as(db, user, wiki, anonymous)
    _change_file(db, file, data, credit, uploader, added_by)
    _log_picture(db, wiki, user, "replaced a picture", file.name, hidden=added_by is not None)
    if commit:
        db.commit()


def _log_picture(db: Session, wiki: Wiki, user: User, action: str, detail: str, hidden: bool) -> None:
    """`hidden`: the picture doesn't name them, so the public log mustn't either."""
    from .accounts import anonymous
    log(db, wiki, anonymous(db) if hidden else user, action, detail)


def change_credit(db: Session, user: User, wiki: Wiki, file: File, credit: str, commit: bool = True) -> None:
    """Say something else about who made a picture, and its licence. The log keeps what it said."""
    if not can_replace(db, user, wiki, file):
        raise ServiceError(tr("Only the person who added a picture, or someone with a role in this subwiki, can do that."), 403)
    credit = new_credit(credit)
    if credit == file.credit:
        return
    if user.local:
        spam.check(db, user, credit, file.credit)
    _log_picture(db, wiki, user, "changed a picture's credit", f"{file.name}, which said: {file.credit}", hidden=file.added_by == user.id)
    file.credit = credit
    db.flush()
    if commit:
        db.commit()


def new_credit(credit: str) -> str:
    credit = clean_line(credit, 300)
    if not credit:
        raise ServiceError(tr("Say who made the picture, and why it can be shared here."))
    return credit


def check_same_kind(name: str, old: str, new: str) -> None:
    if old != new:
        kind = next(k for k, (m, _) in IMAGE_TYPES.items() if m == old)
        raise ServiceError(tr("{name} is a {kind} picture, so what replaces it has to be one too.", name=name, kind=kind))


def _change_file(db: Session, file: File, data: bytes, credit: str, uploader: str, added_by: int | None) -> None:
    db.add(FileVersion(file_id=file.id, data=file.data, size=file.size, credit=file.credit, uploader=file.uploader,
                       added_by=file.added_by, created_at=file.created_at))
    db.execute(delete(Thumb).where(Thumb.file_id == file.id))
    file.data, file.size, file.credit, file.created_at = data, len(data), credit, utcnow()
    file.uploader, file.added_by = uploader, added_by
    db.flush()


def file_versions(db: Session, file: File) -> list[FileVersion]:
    """What it was before, newest first."""
    return list(db.scalars(select(FileVersion).where(FileVersion.file_id == file.id).order_by(FileVersion.id.desc())))


def put_back_file(db: Session, user: User, wiki: Wiki, version: FileVersion) -> None:
    file = version.file
    if not can_replace(db, user, wiki, file):
        raise ServiceError(tr("Only the person who added a picture, or someone with a role in this subwiki, can do that."), 403)
    data, credit, uploader, added_by = version.data, version.credit, version.uploader, version.added_by
    hidden = user.id in (added_by, file.added_by)
    db.delete(version)
    _change_file(db, file, data, credit, uploader, added_by)
    _log_picture(db, wiki, user, "put back an older version of a picture", file.name, hidden)
    db.commit()


def delete_file_version(db: Session, moderator: User, wiki: Wiki, version: FileVersion) -> None:
    require_moderator(db, moderator, wiki)
    log(db, wiki, moderator, "deleted an older version of a picture", version.file.name)
    db.delete(version)
    db.commit()


WIDTHS = (200, 400, 800, 1600)               # of the smaller copies


def sized(db: Session, file: File, width: int) -> bytes:
    """The picture at the nearest of WIDTHS that's at least this wide, or as it is if that's no smaller."""
    width = next((w for w in WIDTHS if w >= width), 0)
    if not width:
        return file.data
    if (thumb := db.get(Thumb, (file.id, width))) is not None:
        return thumb.data
    img = Image.open(io.BytesIO(file.data))
    if img.width <= width or getattr(img, "is_animated", False):
        return file.data
    fmt, file_id, whole = img.format, file.id, file.data
    if img.mode == "P":
        img = img.convert("RGBA")
    img = img.resize((width, max(1, round(img.height * width / img.width))), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, fmt, **({"quality": 85} if fmt in ("JPEG", "WEBP") else {"optimize": True}))
    data = min(out.getvalue(), whole, key=len)
    db.add(Thumb(file_id=file_id, width=width, data=data))
    try:
        db.commit()
    except IntegrityError:                  # someone else asked for it at the same moment, or it was deleted
        db.rollback()
    return data


def files(db: Session, wiki: Wiki) -> list[File]:
    return list(db.scalars(select(File).where(File.wiki_id == wiki.id).order_by(File.created_at.desc())))
