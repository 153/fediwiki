"""The SQLite database.

Schema changes: raise SCHEMA_VERSION and add a function to MIGRATIONS that takes a connection
from the version before to the new one. A database is copied before it's upgraded.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings

log = logging.getLogger("fediwiki")

SCHEMA_VERSION = 16


def _add_imports(conn) -> None:
    conn.exec_driver_sql("""CREATE TABLE imports (
        id INTEGER NOT NULL PRIMARY KEY, user_id INTEGER NOT NULL UNIQUE REFERENCES users (id), name VARCHAR NOT NULL,
        file VARCHAR NOT NULL, size INTEGER NOT NULL, status VARCHAR NOT NULL, reason VARCHAR NOT NULL,
        created_at DATETIME NOT NULL)""")


def _add_talk_and_looks(conn) -> None:
    for sql in (
        "ALTER TABLE wikis ADD COLUMN comment_policy VARCHAR",
        "ALTER TABLE wikis ADD COLUMN logo_url VARCHAR",
        "ALTER TABLE wikis ADD COLUMN accent VARCHAR NOT NULL DEFAULT ''",
        "ALTER TABLE wikis ADD COLUMN menu TEXT NOT NULL DEFAULT ''",
        "UPDATE wikis SET comment_policy='wikis' WHERE local",
        "UPDATE wikis SET fetched_at='2000-01-01 00:00:00.000000' WHERE NOT local",     # ask whether they have talk pages
        "ALTER TABLE pages ADD COLUMN comments_url VARCHAR",
        "ALTER TABLE pages ADD COLUMN talk_fetched_at DATETIME",
        """CREATE TABLE comments (
            id INTEGER NOT NULL PRIMARY KEY, ap_id VARCHAR NOT NULL UNIQUE, activity_id VARCHAR,
            page_id INTEGER NOT NULL REFERENCES pages (id), topic_id INTEGER REFERENCES comments (id),
            author_id INTEGER REFERENCES users (id), title VARCHAR NOT NULL, source TEXT NOT NULL,
            license VARCHAR NOT NULL, outside BOOLEAN NOT NULL, status VARCHAR NOT NULL, reason VARCHAR,
            note VARCHAR NOT NULL, confirmed BOOLEAN, confirm_tries INTEGER NOT NULL, confirm_at DATETIME,
            sent_at DATETIME, sends INTEGER NOT NULL, published_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_comments_page ON comments (page_id, status)",
        "CREATE INDEX ix_comments_activity_id ON comments (activity_id)",
        "CREATE INDEX ix_comments_topic_id ON comments (topic_id)",
        "CREATE INDEX ix_comments_author_id ON comments (author_id)",
        """CREATE TABLE watches (
            user_id INTEGER NOT NULL REFERENCES users (id), page_id INTEGER NOT NULL REFERENCES pages (id),
            created_at DATETIME NOT NULL, PRIMARY KEY (user_id, page_id))""",
        "CREATE INDEX ix_watches_page_id ON watches (page_id)",
        """CREATE TABLE alerts (
            id INTEGER NOT NULL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users (id), kind VARCHAR NOT NULL,
            page_id INTEGER NOT NULL REFERENCES pages (id), actor_id INTEGER NOT NULL REFERENCES users (id),
            comment_id INTEGER REFERENCES comments (id), old INTEGER, new INTEGER, seen BOOLEAN NOT NULL,
            created_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_alerts_user ON alerts (user_id, seen)",
        """CREATE TABLE password_resets (
            user_id INTEGER NOT NULL PRIMARY KEY REFERENCES users (id), token VARCHAR NOT NULL UNIQUE,
            created_at DATETIME NOT NULL)""",
        "CREATE TABLE logos (wiki_id INTEGER NOT NULL PRIMARY KEY REFERENCES wikis (id), data BLOB NOT NULL)",
    ):
        conn.exec_driver_sql(sql)


def _find_category_lines(conn) -> None:
    """Pages written before a line like "Category: History" meant anything."""
    from .wikitext import render, title_key
    rows = conn.exec_driver_sql("""SELECT p.id, p.wiki_id, w.name, w.domain, r.source FROM pages p
        JOIN wikis w ON w.id = p.wiki_id JOIN revisions r ON r.id = p.revision_id
        WHERE NOT p.deleted AND r.source LIKE '%category:%'""").all()
    for page_id, wiki_id, name, domain, source in rows:
        conn.exec_driver_sql("DELETE FROM categories WHERE page_id = ?", (page_id,))
        for category in render(source, name, domain).categories:
            conn.exec_driver_sql("INSERT INTO categories (page_id, wiki_id, name_key, name) VALUES (?, ?, ?, ?)",
                                 (page_id, wiki_id, title_key(category), category))


def _add_forks_and_trust(conn) -> None:
    for sql in (
        "ALTER TABLE wikis ADD COLUMN listed BOOLEAN NOT NULL DEFAULT 1",
        "ALTER TABLE wikis ADD COLUMN directory_url VARCHAR",
        "ALTER TABLE wikis ADD COLUMN filters TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE wikis ADD COLUMN link_limit INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE wikis ADD COLUMN moved_to VARCHAR",
        "UPDATE wikis SET fetched_at='2000-01-01 00:00:00.000000' WHERE NOT local",     # ask where their directory is
        "ALTER TABLE roles ADD COLUMN until DATETIME",
        "ALTER TABLE pages ADD COLUMN locked_until DATETIME",
        "ALTER TABLE pages ADD COLUMN fork_of VARCHAR",
        "ALTER TABLE pages ADD COLUMN fork_revision VARCHAR",
        "ALTER TABLE pages ADD COLUMN fork_number INTEGER",
        "ALTER TABLE pages ADD COLUMN fork_title VARCHAR",
        "ALTER TABLE pages ADD COLUMN fork_wiki VARCHAR",
        "CREATE INDEX ix_pages_fork_of ON pages (fork_of)",
        "ALTER TABLE revisions ADD COLUMN hidden BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE edits ADD COLUMN flag VARCHAR NOT NULL DEFAULT ''",
        "ALTER TABLE comments ADD COLUMN flag VARCHAR NOT NULL DEFAULT ''",
        """CREATE TABLE server_rules (
            wiki_id INTEGER NOT NULL REFERENCES wikis (id), domain VARCHAR NOT NULL, rule VARCHAR NOT NULL,
            note VARCHAR NOT NULL, created_at DATETIME NOT NULL, PRIMARY KEY (wiki_id, domain))""",
        """CREATE TABLE listings (
            name VARCHAR NOT NULL, domain VARCHAR NOT NULL, title VARCHAR NOT NULL, description TEXT NOT NULL,
            pages INTEGER NOT NULL, updated_at DATETIME, fetched_at DATETIME NOT NULL, PRIMARY KEY (name, domain))""",
        """CREATE TABLE versions (
            id INTEGER NOT NULL PRIMARY KEY, page_id INTEGER NOT NULL REFERENCES pages (id), ap_id VARCHAR NOT NULL,
            wiki VARCHAR NOT NULL, title VARCHAR NOT NULL, author_id INTEGER NOT NULL REFERENCES users (id),
            status VARCHAR NOT NULL, created_at DATETIME NOT NULL, UNIQUE (page_id, ap_id))""",
        "CREATE INDEX ix_versions_page_id ON versions (page_id)",
        """CREATE TABLE drafts (
            id INTEGER NOT NULL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users (id),
            wiki_id INTEGER NOT NULL REFERENCES wikis (id), page_id INTEGER REFERENCES pages (id),
            base_id INTEGER REFERENCES revisions (id), section VARCHAR NOT NULL, title VARCHAR NOT NULL,
            source TEXT NOT NULL, summary VARCHAR NOT NULL, updated_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_drafts_user_id ON drafts (user_id)",
    ):
        conn.exec_driver_sql(sql)


def _add_tools(conn) -> None:
    from .wikitext import file_key, render
    for sql in (
        "ALTER TABLE users ADD COLUMN last_seen_at DATETIME",
        # Nobody's been away, as far as we know.
        "UPDATE users SET last_seen_at = strftime('%Y-%m-%d %H:%M:%f000', 'now') WHERE local",
        "ALTER TABLE revisions ADD COLUMN minor BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE edits ADD COLUMN minor BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE drafts ADD COLUMN minor BOOLEAN NOT NULL DEFAULT 0",
        """CREATE TABLE file_versions (
            id INTEGER NOT NULL PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files (id), data BLOB NOT NULL,
            size INTEGER NOT NULL, credit VARCHAR NOT NULL, uploader VARCHAR NOT NULL, created_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_file_versions_file_id ON file_versions (file_id)",
        """CREATE TABLE thumbs (
            file_id INTEGER NOT NULL REFERENCES files (id), width INTEGER NOT NULL, data BLOB NOT NULL,
            PRIMARY KEY (file_id, width))""",
        """CREATE TABLE adoptions (
            id INTEGER NOT NULL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users (id),
            wiki_id INTEGER NOT NULL REFERENCES wikis (id), note TEXT NOT NULL, status VARCHAR NOT NULL,
            reason VARCHAR NOT NULL, created_at DATETIME NOT NULL, UNIQUE (user_id, wiki_id))""",
        "CREATE INDEX ix_adoptions_wiki_id ON adoptions (wiki_id)",
    ):
        conn.exec_driver_sql(sql)
    rows = conn.exec_driver_sql("""SELECT p.id, w.name, w.domain, r.source FROM pages p
        JOIN wikis w ON w.id = p.wiki_id JOIN revisions r ON r.id = p.revision_id
        WHERE NOT p.deleted AND r.source LIKE '%file:%'""").all()
    for page_id, name, domain, source in rows:
        for key, shown in {file_key(f): f for f in render(source, name, domain).files}.items():
            conn.exec_driver_sql("INSERT INTO links (page_id, wiki, title_key, title) VALUES (?, ?, ?, ?)",
                                 (page_id, f"{name}@{domain}", f"file:{key}", f"File:{shown}"))


def _add_picture_offers(conn) -> None:
    for sql in (
        "ALTER TABLE wikis ADD COLUMN rename_policy VARCHAR NOT NULL DEFAULT 'editors'",
        "ALTER TABLE wikis ADD COLUMN max_picture_bytes INTEGER",
        """CREATE TABLE picture_offers (
            id INTEGER NOT NULL PRIMARY KEY, ap_id VARCHAR NOT NULL UNIQUE, offer_id VARCHAR NOT NULL,
            author_id INTEGER NOT NULL REFERENCES users (id), wiki_id INTEGER NOT NULL REFERENCES wikis (id),
            name VARCHAR NOT NULL, url VARCHAR NOT NULL, media_type VARCHAR NOT NULL, digest VARCHAR NOT NULL,
            credit VARCHAR NOT NULL, replaces VARCHAR, data BLOB, status VARCHAR NOT NULL, reason VARCHAR,
            note VARCHAR NOT NULL, answer TEXT, sent_at DATETIME, sends INTEGER NOT NULL, tries INTEGER NOT NULL,
            next_at DATETIME NOT NULL, published_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_picture_offers_offer_id ON picture_offers (offer_id)",
        "CREATE INDEX ix_picture_offers_author_id ON picture_offers (author_id)",
    ):
        conn.exec_driver_sql(sql)


def _add_messages(conn) -> None:
    for sql in (
        "ALTER TABLE users ADD COLUMN message_policy VARCHAR NOT NULL DEFAULT 'anyone'",
        "ALTER TABLE deliveries ADD COLUMN message_id INTEGER",
        """CREATE TABLE messages (
            id INTEGER NOT NULL PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users (id),
            other_id INTEGER NOT NULL REFERENCES users (id), ap_id VARCHAR NOT NULL, outgoing BOOLEAN NOT NULL,
            text TEXT NOT NULL, others INTEGER NOT NULL, edited BOOLEAN NOT NULL, status VARCHAR NOT NULL, note VARCHAR NOT NULL,
            seen BOOLEAN NOT NULL, published_at DATETIME NOT NULL, UNIQUE (owner_id, ap_id))""",
        "CREATE INDEX ix_messages_conversation ON messages (owner_id, other_id)",
        "CREATE INDEX ix_messages_unread ON messages (owner_id, seen)",
        "CREATE INDEX ix_messages_other_id ON messages (other_id)",
        "CREATE INDEX ix_messages_ap_id ON messages (ap_id)",
        """CREATE TABLE blocks (
            user_id INTEGER NOT NULL REFERENCES users (id), other_id INTEGER NOT NULL REFERENCES users (id),
            created_at DATETIME NOT NULL, PRIMARY KEY (user_id, other_id))""",
        """CREATE TABLE reports (
            id INTEGER NOT NULL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users (id),
            about_id INTEGER NOT NULL REFERENCES users (id), note TEXT NOT NULL, messages TEXT NOT NULL,
            created_at DATETIME NOT NULL, UNIQUE (user_id, about_id))""",
    ):
        conn.exec_driver_sql(sql)


def _add_bell(conn) -> None:
    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN alerts_seen_at DATETIME")


def _add_import_license(conn) -> None:
    conn.exec_driver_sql("ALTER TABLE imports ADD COLUMN license VARCHAR NOT NULL DEFAULT ''")


def _add_templates(conn) -> None:
    for sql in (
        "ALTER TABLE pages ADD COLUMN index_again BOOLEAN NOT NULL DEFAULT 0",
        "CREATE INDEX ix_pages_index_again ON pages (index_again)",
        # Pages that may use one. The worker looks at them.
        "UPDATE pages SET index_again = 1 WHERE NOT deleted AND revision_id IN (SELECT id FROM revisions WHERE source LIKE '%{{%')",
    ):
        conn.exec_driver_sql(sql)


def _add_languages(conn) -> None:
    for table in ("wikis", "users", "listings"):
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN language VARCHAR NOT NULL DEFAULT ''")


def _add_spam_defences(conn) -> None:
    for sql in (
        "ALTER TABLE users ADD COLUMN last_address VARCHAR NOT NULL DEFAULT ''",
        """CREATE TABLE signups (
            id INTEGER NOT NULL PRIMARY KEY, username VARCHAR NOT NULL UNIQUE, password_hash VARCHAR NOT NULL,
            display_name VARCHAR NOT NULL, note TEXT NOT NULL, address VARCHAR NOT NULL, status VARCHAR NOT NULL,
            reason VARCHAR NOT NULL, created_at DATETIME NOT NULL)""",
        """CREATE TABLE address_bans (
            id INTEGER NOT NULL PRIMARY KEY, network VARCHAR NOT NULL UNIQUE, note VARCHAR NOT NULL, until DATETIME,
            created_at DATETIME NOT NULL)""",
    ):
        conn.exec_driver_sql(sql)


def _add_anonymity(conn) -> None:
    for sql in (
        "ALTER TABLE users ADD COLUMN anonymous BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN hides_name BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE edits ADD COLUMN anonymous BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE drafts ADD COLUMN anonymous BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE wikis ADD COLUMN anonymous_edits BOOLEAN NOT NULL DEFAULT 1",
        "UPDATE wikis SET anonymous_edits = 0 WHERE NOT local",          # until their servers say so
    ):
        conn.exec_driver_sql(sql)


def _add_anonymous_pictures(conn) -> None:
    for sql in (
        "ALTER TABLE files ADD COLUMN added_by INTEGER",
        "ALTER TABLE file_versions ADD COLUMN added_by INTEGER",
    ):
        conn.exec_driver_sql(sql)


def _add_css(conn) -> None:
    conn.exec_driver_sql("ALTER TABLE wikis ADD COLUMN css TEXT NOT NULL DEFAULT ''")


MIGRATIONS: dict[int, Callable] = {2: _add_imports, 3: _add_talk_and_looks, 4: _find_category_lines,
                                   5: _add_forks_and_trust, 6: _add_tools, 7: _add_picture_offers,
                                   8: _add_messages, 9: _add_bell, 10: _add_import_license, 11: _add_templates, 12: _add_languages,
                                   13: _add_spam_defences, 14: _add_anonymity,
                                   15: _add_anonymous_pictures, 16: _add_css}


class Base(DeclarativeBase):
    pass


# No limit on connections: one request may use two, so with a limit, enough requests at once could each
# hold one and wait forever for another. The number of request threads keeps it in bounds.
engine = create_engine(f"sqlite:///{settings.db}", connect_args={"check_same_thread": False, "timeout": 30},
                       max_overflow=-1)


@event.listens_for(engine, "connect")
def _pragmas(conn, _record):
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=30000")
    cur.close()


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def backup() -> Path:
    target = Path(f"{settings.db}.backup-{datetime.now():%Y%m%d-%H%M%S}")
    src, dst = sqlite3.connect(settings.db), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    return target


def init_db() -> None:
    from . import models, search  # noqa: F401  (register the tables)

    with engine.connect() as conn:
        version = conn.exec_driver_sql("PRAGMA user_version").scalar() or 0
        new = not inspect(conn).get_table_names()
        conn.rollback()
    if version > SCHEMA_VERSION:
        raise SystemExit("fediwiki: this database was used by a newer version of fediwiki. Upgrade fediwiki.")
    if new:
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            search.create(conn)
            conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")
        return
    if version < SCHEMA_VERSION:
        log.info("Copied the database to %s before upgrading it", backup())
        for step in range(version + 1, SCHEMA_VERSION + 1):
            with engine.begin() as conn:
                MIGRATIONS[step](conn)
                conn.exec_driver_sql(f"PRAGMA user_version={step}")


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
