"""Tables. Times are naive UTC. Rows for things on other servers have local=False."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import ForeignKey, Index, LargeBinary, Text, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column, object_session, relationship

from . import urls
from .db import Base
from .lang import tr


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("username", "domain"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str]
    domain: Mapped[str]
    local: Mapped[bool] = mapped_column(default=False)
    ap_id: Mapped[str] = mapped_column(unique=True)
    url: Mapped[str | None]
    display_name: Mapped[str | None]
    bio: Mapped[str] = mapped_column(Text, default="")        # plain text
    inbox: Mapped[str | None]
    shared_inbox: Mapped[str | None]
    public_key_pem: Mapped[str | None] = mapped_column(Text)
    private_key_pem: Mapped[str | None] = mapped_column(Text)
    password_hash: Mapped[str | None]
    session_version: Mapped[int] = mapped_column(default=0)
    is_admin: Mapped[bool] = mapped_column(default=False)
    is_bot: Mapped[bool] = mapped_column(default=False)
    anonymous: Mapped[bool] = mapped_column(default=False)    # its server's account for everyone who isn't named: see anonymity.py
    hides_name: Mapped[bool] = mapped_column(default=False)   # someone here: whether they edit anonymously until they say otherwise
    suspended: Mapped[bool] = mapped_column(default=False)
    deleted: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    fetched_at: Mapped[datetime | None]
    last_seen_at: Mapped[datetime | None]                     # someone here: when they last used the site, to within hours
    alerts_seen_at: Mapped[datetime | None]                   # when they last looked at their alerts
    language: Mapped[str] = mapped_column(default="")                   # of the interface, if they chose one
    last_address: Mapped[str] = mapped_column(default="")               # someone here: where they last wrote from, for admins
    message_policy: Mapped[str] = mapped_column(default="anyone")       # who can write to them: see messages.py

    @property
    def handle(self) -> str:
        return self.username if self.local else f"{self.username}@{self.domain}"

    @property
    def label(self) -> str:
        if self.deleted:
            return tr("deleted user")
        return tr("Anonymous") if self.anonymous else self.display_name or self.username


class Wiki(Base):
    """A subwiki."""
    __tablename__ = "wikis"
    __table_args__ = (UniqueConstraint("name", "domain"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    domain: Mapped[str]
    local: Mapped[bool] = mapped_column(default=False)
    ap_id: Mapped[str] = mapped_column(unique=True)
    url: Mapped[str | None]
    title: Mapped[str]
    description: Mapped[str] = mapped_column(Text, default="")   # plain text
    language: Mapped[str] = mapped_column(default="")            # what it's written in: one of lang.WRITTEN, or "" if nobody said
    license: Mapped[str]
    edit_policy: Mapped[str] = mapped_column(default="reviewNewcomers")
    rename_policy: Mapped[str] = mapped_column(default="editors")    # who can rename pages: one of wikis.RENAMERS
    protocol: Mapped[int] = mapped_column(default=1)
    max_source_bytes: Mapped[int] = mapped_column(default=500_000)
    inbox: Mapped[str | None]
    shared_inbox: Mapped[str | None]
    followers_url: Mapped[str | None]
    pages_url: Mapped[str | None]
    files_url: Mapped[str | None]
    max_picture_bytes: Mapped[int | None]        # for copies: the largest picture its server takes from others. None: it takes none
    comment_policy: Mapped[str | None]           # who may use talk pages: wikis or anyone. None: its server has none
    anonymous_edits: Mapped[bool] = mapped_column(default=True)  # whether people can edit without being named
    logo_url: Mapped[str | None]
    accent: Mapped[str] = mapped_column(default="")              # one of wikis.ACCENTS
    menu: Mapped[str] = mapped_column(Text, default="")          # wiki text for the sidebar
    css: Mapped[str] = mapped_column(Text, default="")           # a stylesheet for its pages, as wikis.safe_css allows
    listed: Mapped[bool] = mapped_column(default=True)           # whether the directory may show it
    directory_url: Mapped[str | None]                            # for copies: where its server lists its subwikis
    filters: Mapped[str] = mapped_column(Text, default="")       # words that make an edit wait, one a line. For moderators' eyes
    link_limit: Mapped[int] = mapped_column(default=0)           # web links a newcomer may add before it waits. 0: any
    moved_to: Mapped[str | None]                                 # id of the subwiki that replaces it
    public_key_pem: Mapped[str | None] = mapped_column(Text)
    private_key_pem: Mapped[str | None] = mapped_column(Text)
    creator_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    restored_from: Mapped[str | None]            # address of the subwiki this was restored from
    deleted: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    fetched_at: Mapped[datetime | None]

    @property
    def handle(self) -> str:
        return self.name if self.local else f"{self.name}@{self.domain}"

    @property
    def address(self) -> str:
        return f"!{self.name}@{self.domain}"

    @property
    def path(self) -> str:
        return urls.wiki_path(self.handle)


class Role(Base):
    """What someone is in a subwiki on this server: moderator, reviewer (a trusted editor, who settles held edits
    too), editor (never reviewed) or banned."""
    __tablename__ = "roles"

    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    role: Mapped[str]
    note: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    until: Mapped[datetime | None]                   # when a ban ends
    user: Mapped[User] = relationship()
    wiki: Mapped[Wiki] = relationship()


class ServerRule(Base):
    """How a subwiki here treats everyone from another server: hold (their edits always wait) or ban."""
    __tablename__ = "server_rules"

    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"), primary_key=True)
    domain: Mapped[str] = mapped_column(primary_key=True)
    rule: Mapped[str]
    note: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Listing(Base):
    """A subwiki that another server has in its directory."""
    __tablename__ = "listings"

    name: Mapped[str] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(primary_key=True)
    title: Mapped[str]
    description: Mapped[str] = mapped_column(Text, default="")
    language: Mapped[str] = mapped_column(default="")
    pages: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[datetime | None]
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow)


class Follow(Base):
    __tablename__ = "follows"
    __table_args__ = (UniqueConstraint("wiki_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    activity_id: Mapped[str | None]
    accepted: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship()
    wiki: Mapped[Wiki] = relationship()


class Page(Base):
    __tablename__ = "pages"
    __table_args__ = (Index("ix_pages_title", "wiki_id", "title_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"))
    ap_id: Mapped[str | None] = mapped_column(unique=True)     # None only while being created
    url: Mapped[str | None]
    title: Mapped[str]
    title_key: Mapped[str]
    revision_id: Mapped[int | None] = mapped_column(ForeignKey("revisions.id", use_alter=True))
    revision_number: Mapped[int] = mapped_column(default=0)
    protected: Mapped[bool] = mapped_column(default=False)
    locked_until: Mapped[datetime | None]                      # when its protection ends
    deleted: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    # For a fork: the page it was made from, and which version of it. These never change.
    fork_of: Mapped[str | None] = mapped_column(index=True)
    fork_revision: Mapped[str | None]
    fork_number: Mapped[int | None]
    fork_title: Mapped[str | None]
    fork_wiki: Mapped[str | None]                              # name@domain
    fetched_at: Mapped[datetime | None]
    comments_url: Mapped[str | None]                           # for copies: where the talk page's comments are
    talk_fetched_at: Mapped[datetime | None]
    index_again: Mapped[bool] = mapped_column(default=False, index=True)     # a template it uses has changed
    wiki: Mapped[Wiki] = relationship()
    revision: Mapped["Revision | None"] = relationship(foreign_keys=[revision_id], post_update=True)

    @property
    def path(self) -> str:
        return urls.page_path(self.wiki.handle, self.title)


class Alias(Base):
    """A title a page used to have. It still leads to the page."""
    __tablename__ = "aliases"

    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"), primary_key=True)
    title_key: Mapped[str] = mapped_column(primary_key=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id"), index=True)
    title: Mapped[str]


class Revision(Base):
    __tablename__ = "revisions"
    __table_args__ = (Index("ix_revisions_page", "page_id", "number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id"))
    ap_id: Mapped[str | None] = mapped_column(unique=True)
    number: Mapped[int]
    previous_ap_id: Mapped[str | None]
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    accepted_by: Mapped[str]                         # ActivityPub id of a moderator or the subwiki
    edit_ap_id: Mapped[str] = mapped_column(index=True)
    merged: Mapped[bool] = mapped_column(default=False)
    title: Mapped[str]
    source: Mapped[str | None] = mapped_column(Text)  # None: on another server, not fetched yet
    digest: Mapped[str]
    summary: Mapped[str] = mapped_column(default="")
    license: Mapped[str]
    minor: Mapped[bool] = mapped_column(default=False)    # its author says it's a small change
    restored_from: Mapped[str | None]                # the revision this is a restored copy of
    published_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    confirmed: Mapped[bool | None]                   # did the author's server say they wrote it? None: not asked yet
    confirm_tries: Mapped[int] = mapped_column(default=0)
    confirm_at: Mapped[datetime | None]
    hidden: Mapped[bool] = mapped_column(default=False)   # by a moderator: its text isn't shown or sent
    page: Mapped[Page] = relationship(foreign_keys=[page_id])
    author: Mapped[User] = relationship()
    writer = None                                    # who an anonymous one is really by, if the reader may know: see anonymity.py


class Edit(Base):
    """A proposed change: one made here (to any subwiki), or one sent to a subwiki here.

    status: sending (no answer yet), held, accepted, refused, withdrawn, unanswered (gave up).
    """
    __tablename__ = "edits"
    __table_args__ = (Index("ix_edits_wiki_status", "wiki_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ap_id: Mapped[str] = mapped_column(unique=True)
    offer_id: Mapped[str] = mapped_column(index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    anonymous: Mapped[bool] = mapped_column(default=False)    # by someone here who isn't to be named. Show `credited`, not `author`
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"))
    page_id: Mapped[int | None] = mapped_column(ForeignKey("pages.id"))
    page_ap_id: Mapped[str | None]                   # None: proposes a new page
    base_ap_id: Mapped[str | None]
    base_title: Mapped[str | None]                   # kept for edits made here, to sort out conflicts
    base_source: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str]
    source: Mapped[str] = mapped_column(Text)
    digest: Mapped[str]
    summary: Mapped[str] = mapped_column(default="")
    license: Mapped[str]
    minor: Mapped[bool] = mapped_column(default=False)
    revert_to: Mapped[str | None]
    replaces: Mapped[str | None]
    published_at: Mapped[datetime] = mapped_column(default=utcnow)
    status: Mapped[str] = mapped_column(default="sending")
    reason: Mapped[str | None]
    note: Mapped[str] = mapped_column(default="")
    flag: Mapped[str] = mapped_column(default="")     # what the spam filter found, for moderators' eyes
    answer: Mapped[str | None] = mapped_column(Text)  # the last answer sent, to send again if asked
    revision_id: Mapped[int | None] = mapped_column(ForeignKey("revisions.id"))   # accepted as, or in conflict with
    sent_at: Mapped[datetime | None]
    sends: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    author: Mapped[User] = relationship()
    wiki: Mapped[Wiki] = relationship()
    page: Mapped[Page | None] = relationship()
    revision: Mapped[Revision | None] = relationship()
    writer = None                                     # as in Revision

    @property
    def credited(self) -> User:
        """Who it's shown and sent as being by."""
        return object_session(self).scalars(select(User).where(User.local, User.anonymous)).one() if self.anonymous else self.author


