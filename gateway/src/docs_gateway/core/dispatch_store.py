"""Track A _dispatch/YYMM/<msg_id>.md mailbox storage, parsing, and validation."""

from __future__ import annotations

import re
import secrets
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.core.storage import Document, StorageCore
from docs_gateway.guards.rbac_policy import own_bot_slug, resolve_dispatch_drawer_owner

KST = ZoneInfo("Asia/Seoul")
DISPATCH_DIR_NAME = "_dispatch"
VALID_DISPATCH_KINDS = frozenset({"handoff", "request", "notice", "reply"})
VALID_DISPATCH_STATUSES = frozenset({"unread", "checked"})
MAX_DISPATCH_TITLE_CHARS = 200
MAX_DISPATCH_BODY_BYTES = 16 * 1024
MAX_DISPATCH_REFS = 20
MAX_DISPATCH_ACK_NOTE_CHARS = 500
MSG_ID_RE = re.compile(r"^\d{6}-\d{6}-[A-Za-z0-9_.-]+-[0-9a-f]{6}\Z")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class DispatchError(ValueError):
    """Structured error raised by dispatch mailbox validation or RBAC checks."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.extra = extra or {}


def now_kst(raw: datetime) -> datetime:
    return raw.replace(tzinfo=KST) if raw.tzinfo is None else raw.astimezone(KST)


def resolve_sender_identity(
    principal: Principal, registry: ProjectRegistry
) -> tuple[str, str, ProjectRecord | None]:
    """Return (sender_project, sender_root, sender_rec) for a dispatch sender."""
    if principal.tier == "owner":
        return "owner", "_bots/owner", None
    if principal.tier == "bot":
        bot_slug = own_bot_slug(principal)
        if not bot_slug:
            raise DispatchError(403, "DISPATCH_FORBIDDEN", "Invalid bot principal_id for dispatch")
        rec = registry.get(bot_slug)
        root = rec.normalized_root() if rec is not None else f"_bots/{bot_slug}"
        return bot_slug, root, rec
    if principal.tier in ("project", "infra"):
        if principal.project:
            rec = registry.get(principal.project)
            if rec is None:
                raise DispatchError(403, "UNKNOWN_SENDER_PROJECT", f"Unknown sender project: {principal.project}")
            return rec.project, rec.normalized_root(), rec
        if principal.tier == "infra":
            rec = registry.get("infra")
            if rec is not None:
                return rec.project, rec.normalized_root(), rec
            slug = _SAFE_SLUG_RE.sub("-", principal.principal_id.split(":", 1)[-1]).strip("-") or "infra"
            return slug, f"_ops/{slug}", None
    raise DispatchError(403, "DISPATCH_FORBIDDEN", f"Principal tier {principal.tier!r} cannot send dispatches")


def generate_msg_id(ts_kst: datetime, sender_slug: str) -> tuple[str, str]:
    """Return (YYMM, sortable unique msg_id) for Track A _dispatch storage."""
    clean_slug = _SAFE_SLUG_RE.sub("-", sender_slug.strip()).strip("-") or "sender"
    yymm = ts_kst.strftime("%y%m")
    stamp = ts_kst.strftime("%y%m%d-%H%M%S")
    return yymm, f"{stamp}-{clean_slug}-{secrets.token_hex(3)}"


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _extract_title_from_body(body: str, fallback: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip() or fallback
    return fallback


def parse_dispatch_doc(doc: Document, *, registry: ProjectRegistry | None = None) -> dict[str, Any] | None:
    """Parse a _dispatch markdown Document into a normalized dispatch dict."""
    meta = doc.meta
    if str(meta.get("doc_type") or "").strip().lower() != "dispatch":
        return None
    msg_id = str(meta.get("msg_id") or "").strip()
    if not msg_id:
        return None
    sender_project = str(meta.get("sender_project") or meta.get("project") or "")
    if registry is not None:
        drawer_owner = resolve_dispatch_drawer_owner(doc.rel_path, registry)
        if not drawer_owner or sender_project != drawer_owner:
            return None
    title = str(meta.get("title") or "").strip() or _extract_title_from_body(doc.body, msg_id)
    return {
        "msg_id": msg_id,
        "rel_path": doc.rel_path,
        "canonical_ref": f"wiki://{doc.rel_path[:-3]}" if doc.rel_path.endswith(".md") else f"wiki://{doc.rel_path}",
        "sender_principal": str(meta.get("sender_principal") or ""),
        "sender_project": sender_project,
        "target_project": str(meta.get("target_project") or ""),
        "kind": str(meta.get("kind") or "handoff"),
        "status": str(meta.get("status") or "unread"),
        "reply_to": str(meta["reply_to"]).strip() if meta.get("reply_to") else None,
        "refs": _as_str_list(meta.get("refs")),
        "title": title,
        "body": doc.body,
        "created_at": str(meta.get("created_at") or ""),
        "checked_at": str(meta["checked_at"]).strip() if meta.get("checked_at") else None,
        "checked_by": str(meta["checked_by"]).strip() if meta.get("checked_by") else None,
        "ack_note": str(meta["ack_note"]).strip() if meta.get("ack_note") else None,
        "ack_ref": str(meta["ack_ref"]).strip() if meta.get("ack_ref") else None,
        "sha256": doc.sha256,
    }


def _collect_dispatch_paths(storage: StorageCore, registry: ProjectRegistry) -> list[str]:
    seen: set[str] = set()
    paths: list[str] = []

    def _add(rel: str) -> None:
        if rel not in seen and f"/{DISPATCH_DIR_NAME}/" in f"/{rel}":
            seen.add(rel)
            paths.append(rel)

    for rec in registry.all_projects():
        for rel in storage.list_files(f"{rec.normalized_root()}/{DISPATCH_DIR_NAME}", suffix=".md"):
            _add(rel)
    for area in ("_bots", "_ops"):
        for rel in storage.list_files(area, suffix=".md"):
            _add(rel)
    return paths


def iter_all_dispatches(
    storage: StorageCore, registry: ProjectRegistry
) -> list[tuple[Document, dict[str, Any]]]:
    """Scan all sender-owned _dispatch/ drawers and return parsed dispatch records."""
    items: list[tuple[Document, dict[str, Any]]] = []
    for rel in _collect_dispatch_paths(storage, registry):
        try:
            doc = storage.read_document(rel)
        except OSError:
            continue
        parsed = parse_dispatch_doc(doc, registry=registry)
        if parsed is not None:
            items.append((doc, parsed))
    items.sort(key=lambda pair: (pair[1]["created_at"], pair[1]["msg_id"]), reverse=True)
    return items


def find_dispatch_by_id(
    storage: StorageCore, registry: ProjectRegistry, msg_id: str
) -> tuple[Document, dict[str, Any]] | None:
    """Locate a dispatch document by its unique msg_id across all sender drawers."""
    clean_id = str(msg_id or "").strip()
    if not MSG_ID_RE.match(clean_id):
        return None
    suffix = f"/{clean_id}.md"
    for rel in _collect_dispatch_paths(storage, registry):
        if rel.endswith(suffix):
            doc = storage.read_document(rel)
            parsed = parse_dispatch_doc(doc, registry=registry)
            if parsed is not None and parsed["msg_id"] == clean_id:
                return doc, parsed
    return None
