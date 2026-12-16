"""Subwikis: creating them, who may do what in them, following them, and their pictures."""

from __future__ import annotations

import io
import re
import warnings
from datetime import timedelta

from PIL import Image, ImageOps
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import urls
from .config import settings
from .errors import ServiceError
from .models import Comment, Edit, File, Follow, LogEntry, Logo, Page, Revision, Role, User, Wiki, utcnow
from .security import generate_keypair, valid_name
from .wikitext import HOME, clean_line, digest, normalize_text

LICENSES = {
    "https://creativecommons.org/licenses/by-sa/4.0/": "CC BY-SA 4.0",
    "https://creativecommons.org/licenses/by/4.0/": "CC BY 4.0",
    "https://creativecommons.org/publicdomain/zero/1.0/": "CC0 1.0 (public domain)",
}
DEFAULT_LICENSE = next(iter(LICENSES))
POLICIES = {
    "reviewNewcomers": "Review newcomers: each person's first few edits wait for a moderator",
    "open": "Open: everyone's edits go live at once",
    "approvedEditors": "Approved editors: everyone else's edits wait for a moderator",
}
PROTOCOL = 1
ACCENTS = {"": "Each reader's own", "red": "Red", "orange": "Orange", "gold": "Gold", "green": "Green", "teal": "Teal",
           "blue": "Blue", "violet": "Violet", "pink": "Pink", "grey": "Grey"}      # the colours are in style.css
MAX_MENU = 5000
LOGO_SIZE = 256


def license_name(url: str) -> str:
    return LICENSES.get(url, url)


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
        raise ServiceError("This account is suspended.", 403)
    if user.is_admin:
        return
    if settings.subwiki_creation == "admins":
        raise ServiceError("Only admins can start subwikis on this server.", 403)
    recent = db.scalar(select(func.count()).select_from(Wiki).where(
        Wiki.creator_id == user.id, Wiki.created_at > utcnow() - timedelta(days=1))) or 0
    if recent >= settings.subwikis_per_day:
        raise ServiceError(f"You can start {settings.subwikis_per_day} subwikis a day. Try again tomorrow.", 429)


def new_wiki(db: Session, user: User, name: str, title: str, description: str, license: str, policy: str) -> Wiki:
    """Make the subwiki, with no pages in it yet. Doesn't commit, or check that they may start one."""
    from .accounts import check_name_free
    name = name.strip().lower().lstrip("!")
    if not valid_name(name):
        raise ServiceError("A subwiki's address is 2 to 32 characters: a-z, 0-9 and _.")
    check_name_free(db, name)
    if policy not in POLICIES:
        raise ServiceError("Pick who can edit.")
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
           policy: str = "reviewNewcomers") -> Wiki:
    from . import editing
    check_can_create(db, user)
    if license not in LICENSES:
        raise ServiceError("Pick a licence for the text.")
    wiki = new_wiki(db, user, name, title, description, license, policy)
    db.commit()
    about = f" {wiki.description}" if wiki.description else ""
    first = editing.propose(
        db, user, wiki, None, HOME,
        f"Welcome to **{wiki.title}**.{about}\n\n"
        "This is the front page. Edit it to say what this wiki is about, and link to its first pages:\n\n"
        "- [[About this wiki]]\n", "Start the wiki")
    first.page.protected = True             # everyone's first sight of the wiki; moderators can unlock it
    db.commit()
    return wiki


def update(db: Session, user: User, wiki: Wiki, title: str, description: str, policy: str, talk: str) -> None:
    from .ap import outbound
    from .comments import POLICIES as TALK
    require_moderator(db, user, wiki)
    if policy not in POLICIES:
        raise ServiceError("Pick who can edit.")
    if talk not in TALK:
        raise ServiceError("Pick who can comment.")
    if talk != wiki.comment_policy:
        log(db, wiki, user, "changed who can comment", TALK[talk].split(":")[0])
    if policy != wiki.edit_policy:
        log(db, wiki, user, "changed who can edit", POLICIES[policy].split(":")[0])
    wiki.title = clean_line(title, 100) or wiki.name
    wiki.description, wiki.edit_policy, wiki.comment_policy = clean_line(description, 500), policy, talk
    outbound.announce_wiki(db, wiki)
    db.commit()
    outbound.wake()