class Comment(Base):
    """A comment on a page's talk page. One without a topic starts a topic; the others are replies in one.

    status: sending (no answer yet), held, shown, refused, removed, unanswered (gave up).
    """
    __tablename__ = "comments"
    __table_args__ = (Index("ix_comments_page", "page_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ap_id: Mapped[str] = mapped_column(unique=True)
    activity_id: Mapped[str | None] = mapped_column(index=True)      # the Create that brought it, which answers name
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id"))
    topic_id: Mapped[int | None] = mapped_column(ForeignKey("comments.id"), index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)   # None: a removed one we never saw
    title: Mapped[str] = mapped_column(default="")                   # of the topic it starts
    source: Mapped[str] = mapped_column(Text, default="")
    license: Mapped[str] = mapped_column(default="")
    outside: Mapped[bool] = mapped_column(default=False)             # a reply from software that isn't a wiki
    status: Mapped[str] = mapped_column(default="sending")
    reason: Mapped[str | None]
    note: Mapped[str] = mapped_column(default="")
    flag: Mapped[str] = mapped_column(default="")                    # as for an edit
    confirmed: Mapped[bool | None]                                   # as for a revision
    confirm_tries: Mapped[int] = mapped_column(default=0)
    confirm_at: Mapped[datetime | None]
    sent_at: Mapped[datetime | None]
    sends: Mapped[int] = mapped_column(default=0)
    published_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    page: Mapped[Page] = relationship()
    author: Mapped[User | None] = relationship()
    topic: Mapped["Comment | None"] = relationship(remote_side=[id])

    @property
    def path(self) -> str:
        return f"/page/{self.page_id}/talk#c{self.id}"


class Version(Base):
    """A fork of a page here, for its list of other versions. status: shown, held or hidden."""
    __tablename__ = "versions"
    __table_args__ = (UniqueConstraint("page_id", "ap_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id"), index=True)
    ap_id: Mapped[str]                                               # the fork's
    wiki: Mapped[str]                                                # name@domain of the subwiki it's in
    title: Mapped[str]
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    page: Mapped[Page] = relationship()
    author: Mapped[User] = relationship()


class Draft(Base):
    """An edit someone here is still writing. Only they can see it."""
    __tablename__ = "drafts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"))
    page_id: Mapped[int | None] = mapped_column(ForeignKey("pages.id"))       # None: a new page
    base_id: Mapped[int | None] = mapped_column(ForeignKey("revisions.id"))
    section: Mapped[str] = mapped_column(default="")                 # the address of the one section it's of
    title: Mapped[str] = mapped_column(default="")
    source: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(default="")
    minor: Mapped[bool] = mapped_column(default=False)
    anonymous: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    wiki: Mapped[Wiki] = relationship()
    page: Mapped[Page | None] = relationship()


