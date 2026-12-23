"""Live authorization and document-level rank fusion before cross-encoding."""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import PurePosixPath

from docs_gateway.adapters.semantic_chunker import (
    _resolve_lifecycle,
    is_full_isolated,
    is_static_excluded_path,
    should_exclude_document,
)
from docs_gateway.adapters.fts import priority
from docs_gateway.core.date_filter import date_in_range, extract_doc_date_ymd

_LOG = logging.getLogger(__name__)
_SUFFIX = re.compile(r"(?:으로부터|에서|으로|까지|에게|하려면|하면|하는|하고|할까|인가요|하나요|인가|나요|도록|을|를|은|는|이|가|와|과|의|에|로|도|만|씩)$")
_STOP = {"어떤", "어떻게", "어디", "어디서", "언제", "무엇", "왜", "어느", "누가", "누구", "얼마", "함께", "위해", "대한", "통해", "가장", "이번", "있나요", "있는", "해야", "하나요", "있나", "방법"}


def query_terms(query):
    terms = {}
    for word in re.findall(r"[^\W_]+", query[:1024].casefold()):
        if word in _STOP or len(word) > 64:
            continue
        stem = _SUFFIX.sub("", word)
        term = stem if len(stem) >= 2 else word
        if len(term) >= 2 and term not in _STOP:
            terms[term] = None
    return list(terms)[:16]


def _lexical(index, target, allowed, terms, filters, limit):
    if not terms or not allowed:
        return []
    where, params = index._build_where(scope=target, owner_scope=None, lifecycle=None, **filters)
    expr = "-links : (" + " OR ".join(f'"{word}"*' for word in terms) + ")"
    marks = ",".join("?" for _ in allowed)
    global_sql = " OR substr(m.rel_path,1,8)='_shared/'" if "_shared" in allowed else ""
    sql = (
        "SELECT m.rel_path, m.sha256, snippet(docs_fts, 2, '', '', '…', 34) AS excerpt "
        "FROM docs_fts JOIN docs_meta m ON m.rel_path=docs_fts.rel_path "
        f"WHERE docs_fts MATCH ? AND {where} AND m.visibility!='full_isolated' "
        f"AND (m.project IN ({marks}){global_sql}) "
        "ORDER BY bm25(docs_fts, 0, 8, 1, 3, 5, 0.5, 0), m.rel_path LIMIT ?"
    )
    try:
        with index._connect() as db:
            return db.execute(sql, [expr, *params, *allowed, limit]).fetchall()
    except sqlite3.Error:
        _LOG.warning("Lexical ranking unavailable, using authorized dense candidates")
        return []


def reciprocal_rank_fusion(dense, lexical):
    """Weighted RRF over short lists, with one vote per source and document."""
    if not lexical:
        return list(dense.values())
    scores = {}
    for ranking, weight in ((dense, 1.5), (lexical, 1.0)):
        for rank, path in enumerate(ranking, 1):
            scores[path] = scores.get(path, 0) + weight / (4 + rank)
    fused = []
    for path, score in scores.items():
        payload = (dense.get(path) or lexical[path])["payload"]
        fused.append({"score": score * priority(payload.get("doc_type")), "payload": {**payload, "rrf": True}})
    return sorted(fused, key=lambda row: row["score"], reverse=True)


def _passage(title, heading, snippet, terms):
    """Reserve space for title, local section and a focused passage."""
    section = heading.split(" > ")[-1]
    pieces = [title[:32]]
    if section and section != title:
        pieces.append(section[:25])
    prefix = " / ".join(pieces)
    prose = re.sub(r"[\s|\x60*#]+", " ", snippet).strip()
    room = max(28, 96 - len(prefix))
    if len(prose) > room:
        folded = prose.casefold()
        offsets = [max(0, folded.find(w) - 12) for w in terms if w in folded]
        start = max([0, *offsets], key=lambda i: sum(w in folded[i:i+room] for w in terms))
        start = min(len(prose) - room, start)
        prose = prose[start:start + room]
    return (prefix + "\n" + prose).strip()[:98]