def set_look(db: Session, user: User, wiki: Wiki, accent: str, menu: str, logo: bytes = b"", no_logo: bool = False) -> None:
    from .ap import outbound
    require_moderator(db, user, wiki)
    if accent not in ACCENTS:
        raise ServiceError("Pick one of the colours.")
    menu = normalize_text(menu)
    if len(menu.encode()) > MAX_MENU:
        raise ServiceError(f"The menu is too long: at most {MAX_MENU} characters.", 413)
    if logo:
        if not settings.upload_max_mb:
            raise ServiceError("This server doesn't take pictures.", 403)
        if len(logo) > settings.upload_max_mb * 1_000_000:
            raise ServiceError(f"A picture can be at most {settings.upload_max_mb} MB.", 413)
        store_logo(db, wiki, logo)
    elif no_logo:
        wiki.logo_url = None
        if (old := db.get(Logo, wiki.id)) is not None:
            db.delete(old)
    wiki.accent, wiki.menu = accent, menu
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
        raise ServiceError("Only an admin can do that.", 403)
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
    return role.role if role else None


def can_moderate(db: Session, user: User | None, wiki: Wiki) -> bool:
    if user is None or not wiki.local or not user.local or user.suspended or user.deleted:
        return False
    return user.is_admin or role_of(db, wiki, user) == "moderator"


def require_moderator(db: Session, user: User, wiki: Wiki) -> None:
    if not can_moderate(db, user, wiki):
        raise ServiceError("Only this subwiki's moderators can do that.", 403)


def moderators(db: Session, wiki: Wiki) -> list[User]:
    return list(db.scalars(select(User).join(Role, Role.user_id == User.id)
                           .where(Role.wiki_id == wiki.id, Role.role == "moderator").order_by(Role.created_at)))


def accepted_edits(db: Session, wiki: Wiki, user: User) -> int:
    return db.scalar(select(func.count()).select_from(Revision).join(Page, Revision.page_id == Page.id).where(
        Page.wiki_id == wiki.id, Revision.author_id == user.id, Revision.restored_from.is_(None))) or 0


def needs_review(db: Session, wiki: Wiki, user: User) -> bool:
    if wiki.edit_policy == "open" or role_of(db, wiki, user) in ("moderator", "editor") or can_moderate(db, user, wiki):
        return False
    return wiki.edit_policy == "approvedEditors" or accepted_edits(db, wiki, user) < settings.newcomer_edits


def set_role(db: Session, moderator: User, wiki: Wiki, target: User, role: str, note: str = "") -> None:
    """`role`: moderator, editor, banned or "" for none."""
    require_moderator(db, moderator, wiki)
    if role not in ("moderator", "editor", "banned", ""):
        raise ServiceError("There's no such role.")
    if target.deleted or target.is_bot:
        raise ServiceError("That account can't have a role.")
    if role == "moderator" and not target.local:
        raise ServiceError("A moderator needs an account on this server.")
    if role == "banned" and target.is_admin and target.local:
        raise ServiceError("An admin can't be banned.")
    current = db.get(Role, (wiki.id, target.id))
    if current is None and not role:
        return
    if current and current.role == "moderator" and role != "moderator" and len(moderators(db, wiki)) == 1:
        raise ServiceError("A subwiki needs a moderator. Add another one first.")
    note = clean_line(note, 300)
    if role:
        action = {"moderator": "made a moderator", "editor": "made an approved editor", "banned": "banned"}[role]
    else:
        action = {"moderator": "removed as moderator", "editor": "removed as approved editor",
                  "banned": "unbanned"}[current.role]
    log(db, wiki, moderator, action, target.handle + (f": {note}" if note else ""))
    if current:
        db.delete(current)
        db.flush()
    if role:
        db.add(Role(wiki_id=wiki.id, user_id=target.id, role=role, note=note))
    db.commit()


def roles(db: Session, wiki: Wiki) -> list[Role]:
    return list(db.scalars(select(Role).where(Role.wiki_id == wiki.id).order_by(Role.role.desc(), Role.created_at)))


