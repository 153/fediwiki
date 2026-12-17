"""The server's own spam filter, and what it shares with those of subwikis.

Both match whole words and phrases. A star at the end of one matches the start of a word: casino* finds casinos too.
A subwiki's filter makes an edit wait for a moderator. The server's refuses outright, everywhere on the server and
whatever someone's role in a subwiki is, because spammers start subwikis of their own. Only admins get past it.
"""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from .errors import ServiceError
from .lang import tr
from .models import KeyValue, User
from .wikitext import clean_line

MAX_PHRASES = 500
KEY = "filters"
REFUSED = "This server's spam filter stopped it."


def read_phrases(text: str) -> list[str]:
    """What a moderator or admin typed, one on each line."""
    phrases = list(dict.fromkeys(p for line in text.splitlines() if (p := clean_line(line, 100))))
    if len(phrases) > MAX_PHRASES:
        raise ServiceError(tr("That's too many: at most {n}.", n=MAX_PHRASES))
    if any(len(p.rstrip("* ")) < 3 or not re.search(r"\w", p) for p in phrases):
        raise ServiceError(tr("Each line needs at least 3 characters, or it would catch nearly everything."))
    return phrases


def added(filters: str, new: str, old: str = "") -> str:
    """The first phrase that's in `new` more often than in `old`. Empty if there's none."""
    new, old = new.casefold(), old.casefold()
    for phrase in filters.split("\n"):
        low = phrase.casefold()
        word = low.rstrip("* ")
        if word and word in new:
            at = re.compile(rf"(?<!\w){re.escape(word)}" + ("" if low.endswith("*") else r"(?!\w)"))
            if len(at.findall(new)) > len(at.findall(old)):
                return phrase
    return ""


def server_filters(db: Session) -> str:
    row = db.get(KeyValue, KEY)
    return row.value if row else ""


def set_server_filters(db: Session, admin: User, text: str) -> None:
    from . import wikis
    db.merge(KeyValue(key=KEY, value="\n".join(read_phrases(text))))
    wikis.log(db, None, admin, "changed the server's spam filter")
    db.commit()


def refused(db: Session, user: User | None, new: str, old: str = "") -> str:
    """What the server's filter finds in what someone adds. Empty if it's fine."""
    if user is not None and user.local and user.is_admin:
        return ""
    return added(server_filters(db), new, old)


def check(db: Session, user: User | None, new: str, old: str = "") -> None:
    """For people here, who can be told what's wrong with it."""
    if found := refused(db, user, new, old):
        raise ServiceError(tr("This server's spam filter stops “{words}”. Take it out, or ask an admin if it belongs there.",
                              words=found), 403)
