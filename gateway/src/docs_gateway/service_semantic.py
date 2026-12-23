"""RBAC-enforced Adaptive Retrieval (`semantic_search`) handler for DocsGatewayService."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from docs_gateway.adapters.hybrid import HybridSearch
from docs_gateway.adapters.semantic_chunker import is_full_isolated
from docs_gateway.adapters.semantic_qdrant import SemanticUnavailableError
from docs_gateway.core.auth import Principal
from docs_gateway.core.date_filter import parse_date_range
from docs_gateway.guards.base import GuardRequest
from docs_gateway.guards.rbac_policy import can_read_project, is_own_project
from docs_gateway.guards.spaces_vault import (
    is_bot_shared_path,
    is_full_isolated_caller,
    is_global_shared_path,
    is_vault_path,
    normalize_scope_path,
)

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService, ServiceResponse

LOGGER = logging.getLogger(__name__)
_FALLBACK_HINT = "Use docs_search (exact keywords/YAML filters) or knowledge_map / knowhow_search instead."


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    raw = str(value).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off", ""):
        return False
    return default


def _parse_top_k(value: Any, default: int = 8) -> tuple[int, str | None]:
    if value is None or str(value).strip() == "":
        return default, None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default, "'top_k' must be an integer between 1 and 30"
    return max(1, min(parsed, 30)), None


def _compute_allowed_projects(
    svc: DocsGatewayService,
    principal: Principal,
    target: str,
) -> tuple[list[str], ServiceResponse | None]:
    from docs_gateway.service import ServiceResponse

    target, target_err = normalize_scope_path(target)
    if target_err is not None:
        return [], ServiceResponse(400, False, error_code="INVALID_PATH", message=target_err)
    if target == "_private" or target.startswith("_private/"):
        return [], ServiceResponse(
            403,
            False,
            error_code="PRIVATE_NOTES_FORBIDDEN",
            message="_private is permanently excluded from semantic search",
        )
    if is_vault_path(target):
        return [], ServiceResponse(
            403,
            False,
            error_code="VAULT_ACCESS_FORBIDDEN",
            message="_shared/_vault is permanently excluded from semantic search",
        )
    if is_bot_shared_path(target) and principal.tier not in ("owner", "bot"):
        return [], ServiceResponse(
            403,
            False,
            error_code="BOT_SHARED_FORBIDDEN",
            message="_bots/_shared is restricted to bot tier and owner",
        )

    is_caller_full_isolated = is_full_isolated_caller(principal, svc.registry)
    caller_label = principal.project or principal.project_group or principal.principal_id

    if target:
        if is_global_shared_path(target):
            if is_caller_full_isolated:
                return [], ServiceResponse(
                    403, False, error_code="FULL_ISOLATED_FORBIDDEN",
                    message=f"full_isolated project {caller_label} cannot search _shared/common",
                )
            return ["_shared"], None
        if target == "_shared":
            return ["_shared"], None
        target_rec = svc.registry.get(target)
        if target_rec is None:
            return [], ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown target project: {target}")
        if is_caller_full_isolated and not is_own_project(principal, target_rec):
            return [], ServiceResponse(
                403,
                False,
                error_code="FULL_ISOLATED_FORBIDDEN",
                message=f"full_isolated project {caller_label} may only search itself or _shared",
            )
        if not can_read_project(principal, target_rec, svc.registry):
            err_code = "FULL_ISOLATED_FORBIDDEN" if target_rec.visibility == "full_isolated" else "ISOLATED_PROJECT_FORBIDDEN"
            return [], ServiceResponse(403, False, error_code=err_code, message=f"Read access denied for {target_rec.project}")
        return ([] if is_full_isolated(None, target_rec) else [target_rec.project]), None

    if is_caller_full_isolated:
        return ["_shared"], None

    allowed = {"_shared"}
    for rec in svc.registry.all_projects():
        if not is_full_isolated(None, rec) and can_read_project(principal, rec, svc.registry):
            allowed.add(rec.project)
    return sorted(allowed), None


def _parse_search_request(
    payload: dict[str, Any],
) -> tuple[tuple[str, str, str | None, bool, bool, int, str | None, str | None] | None, ServiceResponse | None]:
    from docs_gateway.service import ServiceResponse

    query = str(payload.get("q") or payload.get("query") or "").strip()
    if not query:
        return None, ServiceResponse(400, False, error_code="INVALID_QUERY", message="Non-empty 'q' or 'query' is required")
    scope = str(payload.get("scope") or "").strip()
    names = {str(payload.get(k) or "").strip() for k in ("target", "project")} - {""}
    if scope not in ("", "all", "current"):
        names.add(scope)
    if len(names) > 1:
        return None, ServiceResponse(400, False, error_code="INVALID_ARGUMENT", message="Conflicting project scopes")
    target, target_err = normalize_scope_path(next(iter(names), ""))
    if target_err is not None:
        return None, ServiceResponse(400, False, error_code="INVALID_PATH", message=target_err)
    doc_type = str(payload.get("doc_type") or "").strip().lower() or None
    top_k, top_k_err = _parse_top_k(payload.get("top_k"), default=8)
    if top_k_err is not None:
        return None, ServiceResponse(400, False, error_code="INVALID_ARGUMENT", message=top_k_err)
    from_date, to_date, date_err = parse_date_range(payload.get("from_date"), payload.get("to_date"))
    if date_err is not None:
        return None, ServiceResponse(400, False, error_code="INVALID_DATE_RANGE", message=date_err)
    include_legacy = _parse_bool(payload.get("include_legacy"), default=False)
    include_archive = _parse_bool(payload.get("include_archive"), default=False)
    return (query, target, doc_type, include_legacy, include_archive, top_k, from_date, to_date), None


def _post_filter_hits(
    svc: DocsGatewayService,
    principal: Principal,
    raw_results: list[dict[str, Any]],
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    hybrid: HybridSearch | None = None,
) -> list[dict[str, Any]]:
    if hybrid is not None:
        return [item for item in raw_results if hybrid.still_visible(item)]
    allowed, error = _compute_allowed_projects(svc, principal, "")
    if error:
        return []
    hybrid = HybridSearch(
        svc, principal, "", allowed, "", 8, doc_type=None, include_legacy=False,
        include_archive=False, from_date=from_date, to_date=to_date,
    )
    return [item for item in raw_results if hybrid.still_visible(item)]


def handle_semantic_search(
    svc: DocsGatewayService,
    principal: Principal,
    payload: dict[str, Any],
) -> ServiceResponse:
    """Execute RBAC-safe Qdrant + bge-m3 + optional bge-reranker semantic search."""
    from docs_gateway.service import ServiceResponse

    if payload.get("scope") == "current" and not (payload.get("target") or payload.get("project")):
        if not principal.project:
            return ServiceResponse(400, False, error_code="INVALID_ARGUMENT", message="Missing current project")
        payload = {**payload, "target": principal.project}
    parsed, parse_err = _parse_search_request(payload)
    if parse_err is not None or parsed is None:
        assert parse_err is not None
        return parse_err
    query, target, doc_type, include_legacy_req, include_archive_req, top_k, from_date, to_date = parsed

    if target == "_private" or target.startswith("_private/"):
        return ServiceResponse(
            403,
            False,
            error_code="PRIVATE_NOTES_FORBIDDEN",
            message="_private is permanently excluded from semantic search",
        )

    norm_payload = {
        **payload, "query": query, "target": target,
        "include_legacy": include_legacy_req, "include_archive": include_archive_req, "top_k": top_k,
    }
    ctx = svc.make_ctx()
    decision = svc.guard_chain.evaluate(
        GuardRequest(action="semantic_search", principal=principal, target=target, payload=norm_payload),
        ctx,
    )
    if not decision.allow:
        return ServiceResponse(decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra)

    enforced = bool(ctx.extra.get("legacy_filter_enforced"))
    include_legacy = bool(ctx.extra.get("include_legacy", include_legacy_req)) if enforced else include_legacy_req
    include_archive = bool(ctx.extra.get("include_archive", include_archive_req)) if enforced else include_archive_req
    allowed_projects, scope_err = _compute_allowed_projects(svc, principal, target)
    if scope_err is not None:
        return scope_err

    visibility = str(payload.get("visibility") or "").strip().lower()
    if visibility:
        if visibility not in {"shared", "isolated", "full_isolated"}:
            return ServiceResponse(400, False, error_code="INVALID_ARGUMENT", message="Invalid visibility")
        allowed_projects = [
            slug for slug in allowed_projects
            if ("shared" if slug == "_shared" else svc.registry.get(slug).visibility) == visibility
        ]

    if svc.semantic_client is None:
        return ServiceResponse(
            503, False, error_code="SEMANTIC_UNAVAILABLE",
            message=f"Semantic search backend is disabled or not configured. {_FALLBACK_HINT}",
            extra={"hint": _FALLBACK_HINT},
        )
    hybrid = HybridSearch(
        svc, principal, target, allowed_projects, query, top_k, doc_type=doc_type,
        include_legacy=include_legacy, include_archive=include_archive, from_date=from_date, to_date=to_date,
    )
    try:
        search_res = svc.semantic_client.search(
            query, allowed_projects, doc_type=doc_type, fuse=hybrid.fuse,
            include_legacy=include_legacy, include_archive=include_archive,
            from_date=from_date, to_date=to_date, top_k=top_k, rerank=_parse_bool(payload.get("rerank"), True),
        )
    except SemanticUnavailableError as exc:
        LOGGER.warning("Semantic search backend unavailable: %s", exc)
        return ServiceResponse(
            503, False, error_code="SEMANTIC_UNAVAILABLE",
            message=f"Semantic search backend is temporarily unavailable. {_FALLBACK_HINT}",
            extra={"hint": _FALLBACK_HINT},
        )

    results = _post_filter_hits(svc, principal, list(search_res.get("results") or []), hybrid=hybrid)
    return ServiceResponse(200, True, {
        "query": query, "target": target or None, "doc_type": doc_type,
        "from_date": from_date, "to_date": to_date,
        "include_legacy": include_legacy, "include_archive": include_archive,
        **({"fallback_reason": search_res["fallback_reason"]} if search_res.get("fallback_reason") else {}),
        "top_k": top_k, "reranked": bool(search_res.get("reranked", False)), "count": len(results), "results": results,
    })
