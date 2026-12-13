"""Env configuration and result post-processing for Qdrant/TEI semantic search."""

from __future__ import annotations

import logging
import os
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Mapping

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

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "SemanticConfig":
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
        active = bool(flag and qdrant_url and embed_url)
        return cls(
            enabled=active,
            qdrant_url=qdrant_url,
            collection=collection,
            embed_url=embed_url,
            rerank_url=rerank_url,
            vector_size=vector_size,
            timeout_seconds=timeout_sec,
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
        if payload.get("never_ai") is True or str(payload.get("project") or "") not in allowed_set:
            continue
        candidates.append({"score": float(hit.get("score") or 0.0), "payload": payload})

    reranked = False
    if candidates and rerank_fn is not None:
        texts = [
            f"{c['payload'].get('heading', '')}\n{c['payload'].get('snippet', '')}".strip()
            for c in candidates
        ]
        rerank_scores = rerank_fn(query, texts)
        if rerank_scores is not None:
            score_map = dict(rerank_scores)
            if len(score_map) == len(candidates) and all(idx in score_map for idx in range(len(candidates))):
                reranked = True
                for idx, cand in enumerate(candidates):
                    cand["score"] = score_map[idx]
            else:
                LOGGER.warning(
                    "Semantic reranker returned partial scores (%d/%d), falling back to cosine scores",
                    len(score_map),
                    len(candidates),
                )

    candidates.sort(key=lambda item: item["score"], reverse=True)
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
            "reranked": reranked,
            "project": str(pl.get("project") or ""),
            "rel_path": rel_path,
            "canonical_ref": str(pl.get("canonical_ref") or ""),
            "doc_type": str(pl.get("doc_type") or ""),
            "heading": str(pl.get("heading") or ""),
            "snippet": str(pl.get("snippet") or ""),
            "lifecycle": str(pl.get("lifecycle") or "active"),
            "updated": str(pl.get("updated") or ""),
        })
        if len(deduped) >= top_k:
            break
    return {"results": deduped, "reranked": reranked, "candidate_count": len(candidates)}
