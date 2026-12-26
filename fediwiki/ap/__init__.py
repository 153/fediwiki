"""ActivityPub: how subwikis here talk to other servers. The messages are described in PROTOCOL.md."""

from __future__ import annotations

from datetime import datetime, timezone

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"

# The same as in PROTOCOL.md, section 2 (a test compares them).
CONTEXT = [
    "https://www.w3.org/ns/activitystreams",
    "https://w3id.org/security/v1",
    {
        "fw": "https://fediwiki.net/ns#",
        "lemmy": "https://join-lemmy.org/ns#",
        "postingRestrictedToMods": "lemmy:postingRestrictedToMods",
        "commentsEnabled": "https://joinpeertube.org/ns#commentsEnabled",
        "license": {"@id": "https://schema.org/license", "@type": "@id"},
        "Edit": "fw:Edit",
        "Revision": "fw:Revision",
        "wikiProtocol": "fw:wikiProtocol",
        "editPolicy": "fw:editPolicy",
        "renamePolicy": "fw:renamePolicy",
        "maxSourceBytes": "fw:maxSourceBytes",
        "maxPictureBytes": "fw:maxPictureBytes",
        "pages": {"@id": "fw:pages", "@type": "@id"},
        "files": {"@id": "fw:files", "@type": "@id"},
        "page": {"@id": "fw:page", "@type": "@id"},
        "protected": "fw:protected",
        "templates": {"@id": "fw:templates", "@container": "@list"},
        "revisions": {"@id": "fw:revisions", "@type": "@id"},
        "currentRevision": {"@id": "fw:currentRevision", "@type": "@id"},
        "baseRevision": {"@id": "fw:baseRevision", "@type": "@id"},
        "previousRevision": {"@id": "fw:previousRevision", "@type": "@id"},
        "restoredFrom": {"@id": "fw:restoredFrom", "@type": "@id"},
        "revertTo": {"@id": "fw:revertTo", "@type": "@id"},
        "replaces": {"@id": "fw:replaces", "@type": "@id"},
        "edit": {"@id": "fw:edit", "@type": "@id"},
        "acceptedBy": {"@id": "fw:acceptedBy", "@type": "@id"},
        "revisionNumber": "fw:revisionNumber",
        "merged": "fw:merged",
        "sourceDigest": "fw:sourceDigest",
        "reason": "fw:reason",
        "wikiComment": "fw:wikiComment",
        "commentPolicy": "fw:commentPolicy",
        "anonymousEdits": "fw:anonymousEdits",
        "anonymous": "fw:anonymous",
        "accent": "fw:accent",
        "menu": "fw:menu",
        "css": "fw:css",
        "hidden": "fw:hidden",
        "minor": "fw:minor",
        "forkedFrom": {"@id": "fw:forkedFrom", "@type": "@id"},
        "forkedRevision": {"@id": "fw:forkedRevision", "@type": "@id"},
        "forks": {"@id": "fw:forks", "@type": "@id"},
        "wikiAddress": "fw:wikiAddress",
        "credit": "fw:credit",
        "uploader": "fw:uploader",
        "pictureDigest": "fw:pictureDigest",
        "oldTitles": "fw:oldTitles",
        "directory": {"@id": "fw:directory", "@type": "@id"},
        "pageCount": "fw:pageCount",
        "contentLanguage": "fw:contentLanguage",
        "movedTo": {"@id": "as:movedTo", "@type": "@id"},
        "alsoKnownAs": {"@id": "as:alsoKnownAs", "@type": "@id"},
    },
]

CONTENT_TYPE = "application/activity+json"
ACCEPT = f'{CONTENT_TYPE}, application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


def wants_activitypub(accept: str | None) -> bool:
    accept = (accept or "").lower()
    return "application/activity+json" in accept or "application/ld+json" in accept


def as_list(value) -> list:
    return [] if value is None else value if isinstance(value, list) else [value]


def id_of(value) -> str | None:
    """The id of an object given in full or by its address."""
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) else None


def text_of(value, default: str = "") -> str:
    return value if isinstance(value, str) else default


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat() + "Z"


def parse_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
    except (ValueError, OverflowError):
        return None
