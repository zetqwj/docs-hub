"""Shared Spaces (_shared/common/, _bots/_shared/) & Vault (_shared/_vault/) guards."""

from __future__ import annotations

from typing import Any, Collection

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry, RegistryError
from docs_gateway.guards.base import GuardDecision, GuardRequest

GLOBAL_SHARED_PREFIX = "_shared/common"
BOT_SHARED_PREFIX = "_bots/_shared"
VAULT_PREFIX = "_shared/_vault"
GLOBAL_SHARED_WRITE_ACTIONS = frozenset({"docs_create", "docs_update", "docs_patch", "docs_append"})


def _norm(path: str) -> str:
    return "/".join(p for p in path.replace("\\", "/").strip().split("/") if p and p != ".")


def normalize_scope_path(raw: str) -> tuple[str, str | None]:
    """Normalize search scope/target; reject null bytes, backslashes, or '..' traversal."""
    val = raw.strip()
    if not val:
        return "", None
    if "\x00" in val or "\\" in val:
        return "", f"Invalid characters in scope/target: {raw!r}"
    parts = [p for p in val.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        return "", f"Path traversal forbidden in scope/target: {raw!r}"
    return "/".join(parts), None


def is_global_shared_path(rel_path: str) -> bool:
    norm = _norm(rel_path)
    return norm == GLOBAL_SHARED_PREFIX or norm.startswith(f"{GLOBAL_SHARED_PREFIX}/")


def is_bot_shared_path(rel_path: str) -> bool:
    norm = _norm(rel_path)
    return norm == BOT_SHARED_PREFIX or norm.startswith(f"{BOT_SHARED_PREFIX}/")


def is_vault_path(rel_path: str) -> bool:
    norm = _norm(rel_path)
    return norm == VAULT_PREFIX or norm.startswith(f"{VAULT_PREFIX}/")


def vault_card_rel_path(rel_path: str) -> str | None:
    """Return card path relative to `_shared/_vault/`, or None if not a specific card."""
    norm = _norm(rel_path)
    prefix = f"{VAULT_PREFIX}/"
    if not norm.startswith(prefix):
        return None
    card = norm[len(prefix) :].strip("/")
    return card or None


def _caller_record(principal: Principal, registry: ProjectRegistry) -> ProjectRecord | None:
    return registry.get(principal.project) if principal.project else None


def caller_records(principal: Principal, registry: ProjectRegistry) -> list[ProjectRecord]:
    """Resolve principal's project record(s), supporting group-scoped tokens when project is None."""
    if principal.project:
        rec = registry.get(principal.project)
        return [rec] if rec is not None else []
    if principal.project_group:
        return [r for r in registry.all_projects() if r.project_group == principal.project_group]
    return []


def is_full_isolated_caller(principal: Principal, registry: ProjectRegistry) -> bool:
    """Return True if a project-tier principal (single or group-scoped) owns any full_isolated project."""
    if principal.tier != "project":
        return False
    return any(r.visibility == "full_isolated" for r in caller_records(principal, registry))


def has_vault_read_grant(
    principal: Principal, rel_path: str, registry: ProjectRegistry
) -> bool:
    """Return True iff caller has an explicit read-only grant for this exact vault card."""
    card = vault_card_rel_path(rel_path)
    if not card:
        return False
    rec = _caller_record(principal, registry)
    if rec is None or rec.lifecycle != "active" or not rec.vault_grants:
        return False
    return card in rec.vault_grants


def check_vault_access(
    req: GuardRequest,
    registry: ProjectRegistry,
    read_actions: Collection[str],
) -> GuardDecision:
    """Enforce default full_isolated Vault RBAC with exact read-only card grants."""
    principal = req.principal
    if principal.tier == "owner":
        return GuardDecision.ok()
    if principal.token_role in ("mirror", "sync"):
        return GuardDecision.deny(
            403, "VAULT_ACCESS_FORBIDDEN", "_shared/_vault is blocked for mirror/sync tokens"
        )
    target_path = req.rel_path or req.target
    granted = has_vault_read_grant(principal, target_path, registry)
    if req.action not in read_actions:
        if granted:
            return GuardDecision.deny(
                403,
                "VAULT_WRITE_FORBIDDEN",
                f"Vault grants are strictly read-only: {target_path}",
            )
        return GuardDecision.deny(
            403,
            "VAULT_ACCESS_FORBIDDEN",
            f"Access to Vault is denied: {target_path}",
        )
    if req.action == "docs_read" and granted:
        return GuardDecision.ok()
    return GuardDecision.deny(
        403,
        "VAULT_ACCESS_FORBIDDEN",
        f"Vault requires an explicit exact-card read grant: {target_path}",
    )


def check_global_shared_access(
    req: GuardRequest, registry: ProjectRegistry, read_actions: Collection[str]
) -> GuardDecision:
    """Enforce _shared/common/ rules: active shared/isolated/bot/infra doc R/W; full_isolated 403."""
    principal = req.principal
    if principal.tier == "project" and is_full_isolated_caller(principal, registry):
        label = principal.project or principal.project_group or principal.principal_id
        return GuardDecision.deny(
            403,
            "FULL_ISOLATED_FORBIDDEN",
            f"full_isolated project {label} cannot access _shared/common",
        )
    if req.action not in read_actions and req.action not in GLOBAL_SHARED_WRITE_ACTIONS:
        return GuardDecision.deny(
            403,
            "GLOBAL_SHARED_ACTION_FORBIDDEN",
            f"Action {req.action!r} is forbidden on _shared/common; only document create/update/patch allowed",
        )
    if principal.tier in ("owner", "bot", "infra"):
        return GuardDecision.ok()
    if principal.tier == "project":
        if req.action in read_actions:
            return GuardDecision.ok()
        recs = caller_records(principal, registry)
        if not recs or any(r.lifecycle != "active" or not r.common_write for r in recs):
            label = principal.project or principal.project_group or principal.principal_id
            return GuardDecision.deny(
                403,
                "GLOBAL_READONLY",
                f"Read-only project {label} cannot write to _shared/common",
            )
        return GuardDecision.ok()
    return GuardDecision.deny(403, "FORBIDDEN", "Access denied to _shared/common")


def check_bot_shared_access(req: GuardRequest) -> GuardDecision:
    """Enforce _bots/_shared/ rules: bot & owner ONLY; all projects/infra receive 403."""
    if req.action not in GLOBAL_SHARED_WRITE_ACTIONS and req.action not in {"docs_read", "docs_tree", "docs_search", "semantic_search"}:
        return GuardDecision.deny(403, "BOT_SHARED_FORBIDDEN", "Only documents are supported")
    if req.principal.tier in ("owner", "bot") and req.principal.token_role not in ("mirror", "sync"):
        return GuardDecision.ok()
    return GuardDecision.deny(
        403,
        "BOT_SHARED_FORBIDDEN",
        "_bots/_shared is restricted strictly to bot tier principals and owner",
    )


def is_special_space_visible(
    principal: Principal, rel_path: str, registry: ProjectRegistry
) -> bool | None:
    """Return visibility decision for _vault, _shared/common, and _bots/_shared, or None."""
    if is_vault_path(rel_path):
        return principal.tier == "owner"
    if is_bot_shared_path(rel_path):
        return principal.tier in ("owner", "bot") and principal.token_role not in ("mirror", "sync")
    if is_global_shared_path(rel_path):
        if principal.tier == "owner":
            return True
        if is_full_isolated_caller(principal, registry):
            return False
        return True
    return None
