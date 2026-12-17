"""Atom feeds of changes, for feed readers."""

from __future__ import annotations

import hashlib
from xml.etree import ElementTree

from fastapi import Request
from fastapi.responses import Response

from ..ap import iso
from ..config import settings
from ..lang import tr
from ..models import Revision, utcnow

ATOM = "http://www.w3.org/2005/Atom"


def atom(request: Request, title: str, path: str, revisions: list[Revision]) -> Response:
    """`path` is the page the feed is about. The revisions are newest first."""
    root = ElementTree.Element("feed", xmlns=ATOM)

    def add(parent, name: str, text: str | None = None, **attributes: str):
        element = ElementTree.SubElement(parent, name, attributes)
        element.text = text
        return element
    here = settings.base_url + request.url.path
    add(root, "id", here)
    add(root, "title", title)
    add(root, "link", rel="self", type="application/atom+xml", href=here)
    add(root, "link", rel="alternate", type="text/html", href=settings.base_url + path)
    add(root, "updated", iso(revisions[0].published_at if revisions else utcnow()))
    for r in revisions:
        if r.hidden:
            continue
        entry = add(root, "entry")
        add(entry, "id", r.ap_id)
        add(entry, "title", tr("{title} (new page)", title=r.title) if r.number == 1 else r.title)
        address = f"/page/{r.page_id}/diff?new={r.number}" if r.number > 1 else r.page.path
        add(entry, "link", rel="alternate", type="text/html", href=settings.base_url + address)
        add(entry, "updated", iso(r.published_at))
        author = add(entry, "author")
        add(author, "name", r.author.label if r.author.deleted else f"{r.author.username}@{r.author.domain}")
        add(entry, "summary", r.summary or (tr("A new page.") if r.number == 1 else tr("No note about what changed.")))
    body = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
    # Feed readers ask often; most of the time, nothing is new.
    tag = f'"{hashlib.sha256(body).hexdigest()[:20]}"' if revisions else ""
    headers = {"Cache-Control": "public, max-age=300", **({"ETag": tag} if tag else {})}
    if tag and request.headers.get("if-none-match", "").removeprefix("W/") == tag:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/atom+xml", headers=headers)
