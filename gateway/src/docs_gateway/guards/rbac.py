"""guard_rbac: unified single-law RBAC across bot -> infra -> multi-level project."""

from __future__ import annotations

from typing import Any

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.guards import spaces_vault as spaces
from docs_gateway.guards.base import GuardContext, GuardDecision, GuardRequest
from docs_gateway.guards.rbac_policy import (
    DEFAULT_CURATOR_BOT_PRINCIPALS,
    can_probe_dispatch_drawer,
    can_read_project,
    can_see_dispatch_participants,
    deny_bot_peer_write,
    deny_full_isolated,
    get_curator_bot_principals,
    is_allow_read_from_grant,
    is_dispatch_path,
    is_lead_bot,
    is_never_ai,
    is_own_project,
)

__all__ = ["RBACGuard", "can_read_project"]

READ_ACTIONS = frozenset({
    "docs_read", "docs_tree", "docs_search", "docs_graph", "project_summary",
    "doc_lint_run", "asset_list", "asset_download", "knowledge_map", "knowhow_search",
    "inbox_list", "inbox_download", "semantic_search",
})
CREATE_ACTIONS = frozenset({"docs_create", "asset_upload"})
MODIFY_ACTIONS = frozenset({"docs_update", "docs_delete", "docs_rename", "docs_append"})
MIRROR_ACTIONS = frozenset({"mirror_push", "sync_readonly_push"})
KNOWLEDGE_CURATOR_BOT_PRINCIPALS = DEFAULT_CURATOR_BOT_PRINCIPALS
_CURATOR_WRITE_ACTIONS = frozenset({"docs_create", "docs_update", "docs_append"})


