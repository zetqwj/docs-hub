"""Write-side tool handlers (create, update, append, mirror) for DocsGatewayService."""

from __future__ import annotations

from docs_gateway.core.conflict import build_conflict_details

from typing import TYPE_CHECKING, Any

from docs_gateway.core.auth import Principal
from docs_gateway.core.frontmatter import parse_frontmatter, serialize_frontmatter
from docs_gateway.core.knowledge import render_knowledge_map, resolve_knowledge_scope_root
from docs_gateway.guards.base import GuardRequest

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService, ServiceResponse


def handle_docs_create(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    target = str(payload.get("target") or "")
    rel_path = svc.resolve_doc_path(target, payload.get("path"))
    markdown = str(payload.get("markdown", ""))
    incoming_meta, _ = parse_frontmatter(markdown)
    existing_meta = svc.storage.read_document(rel_path).meta if svc.storage.exists(rel_path) else {}
    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="docs_create",
            principal=principal,
            target=target,
            rel_path=rel_path,
            payload=payload,
            document_meta=existing_meta,
            incoming_meta=incoming_meta,
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        return ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )
    try:
        doc = svc.storage.create_text(
            rel_path, markdown, commit_message=f"create({principal.principal_id}): {rel_path}"
        )
    except FileExistsError:
        return ServiceResponse(409, False, error_code="ALREADY_EXISTS", message=f"Document exists: {rel_path}")
    siyuan_sync = svc.sync_after_write(doc.rel_path, refresh_indexes=True)
    res_data: dict[str, Any] = {"rel_path": doc.rel_path, "sha256": doc.sha256, "siyuan_sync": siyuan_sync}
    if (k_scope := resolve_knowledge_scope_root(doc.rel_path, svc.registry)) is not None:
        with svc.storage.write_lock:
            k_map = render_knowledge_map(svc.storage, svc.registry, k_scope, clock=svc.clock)
        svc.sync_after_write(k_map.rel_path)
        res_data["knowledge_map_path"] = k_map.rel_path
    return ServiceResponse(201, True, res_data)


def handle_docs_update(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    return _edit(svc, principal, payload, append=False)


def handle_docs_append(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    return _edit(svc, principal, payload, append=True)


def _edit(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any], *, append: bool
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    target = str(payload.get("target") or "")
    rel = svc.resolve_doc_path(target, payload.get("path"))
    text = payload.get("markdown")
    if not isinstance(text, str) or (append and not text):
        return ServiceResponse(400, False, error_code="INVALID_CONTENT", message="Expected Markdown text")
    action = "docs_append" if append else "docs_update"
    with svc.storage.write_lock:
        current = svc.storage.read_document(rel) if svc.storage.exists(rel) else None
        before = current.meta if current else {}
        markdown = current.raw + text if append and current else text
        after, _ = parse_frontmatter(markdown)
        decision = svc.guard_chain.evaluate(
            GuardRequest(
                action=action, principal=principal, target=target, rel_path=rel,
                payload={**payload, "markdown": markdown}, document_meta=before, incoming_meta=after,
            ), svc.make_ctx(),
        )
        if not decision.allow:
            return ServiceResponse(
                decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
            )
        if current is None:
            return ServiceResponse(404, False, error_code="NOT_FOUND", message="Document not found")
        if append and before != after:
            return ServiceResponse(400, False, error_code="METADATA_CHANGE", message="Append cannot change metadata")
        expected = payload.get("expected_sha256")
        if expected and str(expected).strip() != current.sha256:
            return ServiceResponse(
                409, False, error_code="SHA256_MISMATCH", message="Document changed concurrently",
                extra={"actual_sha256": current.sha256, "conflict_details": build_conflict_details(
                    rel, str(expected), current, proposed_markdown=markdown,
                )},
            )
        doc = svc.storage.write_text(rel, markdown, commit_message=f"{action}: {rel}")
    data = {"rel_path": rel, "sha256": doc.sha256, "siyuan_sync": svc.sync_after_write(rel)}
    if (scope := resolve_knowledge_scope_root(rel, svc.registry)) is not None:
        with svc.storage.write_lock:
            index = render_knowledge_map(svc.storage, svc.registry, scope, clock=svc.clock)
        svc.sync_after_write(index.rel_path)
        data["knowledge_map_path"] = index.rel_path
    return ServiceResponse(200, True, data)


def handle_mirror_push(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    with svc.storage.write_lock:
        return _mirror_locked(svc, principal, payload)


def _mirror_locked(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    target = str(payload.get("target") or "")
    rel_path = svc.resolve_doc_path(target, payload.get("path"))
    markdown = str(payload.get("markdown", ""))
    incoming_meta, body = parse_frontmatter(markdown)
    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="mirror_push",
            document_meta=svc.storage.read_document(rel_path).meta if svc.storage.exists(rel_path) else {},
            principal=principal,
            target=target,
            rel_path=rel_path,
            payload=payload,
            incoming_meta=incoming_meta,
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        return ServiceResponse(decision.status_code, False, error_code=decision.code, message=decision.message)
    mode = str(payload.get("source_mode") or incoming_meta.get("source_mode") or "mirror_readonly")
    if mode not in ("mirror_readonly", "sync_readonly"):
        mode = "mirror_readonly"
    meta = dict(incoming_meta)
    meta.setdefault("schema_version", "docs-hub.v1")
    meta["source_mode"] = mode
    if payload.get("source_sha256"):
        meta["source_sha256"] = str(payload["source_sha256"])
    raw = serialize_frontmatter(meta, body)
    doc = svc.storage.write_text(rel_path, raw, commit_message=f"mirror_push({principal.principal_id}): {rel_path}")
    siyuan_sync = svc.sync_after_write(doc.rel_path)
    return ServiceResponse(200, True, {"rel_path": doc.rel_path, "sha256": doc.sha256, "source_mode": mode, "siyuan_sync": siyuan_sync})
