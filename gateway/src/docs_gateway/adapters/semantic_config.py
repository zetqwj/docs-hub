"""Env configuration and result post-processing for Qdrant/TEI semantic search."""

from __future__ import annotations

import logging
import os
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from docs_gateway.adapters.semantic_chunker import is_full_isolated

LOGGER = logging.getLogger(__name__)

DEFAULT_COLLECTION = "docs_hub_wiki_v1"
DEFAULT_VECTOR_SIZE = 1024
DEFAULT_TIMEOUT_SECONDS = 10.0


class SemanticUnavailableError(RuntimeError):
    """Raised when Qdrant or embedding backend is disabled or unreachable."""


def clean_http_url(raw: str) -> str:
    """Validate and normalize an http(s) URL, returning empty string when invalid."""
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        LOGGER.warning("Ignoring invalid semantic backend URL: %r", raw)
        return ""
    return cleaned


def endpoint_url(base_url: str, suffix: str) -> str:
    """Append `suffix` unless `base_url` already ends with it."""
    base = base_url.rstrip("/")
    return base if base.endswith(suffix) else f"{base}{suffix}"


@dataclass(frozen=True)
class SemanticConfig:
    """Optional env-driven configuration for semantic search adapters."""

    enabled: bool = False
    qdrant_url: str = ""
    collection: str = DEFAULT_COLLECTION
    embed_url: str = ""
    rerank_url: str = ""
    vector_size: int = DEFAULT_VECTOR_SIZE
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    rerank_timeout_seconds: float = 4.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SemanticConfig:
        source = os.environ if env is None else env
        flag = str(source.get("SEMANTIC_ENABLED", "false")).strip().lower() == "true"
        qdrant_url = clean_http_url(str(source.get("QDRANT_URL", "")))
        embed_url = clean_http_url(str(source.get("EMBED_URL", "")))
        rerank_url = clean_http_url(str(source.get("RERANK_URL", "")))
        collection = str(source.get("QDRANT_COLLECTION", DEFAULT_COLLECTION)).strip() or DEFAULT_COLLECTION
        try:
            vector_size = max(1, int(str(source.get("SEMANTIC_VECTOR_SIZE", DEFAULT_VECTOR_SIZE)).strip()))
        except ValueError:
            vector_size = DEFAULT_VECTOR_SIZE
        try:
            timeout_sec = max(0.5, float(str(source.get("SEMANTIC_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)).strip()))
        except ValueError:
            timeout_sec = DEFAULT_TIMEOUT_SECONDS
        try:
            rerank_sec = float(source.get("RERANK_TIMEOUT_SECONDS", "4.0"))
            if not 0 < rerank_sec <= 4:
                rerank_sec = 4.0
        except (ValueError, TypeError):
            rerank_sec = 4.0
        active = bool(flag and qdrant_url and embed_url)
        return cls(
            enabled=active,
            qdrant_url=qdrant_url,
            collection=collection,
            embed_url=embed_url,
            rerank_url=rerank_url,
            vector_size=vector_size,
            timeout_seconds=timeout_sec, rerank_timeout_seconds=rerank_sec,
        )


def finalize_search_hits(
    *,
    query: str,
    raw_hits: list[dict[str, Any]],
    allowed_set: set[str],
    top_k: int,
    rerank_fn: Callable[[str, list[str]], list[tuple[int, float]] | None] | None = None,
) -> dict[str, Any]:
    """Filter, optionally rerank, and deduplicate Qdrant hits by rel_path."""
    candidates: list[dict[str, Any]] = []
    for hit in raw_hits:
        payload = hit.get("payload") or {}
        if is_full_isolated(payload) or payload.get("never_ai") is True or str(payload.get("project") or "") not in allowed_set:
            continue
        candidates.append({"score": float(hit.get("score") or 0.0), "payload": payload})

    candidates.sort(key=lambda item: item["score"], reverse=True)
    reranked = False
    fallback = None
    if candidates and rerank_fn is not None:
        # Bound cross-encoder cost independently of the dense retrieval / deduplication pool.
        batch = candidates[:min(max(top_k + 1, 6), 8)]
        texts = [
            c["payload"].get("passage") or f"{str(c['payload'].get('heading') or '')[-56:]}\n{c['payload'].get('snippet', '')}".strip()[:112]
            for c in batch
        ]
        try:
            scores = dict(rerank_fn(query, texts) or [])
        except TimeoutError:
            fallback = "rerank_timeout"
            scores = {}
        if scores.keys() == set(range(len(batch))):
            reranked = True
            # A short, sometimes truncated passage is one more vote, not a replacement
            # for document-level agreement. Only compare ranks across model scales.
            order = sorted(scores, key=scores.get, reverse=True)
            for idx, cand in enumerate(batch):
                score = scores[idx]
                if cand["payload"].get("rrf"):
                    score = cand["score"] + 1.0 / (4 + order.index(idx) + 1)
                cand.update(score=score, reranked=True)
            # Overflow retains its retrieval order.
            candidates[:len(batch)] = sorted(batch, key=lambda item: item["score"], reverse=True)
        elif not fallback:
            fallback = "rerank_unavailable"

    deduped: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for cand in candidates:
        pl = cand["payload"]
        rel_path = str(pl.get("rel_path") or "")
        if not rel_path or rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)
        deduped.append({
            "score": round(float(cand["score"]), 6),
            "reranked": cand.get("reranked", False),
            "project": str(pl.get("project") or ""),
            "rel_path": rel_path,
            "canonical_ref": str(pl.get("canonical_ref") or ""),
            "doc_type": str(pl.get("doc_type") or ""),
            "heading": str(pl.get("heading") or ""),
            "snippet": str(pl.get("snippet") or ""),
            "lifecycle": str(pl.get("lifecycle") or "active"),
            "updated": str(pl.get("updated") or ""),
            "date_ymd": str(pl.get("date_ymd") or ""),
        })
        if len(deduped) >= top_k:
            break
    result = {"results": deduped, "reranked": reranked, "candidate_count": len(candidates)}
    if fallback:
        result["fallback_reason"] = fallback
    return result


def add_date_filter(must, from_date, to_date):
    from docs_gateway.core.date_filter import date_ymd_to_int

    range_cond: dict[str, int] = {}
    if (f_int := date_ymd_to_int(from_date)) is not None:
        range_cond["gte"] = f_int
    if (t_int := date_ymd_to_int(to_date)) is not None:
        range_cond["lte"] = t_int
    if range_cond:
        must.append({
            "should": [
                {"key": "date_int", "range": range_cond},
                {"is_empty": {"key": "date_int"}},
            ]
        })