class RBACGuard:
    """Enforces unified tier + multi-level parent_project + visibility + never-ai rules."""

    name = "guard_rbac"

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options = options or {}

    def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
        principal = req.principal
        if principal.tier == "owner":
            return GuardDecision.ok()

        if is_never_ai(req.document_meta) or is_never_ai(req.incoming_meta):
            return GuardDecision.deny(403, "NEVER_AI_FORBIDDEN", "Document marked ai_policy: never-ai is permanently blocked for all agents")

        path = req.rel_path or req.target
        if spaces.is_vault_path(path):
            return spaces.check_vault_access(req, ctx.registry, READ_ACTIONS)
        if spaces.is_bot_shared_path(path):
            return spaces.check_bot_shared_access(req)
        if spaces.is_global_shared_path(path):
            if principal.token_role in ("mirror", "sync"):
                return GuardDecision.deny(403, "MIRROR_TARGET_FORBIDDEN", "Shared space")
            return spaces.check_global_shared_access(req, ctx.registry, READ_ACTIONS)
        if principal.token_role in ("mirror", "sync"):
            return self._check_mirror_principal(req, ctx.registry)

        if req.action in MIRROR_ACTIONS:
            return GuardDecision.deny(403, "MIRROR_TOKEN_REQUIRED", "mirror_push requires a dedicated mirror/sync token")

        if req.action == "wiki_request_access":
            if principal.tier != "bot":
                return GuardDecision.deny(403, "PRIVATE_NOTES_FORBIDDEN", "Only bot tier may request _private access")
            return GuardDecision.ok()

        if req.action in ("docs_search", "docs_graph", "doc_lint_run", "knowhow_search", "semantic_search") and not req.rel_path:
            if req.target:
                return self._check_target_access(req, ctx.registry)
            return GuardDecision.ok()

        return self._check_target_access(req, ctx.registry)

    def _check_mirror_principal(self, req: GuardRequest, registry: ProjectRegistry) -> GuardDecision:
        if req.action not in (*MIRROR_ACTIONS, "docs_read"):
            return GuardDecision.deny(403, "MIRROR_TOKEN_SCOPE_FORBIDDEN", f"Mirror token cannot invoke {req.action}")
        area = self._resolve_area(req, registry)
        if area == "_private":
            return GuardDecision.deny(403, "PRIVATE_NOTES_FORBIDDEN", "Mirror token cannot access _private")
        rec = self._resolve_project(req, registry)
        if (full_iso := deny_full_isolated(req.principal, rec)) is not None:
            return full_iso
        if req.principal.allowed_targets:
            target_key = rec.project if rec else req.target
            if target_key not in req.principal.allowed_targets:
                return GuardDecision.deny(403, "MIRROR_TARGET_FORBIDDEN", f"Mirror token not permitted for target {target_key}")
        return GuardDecision.ok()

    def _check_target_access(self, req: GuardRequest, registry: ProjectRegistry) -> GuardDecision:
        area = self._resolve_area(req, registry)
        rec = self._resolve_project(req, registry)
        tier = req.principal.tier
        if (full_iso := deny_full_isolated(req.principal, rec)) is not None:
            return full_iso

        if rec and tier == "bot" and not can_read_project(req.principal, rec, registry):
            return GuardDecision.deny(403, "ISOLATED_PROJECT_FORBIDDEN", "No project grant")
        if (rec and tier == "bot" and (req.principal.project or req.principal.project_group)
                and rec.visibility == "isolated" and req.action not in READ_ACTIONS
                and not is_own_project(req.principal, rec) and not is_lead_bot(req.principal, rec)):
            return GuardDecision.deny(403, "PEER_WRITE_FORBIDDEN", "Read grant cannot authorize changes")
        if req.action == "docs_read" and is_dispatch_path(req.rel_path):
            if req.document_meta:
                sender_p = str(req.document_meta.get("sender_project") or req.document_meta.get("project") or "")
                target_p = str(req.document_meta.get("target_project") or "")
                if can_see_dispatch_participants(
                    req.principal, sender_p, target_p, registry,
                    curator_principals=get_curator_bot_principals(), rel_path=req.rel_path,
                ):
                    return GuardDecision.ok()
            elif can_probe_dispatch_drawer(
                req.principal, req.rel_path, registry, curator_principals=get_curator_bot_principals()
            ):
                return GuardDecision.ok()
            return GuardDecision.deny(
                403, "DISPATCH_ACCESS_FORBIDDEN", f"Not authorized to read dispatch document: {req.rel_path}"
            )

        if area == "_private":
            if tier != "bot":
                return GuardDecision.deny(403, "PRIVATE_NOTES_FORBIDDEN", "_private is blocked for non-bot tiers")
            if req.action not in READ_ACTIONS:
                return GuardDecision.deny(403, "PRIVATE_NOTES_READONLY", "Bot access to _private is strictly read-only")
            return GuardDecision.ok()

        if area == "_bots":
            if tier != "bot":
                return GuardDecision.deny(403, "SYSTEM_AREA_FORBIDDEN", "_bots is restricted to bot tier")
            if req.action not in READ_ACTIONS:
                if (peer_deny := deny_bot_peer_write(req.principal, req.rel_path or req.target)) is not None:
                    return peer_deny
            return GuardDecision.ok()

        if area == "_shared":
            if tier == "project" and req.action not in READ_ACTIONS:
                return GuardDecision.deny(403, "GLOBAL_READONLY", "Project tier has read-only access to _shared")
            return GuardDecision.ok()

        if area == "_archive" or (rec and rec.lifecycle == "retired"):
            if req.action not in READ_ACTIONS:
                return GuardDecision.deny(403, "ARCHIVE_READONLY", "Retired _archive projects are read-only")
            if tier in ("project", "infra") and rec and rec.visibility == "isolated":
                if not can_read_project(req.principal, rec, registry):
                    return GuardDecision.deny(403, "ISOLATED_PROJECT_FORBIDDEN", f"Project {rec.project} is isolated")
            return GuardDecision.ok()

        if area == "_ops":
            return self._check_infra_area(req, rec, registry)

        return self._check_project_area(req, rec, registry)

    def _check_infra_area(
        self, req: GuardRequest, rec: ProjectRecord | None, registry: ProjectRegistry
    ) -> GuardDecision:
        tier = req.principal.tier
        if tier == "project":
            return GuardDecision.deny(403, "INFRA_AREA_FORBIDDEN", "_ops is blocked for project tier")
        if tier == "bot":
            if is_lead_bot(req.principal, rec) or self._is_curator_knowledge_write(req, rec):
                return GuardDecision.ok()
            return self._descendant_decision(req.action)
        if tier == "infra":
            if (not req.principal.project and not req.principal.project_group) or rec is None:
                return GuardDecision.ok()
            if req.principal.project and registry.is_descendant(req.principal.project, rec.project):
                return self._descendant_decision(req.action)
            if is_own_project(req.principal, rec):
                return GuardDecision.ok()
            if req.action in READ_ACTIONS:
                if rec.visibility == "isolated" and not is_allow_read_from_grant(req.principal, rec, registry):
                    return GuardDecision.deny(403, "ISOLATED_PROJECT_FORBIDDEN", f"Project {rec.project} is isolated")
                return GuardDecision.ok()
            return GuardDecision.deny(403, "PEER_WRITE_FORBIDDEN", "Cannot write to peer infra project")
        return GuardDecision.deny(403, "FORBIDDEN", "Access denied")

    def _check_project_area(
        self, req: GuardRequest, rec: ProjectRecord | None, registry: ProjectRegistry
    ) -> GuardDecision:
        tier = req.principal.tier
        if tier == "bot":
            if is_lead_bot(req.principal, rec) or self._is_curator_knowledge_write(req, rec):
                return GuardDecision.ok()
            return self._descendant_decision(req.action)
        if tier == "infra":
            if rec and rec.visibility == "isolated" and not is_own_project(req.principal, rec):
                if req.action in READ_ACTIONS and is_allow_read_from_grant(req.principal, rec, registry):
                    return GuardDecision.ok()
                return GuardDecision.deny(403, "ISOLATED_PROJECT_FORBIDDEN", f"Project {rec.project} has visibility=isolated")
            return self._descendant_decision(req.action)
        if tier != "project":
            return GuardDecision.deny(403, "FORBIDDEN", f"Unknown tier: {tier}")
        if rec is None:
            return GuardDecision.deny(403, "UNKNOWN_TARGET", "Target project not registered")
        if req.principal.project and registry.is_descendant(req.principal.project, rec.project):
            return self._descendant_decision(req.action)
        if is_own_project(req.principal, rec):
            return GuardDecision.ok()
        if rec.visibility == "isolated":
            if req.action in READ_ACTIONS and is_allow_read_from_grant(req.principal, rec, registry):
                return GuardDecision.ok()
            return GuardDecision.deny(403, "ISOLATED_PROJECT_FORBIDDEN", f"Project {rec.project} has visibility=isolated")
        if req.action in READ_ACTIONS:
            return GuardDecision.ok()
        return GuardDecision.deny(
            403, "PEER_WRITE_FORBIDDEN", f"Project tier {req.principal.project} has read-only access to {rec.project}"
        )

    def _is_curator_knowledge_write(self, req: GuardRequest, rec: ProjectRecord | None) -> bool:
        if req.principal.principal_id.strip() not in get_curator_bot_principals() or req.action not in _CURATOR_WRITE_ACTIONS:
            return False
        if rec is None or rec.lifecycle != "active" or rec.visibility not in ("shared", "isolated"):
            return False
        norm, prefix = req.rel_path.strip("/"), f"{rec.normalized_root()}/"
        if not norm.startswith(prefix):
            return False
        sub = norm[len(prefix):]
        return bool(sub) and ".." not in sub.split("/") and (sub.startswith("knowledge/") or sub.startswith("legacy/knowledge/"))

    def _descendant_decision(self, action: str) -> GuardDecision:
        if action in READ_ACTIONS or action in CREATE_ACTIONS:
            return GuardDecision.ok()
        return GuardDecision.deny(403, "DOWNSTREAM_MODIFY_FORBIDDEN", "Descendant area allows read and create only; modify/delete is forbidden")

    def _resolve_area(self, req: GuardRequest, registry: ProjectRegistry) -> str:
        if req.rel_path:
            return registry.resolve_area(req.rel_path)
        if req.target:
            rec = registry.get(req.target)
            return registry.resolve_area(rec.normalized_root() if rec else req.target)
        return ""

    def _resolve_project(self, req: GuardRequest, registry: ProjectRegistry) -> ProjectRecord | None:
        if req.rel_path:
            rec = registry.resolve_project_for_path(req.rel_path)
            if rec:
                return rec
        if req.target:
            return registry.get(req.target) or registry.resolve_project_for_path(req.target)
        return None

    def is_doc_visible(
        self, principal: Principal, rel_path: str, meta: dict[str, Any], registry: ProjectRegistry
    ) -> bool:
        """Check whether principal can view a document in search/graph/tree listings."""
        if principal.tier == "owner":
            return True
        if is_never_ai(meta):
            return False
        special = spaces.is_special_space_visible(principal, rel_path, registry)
        if special is not None:
            return special
        if is_dispatch_path(rel_path):
            sender_p = str(meta.get("sender_project") or meta.get("project") or "")
            target_p = str(meta.get("target_project") or "")
            return can_see_dispatch_participants(
                principal, sender_p, target_p, registry,
                curator_principals=get_curator_bot_principals(), rel_path=rel_path,
            )
        area = registry.resolve_area(rel_path)
        if area in ("_private", "_bots"):
            rec = registry.resolve_project_for_path(rel_path)
            return principal.tier == "bot" and (not rec or can_read_project(principal, rec, registry))
        if area == "_shared":
            return True
        rec = registry.resolve_project_for_path(rel_path)
        if rec is None:
            return principal.tier in ("bot", "infra")
        return can_read_project(principal, rec, registry)