def moderated_by(db: Session, user: User) -> list[Wiki]:
    query = select(Wiki).where(Wiki.local, Wiki.deleted.is_(False))
    if not user.is_admin:
        query = query.join(Role, Role.wiki_id == Wiki.id).where(Role.user_id == user.id, Role.role == "moderator")
    return list(db.scalars(query.order_by(Wiki.name)))


def held_edits(db: Session, wiki_list: list[Wiki]) -> list[Edit]:
    return list(db.scalars(select(Edit).where(Edit.wiki_id.in_([w.id for w in wiki_list]), Edit.status == "held")
                           .order_by(Edit.id)))


def held_count(db: Session, user: User) -> int:
    """Edits and comments waiting in the subwikis this person moderates."""
    ids = [w.id for w in moderated_by(db, user)]
    if not ids:
        return 0
    edits = db.scalar(select(func.count()).select_from(Edit).where(Edit.wiki_id.in_(ids), Edit.status == "held")) or 0
    return edits + (db.scalar(select(func.count()).select_from(Comment).join(Page, Comment.page_id == Page.id)
                              .where(Page.wiki_id.in_(ids), Comment.status == "held")) or 0)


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
        raise ServiceError("This subwiki has been deleted.", 410)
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
                raise ServiceError("That isn't a JPEG, PNG, GIF or WebP picture.")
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
        raise ServiceError("That picture can't be read.") from None


def file_name(name: str, ext: str) -> str:
    stem = re.sub(r"\.(jpe?g|png|gif|webp)$", "", name.replace("\\", "/").rsplit("/", 1)[-1], flags=re.I)
    stem = re.sub(r"[^\w.\-]+", "_", stem).strip("._")[:80]
    if not stem:
        raise ServiceError("Give the picture a name.")
    return f"{stem}.{ext}"


def add_file(db: Session, user: User, wiki: Wiki, name: str, data: bytes, credit: str) -> File:
    if not wiki.local or wiki.deleted:
        raise ServiceError("Pictures can only be added on the subwiki's own server.", 403)
    if user.suspended or role_of(db, wiki, user) == "banned":
        raise ServiceError("You're banned from this subwiki.", 403)
    if needs_review(db, wiki, user):
        raise ServiceError("You can add pictures once your first edits here have been approved.", 403)
    if not settings.upload_max_mb:
        raise ServiceError("This server doesn't take pictures.", 403)
    if len(data) > settings.upload_max_mb * 1_000_000:
        raise ServiceError(f"A picture can be at most {settings.upload_max_mb} MB.", 413)
    credit = clean_line(credit, 300)
    if not credit:
        raise ServiceError("Say who made the picture, and why it can be shared here.")
    data, media_type, ext = clean_image(data)
    name = file_name(name, ext)
    if find_file(db, wiki, name):
        raise ServiceError(f"There's already a picture called {name}. Pick another name.")
    file = File(wiki_id=wiki.id, name=name, media_type=media_type, data=data, size=len(data), credit=credit,
                uploader=f"{user.username}@{user.domain}")
    db.add(file)
    db.commit()
    return file


def find_file(db: Session, wiki: Wiki, name: str) -> File | None:
    return db.scalar(select(File).where(File.wiki_id == wiki.id, func.lower(File.name) == name.lower()))


def suggest_files(db: Session, wiki: Wiki, text: str, limit: int = 10) -> list[str]:
    text = text.strip().replace(" ", "_")
    return list(db.scalars(select(File.name).where(File.wiki_id == wiki.id, File.name.icontains(text, autoescape=True))
                           .order_by(File.name).limit(limit)))


def delete_file(db: Session, moderator: User, wiki: Wiki, file: File) -> None:
    require_moderator(db, moderator, wiki)
    log(db, wiki, moderator, "deleted a picture", file.name)
    db.delete(file)
    db.commit()


def files(db: Session, wiki: Wiki) -> list[File]:
    return list(db.scalars(select(File).where(File.wiki_id == wiki.id).order_by(File.created_at.desc())))
