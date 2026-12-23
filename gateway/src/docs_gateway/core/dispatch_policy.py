"""RBAC, isolation, hygiene, and URI validation policy helpers for Dispatch Mailbox."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from docs_gateway.core.assets import AssetError
from docs_gateway.core.auth import Principal
from docs_gateway.core.dispatch_store import DispatchError, resolve_sender_identity
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.core.storage import PathContainmentError
from docs_gateway.guards.rbac_policy import (
    can_read_project,
    can_see_dispatch_participants,
    get_curator_bot_principals,
    is_dispatch_path,
    is_lead_bot,
    is_never_ai,
    is_own_project,
    own_bot_slug,
    resolve_principal_dispatch_slug,
)

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService


def reject_mirror(principal: Principal) -> None:
    if principal.token_role in ("mirror", "sync"):
        raise DispatchError(403, "MIRROR_TOKEN_SCOPE_FORBIDDEN", "Mirror/sync tokens cannot access dispatch mailbox")


_IPV4_RE = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("tailscale_auth_key", re.compile(r"tskey-[A-Za-z0-9_-]{8,}")),
    ("github_token", re.compile(r"(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("api_secret_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key_header", re.compile(r"BEGIN (?:RSA|OPENSSH|EC|DSA|PRIVATE) KEY")),
    ("bearer_literal", re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}")),
)


def _find_sensitive_values(text: str) -> list[str]:
    """Return hygiene violation codes without echoing any secret values."""
    violations: list[str] = []
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            violations.append(f"secret_pattern:{label}")
    for match in _IPV4_RE.finditer(text):
        octets = tuple(int(part) for part in match.groups())
        if all(0 <= val <= 255 for val in octets) and octets[0] != 127:
            violations.append("raw_ipv4_literal")
            break
    return violations


def check_text_hygiene(text: str, field_name: str) -> None:
    violations = _find_sensitive_values(text)
    if violations:
        raise DispatchError(
            400,
            "HYGIENE_VIOLATION",
            f"Dispatch {field_name} rejected by hygiene guard: {', '.join(violations)}",
            extra={"violations": violations},
        )


def _deny_for_rec(rec: ProjectRecord, fallback_code: str = "DISPATCH_REF_FORBIDDEN") -> DispatchError:
    if rec.visibility == "full_isolated":
        return DispatchError(403, "FULL_ISOLATED_FORBIDDEN", f"Project {rec.project} has visibility=full_isolated")
    if rec.visibility == "isolated":
        return DispatchError(403, "ISOLATED_PROJECT_FORBIDDEN", f"Project {rec.project} has visibility=isolated")
    return DispatchError(403, fallback_code, f"Access denied to project {rec.project}")


def _check_target_can_read_ref(registry, target_rec: ProjectRecord | None, ref_rec: ProjectRecord | None) -> None:
    """Ensure the dispatch recipient is allowed to read an isolated/full_isolated reference."""
    if target_rec is None or ref_rec is None:
        return
    if ref_rec.visibility == "full_isolated" and target_rec.project != ref_rec.project:
        raise DispatchError(
            403, "FULL_ISOLATED_FORBIDDEN", f"Target {target_rec.project} cannot receive full_isolated ref from {ref_rec.project}"
        )
    if ref_rec.visibility == "isolated":
        if (
            target_rec.project == ref_rec.project
            or target_rec.tier == "owner"
            or (target_rec.tier == "bot" and can_read_project(
                Principal("bot:" + target_rec.project, "bot", target_rec.project), ref_rec, registry))
            or ref_rec.project in target_rec.allow_read_from
        ):
            return
        raise DispatchError(
            403,
            "ISOLATED_PROJECT_FORBIDDEN",
            f"Target {target_rec.project} is not permitted to read isolated project {ref_rec.project}",
        )


def validate_dispatch_uri(
    svc: DocsGatewayService,
    principal: Principal,
    raw_uri: Any,
    *,
    target_rec: ProjectRecord | None = None,
) -> str:
    """Validate wiki:// or wiki-asset:// URI with strict sender/target read-permission and existence checks."""
    if not isinstance(raw_uri, str):
        raise DispatchError(400, "INVALID_DISPATCH_REF", "Dispatch ref must be a string URI")
    uri = raw_uri.strip()
    if not uri or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in uri) or ".." in uri:
        raise DispatchError(400, "INVALID_DISPATCH_REF", f"Malformed dispatch URI: {raw_uri!r}")
    if uri.startswith("wiki://"):
        body = uri[len("wiki://"):].split("#", 1)[0].strip("/")
        try:
            norm = svc.storage.normalize_rel_path(body)
        except PathContainmentError as exc:
            raise DispatchError(400, "INVALID_DISPATCH_REF", f"Invalid wiki:// URI: {uri}") from exc
        if is_dispatch_path(norm):
            raise DispatchError(
                400,
                "INVALID_DISPATCH_REF",
                "Cannot reference _dispatch/ paths in refs; use reply_to with msg_id instead",
            )
        if norm.startswith("_shared/_vault/") or norm.startswith("_bots/_shared/"):
            raise DispatchError(403, "PRIVATE_REFERENCE", "Private space references cannot be forwarded")
        if norm.startswith("_shared/common/") and target_rec and target_rec.visibility == "full_isolated":
            raise DispatchError(403, "FULL_ISOLATED_FORBIDDEN", "Common space is unavailable")
        area = svc.registry.resolve_area(norm)
        if area == "_private" and principal.tier != "owner":
            raise DispatchError(403, "PRIVATE_NOTES_FORBIDDEN", "Dispatch refs cannot reference _private")
        if area == "_bots" and principal.tier not in ("bot", "owner"):
            raise DispatchError(403, "SYSTEM_AREA_FORBIDDEN", "_bots refs are restricted to bot tier")
        rec = svc.registry.resolve_project_for_path(norm)
        if rec is not None and not can_read_project(principal, rec, svc.registry):
            raise _deny_for_rec(rec)
        _check_target_can_read_ref(svc.registry, target_rec, rec)
        if rec is None and area == "_ops" and principal.tier not in ("bot", "infra", "owner"):
            raise DispatchError(403, "INFRA_AREA_FORBIDDEN", "_ops refs are blocked for project tier")
        cands = [norm] if norm.endswith(".md") else [norm, f"{norm}.md"]
        found = next((c for c in cands if svc.storage.exists(c)), None)
        if found is None:
            raise DispatchError(400, "INVALID_DISPATCH_REF", f"Referenced wiki document does not exist: {uri}")
        if found.endswith(".md") and principal.tier != "owner":
            if is_never_ai(svc.storage.read_document(found).meta):
                raise DispatchError(403, "NEVER_AI_FORBIDDEN", "Cannot reference ai_policy=never-ai document")
        return uri
    if uri.startswith("wiki-asset://"):
        parts = uri[len("wiki-asset://"):].split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise DispatchError(400, "INVALID_DISPATCH_REF", f"Invalid wiki-asset:// URI: {uri}")
        proj, fname = parts
        rec = svc.registry.get(proj)
        if rec is None:
            raise DispatchError(400, "INVALID_DISPATCH_REF", f"Unknown asset project in URI: {uri}")
        if not can_read_project(principal, rec, svc.registry):
            raise _deny_for_rec(rec)
        _check_target_can_read_ref(svc.registry, target_rec, rec)
        try:
            svc.assets.locate_asset(rec, fname)
        except (AssetError, PathContainmentError) as exc:
            raise DispatchError(400, "INVALID_DISPATCH_REF", f"Referenced asset not found or invalid: {uri}") from exc
        return uri
    raise DispatchError(400, "INVALID_DISPATCH_REF", f"Unsupported URI scheme (expected wiki:// or wiki-asset://): {uri}")


