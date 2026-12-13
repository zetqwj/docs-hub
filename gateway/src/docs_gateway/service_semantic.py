"""RBAC-enforced Adaptive Retrieval (`semantic_search`) handler for DocsGatewayService."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from docs_gateway.adapters.semantic_chunker import is_never_ai_metadata, is_static_excluded_path
from docs_gateway.adapters.semantic_qdrant import SemanticUnavailableError
from docs_gateway.core.auth import Principal
from docs_gateway.guards.base import GuardRequest
from docs_gateway.guards.rbac_policy import can_read_project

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

    if target == "_private" or target.startswith("_private/"):
        return [], ServiceResponse(
            403,
            False,
            error_code="PRIVATE_NOTES_FORBIDDEN",
            message="_private is permanently excluded from semantic search",
        )

    caller_rec = svc.registry.get(principal.project) if principal.project else None
    is_caller_full_isolated = bool(
        principal.tier == "project"
        and caller_rec is not None
        and caller_rec.visibility == "full_isolated"
    )

    if target:
        if target == "_shared":
            return ["_shared"], None
        target_rec = svc.registry.get(target)
        if target_rec is None:
            return [], ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown target project: {target}")
        if is_caller_full_isolated and target_rec.project != caller_rec.project:
            return [], ServiceResponse(
                403,
                False,
                error_code="FULL_ISOLATED_FORBIDDEN",
                message=f"full_isolated project {caller_rec.project} may only search itself or _shared",
            )
        if not can_read_project(principal, target_rec, svc.registry):
            err_code = "FULL_ISOLATED_FORBIDDEN" if target_rec.visibility == "full_isolated" else "ISOLATED_PROJECT_FORBIDDEN"
            return [], ServiceResponse(403, False, error_code=err_code, message=f"Read access denied for {target_rec.project}")
        return [target_rec.project], None

    if is_caller_full_isolated and caller_rec is not None:
        return sorted({caller_rec.project, "_shared"}), None

    allowed = {"_shared"}
    for rec in svc.registry.all_projects():
        if can_read_project(principal, rec, svc.registry):
            allowed.add(rec.project)
    return sorted(allowed), None


def _parse_search_request(
    payload: dict[str, Any],
) -> tuple[tuple[str, str, str | None, bool, bool, int] | None, ServiceResponse | None]:
    from docs_gateway.service import ServiceResponse

    query = str(payload.get("q") or payload.get("query") or "").strip()
    if not query:
        return None, ServiceResponse(400, False, error_code="INVALID_QUERY", message="Non-empty 'q' or 'query' is required")
    target = str(payload.get("target") or "").strip()
    doc_type = str(payload.get("doc_type") or "").strip().lower() or None
    top_k, top_k_err = _parse_top_k(payload.get("top_k"), default=8)
    if top_k_err is not None:
        return None, ServiceResponse(400, False, error_code="INVALID_ARGUMENT", message=top_k_err)
    include_legacy = _parse_bool(payload.get("include_legacy"), default=False)
    include_archive = _parse_bool(payload.get("include_archive"), default=False)
    return (query, target, doc_type, include_legacy, include_archive, top_k), None


def _post_filter_hits(
    svc: DocsGatewayService, principal: Principal, raw_results: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    vis = svc.visibility_filter(principal)
    filtered: list[dict[str, Any]] = []
    for item in raw_results:
        rel_path = str(item.get("rel_path") or "").strip().lstrip("/")
        if not rel_path or is_static_excluded_path(rel_path) or not svc.storage.exists(rel_path):
            continue
        try:
            live_meta = svc.storage.read_document(rel_path).meta
        except OSError:
            continue
        if is_never_ai_metadata(live_meta) or not vis(rel_path, live_meta):
            continue
        filtered.append(item)
    return filtered


def handle_semantic_search(
    svc: DocsGatewayService,
    principal: Principal,
    payload: dict[str, Any],
) -> ServiceResponse:
    """Execute RBAC-safe Qdrant + bge-m3 + optional bge-reranker semantic search."""
    from docs_gateway.service import ServiceResponse

    parsed, parse_err = _parse_search_request(payload)
    if parse_err is not None or parsed is None:
        assert parse_err is not None
        return parse_err
    query, target, doc_type, include_legacy_req, include_archive_req, top_k = parsed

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

    if svc.semantic_client is None:
        return ServiceResponse(
            503, False, error_code="SEMANTIC_UNAVAILABLE",
            message=f"Semantic search backend is disabled or not configured. {_FALLBACK_HINT}",
            extra={"hint": _FALLBACK_HINT},
        )
    try:
        search_res = svc.semantic_client.search(
            query, allowed_projects, doc_type=doc_type,
            include_legacy=include_legacy, include_archive=include_archive, top_k=top_k,
        )
    except SemanticUnavailableError as exc:
        LOGGER.warning("Semantic search backend unavailable: %s", exc)
        return ServiceResponse(
            503, False, error_code="SEMANTIC_UNAVAILABLE",
            message=f"Semantic search backend is temporarily unavailable. {_FALLBACK_HINT}",
            extra={"hint": _FALLBACK_HINT},
        )

    results = _post_filter_hits(svc, principal, list(search_res.get("results") or []))
    return ServiceResponse(200, True, {
        "query": query, "target": target or None, "doc_type": doc_type,
        "include_legacy": include_legacy, "include_archive": include_archive,
        "top_k": top_k, "reranked": bool(search_res.get("reranked", False)), "count": len(results), "results": results,
    })
