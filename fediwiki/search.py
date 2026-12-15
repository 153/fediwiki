"""Full-text search of page titles and text (SQLite FTS5)."""

from __future__ import annotations

import re

from markupsafe import Markup, escape
from sqlalchemy import text
from sqlalchemy.orm import Session


def create(conn) -> None:
    conn.exec_driver_sql("CREATE VIRTUAL TABLE page_search USING fts5(title, body, tokenize='porter unicode61')")


def store(db: Session, page_id: int, title: str, body: str) -> None:
    remove(db, page_id)
    db.execute(text("INSERT INTO page_search(rowid, title, body) VALUES (:i, :t, :b)"),
               {"i": page_id, "t": title, "b": body})


def remove(db: Session, page_id: int) -> None:
    db.execute(text("DELETE FROM page_search WHERE rowid = :i"), {"i": page_id})


def _match(query: str) -> str:
    """Every word must match; "quoted words" must come together."""
    terms = re.findall(r'"([^"]+)"|(\S+)', query)
    terms = [" ".join(re.findall(r"\w+", a or b)) for a, b in terms]
    return " ".join(f'"{t}"' for t in terms if t)


def find(db: Session, query: str, wiki_id: int | None = None, limit: int = 50) -> list[tuple[int, Markup]]:
    """[(page id, piece of the text with the words marked)], best first."""
    match = _match(query)
    if not match:
        return []
    rows = db.execute(text(
        "SELECT s.rowid, snippet(page_search, 1, char(2), char(3), '…', 30) FROM page_search s "
        "JOIN pages p ON p.id = s.rowid JOIN wikis w ON w.id = p.wiki_id "
        "WHERE page_search MATCH :q AND NOT p.deleted AND NOT w.deleted AND (:w IS NULL OR p.wiki_id = :w) "
        "ORDER BY bm25(page_search, 8.0, 1.0) LIMIT :n"), {"q": match, "w": wiki_id, "n": limit})
    return [(i, Markup(str(escape(s)).replace("\x02", "<mark>").replace("\x03", "</mark>"))) for i, s in rows]