def authorize_send(
    principal: Principal, sender_rec: ProjectRecord | None, target_rec: ProjectRecord, registry
) -> None:
    """Enforce active-target, full_isolated, and isolated collaboration pair rules."""
    if target_rec.lifecycle == "retired" or target_rec.normalized_root().startswith("_archive"):
        raise DispatchError(403, "ARCHIVE_READONLY", f"Target project {target_rec.project} is retired and read-only")
    if target_rec.lifecycle != "active":
        raise DispatchError(403, "TARGET_NOT_ACTIVE", f"Target project {target_rec.project} is not active")
    if target_rec.visibility == "full_isolated":
        if principal.tier != "owner" and not is_own_project(principal, target_rec):
            raise DispatchError(403, "FULL_ISOLATED_FORBIDDEN", f"Project {target_rec.project} has visibility=full_isolated")
    if sender_rec is not None and sender_rec.visibility == "full_isolated" and sender_rec.project != target_rec.project:
        raise DispatchError(403, "FULL_ISOLATED_FORBIDDEN", f"full_isolated project {sender_rec.project} cannot dispatch externally")
    if target_rec.visibility == "isolated":
        if principal.tier == "bot" and not can_read_project(principal, target_rec, registry):
            raise _deny_for_rec(target_rec)
        if principal.tier in ("owner", "bot") or is_own_project(principal, target_rec):
            return
        if sender_rec is not None and (
            sender_rec.project in target_rec.allow_read_from or target_rec.project in sender_rec.allow_read_from
        ):
            return
        raise DispatchError(403, "ISOLATED_PROJECT_FORBIDDEN", f"Project {target_rec.project} has visibility=isolated")


