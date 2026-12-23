"""Shared RBAC helper predicates for tier, lead_bot, and allow_read_from rules."""

from __future__ import annotations

import os
import re
from typing import Any

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.guards.base import GuardDecision

_DISPATCH_DIR_RE = re.compile(r"(?:^|/)_dispatch(?:/|$)", re.IGNORECASE)
_SAFE_INFRA_SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")
DEFAULT_CURATOR_BOT_PRINCIPALS = frozenset({"bot:curator"})


def get_curator_bot_principals() -> frozenset[str]:
    """Return configured curator bot principal IDs from CURATOR_BOT_PRINCIPALS env var."""
    raw = os.environ.get("CURATOR_BOT_PRINCIPALS", "").strip()
    if not raw:
        return DEFAULT_CURATOR_BOT_PRINCIPALS
    parsed = frozenset(item.strip() for item in raw.split(",") if item.strip())
    return parsed or DEFAULT_CURATOR_BOT_PRINCIPALS


def is_never_ai(meta: dict[str, Any] | None) -> bool:
    from docs_gateway.adapters.semantic_chunker import is_never_ai_metadata
    return is_never_ai_metadata(meta)


def is_own_project(principal: Principal, rec: ProjectRecord) -> bool:
    if principal.project is not None:
        return principal.project == rec.project
    return bool(principal.project_group and principal.project_group == rec.project_group)


def own_bot_slug(principal: Principal) -> str | None:
    pid = principal.principal_id.strip()
    if pid.startswith("bot:") and len(pid) > 4:
        return pid.split(":", 1)[1].strip() or None
    return None


def target_bot_slug(path_or_target: str) -> str | None:
    parts = [p for p in path_or_target.strip("/").split("/") if p]
    if len(parts) < 2 or parts[0] != "_bots":
        return None
    if len(parts) == 2 and "." in parts[1]:
        return None
    return parts[1]


def deny_bot_peer_write(principal: Principal, path_or_target: str) -> GuardDecision | None:
    target_bot = target_bot_slug(path_or_target)
    own_bot = own_bot_slug(principal)
    if target_bot and own_bot and target_bot != own_bot:
        return GuardDecision.deny(
            403, "BOT_PEER_WRITE_FORBIDDEN", f"Bot {principal.principal_id} cannot modify _bots/{target_bot}"
        )
    return None


def deny_full_isolated(principal: Principal, rec: ProjectRecord | None) -> GuardDecision | None:
    if rec is not None and rec.visibility == "full_isolated" and not is_own_project(principal, rec):
        return GuardDecision.deny(
            403,
            "FULL_ISOLATED_FORBIDDEN",
            f"Project {rec.project} has visibility=full_isolated",
        )
    return None


def is_lead_bot(principal: Principal, rec: ProjectRecord | None) -> bool:
    """Return True iff principal is the designated lead_bot for an active non-full_isolated project."""
    if principal.tier != "bot" or rec is None:
        return False
    if rec.lifecycle != "active" or rec.visibility == "full_isolated":
        return False
    return bool(rec.lead_bot and rec.lead_bot == principal.principal_id.strip())


def is_allow_read_from_grant(
    principal: Principal, target_rec: ProjectRecord | None, registry: ProjectRegistry
) -> bool:
    """Return True iff caller's project explicitly lists isolated target_rec in allow_read_from."""
    if target_rec is None or target_rec.visibility != "isolated":
        return False
    if not principal.project:
        return False
    caller_rec = registry.get(principal.project)
    if caller_rec is None:
        return False
    return target_rec.project in caller_rec.allow_read_from


def can_read_project(
    principal: Principal, target_rec: ProjectRecord | None, registry: ProjectRegistry
) -> bool:
    """Unified read-visibility predicate across all read surfaces (incl. allow_read_from)."""
    if principal.tier == "owner":
        return True
    if target_rec is None:
        return False
    if target_rec.visibility == "full_isolated":
        return is_own_project(principal, target_rec)
    if (principal.tier == "bot" and (principal.project or principal.project_group) and target_rec.visibility == "isolated"
            and not is_own_project(principal, target_rec) and not is_lead_bot(principal, target_rec)):
        return is_allow_read_from_grant(principal, target_rec, registry)
    area = registry.resolve_area(target_rec.normalized_root())
    if area == "_bots":
        return principal.tier == "bot"
    if area == "_ops":
        if principal.tier == "bot":
            return True
        if principal.tier == "infra":
            if (not principal.project and not principal.project_group) or is_own_project(principal, target_rec):
                return True
            if principal.project and registry.is_descendant(principal.project, target_rec.project):
                return True
            if is_allow_read_from_grant(principal, target_rec, registry):
                return True
            return target_rec.visibility != "isolated"
        return False
    if principal.tier == "bot":
        return True
    if principal.tier == "infra":
        if is_own_project(principal, target_rec) or is_allow_read_from_grant(principal, target_rec, registry):
            return True
        return target_rec.visibility != "isolated"
    if principal.tier == "project":
        if is_own_project(principal, target_rec):
            return True
        if principal.project and registry.is_descendant(principal.project, target_rec.project):
            return True
        if is_allow_read_from_grant(principal, target_rec, registry):
            return True
        return target_rec.visibility != "isolated"
    return False


