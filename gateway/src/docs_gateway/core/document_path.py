"""Resolve canonical wiki references before any document guard runs."""

from pathlib import PurePosixPath
from urllib.parse import unquote

from docs_gateway.core.registry import TOP_AREAS, ProjectRegistry
from docs_gateway.core.storage import PathContainmentError, StorageCore


class TargetConflictError(PermissionError):
    """An explicit target and a wiki reference point to different roots."""


def resolve_path(
    storage: StorageCore, registry: ProjectRegistry, target: str | None, path: str | None, *, prefix: bool = False,
) -> str:
    if not isinstance(path, str) or (not prefix and not path.strip()):
        raise PathContainmentError("A document path is required")
    raw = path.strip()
    wiki = raw.startswith("wiki://")
    if wiki:
        raw = unquote(raw.removeprefix("wiki://"))
        if "?" in raw or "#" in raw or "//" in raw:
            raise PathContainmentError("Expected a canonical wiki path")
    if raw:
        raw = storage.normalize_rel_path(raw)
    area = raw.partition("/")[0]
    if wiki:
        if area not in TOP_AREAS or "/" not in raw:
            raise PathContainmentError("Unknown wiki root")
        if area not in {"_shared", "_bots", "_private"}:
            project = registry.resolve_project_for_path(raw)
            if not project or (not prefix and raw == project.normalized_root()):
                raise PathContainmentError("Unknown wiki document root")
        if target:
            root = registry.resolve_target_root(target)
            if raw != root and not raw.startswith(root + "/"):
                raise TargetConflictError("Wiki path conflicts with target")
    elif target and area not in TOP_AREAS:
        root = registry.resolve_target_root(target)
        raw = f"{root}/{raw}" if raw else root
    if not prefix and not PurePosixPath(raw).suffix:
        raw += ".md"
    if not prefix and not raw.endswith(".md"):
        raise PathContainmentError("Expected a Markdown document")
    return storage.normalize_rel_path(raw)