class Watch(Base):
    """Someone here wants to hear about changes to a page."""
    __tablename__ = "watches"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id"), primary_key=True, index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    page: Mapped[Page] = relationship()


class Alert(Base):
    """kind: change (to a watched page), comment (on a watched page), reply (in a topic they're in) or
    mention (of them, in a comment); or about a subwiki, whose front page it names: asks (someone offers to run it), chosen or declined (the answer to them)."""
    __tablename__ = "alerts"
    __table_args__ = (Index("ix_alerts_user", "user_id", "seen"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str]
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    comment_id: Mapped[int | None] = mapped_column(ForeignKey("comments.id"))
    old: Mapped[int | None]                          # for changes: the versions before and after them
    new: Mapped[int | None]
    seen: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    page: Mapped[Page] = relationship()
    actor: Mapped[User] = relationship(foreign_keys=[actor_id])
    comment: Mapped[Comment | None] = relationship()


class PasswordReset(Base):
    """A link an admin made for someone who lost their password. Only a digest of it is kept."""
    __tablename__ = "password_resets"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    token: Mapped[str] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship()


class Signup(Base):
    """Someone who asked for an account here, where an admin has to say yes. status: waiting, refused."""
    __tablename__ = "signups"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    display_name: Mapped[str] = mapped_column(default="")
    note: Mapped[str] = mapped_column(Text, default="")
    address: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(default="waiting")
    reason: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AddressBan(Base):
    """A network address, or a range of them, that nobody can sign up, log in or write from."""
    __tablename__ = "address_bans"

    id: Mapped[int] = mapped_column(primary_key=True)
    network: Mapped[str] = mapped_column(unique=True)
    note: Mapped[str] = mapped_column(default="")
    until: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Logo(Base):
    """The picture that stands for a subwiki here."""
    __tablename__ = "logos"

    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)


