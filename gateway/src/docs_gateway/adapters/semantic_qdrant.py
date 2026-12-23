"""Pure-stdlib HTTP client for Qdrant + TEI bge-m3 embedder + TEI bge-reranker-v2-m3."""

from __future__ import annotations

import json
import logging
import math
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from docs_gateway.adapters.semantic_budget import (
    EmbeddingBudget,
    RerankBudget,
    TransientEmbedError,
)
from docs_gateway.adapters.semantic_chunker import chunk_document, is_full_isolated
from docs_gateway.adapters.semantic_config import (
    DEFAULT_COLLECTION,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_VECTOR_SIZE,
    SemanticConfig,
    SemanticUnavailableError,
    endpoint_url,
    finalize_search_hits,
)
from docs_gateway.adapters.semantic_config import add_date_filter
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.core.storage import Document

__all__ = [
    "DEFAULT_COLLECTION", "DEFAULT_TIMEOUT_SECONDS", "DEFAULT_VECTOR_SIZE", "SemanticConfig",
    "SemanticQdrantClient", "SemanticUnavailableError", "build_semantic_client_from_env",
]

LOGGER = logging.getLogger(__name__)

_EMBED_BATCH_SIZE = 8
_RERANK_BATCH_SIZE = 16

_PAYLOAD_INDEX_SCHEMAS: tuple[tuple[str, str], ...] = (
    ("project", "keyword"), ("visibility", "keyword"), ("lifecycle", "keyword"),
    ("doc_type", "keyword"), ("rel_path", "keyword"), ("never_ai", "bool"),
    ("date_ymd", "keyword"), ("date_int", "integer"),
)


def build_semantic_client_from_env(env: Mapping[str, str] | None = None) -> SemanticQdrantClient | None:
    """Return a SemanticQdrantClient when fully enabled via env, else None."""
    cfg = SemanticConfig.from_env(env)
    return SemanticQdrantClient(cfg) if cfg.enabled else None