def can_see_dispatch(svc: DocsGatewayService, principal: Principal, item: dict[str, Any]) -> bool:
    return can_see_dispatch_participants(
        principal,
        str(item.get("sender_project") or ""),
        str(item.get("target_project") or ""),
        svc.registry,
        curator_principals=get_curator_bot_principals(),
        rel_path=str(item.get("rel_path") or ""),
    )


def can_ack_dispatch(svc: DocsGatewayService, principal: Principal, target_slug: str) -> tuple[bool, DispatchError | None]:
    target_rec = svc.registry.get(target_slug)
    if target_rec is not None and target_rec.visibility == "full_isolated":
        if principal.tier != "owner" and not is_own_project(principal, target_rec):
            return False, DispatchError(403, "FULL_ISOLATED_FORBIDDEN", f"Project {target_slug} has visibility=full_isolated")
    if principal.tier == "owner":
        return True, None
    if principal.tier == "bot":
        if own_bot_slug(principal) == target_slug:
            return True, None
        if target_rec is not None and is_lead_bot(principal, target_rec):
            return True, None
        return False, None
    if principal.tier in ("project", "infra"):
        caller_slug = resolve_principal_dispatch_slug(principal, svc.registry)
        if caller_slug == target_slug:
            return True, None
    return False, None


def resolve_list_scope(svc: DocsGatewayService, principal: Principal, req_target: str | None) -> str | None:
    if principal.tier == "owner":
        return req_target
    if principal.tier == "bot":
        bot_slug = own_bot_slug(principal)
        if not req_target or req_target == bot_slug:
            if not bot_slug:
                raise DispatchError(403, "DISPATCH_ACCESS_FORBIDDEN", "Invalid bot principal")
            return bot_slug
        rec = svc.registry.get(req_target)
        if rec is None:
            raise DispatchError(404, "NOT_FOUND", f"Unknown project: {req_target}")
        if rec.visibility == "full_isolated":
            raise DispatchError(403, "FULL_ISOLATED_FORBIDDEN", f"Project {req_target} has visibility=full_isolated")
        if is_lead_bot(principal, rec) or principal.principal_id.strip() in get_curator_bot_principals():
            return rec.project
        raise DispatchError(403, "DISPATCH_ACCESS_FORBIDDEN", f"Bot {principal.principal_id} cannot inspect {req_target} mailbox")
    sender_project, _, _ = resolve_sender_identity(principal, svc.registry)
    if req_target and req_target != sender_project:
        raise DispatchError(403, "DISPATCH_ACCESS_FORBIDDEN", f"Project {sender_project} cannot inspect {req_target} mailbox")
    return sender_project
