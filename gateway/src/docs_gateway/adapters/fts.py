"""FTS5 indexing and section-aware ranking for the canonical Markdown corpus."""

import json
import math
import os
import re
import sqlite3
from pathlib import PurePosixPath
from typing import Callable

from docs_gateway.core.document_views import outline
from docs_gateway.core.storage import Document

_SCHEMA = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5("
    "rel_path, title, body, headings, filename, compounds, links, tokenize='unicode61')"
)
_LINK = re.compile(r"!?\[[^\[\]\n]*\]\([^\n()]*\)|\[\[wiki://[^\]\n]+\]\]")
_WORD = re.compile(r"[^\W_]+")
_KOREAN = re.compile(r"[가-힣]{2,}")


def ensure_fts(conn: sqlite3.Connection) -> bool:
    """Only detect legacy schemas here. Do not drop a working index on startup."""
    conn.execute(_SCHEMA)
    return "links" not in {r[1] for r in conn.execute("PRAGMA table_info(docs_fts)")}


def refresh_fts(conn: sqlite3.Connection, docs: list[Document]) -> None:
    """Reconcile by rowid in the same transaction as metadata and backlink refresh."""
    pending = {doc.rel_path: doc for doc in docs}
    if ensure_fts(conn):
        conn.execute("DROP TABLE docs_fts")
        conn.execute(_SCHEMA)
    else:
        stale = []
        for row in conn.execute("SELECT rowid, * FROM docs_fts"):
            doc = pending.get(row[1])
            if doc and tuple(row[1:]) == _fields(doc):
                del pending[doc.rel_path]
            else:
                stale.append((row[0],))
        conn.executemany("DELETE FROM docs_fts WHERE rowid = ?", stale)
    for doc in pending.values():
        insert_fts(conn, doc)


def _fields(doc: Document) -> tuple[str, ...]:
    # Keep link-only references searchable but out of title, headings and prose.
    links = dict.fromkeys(_LINK.findall(doc.body))
    body = _LINK.sub(" ", doc.body) if links else doc.body
    sections = outline(body.splitlines())
    title = next((s["title"] for s in sections if s["level"] == 1), "")
    headings = "\n".join(s["title"] for s in sections)
    filename = PurePosixPath(doc.rel_path).stem
    # unicode61 does not split joined Korean nouns. Index bounded suffixes only
    # for names and headings so e.g. 이미지저장절차 also matches 저장* and 절차*.
    words = re.findall(r"[가-힣]{4,32}", headings + "\n" + filename)
    suffixes = {w[i:] for w in words for i in range(2, len(w) - 1)}
    return doc.rel_path, title, body, headings, filename, " ".join(sorted(suffixes)), "\n".join(links)


def insert_fts(conn: sqlite3.Connection, doc: Document) -> None:
    conn.execute("INSERT INTO docs_fts VALUES (?, ?, ?, ?, ?, ?, ?)", _fields(doc))


def match_expression(query: str) -> str:
    """Quote user input, allowing particles like 절차를 while retaining AND semantics."""
    if _KOREAN.search(query):
        return " ".join(f'"{w}"*' if _KOREAN.fullmatch(w) else f'"{w}"' for w in _WORD.findall(query))
    return " ".join('"' + w.replace('"', '""') + '"' for w in query.split())


def _compact(text: str) -> str:
    return "".join(_WORD.findall(text.casefold()))


def _section_rank(query: str) -> Callable[..., int]:
    words = _WORD.findall(query.casefold())
    phrase = "".join(words)

    def strength(value: str) -> int:
        if not value or not phrase:
            return 0
        text = _compact(value)
        if text == phrase:
            return 5
        if phrase in text:
            return 4
        if all(w in text for w in words):
            return 3
        # A topic in the title plus a qualifying word in the prose, e.g.
        # "이미지 저장과 검증" with "절차를" in the instructions.
        if len(words) >= 3 and "".join(words[:-1]) in text:
            return 2
        return 0

    def rank(title: str, filename: str, headings: str) -> int:
        best = max((strength(h) for h in headings.splitlines()), default=0)
        name, stem = strength(title), strength(filename)
        return max(name * 10 + 3 if name else 0, stem * 10 + 2 if stem else 0, best * 10)

    return rank


def ranked_query(conn: sqlite3.Connection, where_sql: str, query: str) -> tuple[str, list[str]]:
    """Prefer complete matches outside links, then single-section coverage and BM25."""
    conn.create_function("doc_weight", 1, priority, deterministic=True)
    conn.create_function("section_rank", 3, _section_rank(query), deterministic=True)
    expr = match_expression(query)
    sql = (
        "SELECT m.*, snippet(docs_fts, 2, '[', ']', '...', 16) AS snippet, "
        "docs_fts.rowid IN (SELECT rowid FROM docs_fts WHERE docs_fts MATCH ?) AS direct, "
        "section_rank(title, filename, headings) AS relevance, "
        "bm25(docs_fts, 5.0, 24.0, 1.0, 8.0, 16.0, 0.5, 0.02) * doc_weight(m.doc_type) AS lexical "
        "FROM docs_fts JOIN docs_meta m ON m.rel_path = docs_fts.rel_path "
        f"WHERE docs_fts MATCH ? AND {where_sql} "
        "ORDER BY direct DESC, relevance DESC, lexical, m.rel_path LIMIT ?"
    )
    return sql, [f"-links : ({expr})", expr]

def _weights():
    values = json.loads(os.environ.get("DOCS_HUB_SEARCH_WEIGHTS") or "{}")
    if not isinstance(values, dict) or not all(
        type(n) in (int, float) and math.isfinite(n) and 0 < n <= 10 for n in values.values()
    ):
        raise ValueError("Search weights must be an object of positive numbers up to 10")
    return values


_WEIGHTS = _weights()


def priority(kind):
    return _WEIGHTS.get(kind, 1.0)
