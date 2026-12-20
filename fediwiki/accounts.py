"""Accounts on this server."""

from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import spam, urls
from .config import settings
from .errors import ServiceError
from .lang import tr
from .models import Follow, KeyValue, PasswordReset, Role, Signup, User, Wiki, utcnow
from .security import generate_keypair, hash_password, valid_name, verify_password
from .wikitext import clean_line, clean_lines, digest

WIKIBOT = "wikibot"       # pages are credited to this account, for software that needs a person's name on them
ANONYMOUS = "anonymous"   # and edits to this one, if whoever made them isn't to be named
RESERVED = {"actor", "admin", "administrator", ANONYMOUS, "inbox", "root", "support", "system", WIKIBOT}


def check_name_free(db: Session, name: str) -> None:
    """Users and subwikis share one pool of names: WebFinger doesn't tell @name from !name.
    Deleted ones keep theirs, because other servers remember them."""
    if name in RESERVED:
        raise ServiceError(tr("Nobody can use the name {name}, because it could be mistaken for the server itself. "
                           "Pick another one.", name=name))
    if (db.scalar(select(User.id).where(User.local, User.username == name)) is not None
            or db.scalar(select(Wiki.id).where(Wiki.local, Wiki.name == name)) is not None
            or db.scalar(select(Signup.id).where(Signup.status == "waiting", Signup.username == name)) is not None):
        raise ServiceError(tr("The name {name} is taken.", name=name))


def _new_user(name: str, **values) -> User:
    private, public = generate_keypair()
    ap_id = urls.user(name)
    return User(last_seen_at=utcnow(), username=name, domain=settings.domain, local=True, ap_id=ap_id, url=ap_id,
                inbox=f"{urls.base()}/ap/u/{name}/inbox", shared_inbox=urls.shared_inbox(),
                private_key_pem=private, public_key_pem=public, **values)


# What programs that guess passwords try first, of those that are long enough.
COMMON = frozenset("""00000000 11111111 12121212 12341234 12344321 12345678 123456789 1234567890 12345678910 123123123 123321123
    147258369 159753159 1q2w3e4r 1q2w3e4r5t 1qaz2wsx 1qazxsw2 66666666 77777777 87654321 88888888 987654321 99999999 a1234567
    a12345678 aa123456 aa12345678 abc12345 abcd1234 abcdefgh abcdefg1 admin123 admin1234 administrator alexander asdfasdf asdf1234
    asdfghjk asdfghjkl baseball basketball butterfly changeme changeme1 charlie1 chocolate computer corvette danielle
    dragon123 elephant fediverse fediwiki football football1 football123 hello123 hello1234 iloveyou iloveyou1 iloveyou2 internet jennifer
    jordan23 letmein1 letmein123 liverpool liverpool1 login123 manchester master123 mercedes michael1 michelle midnight monkey123
    mustang1 nicholas p@ssw0rd p@ssword pa55word pass1234 passw0rd password password! password1 password12 password123
    password1234 princess princess1 q1w2e3r4 q1w2e3r4t5 qazwsxedc qwer1234 qwerty12 qwerty123 qwerty1234 qwerty12345 qwertyui qwertyuiop
    samantha sunshine sunshine1 superman superman1 test1234 testtest trustno1 victoria welcome1 welcome123 whatever
    wikipedia zaq12wsx zxcvbnm1 zxcvbnm123 starwars passwort passwort1 passwort123 hallo123 schatz123 motdepasse azertyuiop
    azerty123 doudou123 bismillah sayangku indonesia rahasia123""".split())


def _check_password(password: str, name: str = "") -> None:
    if len(password) < 8:
        raise ServiceError(tr("The password needs at least 8 characters."))
    low = password.casefold()
    if low in COMMON or len(set(low)) < 3 or (name and len(low.replace(name, "")) < 4):
        raise ServiceError(tr("That password is among the first that others would guess. Pick another one."))
    if len(password) > 1000:
        raise ServiceError(tr("That password is too long."))


def check_new(db: Session, name: str, password: str) -> str:
    """Whether someone new can have these. The name as it's kept."""
    name = name.strip().lower()
    if not valid_name(name):
        raise ServiceError(tr("A username is 2 to 32 characters: a-z, 0-9 and _."))
    _check_password(password, name)
    check_name_free(db, name)
    return name


def register(db: Session, name: str, password: str, display_name: str = "") -> User:
    return add(db, check_new(db, name, password), hash_password(password), display_name)


def add(db: Session, name: str, password_hash: str, display_name: str = "") -> User:
    first = not db.scalar(select(func.count()).select_from(User).where(User.local, User.is_bot.is_(False)))
    user = _new_user(name, display_name=clean_line(display_name, 80) or None, is_admin=first,
                     password_hash=password_hash)
    db.add(user)
    db.commit()
    return user


def wikibot(db: Session) -> User:
    bot = db.scalar(select(User).where(User.local, User.username == WIKIBOT))
    if bot is None:
        bot = _new_user(WIKIBOT, display_name=f"{settings.name} wiki bot", is_bot=True,
                        bio="Posts wiki pages on behalf of everyone who wrote them. "
                            "Each page's history says who they are.")
        db.add(bot)
        db.commit()
    return bot


def anonymous(db: Session) -> User:
    """The account that anonymous edits are credited to, here and on other servers."""
    user = db.scalar(select(User).where(User.local, User.anonymous))
    if user is None:
        name, n = ANONYMOUS, 1
        while (db.scalar(select(User.id).where(User.local, User.username == name))         # from before it was reserved
               or db.scalar(select(Wiki.id).where(Wiki.local, Wiki.name == name))):
            n += 1
            name = f"{ANONYMOUS}_{n}"
        user = _new_user(name, display_name="Anonymous", is_bot=True, anonymous=True,
                         bio="Stands in for everyone on this server who edits without giving their name. "
                             "The server's admins can see who they are.")
        db.add(user)
        db.commit()
    return user