def is_dispatch_path(rel_path: str) -> bool:
    return bool(rel_path and _DISPATCH_DIR_RE.search(rel_path))


def resolve_principal_dispatch_slug(principal: Principal, registry: ProjectRegistry) -> str | None:
    """Resolve principal to its canonical dispatch mailbox slug (incl. global infra project=None)."""
    if principal.tier == "owner":
        return "owner"
    if principal.tier == "bot":
        return own_bot_slug(principal)
    if principal.tier in ("project", "infra"):
        if principal.project:
            return principal.project
        if principal.tier == "infra":
            if registry.get("infra") is not None:
                return "infra"
            return _SAFE_INFRA_SLUG_RE.sub("-", principal.principal_id.split(":", 1)[-1]).strip("-") or "infra"
    return None


def resolve_dispatch_drawer_owner(rel_path: str, registry: ProjectRegistry) -> str | None:
    """Return the owning project/bot/infra slug for a canonical _dispatch/ file path."""
    norm = rel_path.strip("/")
    rec = registry.resolve_project_for_path(norm)
    if rec is not None:
        return rec.project if norm.startswith(f"{rec.normalized_root()}/_dispatch/") else None
    parts = norm.split("/")
    if len(parts) >= 4 and parts[0] in ("_bots", "_ops") and parts[2] == "_dispatch":
        return parts[1]
    return None


def can_see_dispatch_participants(
    principal: Principal,
    sender_p: str,
    target_p: str,
    registry: ProjectRegistry,
    *,
    curator_principals: frozenset[str],
    rel_path: str = "",
) -> bool:
    """Unified dispatch participant visibility check (sender, target, lead_bot of either, curator)."""
    if principal.tier == "owner":
        return True
    if not sender_p and not target_p:
        return False
    if rel_path:
        drawer_owner = resolve_dispatch_drawer_owner(rel_path, registry)
        if not drawer_owner or sender_p != drawer_owner:
            return False
    s_rec = registry.get(sender_p) if sender_p else None
    t_rec = registry.get(target_p) if target_p else None
    if principal.tier == "bot" and (principal.project or principal.project_group) and any(
        rec and rec.visibility == "isolated" and not can_read_project(principal, rec, registry)
        for rec in (s_rec, t_rec)
    ):
        return False
    if (s_rec is not None and s_rec.visibility == "full_isolated" and not is_own_project(principal, s_rec)) or (
        t_rec is not None and t_rec.visibility == "full_isolated" and not is_own_project(principal, t_rec)
    ):
        return False
    if principal.tier == "bot":
        bot_slug = own_bot_slug(principal)
        if bot_slug and bot_slug in (sender_p, target_p):
            return True
        if (t_rec is not None and is_lead_bot(principal, t_rec)) or (
            s_rec is not None and is_lead_bot(principal, s_rec)
        ):
            return True
        return principal.principal_id.strip() in curator_principals
    caller_slug = resolve_principal_dispatch_slug(principal, registry)
    return bool(caller_slug and caller_slug in (sender_p, target_p))


def can_probe_dispatch_drawer(
    principal: Principal,
    rel_path: str,
    registry: ProjectRegistry,
    *,
    curator_principals: frozenset[str],
) -> bool:
    """Allow non-existent _dispatch/ reads only for drawer owner/lead_bot/curator so others get 403."""
    if principal.tier == "owner":
        return True
    rec = registry.resolve_project_for_path(rel_path)
    if rec is not None:
        if rec.visibility == "full_isolated":
            return is_own_project(principal, rec)
        if is_own_project(principal, rec):
            return True
        if principal.tier == "bot":
            return (
                own_bot_slug(principal) == rec.project
                or is_lead_bot(principal, rec)
                or principal.principal_id.strip() in curator_principals
            )
        caller_slug = resolve_principal_dispatch_slug(principal, registry)
        return bool(caller_slug and caller_slug == rec.project)
    parts = rel_path.strip("/").split("/")
    drawer_owner = parts[1] if len(parts) >= 2 and parts[0] in ("_bots", "_ops") else None
    if not drawer_owner:
        return False
    if principal.tier == "bot":
        return own_bot_slug(principal) == drawer_owner or principal.principal_id.strip() in curator_principals
    caller_slug = resolve_principal_dispatch_slug(principal, registry)
    return caller_slug == drawer_owner
