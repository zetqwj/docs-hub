"""Idempotent Track A full or single-project Qdrant semantic backfill helper."""

from __future__ import annotations

import logging
from typing import Any

from docs_gateway.adapters.semantic_chunker import is_static_excluded_path, should_exclude_document
from docs_gateway.adapters.semantic_qdrant import SemanticQdrantClient
from docs_gateway.core.registry import ProjectRegistry
from docs_gateway.core.storage import StorageCore

LOGGER = logging.getLogger(__name__)


def _resolve_reindex_prefix(registry: ProjectRegistry, project: str | None) -> str:
    if not project or not project.strip():
        return ""
    cleaned = project.strip().strip("/")
    if cleaned == "_shared":
        return "_shared"
    rec = registry.get(cleaned)
    if rec is None:
        raise KeyError(f"Unknown project for semantic reindex: {project}")
    return rec.normalized_root()


def _load_scoped_hashes(client: SemanticQdrantClient, prefix: str) -> dict[str, str]:
    try:
        all_existing = client.list_indexed_hashes()
    except Exception as exc:
        LOGGER.warning("Could not scroll existing semantic hashes; doing full upsert: %s", exc)
        return {}
    if not prefix:
        return dict(all_existing)
    return {rp: sha for rp, sha in all_existing.items() if rp == prefix or rp.startswith(f"{prefix}/")}


def _purge_orphaned_paths(
    client: SemanticQdrantClient, stale_paths: list[str], failed_docs: list[dict[str, str]]
) -> int:
    deleted = 0
    for stale_path in stale_paths:
        try:
            client.delete_document(stale_path)
            deleted += 1
        except Exception as exc:
            failed_docs.append({"rel_path": stale_path, "error": str(exc)})
    return deleted


def reindex_track_a(
    storage: StorageCore,
    registry: ProjectRegistry,
    client: SemanticQdrantClient,
    *,
    project: str | None = None,
    skip_unchanged: bool = True,
) -> dict[str, Any]:
    """Walk Track A `.md` files and idempotently backfill Qdrant vectors.

    Skips `_private`, `_dispatch`, `never_ai`, and
    `KNOWLEDGE_MAP.md`. Purges newly excluded docs and orphaned Qdrant paths.
    """
    prefix = _resolve_reindex_prefix(registry, project)
    client.ensure_collection()
    existing_hashes = _load_scoped_hashes(client, prefix)

    indexed_docs = indexed_chunks = skipped_docs = unchanged_docs = 0
    failed_docs: list[dict[str, str]] = []
    seen_on_disk: set[str] = set()

    for rel_path in storage.list_files(prefix, suffix=".md"):
        seen_on_disk.add(rel_path)
        if is_static_excluded_path(rel_path):
            if rel_path in existing_hashes:
                _purge_orphaned_paths(client, [rel_path], failed_docs)
            skipped_docs += 1
            continue
        try:
            doc = storage.read_document(rel_path)
        except Exception as exc:
            failed_docs.append({"rel_path": rel_path, "error": str(exc)})
            continue

        rec = registry.resolve_project_for_path(rel_path)
        excluded, reason = should_exclude_document(rel_path, doc.meta, rec)
        if excluded:
            # Never send a new isolated path to the backend, even on forced backfills.
            if rel_path in existing_hashes or (not skip_unchanged and reason != "full_isolated"):
                _purge_orphaned_paths(client, [rel_path], failed_docs)
            skipped_docs += 1
            continue
        if skip_unchanged and existing_hashes.get(rel_path) == doc.sha256:
            unchanged_docs += 1
            continue
        try:
            _, full_path = storage.resolve_safe_path(rel_path)
            chunk_count = client.upsert_document(doc, rec, file_path=full_path)
        except Exception as exc:
            failed_docs.append({"rel_path": rel_path, "error": str(exc)})
            continue
        if chunk_count > 0:
            indexed_docs += 1
            indexed_chunks += chunk_count
        else:
            skipped_docs += 1

    deleted_orphans = _purge_orphaned_paths(client, sorted(set(existing_hashes) - seen_on_disk), failed_docs)
    return {
        "project": project or "all",
        "collection": client.collection,
        "indexed_docs": indexed_docs,
        "indexed_chunks": indexed_chunks,
        "skipped_docs": skipped_docs,
        "unchanged_docs": unchanged_docs,
        "deleted_orphans": deleted_orphans,
        "failed_docs": failed_docs,
    }