def instance_keys(db: Session) -> tuple[str, str]:
    """(private, public) key of the server itself, which signs its requests for things."""
    private, public = db.get(KeyValue, "private_key"), db.get(KeyValue, "public_key")
    if private is None or public is None:
        a, b = generate_keypair()
        db.add_all([KeyValue(key="private_key", value=a), KeyValue(key="public_key", value=b)])
        db.commit()
        return a, b
    return private.value, public.value


def log_in(db: Session, name: str, password: str) -> User | None:
    from . import signups
    user = find_local(db, name)
    if user is None or user.deleted or not verify_password(password, user.password_hash):
        signups.check_waiting(db, name, password)
        return None
    if user.suspended:
        raise ServiceError(tr("This account is suspended."), 403)
    return user


def change_password(db: Session, user: User, old: str, new: str) -> None:
    if not verify_password(old, user.password_hash):
        raise ServiceError(tr("The current password isn't right."))
    set_password(db, user, new)


def log_out_elsewhere(db: Session, user: User) -> None:
    user.session_version += 1
    db.commit()


def set_password(db: Session, user: User, new: str) -> None:
    _check_password(new, user.username)
    user.password_hash = hash_password(new)
    user.session_version += 1      # logs out every other device
    db.commit()


RESET_DAYS = 2
MAX_BIO = 500


def make_reset_link(db: Session, admin: User, who: User) -> str:
    """An address where this person can choose a new password, once. It replaces any made before."""
    from . import wikis
    if not admin.is_admin:
        raise ServiceError(tr("Only admins can do that."), 403)
    if who.suspended:
        raise ServiceError(tr("This account is suspended. Lift the suspension first."))
    token = secrets.token_urlsafe(32)
    db.merge(PasswordReset(user_id=who.id, token=digest(token), created_at=utcnow()))
    wikis.log(db, None, admin, "made a password reset link", who.handle)
    db.commit()
    return f"{settings.base_url}/reset/{token}"


def who_resets(db: Session, token: str) -> User:
    row = db.scalar(select(PasswordReset).where(PasswordReset.token == digest(token)))
    if row is None or row.created_at < utcnow() - timedelta(days=RESET_DAYS) or row.user.deleted or row.user.suspended:
        raise ServiceError(tr("This link has been used already, or is too old. Ask an admin for a new one."), 404)
    return row.user


def reset_password(db: Session, token: str, new: str) -> User:
    user = who_resets(db, token)
    _check_password(new, user.username)
    db.delete(db.get(PasswordReset, user.id))
    set_password(db, user, new)
    return user


def update_profile(db: Session, user: User, display_name: str, bio: str) -> None:
    from .ap import outbound
    spam.check(db, user, f"{clean_line(display_name, 80)}\n{clean_lines(bio, MAX_BIO)}", f"{user.display_name or ''}\n{user.bio}")
    before = user.display_name, user.bio
    user.display_name, user.bio = clean_line(display_name, 80) or None, clean_lines(bio, MAX_BIO)
    if before != (user.display_name, user.bio):
        outbound.announce_profile(db, user)
    db.commit()
    outbound.wake()


def delete_account(db: Session, user: User, password: str) -> None:
    """What they wrote stays, credited to "deleted user"."""
    from . import imports
    from .ap import outbound
    if not verify_password(password, user.password_hash):
        raise ServiceError(tr("The password isn't right."))
    if user.is_admin and not db.scalar(select(User.id).where(User.local, User.is_admin, User.id != user.id,
                                                             User.deleted.is_(False))):
        raise ServiceError(tr("You're the only admin. Make someone else an admin first."))
    outbound.announce_account_deletion(db, user)
    forget(db, user)
    if (wish := imports.of(db, user)) is not None:
        imports.drop(db, wish)
    user.password_hash = None
    user.session_version += 1
    user.is_admin = False
    db.commit()
    outbound.wake()


def forget(db: Session, user: User) -> None:
    """Remove what we know about someone who deleted their account."""
    from . import adoption, alerts, drafts, messages, pictures
    adoption.forget(db, user)
    alerts.forget(db, user)
    drafts.forget(db, user)
    messages.forget(db, user)
    pictures.forget(db, user)
    if (reset := db.get(PasswordReset, user.id)) is not None:
        db.delete(reset)
    user.deleted, user.display_name, user.bio, user.last_address = True, None, "", ""
    for row in db.scalars(select(Follow).where(Follow.user_id == user.id)):
        db.delete(row)
    for row in db.scalars(select(Role).where(Role.user_id == user.id, Role.role != "banned")):
        db.delete(row)


def find_local(db: Session, name: str) -> User | None:
    return db.scalar(select(User).where(User.local, User.username == name.strip().lower().lstrip("@")))


def find_handle(db: Session, handle: str) -> User | None:
    """Someone this server already knows, by name or name@server."""
    name, _, domain = handle.strip().lstrip("@").partition("@")
    return db.scalar(select(User).where(func.lower(User.username) == name.lower(),
                                        User.domain == (domain.lower() or settings.domain)))


def search(db: Session, text: str) -> list[User]:
    query = select(User).where(User.local, User.deleted.is_(False), User.is_bot.is_(False))
    if text.strip():
        like = f"%{text.strip().lstrip('@')}%"
        query = query.where(or_(User.username.like(like), User.display_name.like(like)))
    return list(db.scalars(query.order_by(User.created_at.desc()).limit(100)))
