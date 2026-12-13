"""Direct owner project provisioning and retirement (_archive)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from docs_gateway.adapters.indexer import SQLiteIndexer
from docs_gateway.core.auth import Principal, TokenRegistry
from docs_gateway.core.frontmatter import serialize_frontmatter
from docs_gateway.core.registry import (
    OWNER_SCOPE_TO_PREFIX,
    ProjectRecord,
    ProjectRegistry,
)
from docs_gateway.core.storage import StorageCore

KST = ZoneInfo("Asia/Seoul")


def provision_project(
    *,
    storage: StorageCore,
    registry: ProjectRegistry,
    indexer: SQLiteIndexer,
    tokens: TokenRegistry,
    spec: dict[str, Any],
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Register an empty project and refresh the project directory."""
    slug = str(spec["project"]).strip()
    if not slug or "/" in slug:
        raise ValueError("Invalid project slug")
    if registry.get(slug) is not None:
        raise ValueError(f"Project already exists: {slug}")

    owner_scope = str(spec.get("owner_scope", "personal"))
    tier = str(spec.get("tier", "infra" if owner_scope == "system" else "project"))
    prefix = OWNER_SCOPE_TO_PREFIX.get(owner_scope, "projects")
    root_path = str(spec.get("root_path") or f"{prefix}/{slug}").strip("/")

    raw_allow = spec.get("allow_read_from")
    if raw_allow is None:
        allow_read_from: tuple[str, ...] = ()
    elif isinstance(raw_allow, (list, tuple)):
        allow_read_from = tuple(raw_allow)
    else:
        raise ValueError(f"Invalid allow_read_from for {slug}: must be a list or tuple of project slugs")

    record = ProjectRecord(
        project=slug,
        overview=spec.get("overview", "README.md"),
        root_path=root_path,
        owner_scope=owner_scope,
        tier=tier,
        project_group=spec.get("project_group") or slug,
        parent_project=spec.get("parent_project"),
        depends_on=list(spec.get("depends_on") or []),
        visibility=str(spec.get("visibility", "shared")),
        lifecycle="active",
        source_mode=str(spec.get("source_mode", "native")),
        schema_version="docs-hub.v1",
        inbox_nas_path=spec.get("inbox_nas_path") or f"nas-inbox://{slug}",
        corp=spec.get("corp"),
        lead_bot=spec.get("lead_bot"),
        allow_read_from=allow_read_from,
        host_id=spec.get("host_id"),
    )
    _, directory = storage.resolve_safe_path(root_path)
    registry.register(record)
    directory.mkdir(parents=True, exist_ok=True)

    indexer.generate_system_map()
    issued_token = tokens.issue_token(
        Principal(
            principal_id=f"project:{slug}",
            tier=tier,
            project=slug,
            project_group=record.project_group,
            token_role="agent",
        )
    )
    return {
        "project": record.to_dict(),
        "token": issued_token,
    }


def retire_project(
    *,
    storage: StorageCore,
    registry: ProjectRegistry,
    indexer: SQLiteIndexer,
    tokens: TokenRegistry,
    project: str,
    clock: Callable[[], datetime] | None = None,
    semantic_queue: Any = None,
    semantic_client: Any = None,
) -> dict[str, Any]:
    """Retire a project into _archive, mark metadata, and revoke its write tokens."""
    rec = registry.get(project)
    if rec is None:
        raise KeyError(f"Unknown project: {project}")
    now = (clock() if clock else datetime.now(KST)).astimezone(KST)
    today = now.strftime("%Y-%m-%d")
    old_root = rec.normalized_root()
    new_root = f"_archive/{rec.project}"

    old_files: list[str] = []
    moved_files: list[str] = []
    if old_root != new_root:
        for rel in storage.list_files(old_root):
            suffix_part = rel[len(old_root) :].lstrip("/")
            dest = f"{new_root}/{suffix_part}"
            if rel.endswith(".md"):
                doc = storage.read_document(rel)
                meta = dict(doc.meta)
                meta["lifecycle"] = "retired"
                meta["updated"] = today
                storage.write_text(
                    dest,
                    serialize_frontmatter(meta, doc.body),
                    commit_message=f"retire({project}): archive {dest}",
                )
            else:
                storage.write_text(
                    dest,
                    storage.read_text(rel),
                    commit_message=f"retire({project}): move {dest}",
                )
            storage.delete_file(rel, commit_message=f"retire({project}): remove old {rel}")
            indexer.remove_document(rel)
            if dest.endswith(".md"):
                indexer.index_document(dest)
            old_files.append(rel)
            moved_files.append(dest)

    retired_record = ProjectRecord(
        project=rec.project,
        root_path=new_root,
        owner_scope=rec.owner_scope,
        tier="archive",
        project_group=rec.project_group,
        parent_project=rec.parent_project,
        depends_on=list(rec.depends_on),
        visibility=rec.visibility,
        lifecycle="retired",
        source_mode=rec.source_mode,
        schema_version=rec.schema_version,
        inbox_nas_path=rec.inbox_nas_path,
        corp=rec.corp,
        host_id=rec.host_id,
        overview=rec.overview,
    )
    registry.register(retired_record)
    _sync_retired_semantic_vectors(storage, retired_record, old_files, moved_files, semantic_queue, semantic_client)
    revoked_tokens = tokens.revoke_project_tokens(project)
    indexer.generate_system_map()
    return {
        "project": retired_record.to_dict(),
        "moved_files": len(moved_files),
        "revoked_tokens": revoked_tokens,
    }


def _sync_retired_semantic_vectors(
    storage: StorageCore,
    retired_record: ProjectRecord,
    old_files: list[str],
    moved_files: list[str],
    semantic_queue: Any,
    semantic_client: Any,
) -> None:
    if semantic_queue is not None:
        for old_rel in old_files:
            semantic_queue.enqueue(old_rel)
        for new_rel in moved_files:
            if new_rel.endswith(".md"):
                semantic_queue.enqueue(new_rel)
        return
    if semantic_client is None:
        return
    for old_rel in old_files:
        if old_rel.endswith(".md"):
            try:
                semantic_client.delete_document(old_rel)
            except Exception:
                pass
    for new_rel in moved_files:
        if new_rel.endswith(".md"):
            try:
                semantic_client.upsert_document(storage.read_document(new_rel), retired_record)
            except Exception:
                pass
