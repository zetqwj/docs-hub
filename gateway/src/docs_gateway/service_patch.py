"""Atomic partial Markdown edit handler (`docs_patch`) for DocsGatewayService."""

from __future__ import annotations

from docs_gateway.core.conflict import build_conflict_details

from typing import TYPE_CHECKING, Any

from docs_gateway.core.auth import Principal
from docs_gateway.core.frontmatter import parse_frontmatter
from docs_gateway.core.knowledge import render_knowledge_map, resolve_knowledge_scope_root
from docs_gateway.core.storage import Document, Sha256MismatchError
from docs_gateway.guards.base import GuardRequest

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService, ServiceResponse


def _parse_patch_edits(payload: dict[str, Any]) -> tuple[list[tuple[str, str]] | None, str]:
    """Validate and extract ordered (old_text, new_text) pairs from payload."""
    has_single = "old_text" in payload or "new_text" in payload
    has_multi = "edits" in payload
    if has_single == has_multi:
        return None, "Provide either (old_text, new_text) or non-empty edits list, not both or neither"
    if has_single:
        old_text = payload.get("old_text")
        new_text = payload.get("new_text")
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            return None, "Single patch requires non-empty string old_text and string new_text"
        return [(old_text, new_text)], ""

    edits_raw = payload.get("edits")
    if not isinstance(edits_raw, list) or not edits_raw:
        return None, "edits must be a non-empty list of {old_text, new_text} objects"
    parsed: list[tuple[str, str]] = []
    for idx, item in enumerate(edits_raw):
        if not isinstance(item, dict):
            return None, f"edits[{idx}] must be an object with old_text and new_text"
        old_text = item.get("old_text")
        new_text = item.get("new_text")
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            return None, f"edits[{idx}] requires non-empty string old_text and string new_text"
        parsed.append((old_text, new_text))
    return parsed, ""


def _apply_edits_in_memory(
    rel_path: str, raw: str, edits: list[tuple[str, str]]
) -> tuple[str | None, ServiceResponse | None]:
    """Apply ordered unique string replacements in memory; return error on miss or ambiguity."""
    from docs_gateway.service import ServiceResponse

    patched = raw
    for idx, (old_text, new_text) in enumerate(edits):
        count = patched.count(old_text)
        if count == 0:
            return None, ServiceResponse(
                409,
                False,
                error_code="PATCH_TARGET_NOT_FOUND",
                message=f"Edit #{idx} old_text not found in {rel_path}",
                extra={"edit_index": idx},
            )
        if count > 1:
            return None, ServiceResponse(
                409,
                False,
                error_code="PATCH_TARGET_AMBIGUOUS",
                message=f"Edit #{idx} old_text matched {count} times in {rel_path}; must match uniquely",
                extra={"edit_index": idx, "match_count": count},
            )
        patched = patched.replace(old_text, new_text, 1)
    return patched, None


def _evaluate_patch_guards(
    svc: DocsGatewayService,
    principal: Principal,
    target: str,
    rel_path: str,
    payload: dict[str, Any],
    *,
    document_meta: dict[str, Any],
    incoming_meta: dict[str, Any],
    markdown: str,
) -> ServiceResponse | None:
    from docs_gateway.service import ServiceResponse

    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="docs_update",
            principal=principal,
            target=target,
            rel_path=rel_path,
            payload={**payload, "markdown": markdown},
            document_meta=document_meta,
            incoming_meta=incoming_meta,
        ),
        svc.make_ctx(),
    )
    if decision.allow:
        return None
    return ServiceResponse(
        decision.status_code,
        False,
        error_code=decision.code,
        message=decision.message,
        extra=decision.extra,
    )


