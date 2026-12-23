"""Cross-bot and cross-project tagged Dispatch Mailbox handlers (`_dispatch/`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from docs_gateway.core.auth import Principal
from docs_gateway.core.dispatch_policy import (
    authorize_send,
    can_ack_dispatch,
    can_see_dispatch,
    check_text_hygiene,
    reject_mirror,
    resolve_list_scope,
    validate_dispatch_uri,
)
from docs_gateway.core.dispatch_store import (
    DISPATCH_DIR_NAME,
    MAX_DISPATCH_ACK_NOTE_CHARS,
    MAX_DISPATCH_BODY_BYTES,
    MAX_DISPATCH_REFS,
    MAX_DISPATCH_TITLE_CHARS,
    MSG_ID_RE,
    VALID_DISPATCH_KINDS,
    DispatchError,
    find_dispatch_by_id,
    generate_msg_id,
    iter_all_dispatches,
    now_kst,
    parse_dispatch_doc,
    resolve_sender_identity,
)
from docs_gateway.core.frontmatter import serialize_frontmatter
from docs_gateway.core.registry import ProjectRecord

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService, ServiceResponse


def _validate_send_payload(
    svc: DocsGatewayService, principal: Principal, sender_rec: ProjectRecord | None, payload: dict[str, Any]
) -> tuple[ProjectRecord, str, str, str, list[str], str | None]:
    target_slug = str(payload.get("target_project") or payload.get("target") or "").strip()
    if not target_slug:
        raise DispatchError(400, "INVALID_TARGET", "Non-empty 'target_project' is required")
    target_rec = svc.registry.get(target_slug)
    if target_rec is None:
        raise DispatchError(404, "NOT_FOUND", f"Unknown target project: {target_slug}")
    authorize_send(principal, sender_rec, target_rec, svc.registry)

    kind = str(payload.get("kind") or "handoff").strip().lower()
    if kind not in VALID_DISPATCH_KINDS:
        raise DispatchError(400, "INVALID_DISPATCH_KIND", f"Invalid kind {kind!r}; expected handoff|request|notice|reply")
    raw_title, raw_body = payload.get("title"), payload.get("body")
    if not isinstance(raw_title, str) or not raw_title.strip() or any(c in raw_title for c in ("\r", "\n", "\x00")):
        raise DispatchError(400, "INVALID_DISPATCH_TITLE", "Single-line non-empty string 'title' is required")
    title = raw_title.strip()
    if len(title) > MAX_DISPATCH_TITLE_CHARS:
        raise DispatchError(400, "INVALID_DISPATCH_TITLE", f"Title exceeds {MAX_DISPATCH_TITLE_CHARS} characters")
    if not isinstance(raw_body, str) or not raw_body.strip() or "\x00" in raw_body:
        raise DispatchError(400, "INVALID_DISPATCH_BODY", "Non-empty UTF-8 string 'body' is required")
    if len(raw_body.encode("utf-8")) > MAX_DISPATCH_BODY_BYTES:
        raise DispatchError(400, "INVALID_DISPATCH_BODY", f"Body exceeds {MAX_DISPATCH_BODY_BYTES} bytes")
    check_text_hygiene(f"{title}\n{raw_body}", "content")

    raw_refs = payload.get("refs")
    if raw_refs is None:
        refs_in: list[Any] = []
    elif isinstance(raw_refs, list):
        refs_in = raw_refs
    else:
        raise DispatchError(400, "INVALID_DISPATCH_REF", "'refs' must be a list of wiki:// or wiki-asset:// URIs")
    if len(refs_in) > MAX_DISPATCH_REFS:
        raise DispatchError(400, "INVALID_DISPATCH_REF", f"At most {MAX_DISPATCH_REFS} refs allowed")
    refs = [validate_dispatch_uri(svc, principal, u, target_rec=target_rec) for u in refs_in]

    raw_reply = payload.get("reply_to")
    reply_to = str(raw_reply).strip() if isinstance(raw_reply, str) and raw_reply.strip() else None
    if reply_to is not None:
        if not MSG_ID_RE.match(reply_to):
            raise DispatchError(400, "INVALID_REPLY_TO", f"Malformed reply_to msg_id: {reply_to!r}")
        parent = find_dispatch_by_id(svc.storage, svc.registry, reply_to)
        if parent is None:
            raise DispatchError(404, "NOT_FOUND", f"Parent dispatch not found: {reply_to}")
        if not can_see_dispatch(svc, principal, parent[1]):
            raise DispatchError(403, "DISPATCH_ACCESS_FORBIDDEN", f"Not authorized to reply to {reply_to}")
    return target_rec, kind, title, raw_body.rstrip(), refs, reply_to


def handle_dispatch_send(svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    try:
        reject_mirror(principal)
        sender_project, sender_root, sender_rec = resolve_sender_identity(principal, svc.registry)
        target_rec, kind, title, body, refs, reply_to = _validate_send_payload(svc, principal, sender_rec, payload)
    except DispatchError as exc:
        return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc), extra=exc.extra)

    ts = now_kst(svc.clock())
    yymm, msg_id = generate_msg_id(ts, sender_project)
    rel_path = f"{sender_root}/{DISPATCH_DIR_NAME}/{yymm}/{msg_id}.md"
    meta: dict[str, Any] = {
        "schema_version": "docs-hub.v1", "project": sender_project,
        "owner_scope": sender_rec.owner_scope if sender_rec else "system",
        "tier": sender_rec.tier if sender_rec else principal.tier,
        "visibility": sender_rec.visibility if sender_rec else "shared",
        "lifecycle": "active", "doc_type": "dispatch", "msg_id": msg_id,
        "sender_principal": principal.principal_id, "sender_project": sender_project,
        "target_project": target_rec.project, "kind": kind, "status": "unread",
        "reply_to": reply_to, "refs": refs, "title": title, "created_at": ts.isoformat(),
        "checked_at": None, "checked_by": None, "ack_note": None, "ack_ref": None,
        "canonical_ref": f"wiki://{rel_path[:-3]}",
    }
    raw_md = serialize_frontmatter(meta, f"# {title}\n\n{body}\n")
    doc = svc.storage.create_text(rel_path, raw_md, commit_message=f"dispatch({principal.principal_id}->{target_rec.project}): {msg_id}")
    siyuan_sync = svc.sync_after_write(doc.rel_path)
    parsed = parse_dispatch_doc(doc, registry=svc.registry)
    assert parsed is not None
    return ServiceResponse(201, True, {**parsed, "siyuan_sync": siyuan_sync})


def handle_dispatch_list(svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    try:
        reject_mirror(principal)
        box = str(payload.get("box") or "inbox").strip().lower()
        status = str(payload.get("status") or "unread").strip().lower()
        if box not in ("inbox", "outbox", "all"):
            raise DispatchError(400, "INVALID_ARGUMENT", "box must be inbox|outbox|all")
        if status not in ("unread", "checked", "all"):
            raise DispatchError(400, "INVALID_ARGUMENT", "status must be unread|checked|all")
        try:
            limit = max(1, min(int(payload.get("limit", 50)), 200))
        except (TypeError, ValueError) as exc:
            raise DispatchError(400, "INVALID_ARGUMENT", "limit must be an integer") from exc
        req_target = str(payload.get("target") or "").strip() or None
        scope = resolve_list_scope(svc, principal, req_target)
    except DispatchError as exc:
        return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc), extra=exc.extra)

    matched: list[dict[str, Any]] = []
    for _, item in iter_all_dispatches(svc.storage, svc.registry):
        if not can_see_dispatch(svc, principal, item):
            continue
        if scope is not None:
            if box == "inbox" and item["target_project"] != scope:
                continue
            if box == "outbox" and item["sender_project"] != scope:
                continue
            if box == "all" and scope not in (item["target_project"], item["sender_project"]):
                continue
        if status != "all" and item["status"] != status:
            continue
        matched.append(item)
    trimmed = matched[:limit]
    return ServiceResponse(200, True, {"scope": scope, "box": box, "status": status, "count": len(trimmed), "total_matching": len(matched), "messages": trimmed})


def handle_dispatch_ack(svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    try:
        reject_mirror(principal)
        msg_id = str(payload.get("msg_id") or "").strip()
        if not msg_id or not MSG_ID_RE.match(msg_id):
            raise DispatchError(400, "INVALID_MSG_ID", f"Malformed msg_id: {msg_id!r}")
        raw_note = payload.get("note")
        note = None
        if raw_note is not None:
            if not isinstance(raw_note, str) or any(c in raw_note for c in ("\r", "\n", "\x00")):
                raise DispatchError(400, "INVALID_ACK_NOTE", "ack note must be a single-line string")
            note = raw_note.strip() or None
            if note and len(note) > MAX_DISPATCH_ACK_NOTE_CHARS:
                raise DispatchError(400, "INVALID_ACK_NOTE", f"ack note exceeds {MAX_DISPATCH_ACK_NOTE_CHARS} characters")
            if note:
                check_text_hygiene(note, "ack_note")
    except DispatchError as exc:
        return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc), extra=exc.extra)

    with svc.storage.write_lock:
        found = find_dispatch_by_id(svc.storage, svc.registry, msg_id)
        if found is None:
            return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Dispatch not found: {msg_id}")
        doc, parsed = found
        allowed, custom_err = can_ack_dispatch(svc, principal, parsed["target_project"])
        if not allowed:
            if custom_err is not None:
                return ServiceResponse(custom_err.status_code, False, error_code=custom_err.code, message=str(custom_err))
            return ServiceResponse(403, False, error_code="DISPATCH_ACK_FORBIDDEN", message=f"Only target {parsed['target_project']} (or its lead_bot) may acknowledge {msg_id}")
        if not can_see_dispatch(svc, principal, {**parsed, "rel_path": doc.rel_path}):
            return ServiceResponse(403, False, error_code="DISPATCH_ACK_FORBIDDEN", message="Message unavailable")
        try:
            raw_ref = payload.get("ref")
            sender_rec = svc.registry.get(parsed["sender_project"])
            ack_ref = (
                validate_dispatch_uri(svc, principal, raw_ref, target_rec=sender_rec)
                if (raw_ref is not None and str(raw_ref).strip())
                else None
            )
        except DispatchError as exc:
            return ServiceResponse(exc.status_code, False, error_code=exc.code, message=str(exc), extra=exc.extra)
        if parsed["status"] == "checked":
            return ServiceResponse(200, True, {**parsed, "already_checked": True, "siyuan_sync": "unchanged"})
        meta = dict(doc.meta)
        meta["status"] = "checked"
        meta["checked_at"] = now_kst(svc.clock()).isoformat()
        meta["checked_by"] = principal.principal_id
        meta["ack_note"] = note
        meta["ack_ref"] = ack_ref
        updated = svc.storage.write_text(
            doc.rel_path, serialize_frontmatter(meta, doc.body),
            commit_message=f"dispatch-ack({principal.principal_id}): {msg_id}",
        )
    siyuan_sync = svc.sync_after_write(updated.rel_path)
    out = parse_dispatch_doc(updated, registry=svc.registry)
    assert out is not None
    return ServiceResponse(200, True, {**out, "already_checked": False, "siyuan_sync": siyuan_sync})