class SemanticQdrantClient:
    """Pure-stdlib Qdrant + TEI embedder + optional TEI reranker client."""

    def __init__(self, config: SemanticConfig) -> None:
        self.config = config
        self._budget = RerankBudget(config.rerank_timeout_seconds)
        self._embeddings = EmbeddingBudget()
        self._collection_ready = False
        self._collection_lock = threading.Lock()

    @property
    def collection(self) -> str:
        return self.config.collection

    def _http_json(
        self,
        method: str, url: str, payload: dict[str, Any] | None = None,
        *, allow_404: bool = False, timeout: float | None = None,
    ) -> tuple[int, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json", "User-Agent": "docs-hub-gateway/v0.2"}
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url=url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.config.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                err_body = ""
            finally:
                exc.close()
            if url.endswith("/rerank") and exc.code in (408, 429, 503, 504):
                raise TimeoutError("Reranker busy") from None
            if allow_404 and exc.code == 404:
                return 404, {}
            raise SemanticUnavailableError(f"HTTP {exc.code} from {url}: {err_body[:200]}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            cause = getattr(exc, "reason", exc)
            if url.endswith("/embed") and isinstance(cause, (TimeoutError, ConnectionResetError)):
                raise TransientEmbedError(f"Embed transport failure: {type(cause).__name__}") from exc
            if url.endswith("/rerank") and isinstance(cause, TimeoutError):
                raise TimeoutError("Reranker timed out") from None
            raise SemanticUnavailableError(f"Backend unreachable ({url}): {exc}") from None
        except json.JSONDecodeError as exc:
            raise SemanticUnavailableError(f"Invalid JSON from {url}: {exc}") from None

    def ensure_collection(self) -> bool:
        """Idempotently verify/create Qdrant collection and mandatory payload indexes."""
        if self._collection_ready:
            return True
        with self._collection_lock:
            if self._collection_ready:
                return True
            col = urllib.parse.quote(self.config.collection, safe="")
            base = f"{self.config.qdrant_url}/collections/{col}"
            status, _ = self._http_json("GET", base, allow_404=True)
            if status == 404:
                self._http_json(
                    "PUT",
                    base,
                    {"vectors": {"size": self.config.vector_size, "distance": "Cosine"}},
                )
            for field_name, field_schema in _PAYLOAD_INDEX_SCHEMAS:
                self._http_json(
                    "PUT",
                    f"{base}/index?wait=true",
                    {"field_name": field_name, "field_schema": field_schema},
                )
            self._collection_ready = True
            return True

    def embed_texts(self, texts: list[str], *, timeout: float | None = None) -> list[list[float]]:
        """Embed one or more texts via HuggingFace TEI /embed endpoint in safe batches."""
        if not texts:
            return []
        url = endpoint_url(self.config.embed_url, "/embed")
        vectors: list[list[float]] = []
        for start in range(0, len(texts), _EMBED_BATCH_SIZE):
            batch = texts[start : start + _EMBED_BATCH_SIZE]
            _, data = self._http_json("POST", url, {"inputs": batch}, timeout=timeout)
            if isinstance(data, list) and data and isinstance(data[0], (int, float)) and len(batch) == 1:
                data = [data]
            if not isinstance(data, list) or len(data) != len(batch):
                raise SemanticUnavailableError("Embedder returned unexpected vector count")
            for vec in data:
                if not isinstance(vec, list) or len(vec) != self.config.vector_size:
                    raise SemanticUnavailableError(
                        f"Embedder returned invalid vector dimension (expected {self.config.vector_size})"
                    )
                try:
                    floats = [float(v) for v in vec]
                except (TypeError, ValueError) as exc:
                    raise SemanticUnavailableError("Embedder returned non-numeric vector value") from exc
                if not all(math.isfinite(val) for val in floats):
                    raise SemanticUnavailableError("Embedder returned non-finite vector value")
                vectors.append(floats)
        return vectors

    def rerank_texts(self, query: str, texts: list[str]) -> list[tuple[int, float]] | None:
        """Rerank candidates via optional TEI /rerank endpoint in safe batches; return None on fallback."""
        if not self.config.rerank_url or not texts:
            return None
        url = endpoint_url(self.config.rerank_url, "/rerank")
        parsed: list[tuple[int, float]] = []
        for start in range(0, len(texts), _RERANK_BATCH_SIZE):
            batch = texts[start : start + _RERANK_BATCH_SIZE]
            try:
                _, data = self._http_json("POST", url, {"query": query, "texts": batch}, timeout=self._budget.seconds)
            except SemanticUnavailableError as exc:
                LOGGER.warning("Semantic reranker unavailable, falling back to cosine scores: %s", exc)
                return None
            if not isinstance(data, list):
                LOGGER.warning("Semantic reranker returned non-list payload, falling back to cosine scores")
                return None
            try:
                for item in data:
                    if not isinstance(item, dict) or "index" not in item or "score" not in item:
                        raise ValueError("Missing index or score in rerank item")
                    idx = int(item["index"])
                    score = float(item["score"])
                    if not math.isfinite(score):
                        raise ValueError("Non-finite rerank score")
                    if 0 <= idx < len(batch):
                        parsed.append((start + idx, score))
            except (TypeError, ValueError) as exc:
                LOGGER.warning("Semantic reranker returned malformed payload, falling back to cosine scores: %s", exc)
                return None
        return parsed if parsed else None

    def delete_document(self, rel_path: str) -> None:
        """Delete all Qdrant points matching `rel_path`."""
        self.ensure_collection()
        norm = rel_path.strip().lstrip("/")
        if not norm:
            return
        col = urllib.parse.quote(self.config.collection, safe="")
        url = f"{self.config.qdrant_url}/collections/{col}/points/delete?wait=true"
        self._http_json("POST", url, {"filter": {"must": [{"key": "rel_path", "match": {"value": norm}}]}})

    def upsert_document(
        self, doc: Document, project_record: ProjectRecord | None = None, *, file_path: Path | None = None
    ) -> int:
        """Replace all Qdrant chunks for `doc`; embed first so transient TEI outages preserve old vectors."""
        if is_full_isolated(doc.meta, project_record):
            return 0
        self.ensure_collection()
        chunks = chunk_document(
            rel_path=doc.rel_path, meta=doc.meta, body=doc.body, content_sha256=doc.sha256,
            project_record=project_record,
            file_path=file_path,
        )
        if not chunks:
            self.delete_document(doc.rel_path)
            return 0
        vectors = []
        for chunk in chunks:
            self._embeddings.wait_for_queries()
            vectors.extend(self.embed_texts([chunk.text]))
        points = [
            {"id": chunk.point_id, "vector": vec, "payload": chunk.payload}
            for chunk, vec in zip(chunks, vectors)
        ]
        self.delete_document(doc.rel_path)
        col = urllib.parse.quote(self.config.collection, safe="")
        self._http_json("PUT", f"{self.config.qdrant_url}/collections/{col}/points?wait=true", {"points": points})
        return len(points)

    def list_indexed_hashes(self) -> dict[str, str]:
        """Scroll existing Qdrant payloads to map `rel_path -> content_sha256`."""
        col = urllib.parse.quote(self.config.collection, safe="")
        url = f"{self.config.qdrant_url}/collections/{col}/points/scroll"
        hashes: dict[str, str] = {}
        offset: Any = None
        for _ in range(500):
            body: dict[str, Any] = {"limit": 256, "with_payload": ["rel_path", "content_sha256"], "with_vector": False}
            if offset is not None:
                body["offset"] = offset
            status, data = self._http_json("POST", url, body, allow_404=True)
            if status == 404 or not isinstance(data, dict):
                break
            result = data.get("result") or {}
            for pt in result.get("points") or []:
                pl = pt.get("payload") or {}
                rp, sha = str(pl.get("rel_path") or ""), str(pl.get("content_sha256") or "")
                if rp and sha:
                    hashes[rp] = sha
            offset = result.get("next_page_offset")
            if offset is None:
                break
        return hashes

    def search(
        self, query: str, allowed_projects: Collection[str],
        *, doc_type: str | None = None, include_legacy: bool = False,
        include_archive: bool = False, from_date: str | None = None,
        to_date: str | None = None, top_k: int = 8, rerank: bool = True,
        fuse: Callable[[list[dict]], list[dict]] | None = None,
    ) -> dict[str, Any]:
        """Run RBAC-filtered vector search with optional reranking and per-doc deduplication."""
        clean_allowed = sorted({p.strip() for p in allowed_projects if p and p.strip()})
        clean_query = query.strip()
        if not clean_allowed or not clean_query:
            return {"results": [], "reranked": False, "candidate_count": 0}

        query_vec = self._embeddings.query(self.embed_texts, clean_query)
        allowed_lifecycles = ["active"]
        if include_legacy:
            allowed_lifecycles.append("legacy")
        if include_archive:
            allowed_lifecycles.append("retired")
        must: list[dict[str, Any]] = [
            {"key": "project", "match": {"any": clean_allowed}},
            {"key": "never_ai", "match": {"value": False}},
            {"key": "lifecycle", "match": {"any": allowed_lifecycles}},
        ]
        if doc_type and doc_type.strip():
            must.append({"key": "doc_type", "match": {"value": doc_type.strip().lower()}})
        add_date_filter(must, from_date, to_date)
        candidate_limit = min(max(top_k * 5, 32), 75)
        denied = [{"key": "visibility", "match": {"value": "full_isolated"}}]
        col = urllib.parse.quote(self.config.collection, safe="")
        _, raw_resp = self._http_json(
            "POST",
            f"{self.config.qdrant_url}/collections/{col}/points/search",
            {"vector": query_vec, "filter": {"must": must, "must_not": denied}, "limit": candidate_limit, "with_payload": True}, timeout=8.0,
        )
        raw_hits = list((raw_resp or {}).get("result") or []) if isinstance(raw_resp, dict) else []

        def limited_rerank(q: str, texts: list[str]) -> list[tuple[int, float]] | None:
            return self._budget.run(self.rerank_texts, q, texts)

        return finalize_search_hits(
            query=clean_query, raw_hits=fuse(raw_hits) if fuse else raw_hits, allowed_set=set(clean_allowed), top_k=top_k,
            rerank_fn=limited_rerank if rerank and self.config.rerank_url else None,
        )
