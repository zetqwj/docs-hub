"""Asset upload, list, and download handlers for DocsGatewayService."""

from __future__ import annotations

import base64
import binascii
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from docs_gateway.core.assets import AssetError, asset_download_headers, validate_asset_filename
from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.core.storage import PathContainmentError
from docs_gateway.guards.base import GuardRequest

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService, ServiceResponse


def _resolve_asset_project(svc: DocsGatewayService, target: str) -> ProjectRecord | None:
    cleaned = str(target or "").strip().strip("/")
    if not cleaned:
        return None
    return svc.registry.get(cleaned) or svc.registry.resolve_project_for_path(cleaned)


def handle_asset_upload_precheck(
    svc: DocsGatewayService,
    principal: Principal,
    project: str,
    *,
    filename: str | None = None,
    size_bytes: int | None = None,
) -> tuple[ProjectRecord | None, ServiceResponse | None]:
    from docs_gateway.service import ServiceResponse

    rec = _resolve_asset_project(svc, project)
    if rec is None:
        return None, ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown project: {project}")

    rel_path = f"{rec.normalized_root()}/_assets/asset"
    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="asset_upload",
            principal=principal,
            target=rec.project,
            rel_path=rel_path,
            payload={"filename": filename or "", "size_bytes": size_bytes or 0},
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        return None, ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )
    if filename is not None:
        try:
            validate_asset_filename(filename)
        except AssetError as exc:
            return None, ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc))
    return rec, None


def handle_asset_upload_stream(
    svc: DocsGatewayService,
    principal: Principal,
    project: str,
    *,
    filename: str,
    stream: BinaryIO,
    expected_length: int,
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    rec, err = handle_asset_upload_precheck(svc, principal, project, filename=filename, size_bytes=expected_length)
    if err is not None or rec is None:
        assert err is not None
        return err

    try:
        entry, created = svc.assets.upload_from_stream(
            rec, filename, stream, expected_length=expected_length, uploaded_by=principal.principal_id
        )
    except AssetError as exc:
        return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc))
    except PathContainmentError as exc:
        return ServiceResponse(400, False, error_code="INVALID_ASSET_FILENAME", message=str(exc))

    return ServiceResponse(201 if created else 200, True, {**entry, "created": created, "idempotent": not created})


def handle_asset_upload(
    svc: DocsGatewayService,
    principal: Principal,
    project: str,
    *,
    filename: str,
    data: bytes,
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    rec, err = handle_asset_upload_precheck(svc, principal, project, filename=filename, size_bytes=len(data))
    if err is not None or rec is None:
        assert err is not None
        return err

    try:
        entry, created = svc.assets.upload(rec, filename, data, uploaded_by=principal.principal_id)
    except AssetError as exc:
        return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc))
    except PathContainmentError as exc:
        return ServiceResponse(400, False, error_code="INVALID_ASSET_FILENAME", message=str(exc))

    return ServiceResponse(201 if created else 200, True, {**entry, "created": created, "idempotent": not created})


def handle_asset_upload_json(
    svc: DocsGatewayService,
    principal: Principal,
    project: str,
    payload: dict[str, Any],
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    filename = str(payload.get("filename") or "").strip()
    _, err = handle_asset_upload_precheck(svc, principal, project, filename=filename)
    if err is not None:
        return err
    raw_b64 = payload.get("content_base64")
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        return ServiceResponse(
            400, False, error_code="INVALID_ASSET_CONTENT", message="Non-empty string 'content_base64' required"
        )
    max_json_raw = min(svc.assets.max_asset_bytes, svc.assets.max_json_asset_bytes)
    if len(raw_b64.strip()) > (max_json_raw * 4) // 3 + 4:
        return ServiceResponse(
            413, False, error_code="ASSET_TOO_LARGE",
            message=f"JSON base64 upload exceeds limit of {max_json_raw} bytes; use application/octet-stream streaming",
        )
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        return ServiceResponse(400, False, error_code="INVALID_BASE64", message=f"Invalid base64 payload: {exc}")
    if len(data) > max_json_raw:
        return ServiceResponse(
            413, False, error_code="ASSET_TOO_LARGE",
            message=f"JSON base64 upload size {len(data)} exceeds limit of {max_json_raw} bytes; use application/octet-stream streaming",
        )
    return handle_asset_upload(svc, principal, project, filename=filename, data=data)


def handle_asset_list(
    svc: DocsGatewayService,
    principal: Principal,
    payload: dict[str, Any],
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    target = str(payload.get("target") or payload.get("project") or "").strip()
    rec = _resolve_asset_project(svc, target)
    if rec is None:
        return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown project: {target}")

    rel_path = f"{rec.normalized_root()}/_assets/MANIFEST.json"
    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="asset_list",
            principal=principal,
            target=rec.project,
            rel_path=rel_path,
            payload=payload,
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        return ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )
    assets = svc.assets.list_assets(rec)
    return ServiceResponse(200, True, {"project": rec.project, "count": len(assets), "assets": assets})


def handle_asset_download_stream(
    svc: DocsGatewayService,
    principal: Principal,
    project: str,
    filename: str,
) -> tuple[ServiceResponse, Path | None, dict[str, str]]:
    from docs_gateway.service import ServiceResponse

    rec = _resolve_asset_project(svc, project)
    if rec is None:
        return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown project: {project}"), None, {}

    rel_path = f"{rec.normalized_root()}/_assets/asset"
    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="asset_download",
            principal=principal,
            target=rec.project,
            rel_path=rel_path,
            payload={"filename": filename},
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        err = ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )
        return err, None, {}

    try:
        entry, full_path = svc.assets.locate_asset(rec, filename)
    except AssetError as exc:
        return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc)), None, {}
    except PathContainmentError as exc:
        return ServiceResponse(400, False, error_code="INVALID_ASSET_FILENAME", message=str(exc)), None, {}

    headers = asset_download_headers(entry["filename"], str(entry.get("content_type") or "application/octet-stream"))
    return ServiceResponse(200, True, entry), full_path, headers


def handle_asset_download(
    svc: DocsGatewayService,
    principal: Principal,
    project: str,
    filename: str,
) -> tuple[ServiceResponse, bytes | None, dict[str, str]]:
    resp, full_path, headers = handle_asset_download_stream(svc, principal, project, filename)
    if not resp.ok or full_path is None:
        return resp, None, {}
    return resp, full_path.read_bytes(), headers
