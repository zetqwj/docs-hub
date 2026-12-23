"""Read-side tool handlers (search, graph, tree, read) for DocsGatewayService."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from docs_gateway.core.document_views import document_view
from docs_gateway.guards.spaces_vault import normalize_scope_path, is_vault_path
from docs_gateway.core.date_filter import parse_date_range
from docs_gateway.core.auth import Principal
from docs_gateway.core.graph_colors import build_project_graph
from docs_gateway.guards.base import GuardRequest

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService, ServiceResponse


def handle_docs_search(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    from_date, to_date, date_err = parse_date_range(payload.get("from_date"), payload.get("to_date"))
    if date_err is not None:
        return ServiceResponse(400, False, error_code="INVALID_DATE_RANGE", message=date_err)

    ctx = svc.make_ctx()
    raw_scope = payload.get("scope")
    if raw_scope in (None, "", "current"):
        effective_scope = str(payload.get("project") or payload.get("target") or "")
    elif raw_scope == "all":
        effective_scope = ""
    else:
        effective_scope = str(raw_scope)
    effective_scope, scope_err = normalize_scope_path(effective_scope)
    if scope_err is not None:
        return ServiceResponse(400, False, error_code="INVALID_PATH", message=scope_err)

    req = GuardRequest(
        action="docs_search", principal=principal, target=effective_scope, payload=payload
    )
    decision = svc.guard_chain.evaluate(req, ctx)
    if not decision.allow:
        return ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )
    if ctx.extra.get("legacy_filter_enforced"):
        include_legacy = bool(ctx.extra["include_legacy"])
        include_archive = bool(ctx.extra["include_archive"])
    else:
        include_legacy = bool(payload.get("include_legacy", True))
        include_archive = bool(payload.get("include_archive", True))

    hits = svc.indexer.search(
        query=str(payload.get("query") or ""),
        scope=effective_scope or None,
        owner_scope=payload.get("owner_scope"),
        depends_on=payload.get("depends_on"),
        lifecycle=payload.get("lifecycle"),
        doc_type=payload.get("doc_type"),
        pattern_tags=payload.get("pattern_tags"),
        include_archive=include_archive,
        include_legacy=include_legacy,
        from_date=from_date,
        to_date=to_date,
        visibility_filter=svc.visibility_filter(principal),
        limit=int(payload.get("limit", 50)),
    )
    private_hits = [
        h["rel_path"]
        for h in hits
        if svc.registry.resolve_area(h["rel_path"]) == "_private"
    ]
    if private_hits and principal.tier != "owner":
        svc.state_store.record_audit(
            "private_search_hits",
            principal.principal_id,
            "_private",
            "allow",
            {"hit_count": len(private_hits), "paths": private_hits[:20]},
        )
    return ServiceResponse(200, True, {"results": hits, "count": len(hits)})


def handle_docs_graph(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    raw_filter = payload.get("filter")
    if isinstance(raw_filter, dict):
        filter_project = str(raw_filter.get("project") or payload.get("project") or "")
        filter_owner_scope = str(raw_filter.get("owner_scope") or payload.get("owner_scope") or "")
    else:
        filter_project = str(payload.get("project") or raw_filter or "")
        filter_owner_scope = str(payload.get("owner_scope") or "")
    decision = svc.guard_chain.evaluate(
        GuardRequest(action="docs_graph", principal=principal, target=filter_project, payload=payload),
        svc.make_ctx(),
    )
    if not decision.allow:
        return ServiceResponse(decision.status_code, False, error_code=decision.code, message=decision.message)
    data = svc.indexer.graph(
        filter_project=filter_project or None,
        filter_owner_scope=filter_owner_scope or None,
        visibility_filter=svc.visibility_filter(principal),
    )
    if payload.get("enriched") and filter_project:
        visible_slugs = {str(p.get("project") or "") for p in data.get("projects", [])}
        rec = svc.registry.get(filter_project)
        if rec is not None and rec.project in visible_slugs:
            data["enriched"] = build_project_graph(
                svc,
                rec,
                include_legacy=bool(payload.get("include_legacy", False)),
                include_assets=bool(payload.get("include_assets", True)),
                visibility_filter=svc.visibility_filter(principal),
            )
    return ServiceResponse(200, True, data)


def handle_docs_tree(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    target, prefix = str(payload.get("target") or ""), str(payload.get("prefix") or "")
    rel_prefix = svc.resolve_doc_path(target, prefix, prefix=True) if (target or prefix) else ""
    decision = svc.guard_chain.evaluate(
        GuardRequest(action="docs_tree", principal=principal, target=target, rel_path=rel_prefix, payload=payload),
        svc.make_ctx(),
    )
    if not decision.allow:
        return ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )
    include_legacy = bool(payload.get("include_legacy", False))
    vis = svc.visibility_filter(principal)
    files: list[str] = []
    for rel in svc.storage.list_files(rel_prefix):
        meta = svc.storage.read_document(rel).meta if rel.endswith(".md") else {}
        if not include_legacy and ("/legacy/" in rel or str(meta.get("lifecycle", "")).lower() == "legacy"):
            continue
        if vis(rel, meta):
            files.append(rel)
    return ServiceResponse(200, True, {"prefix": rel_prefix, "files": files})


def handle_docs_read(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any], *, count_view: bool = True
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    target = str(payload.get("target") or "")
    rel_path = svc.resolve_doc_path(target, payload.get("path"))
    doc = svc.storage.read_document(rel_path) if svc.storage.exists(rel_path) else None
    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="docs_read", principal=principal, target=target,
            rel_path=rel_path, payload=payload, document_meta=doc.meta if doc else {},
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        return ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )
    if doc is None:
        return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Document not found: {rel_path}")
    if (
        principal.token_role not in ("mirror", "sync")
        and not is_vault_path(doc.rel_path)
        and not svc.visibility_filter(principal)(doc.rel_path, doc.meta)
    ):
        return ServiceResponse(
            403, False, error_code="DISPATCH_ACCESS_FORBIDDEN", message=f"Not authorized to read document: {rel_path}"
        )
    try:
        data = document_view(doc, payload)
        if count_view:
            svc.activity.note_view(principal, doc, data)
        return ServiceResponse(200, True, data)
    except ValueError as exc:
        return ServiceResponse(400, False, error_code="INVALID_ARGUMENT", message=str(exc))
    except LookupError as exc:
        return ServiceResponse(404, False, error_code="HEADING_NOT_FOUND", message=str(exc))
