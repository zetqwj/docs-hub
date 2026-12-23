"""SQLite FTS5 full-text + YAML metadata + [[wiki://...]] backlink indexer."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from docs_gateway.adapters.fts import ensure_fts, insert_fts, ranked_query, refresh_fts
from docs_gateway.adapters.semantic_chunker import is_never_ai_metadata
from docs_gateway.adapters.system_map import (
    NullVectorIndexAdapter, VectorIndexAdapter, build_filtered_graph_payload, write_system_map,
)
from docs_gateway.core.date_filter import extract_doc_date_ymd
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.core.storage import Document, StorageCore

__all__ = ["SQLiteIndexer", "VectorIndexAdapter", "NullVectorIndexAdapter"]

_WIKI_LINK_RE = re.compile(r"\[\[wiki://([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_PLAIN_WIKI_RE = re.compile(r"wiki://([A-Za-z0-9_./-]+)")


def _extract_links(body: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for pattern in (_WIKI_LINK_RE, _PLAIN_WIKI_RE):
        for match in pattern.finditer(body):
            raw = match.group(1).strip().rstrip(").,;:]\"'").split("#", 1)[0]
            if raw and raw not in seen:
                seen.add(raw)
                found.append(raw)
    return found


def _as_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


class SQLiteIndexer:
    """Maintains SQLite FTS5, YAML metadata, and [[wiki://...]] backlinks."""

    def __init__(
        self, db_path: str | Path, storage: StorageCore, registry: ProjectRegistry,
        *, vector_adapter: VectorIndexAdapter | None = None, rebuild: bool = False,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.storage = storage
        self.registry = registry
        self.vector = vector_adapter or NullVectorIndexAdapter()
        if self._init_schema() or rebuild:
            self.rebuild_index()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> bool:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS docs_meta ("
                "rel_path TEXT PRIMARY KEY, area TEXT NOT NULL, project TEXT NOT NULL,"
                "owner_scope TEXT NOT NULL, tier TEXT NOT NULL, doc_type TEXT NOT NULL,"
                "lifecycle TEXT NOT NULL, visibility TEXT NOT NULL, ai_policy TEXT NOT NULL,"
                "is_legacy INTEGER NOT NULL, is_archive INTEGER NOT NULL,"
                "depends_on_json TEXT NOT NULL, pattern_tags_json TEXT NOT NULL,"
                "meta_json TEXT NOT NULL, sha256 TEXT NOT NULL, updated_date TEXT NOT NULL DEFAULT '');"
                "CREATE TABLE IF NOT EXISTS docs_links ("
                "source_path TEXT NOT NULL, target_ref TEXT NOT NULL, target_path TEXT NOT NULL,"
                "PRIMARY KEY (source_path, target_ref));"
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(docs_meta)").fetchall()}
            if "updated_date" not in cols:
                conn.execute("ALTER TABLE docs_meta ADD COLUMN updated_date TEXT NOT NULL DEFAULT ''")
            return ensure_fts(conn)

    def index_document(self, rel_path: str) -> None:
        if not self.storage.exists(rel_path):
            self.remove_document(rel_path)
            return
        self._upsert_doc(self.storage.read_document(rel_path))

    def _delete_doc_in_conn(self, conn: sqlite3.Connection, rel_path: str) -> None:
        conn.execute("DELETE FROM docs_meta WHERE rel_path = ?", (rel_path,))
        conn.execute("DELETE FROM docs_fts WHERE rel_path = ?", (rel_path,))
        conn.execute("DELETE FROM docs_links WHERE source_path = ?", (rel_path,))

    def _upsert_doc_in_conn(
        self, conn: sqlite3.Connection, doc: Document, *, skip_delete: bool = False
    ) -> bool:
        meta = doc.meta
        if is_never_ai_metadata(meta) or doc.rel_path.startswith("_shared/_vault/"):
            if not skip_delete:
                self._delete_doc_in_conn(conn, doc.rel_path)
            return False
        rec, area = self.registry.resolve_project_for_path(doc.rel_path), self.registry.resolve_area(doc.rel_path)
        lifecycle = str(meta.get("lifecycle") or (rec.lifecycle if rec else "active"))
        is_legacy = int(lifecycle == "legacy" or "/legacy/" in doc.rel_path)
        is_archive = int(lifecycle == "retired" or area == "_archive")
        depends_on = _as_list(meta.get("depends_on")) or (rec.depends_on if rec else [])
        pattern_tags = _as_list(meta.get("pattern_tags"))
        try:
            _, full_path = self.storage.resolve_safe_path(doc.rel_path)
        except Exception:
            full_path = None
        updated_date = extract_doc_date_ymd(meta, file_path=full_path, rel_path=doc.rel_path)
        row_values = (
            doc.rel_path, area, str(meta.get("project") or (rec.project if rec else "")),
            str(meta.get("owner_scope") or (rec.owner_scope if rec else "")),
            str(meta.get("tier") or (rec.tier if rec else "")), str(meta.get("doc_type") or ""),
            lifecycle, str(meta.get("visibility") or (rec.visibility if rec else "shared")),
            str(meta.get("ai_policy") or ""), is_legacy, is_archive,
            json.dumps(depends_on, ensure_ascii=False), json.dumps(pattern_tags, ensure_ascii=False),
            json.dumps(meta, ensure_ascii=False), doc.sha256, updated_date,
        )
        conn.execute("INSERT OR REPLACE INTO docs_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row_values)
        if not skip_delete:
            conn.execute("DELETE FROM docs_fts WHERE rel_path = ?", (doc.rel_path,))
            conn.execute("DELETE FROM docs_links WHERE source_path = ?", (doc.rel_path,))
            insert_fts(conn, doc)
        for ref in _extract_links(doc.body):
            target_path = ref if ref.endswith(".md") else f"{ref}.md"
            conn.execute("INSERT OR IGNORE INTO docs_links VALUES (?, ?, ?)", (doc.rel_path, f"wiki://{ref}", target_path))
        return True

    def _upsert_doc(self, doc: Document) -> None:
        with self._connect() as conn:
            kept = self._upsert_doc_in_conn(conn, doc)
        (self.vector.upsert(doc.rel_path, doc.body, doc.meta) if kept else self.vector.delete(doc.rel_path))

    def remove_document(self, rel_path: str) -> None:
        with self._connect() as conn:
            self._delete_doc_in_conn(conn, rel_path)
        self.vector.delete(rel_path)

    def rebuild_index(self) -> int:
        docs = [self.storage.read_document(rel) for rel in self.storage.list_files(suffix=".md")]
        kept_docs: list[Document] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM docs_meta")
            conn.execute("DELETE FROM docs_links")
            for doc in docs:
                if self._upsert_doc_in_conn(conn, doc, skip_delete=True):
                    kept_docs.append(doc)
            refresh_fts(conn, kept_docs)
        for doc in kept_docs:
            self.vector.upsert(doc.rel_path, doc.body, doc.meta)
        return len(docs)

    def _build_where(
        self, *, scope: str | None, owner_scope: str | None,
        lifecycle: str | None, doc_type: str | None,
        include_archive: bool, include_legacy: bool,
        from_date: str | None = None, to_date: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses = ["LOWER(m.ai_policy) != 'never-ai'"]
        params: list[Any] = []
        if not include_legacy and lifecycle != "legacy":
            clauses.append("m.is_legacy = 0")
        if not include_archive and lifecycle != "retired":
            clauses.append("m.is_archive = 0")
        if scope:
            rec = self.registry.get(scope)
            prefix = rec.normalized_root() if rec else scope.strip("/")
            clauses.append("(m.rel_path = ? OR substr(m.rel_path,1,length(?)) = ?)")
            params.extend([prefix, prefix+"/", prefix+"/"])
        for col, val in (("owner_scope", owner_scope), ("lifecycle", lifecycle), ("doc_type", doc_type)):
            if val:
                clauses.append(f"m.{col} = ?")
                params.append(val)
        if from_date:
            clauses.append("m.updated_date != '' AND m.updated_date >= ?")
            params.append(from_date)
        if to_date:
            clauses.append("m.updated_date != '' AND m.updated_date <= ?")
            params.append(to_date)
        return " AND ".join(clauses), params

    def search(
        self, query: str = "", *, scope: str | None = None, owner_scope: str | None = None,
        depends_on: list[str] | str | None = None, lifecycle: str | None = None,
        doc_type: str | None = None, pattern_tags: list[str] | str | None = None,
        include_archive: bool = False, include_legacy: bool = False,
        from_date: str | None = None, to_date: str | None = None,
        visibility_filter: Callable[[str, dict[str, Any]], bool] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._build_where(
            scope=scope, owner_scope=owner_scope, lifecycle=lifecycle, doc_type=doc_type,
            include_archive=include_archive, include_legacy=include_legacy,
            from_date=from_date, to_date=to_date,
        )
        with self._connect() as conn:
            if query.strip():
                sql, expressions = ranked_query(conn, where_sql, query)
                exec_params = [*expressions, *params, limit * 3]
            else:
                sql = f"SELECT m.*, '' AS snippet FROM docs_meta m WHERE {where_sql} ORDER BY m.rel_path ASC LIMIT ?"
                exec_params = [*params, limit * 3]
            rows = conn.execute(sql, exec_params).fetchall()

        want_deps, want_tags = set(_as_list(depends_on)), set(_as_list(pattern_tags))
        results: list[dict[str, Any]] = []
        for row in rows:
            meta = json.loads(row["meta_json"])
            if want_deps and not want_deps.issubset(set(json.loads(row["depends_on_json"]))):
                continue
            if want_tags and not want_tags.issubset(set(json.loads(row["pattern_tags_json"]))):
                continue
            if visibility_filter and not visibility_filter(row["rel_path"], meta):
                continue
            results.append({
                "rel_path": row["rel_path"], "project": row["project"],
                "owner_scope": row["owner_scope"], "doc_type": row["doc_type"],
                "lifecycle": row["lifecycle"], "updated_date": row["updated_date"],
                "snippet": row["snippet"], "meta": meta,
            })
            if len(results) >= limit:
                break
        return results

    def graph(
        self, *, filter_project: str | None = None, filter_owner_scope: str | None = None,
        visibility_filter: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        all_recs = self.registry.all_projects()
        readable, visible = set(), []
        for rec in all_recs:
            if visibility_filter and not visibility_filter(rec.normalized_root(), rec.to_dict()):
                continue
            readable.add(rec.project)
            if (not filter_project or rec.project == filter_project) and (not filter_owner_scope or rec.owner_scope == filter_owner_scope):
                visible.append(rec)
        projects, parent_edges, depends_edges = build_filtered_graph_payload(
            all_recs, visible, readable, filter_project=filter_project
        )
        backlinks = self._query_visible_backlinks(filter_project, filter_owner_scope, visibility_filter)
        return {"projects": projects, "parent_edges": parent_edges, "depends_edges": depends_edges, "backlinks": backlinks}

    def _query_visible_backlinks(
        self, filter_project: str | None, filter_owner_scope: str | None,
        visibility_filter: Callable[[str, dict[str, Any]], bool] | None,
    ) -> list[dict[str, str]]:
        sql = (
            "SELECT l.source_path, l.target_ref, l.target_path, ms.meta_json AS src_meta, "
            "mt.meta_json AS tgt_meta, ms.owner_scope AS src_scope FROM docs_links l "
            "LEFT JOIN docs_meta ms ON ms.rel_path = l.source_path LEFT JOIN docs_meta mt ON mt.rel_path = l.target_path"
        )
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        rec = self.registry.get(filter_project) if filter_project else None
        root_filter = (rec.normalized_root() if rec else filter_project) if filter_project else None
        backlinks: list[dict[str, str]] = []
        for row in rows:
            src_meta = json.loads(row["src_meta"]) if row["src_meta"] else {}
            if row["tgt_meta"]:
                tgt_meta = json.loads(row["tgt_meta"])
            elif self.storage.exists(row["target_path"]):
                tgt_meta = self.storage.read_document(row["target_path"]).meta
            else:
                tgt_meta = {}
            if str(src_meta.get("ai_policy", "")).strip().lower() == "never-ai" or str(tgt_meta.get("ai_policy", "")).strip().lower() == "never-ai":
                continue
            if visibility_filter and (not visibility_filter(row["source_path"], src_meta) or not visibility_filter(row["target_path"], tgt_meta)):
                continue
            if filter_owner_scope and row["src_scope"] != filter_owner_scope:
                continue
            if root_filter and not (row["source_path"].startswith(root_filter) or row["target_path"].startswith(root_filter)):
                continue
            backlinks.append({"source": row["source_path"], "target_ref": row["target_ref"], "target_path": row["target_path"]})
        return backlinks

    def generate_system_map(self) -> Document:
        doc = write_system_map(self.storage, self.registry)
        self._upsert_doc(doc)
        return doc