class Link(Base):
    """A link in the current text of a page. `wiki` is name@domain, so it works for any server.
    Pictures count too: their title is like "File:loaf.jpg", which no page can have. So do the templates it uses."""
    __tablename__ = "links"
    __table_args__ = (Index("ix_links_target", "wiki", "title_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id"), index=True)
    wiki: Mapped[str]
    title_key: Mapped[str]
    title: Mapped[str]


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (Index("ix_categories_key", "wiki_id", "name_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id"), index=True)
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"))
    name_key: Mapped[str]
    name: Mapped[str]


class File(Base):
    """An image uploaded to a subwiki here."""
    __tablename__ = "files"
    __table_args__ = (UniqueConstraint("wiki_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"))
    name: Mapped[str]
    media_type: Mapped[str]
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    size: Mapped[int]
    credit: Mapped[str] = mapped_column(default="")   # who made it, and under what licence
    uploader: Mapped[str]                             # their address
    added_by: Mapped[int | None]                      # the user id of someone here not named in `uploader`: see anonymity.py
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class FileVersion(Base):
    """What a picture was before it was replaced."""
    __tablename__ = "file_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id"), index=True)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    size: Mapped[int]
    credit: Mapped[str] = mapped_column(default="")
    uploader: Mapped[str]
    added_by: Mapped[int | None]
    created_at: Mapped[datetime]                      # when it was added
    file: Mapped[File] = relationship()


class Thumb(Base):
    """A smaller copy of a picture, made when one is first asked for."""
    __tablename__ = "thumbs"

    file_id: Mapped[int] = mapped_column(ForeignKey("files.id"), primary_key=True)
    width: Mapped[int] = mapped_column(primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)


