"""Owner-only /dash data builders and HTTP route dispatcher."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, unquote

from docs_gateway.core.asset_validation import (
    HTML_EXTENSIONS, IMAGE_EXTENSIONS, AssetError, asset_download_headers,
)
from docs_gateway.core.graph_colors import build_project_graph
from docs_gateway.core.knowledge import collect_active_knowledge_docs, extract_h2_sections
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.core.storage import PathContainmentError
from docs_gateway.core.version import hub_version_info
from docs_gateway.server.dashboard_dispatch import build_project_dispatch_payload, count_unread_dispatches_by_project
from docs_gateway.server.dashboard_html import render_fleet_overview_html, render_project_detail_html

if TYPE_CHECKING:
    from docs_gateway.server.approval_ui import OwnerUIHandler
    from docs_gateway.service import DocsGatewayService

DASH_HTML_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'self'; frame-src 'self'; frame-ancestors 'none'"
)
DASH_HTML_HEADERS: dict[str, str] = {
    "Content-Security-Policy": DASH_HTML_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
DASH_JSON_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

_DASH_ROOT_RE = re.compile(r"^/dash/?$")
_DASH_OVERVIEW_API_RE = re.compile(r"^/dash/api/overview$")
_DASH_DETAIL_API_RE = re.compile(r"^/dash/api/projects/([A-Za-z0-9_.-]+)/detail$")
_DASH_DISPATCH_API_RE = re.compile(r"^/dash/api/projects/([A-Za-z0-9_.-]+)/dispatch$")
_DASH_GRAPH_API_RE = re.compile(r"^/dash/api/projects/([A-Za-z0-9_.-]+)/graph$")
_DASH_ASSET_API_RE = re.compile(r"^/dash/api/projects/([A-Za-z0-9_.-]+)/assets/(.+)$")
_DASH_PROJECT_HTML_RE = re.compile(r"^/dash/([A-Za-z0-9_.-]+)/?$")

def _parse_bool_flag(qs: dict[str, list[str]], key: str, default: bool) -> bool:
    raw = (qs.get(key) or [""])[0].strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _as_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(v).strip() for v in val if str(v).strip()]
    return [val.strip()] if isinstance(val, str) and val.strip() else []


def _asset_kind(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext == ".pdf":
        return "pdf"
    return "html" if ext in HTML_EXTENSIONS else "download"


def _build_overview_card(
    service: DocsGatewayService, rec: ProjectRecord, unread_dispatch_count: int = 0
) -> dict[str, Any]:
    root = rec.normalized_root()
    overview = service.lint.overview(rec)
    lint = service.lint.lint_project(rec)
    k_docs, _ = collect_active_knowledge_docs(service.storage, f"{root}/knowledge")
    assets = service.assets.list_assets(rec)
    head_preview = " · ".join(overview["summary_lines"][:2])
    return {
        **hub_version_info(),
        "project": rec.project, "root_path": root, "owner_scope": rec.owner_scope, "tier": rec.tier,
        "project_group": rec.project_group, "parent_project": rec.parent_project, "visibility": rec.visibility,
        "lifecycle": rec.lifecycle, "corp": rec.corp,
        "lead_bot": rec.lead_bot, "host_id": rec.host_id,
        "depends_on": list(rec.depends_on), "allow_read_from": list(rec.allow_read_from),
        "lint": {
            "ok": bool(lint.get("ok")), "skipped": bool(lint.get("skipped", False)),
            "issue_count": len(lint.get("issues", [])), "warning_count": len(lint.get("warnings", [])),
        },
        "knowledge_count": len(k_docs), "asset_count": len(assets),
        "unread_dispatch_count": unread_dispatch_count,
        "summary": head_preview[:180], "dash_url": f"/dash/{quote(rec.project, safe='')}",
    }


def build_fleet_overview(service: DocsGatewayService) -> dict[str, Any]:
    """Build fleet overview payload for GET /dash and GET /dash/api/overview."""
    unread_map = count_unread_dispatches_by_project(service)
    active_recs = [
        r for r in service.registry.all_projects()
        if r.lifecycle != "retired" and not r.normalized_root().startswith("_archive")
    ]
    cards = [_build_overview_card(service, rec, unread_map.get(rec.project, 0)) for rec in active_recs]
    return {
        "health": {
            **hub_version_info(),
            "schema_version": "docs-hub.v1",
            "supported_schemas": ["docs-hub.v1"],
            "siyuan_queue": service.siyuan_queue_stats(),
            "semantic_queue": service.semantic_queue_stats(),
            "active_projects": len(cards),
            "checked_at": service.clock().isoformat(),
        },
        "projects": cards,
    }


def _collect_knowledge_cards(service: DocsGatewayService, rec: ProjectRecord) -> list[dict[str, Any]]:
    docs, _ = collect_active_knowledge_docs(service.storage, f"{rec.normalized_root()}/knowledge")
    items: list[dict[str, Any]] = []
    for doc in docs:
        sections = extract_h2_sections(doc.body)
        sgmo: dict[str, str] = {}
        for key in ("situation", "goal", "method", "outcome"):
            val = next((v for h, v in sections.items() if h.startswith(key)), "")
            if val:
                cleaned = re.sub(r"\s+", " ", val).strip()
                sgmo[key] = cleaned[:160] + ("..." if len(cleaned) > 160 else "")
        title = next((ln.lstrip("# ").strip() for ln in doc.body.splitlines() if ln.startswith("#")), doc.rel_path)
        items.append({
            "rel_path": doc.rel_path, "canonical_ref": f"wiki://{doc.rel_path[:-3]}", "title": title,
            "doc_type": str(doc.meta.get("doc_type") or "").strip().lower(),
            "confidence": str(doc.meta.get("confidence") or "").strip().lower(),
            "tags": _as_str_list(doc.meta.get("tags")) or _as_str_list(doc.meta.get("pattern_tags")),
            "summary": str(doc.meta.get("summary") or "").strip() or next((ln.strip() for ln in doc.body.splitlines() if ln.strip() and not ln.startswith("#")), ""),
            "sgmo": sgmo, "sources": _as_str_list(doc.meta.get("sources")),
            "related": _as_str_list(doc.meta.get("related")), "updated": str(doc.meta.get("updated") or ""),
        })
    return items


def build_project_detail(service: DocsGatewayService, rec: ProjectRecord) -> dict[str, Any]:
    """Build full 4-tab project detail payload for GET /dash/<project> & API."""
    root = rec.normalized_root()
    overview = service.lint.overview(rec)
    lint = service.lint.lint_project(rec)
    assets = [
        {
            **entry,
            "ext": Path(str(entry.get("filename") or "")).suffix.lower(),
            "kind": _asset_kind(str(entry.get("filename") or "")),
            "url": f"/dash/api/projects/{quote(rec.project, safe='')}/assets/{quote(str(entry.get('filename') or ''), safe='')}",
        }
        for entry in service.assets.list_assets(rec)
    ]
    return {
        **hub_version_info(),
        "project": rec.project, "root_path": root, "owner_scope": rec.owner_scope, "tier": rec.tier,
        "project_group": rec.project_group, "parent_project": rec.parent_project, "visibility": rec.visibility,
        "lifecycle": rec.lifecycle, "corp": rec.corp, "schema_version": rec.schema_version,
        "lead_bot": rec.lead_bot, "host_id": rec.host_id,
        "depends_on": list(rec.depends_on), "allow_read_from": list(rec.allow_read_from),
        "overview": overview,
        "lint": {
            "ok": bool(lint.get("ok")), "issue_count": len(lint.get("issues", [])),
            "warning_count": len(lint.get("warnings", [])),
            "issues": lint.get("issues", []), "warnings": lint.get("warnings", []),
        },
        "knowledge_nodes": _collect_knowledge_cards(service, rec),
        "assets": assets,
        "dispatch": build_project_dispatch_payload(service, rec),
    }


def _send_dash_error(handler: OwnerUIHandler, status: int, code: str, message: str) -> None:
    handler._send_json(status, {"ok": False, "error": {"code": code, "message": message}}, extra_headers=DASH_JSON_HEADERS)


def _serve_owner_asset(handler: OwnerUIHandler, project: str, filename: str) -> None:
    rec = handler.service.registry.get(project)
    if rec is None:
        _send_dash_error(handler, 404, "NOT_FOUND", f"Unknown project: {project}")
        return
    try:
        entry, file_path = handler.service.assets.locate_asset(rec, filename)
    except AssetError as exc:
        _send_dash_error(handler, exc.status_code, exc.code, str(exc))
        return
    except PathContainmentError as exc:
        _send_dash_error(handler, 400, "INVALID_ASSET_FILENAME", str(exc))
        return
    headers = asset_download_headers(entry["filename"], str(entry.get("content_type") or "application/octet-stream"))
    headers["Referrer-Policy"] = "no-referrer"
    handler._send_file(200, file_path, headers)


def dispatch_dashboard_get(handler: OwnerUIHandler, path: str, query: str) -> None:
    """Handle all authenticated owner GET /dash* routes."""
    service = handler.service
    if _DASH_ROOT_RE.match(path):
        handler._send_html(200, render_fleet_overview_html(build_fleet_overview(service)), extra_headers=DASH_HTML_HEADERS)
        return
    if _DASH_OVERVIEW_API_RE.match(path):
        handler._send_json(200, {"ok": True, "data": build_fleet_overview(service)}, extra_headers=DASH_JSON_HEADERS)
        return
    if (m := _DASH_DETAIL_API_RE.match(path)) is not None:
        rec = service.registry.get(m.group(1))
        if rec is None:
            _send_dash_error(handler, 404, "NOT_FOUND", f"Unknown project: {m.group(1)}")
            return
        handler._send_json(200, {"ok": True, "data": build_project_detail(service, rec)}, extra_headers=DASH_JSON_HEADERS)
        return
    if (m := _DASH_DISPATCH_API_RE.match(path)) is not None:
        rec = service.registry.get(m.group(1))
        if rec is None:
            _send_dash_error(handler, 404, "NOT_FOUND", f"Unknown project: {m.group(1)}")
            return
        handler._send_json(200, {"ok": True, "data": build_project_dispatch_payload(service, rec)}, extra_headers=DASH_JSON_HEADERS)
        return
    if (m := _DASH_GRAPH_API_RE.match(path)) is not None:
        rec = service.registry.get(m.group(1))
        if rec is None:
            _send_dash_error(handler, 404, "NOT_FOUND", f"Unknown project: {m.group(1)}")
            return
        qs = parse_qs(query)
        graph = build_project_graph(
            service, rec,
            include_legacy=_parse_bool_flag(qs, "include_legacy", False),
            include_assets=_parse_bool_flag(qs, "include_assets", True),
        )
        handler._send_json(200, {"ok": True, "data": graph}, extra_headers=DASH_JSON_HEADERS)
        return
    if (m := _DASH_ASSET_API_RE.match(path)) is not None:
        _serve_owner_asset(handler, m.group(1), unquote(m.group(2)))
        return
    if (m := _DASH_PROJECT_HTML_RE.match(path)) is not None and m.group(1) != "api":
        rec = service.registry.get(m.group(1))
        if rec is None:
            _send_dash_error(handler, 404, "NOT_FOUND", f"Unknown project: {m.group(1)}")
            return
        handler._send_html(200, render_project_detail_html(build_project_detail(service, rec)), extra_headers=DASH_HTML_HEADERS)
        return
    _send_dash_error(handler, 404, "NOT_FOUND", f"Unknown dashboard route: {path}")