class HybridSearch:
    def __init__(self, svc, principal, target, allowed, query, top_k, **filters):
        self.svc, self.target, self.allowed = svc, target, allowed
        self.vis = svc.visibility_filter(principal)
        self.filters, self.terms = filters, query_terms(query)
        self.limit = min(60, max(20, top_k * 2))
        self.docs = {}

    def _document(self, path):
        if not path or is_static_excluded_path(path):
            return None
        registry = self.svc.registry
        rec = registry.resolve_project_for_path(path)
        project = rec.project if rec else ("_shared" if path.startswith("_shared/") else None)
        if project not in self.allowed or is_full_isolated(None, rec):
            return None
        if self.target and "/" in self.target and not path.startswith(self.target + "/"):
            return None
        try:
            norm, fp = self.svc.storage.resolve_safe_path(path)
            if norm != path:
                return None
            doc = self.svc.storage.read_document(path)
        except (OSError, ValueError):
            return None
        meta, f = doc.meta, self.filters
        if should_exclude_document(path, meta, rec)[0] or not self.vis(path, meta):
            return None
        if str(meta.get("visibility") or "").strip().lower() == "isolated" and (not rec or rec.visibility != "isolated"):
            return None
        if rec and meta.get("project", project) != project:
            return None
        lifecycle = _resolve_lifecycle(path, meta, rec)
        if not f["include_legacy"] and (lifecycle == "legacy" or "/legacy/" in path):
            return None
        if not f["include_archive"] and lifecycle == "retired":
            return None
        day = extract_doc_date_ymd(meta, file_path=fp, rel_path=path)
        if not date_in_range(day, f["from_date"], f["to_date"]):
            return None
        kind = str(meta.get("doc_type") or "").lower()
        if f["doc_type"] and kind != f["doc_type"]:
            return None
        h1 = re.search(r"^#\s+(.+)$", doc.body, re.MULTILINE)
        title = h1[1].strip() if h1 else PurePosixPath(path).stem.replace("_", " ")
        return doc, {
            "project": project, "rel_path": path, "doc_type": kind, "lifecycle": lifecycle,
            "updated": str(meta.get("updated") or ""), "date_ymd": day, "title": title,
            "canonical_ref": str(meta.get("canonical_ref") or f"wiki://{path[:-3]}"),
        }

    def _live(self, path):
        if path not in self.docs:
            self.docs[path] = self._document(path)
        return self.docs[path]

    def still_visible(self, item):
        path = item.get("rel_path", "")
        if is_full_isolated(item) or item.get("never_ai"):
            return False
        current = self._document(path)
        if not current or item.get("project", current[1]["project"]) != current[1]["project"]:
            return False
        prior = self.docs.get(path)
        return prior is None or prior[0].sha256 == current[0].sha256

    def fuse(self, raw_hits):
        dense, lexical = {}, {}
        for hit in raw_hits:
            p = hit.get("payload") or {}
            path = p.get("rel_path", "")
            if path in dense or p.get("project") not in self.allowed or is_full_isolated(p) or p.get("never_ai"):
                continue
            live = self._live(path)
            if not live:
                continue
            doc, meta = live
            if p["project"] != meta["project"] or p.get("content_sha256", doc.sha256) != doc.sha256:
                continue
            if str(p.get("visibility", "")).lower() == "isolated" and not (
                (rec := self.svc.registry.get(p["project"])) and rec.visibility == "isolated"
            ):
                continue
            dense[path] = {"score": hit.get("score", 0), "payload": {**p, **meta, "rrf": False}}
        for row in _lexical(self.svc.indexer, self.target, self.allowed, self.terms, self.filters, self.limit):
            path = row["rel_path"]
            live = self._live(path)
            if not live or row["sha256"] != live[0].sha256:
                continue
            doc, meta = live
            excerpt = row["excerpt"].strip("… ")
            position = doc.body.find(excerpt[:36]) if excerpt else -1
            sections = re.findall(r"^#{2,4}\s+(.+)$", doc.body[:position], re.MULTILINE) if position > 0 else []
            heading = meta["title"] + (" > " + sections[-1] if sections else "")
            lexical[path] = {"payload": {**meta, "heading": heading, "snippet": excerpt[:400]}}
        fused = reciprocal_rank_fusion(dense, lexical)
        for hit in fused:
            p = hit["payload"]
            p["passage"] = _passage(p["title"], p.get("heading", ""), p.get("snippet", ""), self.terms)
        return fused
