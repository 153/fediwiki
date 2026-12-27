"""Addresses. The ones marked (id) are ActivityPub ids and can never change."""

from __future__ import annotations

import secrets
from urllib.parse import quote, urlsplit

from .config import settings


def base() -> str:
    return settings.base_url


def is_local(url: str | None) -> bool:
    return bool(url) and (url == base() or url.startswith(base() + "/"))


def host_of(url: str | None) -> str:
    """Host and port, lower case."""
    return urlsplit(url or "").netloc.lower()


def user(name: str) -> str:            # (id)
    return f"{base()}/u/{name}"


def wiki(name: str) -> str:            # (id)
    return f"{base()}/w/{name}"


def page(page_id: int) -> str:         # (id)
    return f"{base()}/page/{page_id}"


def revision(revision_id: int) -> str:   # (id)
    return f"{base()}/rev/{revision_id}"


def new_edit() -> str:                 # (id)
    return f"{base()}/edit/{secrets.token_urlsafe(12)}"


def new_comment() -> str:              # (id)
    return f"{base()}/comment/{secrets.token_urlsafe(12)}"


def new_picture() -> str:              # (id)
    return f"{base()}/picture/{secrets.token_urlsafe(16)}"


def new_message() -> str:              # (id)
    return f"{base()}/message/{secrets.token_urlsafe(16)}"


def new_activity(kind: str) -> str:    # (id)
    return f"{base()}/activities/{kind}/{secrets.token_urlsafe(12)}"


def instance_actor() -> str:           # (id)
    return f"{base()}/actor"


def shared_inbox() -> str:
    return f"{base()}/inbox"


def title_path(title: str) -> str:
    """A title as it's written in an address: spaces become underscores."""
    return quote(title.replace(" ", "_"), safe="/:,()'!~*-._")


def wiki_path(handle: str) -> str:
    return f"/w/{handle}"


def category_path(handle: str, name: str) -> str:
    return f"/wiki/{handle}/category/{title_path(name)}"


def picture_path(handle: str, name: str) -> str:
    return f"/wiki/{handle}/file/{quote(name, safe='')}"


def page_path(handle: str, title: str) -> str:
    if title.startswith("File:"):                # and the one about a picture with the picture
        return picture_path(handle, title[5:])
    if title.startswith("Category:"):            # the page about a category is shown with its list of pages
        return category_path(handle, title[9:])
    return f"/w/{handle}/{title_path(title)}"