class PictureOffer(Base):
    """A picture for a subwiki on another server: one sent from here, or one sent to a subwiki here.

    status: sending (no answer yet), fetching (here: to be fetched from its author's server), accepted, refused,
    unanswered (gave up).
    """
    __tablename__ = "picture_offers"

    id: Mapped[int] = mapped_column(primary_key=True)
    ap_id: Mapped[str] = mapped_column(unique=True)
    offer_id: Mapped[str] = mapped_column(index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"))
    name: Mapped[str]
    url: Mapped[str]                                 # where the subwiki's server can fetch it
    media_type: Mapped[str]
    digest: Mapped[str]
    credit: Mapped[str] = mapped_column(default="")
    replaces: Mapped[str | None]                     # address of the picture it takes the place of
    data: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)     # on its author's server, until it's settled
    status: Mapped[str] = mapped_column(default="sending")
    reason: Mapped[str | None]
    note: Mapped[str] = mapped_column(default="")
    answer: Mapped[str | None] = mapped_column(Text)                # the answer sent, to send again if asked
    sent_at: Mapped[datetime | None]
    sends: Mapped[int] = mapped_column(default=0)
    tries: Mapped[int] = mapped_column(default=0)                   # at fetching it
    next_at: Mapped[datetime] = mapped_column(default=utcnow)
    published_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    author: Mapped[User] = relationship()
    wiki: Mapped[Wiki] = relationship()


class Adoption(Base):
    """Someone's offer to run a subwiki that nobody looks after any more. status: waiting or declined."""
    __tablename__ = "adoptions"
    __table_args__ = (UniqueConstraint("user_id", "wiki_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id"), index=True)
    note: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(default="waiting")
    reason: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship()
    wiki: Mapped[Wiki] = relationship()


class Import(Base):
    """Someone's wish to import a subwiki from a download, for an admin to decide on."""
    __tablename__ = "imports"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    name: Mapped[str]                                 # what it would be called here
    file: Mapped[str]                                 # in the folder of imports
    size: Mapped[int]
    license: Mapped[str] = mapped_column(default="")  # of the text in a MediaWiki export, as they say. Empty for a download
    status: Mapped[str] = mapped_column(default="waiting")      # waiting, working or refused
    reason: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship()


class Message(Base):
    """One person's copy of a private message. status, if they sent it: sending, sent or failed."""
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("owner_id", "ap_id"), Index("ix_messages_conversation", "owner_id", "other_id"),
                      Index("ix_messages_unread", "owner_id", "seen"))

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    other_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    ap_id: Mapped[str] = mapped_column(index=True)
    outgoing: Mapped[bool] = mapped_column(default=False)
    text: Mapped[str] = mapped_column(Text)                 # plain text
    others: Mapped[int] = mapped_column(default=0)          # how many more people it was sent to
    edited: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(default="sent")
    note: Mapped[str] = mapped_column(default="")
    seen: Mapped[bool] = mapped_column(default=False)
    published_at: Mapped[datetime] = mapped_column(default=utcnow)
    owner: Mapped[User] = relationship(foreign_keys=[owner_id])
    other: Mapped[User] = relationship(foreign_keys=[other_id])


class Block(Base):
    """Someone here who doesn't want messages from someone."""
    __tablename__ = "blocks"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    other_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Report(Base):
    """Messages someone here asked the admins to look at."""
    __tablename__ = "reports"
    __table_args__ = (UniqueConstraint("user_id", "about_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    about_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    note: Mapped[str] = mapped_column(Text, default="")
    messages: Mapped[str] = mapped_column(Text)             # JSON: what they said, as the person reporting has it
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship(foreign_keys=[user_id])
    about: Mapped[User] = relationship(foreign_keys=[about_id])


class LogEntry(Base):
    """Public moderation log."""
    __tablename__ = "log"

    id: Mapped[int] = mapped_column(primary_key=True)
    wiki_id: Mapped[int | None] = mapped_column(ForeignKey("wikis.id"), index=True)
    actor: Mapped[str]
    action: Mapped[str]
    detail: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    wiki: Mapped[Wiki | None] = relationship()


class BlockedServer(Base):
    __tablename__ = "blocked_servers"

    domain: Mapped[str] = mapped_column(primary_key=True)
    note: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Delivery(Base):
    __tablename__ = "deliveries"
    __table_args__ = (Index("ix_deliveries_due", "status", "next_attempt_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    inbox: Mapped[str]
    payload: Mapped[str] = mapped_column(Text)
    signer: Mapped[str]                              # ActivityPub id of a local user or subwiki
    status: Mapped[str] = mapped_column(default="pending")   # pending, done, failed
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    next_attempt_at: Mapped[datetime] = mapped_column(default=utcnow)
    message_id: Mapped[int | None]                   # the private message this carries, if it's one


class SeenActivity(Base):
    __tablename__ = "seen_activities"

    ap_id: Mapped[str] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class KeyValue(Base):
    __tablename__ = "key_values"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(Text)