def _commit_patch_locked(
    svc: DocsGatewayService,
    principal: Principal,
    target: str,
    rel_path: str,
    payload: dict[str, Any],
    expected_sha: str,
    edits: list[tuple[str, str]],
) -> tuple[Document | None, ServiceResponse | None]:
    """Read, guard, patch in memory, re-guard, and atomically commit under write_lock."""
    from docs_gateway.service import ServiceResponse

    with svc.storage.write_lock:
        if not svc.storage.exists(rel_path):
            pre_missing = _evaluate_patch_guards(
                svc, principal, target, rel_path, payload, document_meta={}, incoming_meta={}, markdown=""
            )
            if pre_missing is not None and pre_missing.status_code == 403:
                return None, pre_missing
            return None, ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Document not found: {rel_path}")

        existing_doc = svc.storage.read_document(rel_path)
        pre_err = _evaluate_patch_guards(
            svc, principal, target, rel_path, payload,
            document_meta=existing_doc.meta, incoming_meta=existing_doc.meta, markdown=existing_doc.raw,
        )
        if pre_err is not None:
            return None, pre_err

        if existing_doc.sha256 != expected_sha:
            return None, ServiceResponse(
                409, False, error_code="SHA256_MISMATCH",
                message="Document changed concurrently; expected_sha256 mismatch",
                extra={"actual_sha256": existing_doc.sha256, "conflict_details": build_conflict_details(
                    rel_path, expected_sha, existing_doc, edits=edits,
                )},
            )

        patched_raw, apply_err = _apply_edits_in_memory(rel_path, existing_doc.raw, edits)
        if apply_err is not None or patched_raw is None:
            assert apply_err is not None
            return None, apply_err

        patched_meta, _ = parse_frontmatter(patched_raw)
        post_err = _evaluate_patch_guards(
            svc, principal, target, rel_path, payload,
            document_meta=existing_doc.meta, incoming_meta=patched_meta, markdown=patched_raw,
        )
        if post_err is not None:
            return None, post_err

        try:
            doc = svc.storage.update_text(
                rel_path, patched_raw, expected_sha256=expected_sha,
                commit_message=f"patch({principal.principal_id}): {rel_path}",
            )
        except Sha256MismatchError as exc:
            return None, ServiceResponse(
                409, False, error_code="SHA256_MISMATCH", message=str(exc),
                extra={"actual_sha256": exc.actual_sha256},
            )
        return doc, None


def handle_docs_patch(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    """Atomically apply one or more exact string patches with optimistic SHA256 locking."""
    from docs_gateway.service import ServiceResponse

    raw_path = payload.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return ServiceResponse(400, False, error_code="INVALID_PATH", message="Non-empty string 'path' is required")
    raw_sha = payload.get("expected_sha256")
    if not isinstance(raw_sha, str) or not raw_sha.strip():
        return ServiceResponse(
            400, False, error_code="EXPECTED_SHA256_REQUIRED", message="Non-empty 'expected_sha256' is required"
        )
    edits, edit_err = _parse_patch_edits(payload)
    if edits is None:
        return ServiceResponse(400, False, error_code="INVALID_PATCH", message=edit_err)

    target = str(payload.get("target") or "")
    rel_path = svc.resolve_doc_path(target, raw_path)
    doc, err = _commit_patch_locked(svc, principal, target, rel_path, payload, raw_sha.strip(), edits)
    if err is not None or doc is None:
        assert err is not None
        return err

    siyuan_sync = svc.sync_after_write(doc.rel_path)
    res_data: dict[str, Any] = {
        "rel_path": doc.rel_path,
        "sha256": doc.sha256,
        "edits_applied": len(edits),
        "siyuan_sync": siyuan_sync,
    }
    if (k_scope := resolve_knowledge_scope_root(doc.rel_path, svc.registry)) is not None:
        with svc.storage.write_lock:
            k_map = render_knowledge_map(svc.storage, svc.registry, k_scope, clock=svc.clock)
        svc.sync_after_write(k_map.rel_path)
        res_data["knowledge_map_path"] = k_map.rel_path
    return ServiceResponse(200, True, res_data)
