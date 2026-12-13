"""Per-document write modes and reserved paths for generated content."""

from typing import Any

from docs_gateway.guards.base import GuardContext, GuardDecision, GuardRequest


class DocumentPolicyGuard:
    name = "guard_document_policy"

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options = options or {}

    def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
        if req.action not in {"docs_create", "docs_update", "docs_append", "mirror_push", "sync_readonly_push"}:
            return GuardDecision.ok()
        rel = req.rel_path.strip("/")
        if not rel.endswith(".md") or "_assets" in rel.split("/"):
            return GuardDecision.deny(400, "INVALID_DOCUMENT_PATH", "Choose a Markdown document outside _assets")
        rec = ctx.registry.resolve_project_for_path(rel)
        if rel in {"_shared/SYSTEM_MAP.md", "_shared/knowledge/KNOWLEDGE_MAP.md"} or (
            rec and rel == f"{rec.normalized_root()}/knowledge/KNOWLEDGE_MAP.md"
        ):
            return GuardDecision.deny(403, "GENERATED_DOC_READONLY", "Generated index is read-only")
        if req.incoming_meta.get("write_mode", "editable") not in ("editable", "read_only", "append_only"):
            return GuardDecision.deny(400, "INVALID_WRITE_MODE", "Use editable, read_only or append_only")
        mode = req.document_meta.get("write_mode", "editable")
        if mode == "read_only" or (mode == "append_only" and req.action != "docs_append"):
            return GuardDecision.deny(403, "DOCUMENT_PROTECTED", "Operation blocked by document write mode")
        if req.action not in ("mirror_push", "sync_readonly_push"):
            if req.document_meta.get("source_mode") in ("mirror_readonly", "sync_readonly"):
                return GuardDecision.deny(403, "READONLY_MIRROR_FORBIDDEN", "This document is mirrored")
        return GuardDecision.ok()
