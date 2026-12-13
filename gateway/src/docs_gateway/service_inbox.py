"""Read-only `inbox_list` and streaming `inbox_download` handlers for DocsGatewayService."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from docs_gateway.core.auth import Principal
from docs_gateway.core.inbox import InboxError, inbox_download_headers
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.guards.base import GuardRequest

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService, ServiceResponse


def _resolve_inbox_project(
    svc: DocsGatewayService, target: str, principal: Principal
) -> ProjectRecord | None:
    cleaned = str(target or "").strip().strip("/")
    if not cleaned and principal.project:
        cleaned = principal.project
    if not cleaned:
        return None
    return svc.registry.get(cleaned) or svc.registry.resolve_project_for_path(cleaned)


def handle_inbox_list(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    target = str(payload.get("target") or payload.get("project") or "").strip()
    rec = _resolve_inbox_project(svc, target, principal)
    if rec is None:
        return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown project: {target}")

    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="inbox_list",
            principal=principal,
            target=rec.project,
            rel_path=f"{rec.normalized_root()}/_inbox",
            payload=payload,
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        return ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )

    raw_prefix = payload.get("prefix", "")
    if raw_prefix is None:
        prefix = ""
    elif isinstance(raw_prefix, str):
        prefix = raw_prefix
    else:
        return ServiceResponse(400, False, error_code="INVALID_PATH", message="prefix must be a string")

    raw_limit = payload.get("limit", 200)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return ServiceResponse(400, False, error_code="INVALID_ARGUMENT", message="limit must be an integer")
    else:
        limit = raw_limit

    try:
        data = svc.inbox.list_inbox(rec, prefix=prefix, limit=limit)
    except InboxError as exc:
        return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc))
    return ServiceResponse(200, True, data)


def handle_inbox_download_stream(
    svc: DocsGatewayService,
    principal: Principal,
    project: str,
    rel_path: str,
) -> tuple[ServiceResponse, Path | None, dict[str, str]]:
    from docs_gateway.service import ServiceResponse

    rec = _resolve_inbox_project(svc, project, principal)
    if rec is None:
        return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown project: {project}"), None, {}

    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="inbox_download",
            principal=principal,
            target=rec.project,
            rel_path=f"{rec.normalized_root()}/_inbox",
            payload={"path": rel_path},
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        err = ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )
        return err, None, {}

    try:
        full_path, size_bytes, content_type, content_disposition = svc.inbox.resolve_inbox_file(rec, rel_path)
    except InboxError as exc:
        return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc)), None, {}

    headers = inbox_download_headers(full_path.name, content_type, content_disposition)
    meta = {
        "project": rec.project,
        "rel_path": rel_path,
        "size_bytes": size_bytes,
        "content_type": content_type,
        "inbox_ref": f"nas-inbox://{rec.project}/{rel_path}",
    }
    return ServiceResponse(200, True, meta), full_path, headers
