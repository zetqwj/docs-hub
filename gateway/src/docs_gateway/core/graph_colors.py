"""color-coded project knowledge graph builder (wiki:// and wiki-asset://)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import quote

from docs_gateway.core.asset_validation import extract_asset_refs
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.core.storage import Document

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService

LEGACY_COLOR = "#CBD5E1"
DEFAULT_DOC_COLOR = "#0284C7"

DOC_TYPE_COLORS: dict[str, str] = {
    "guide": "#2563EB",
    "status": "#0D9488",
    "concept": "#1D4ED8",
    "entity": "#16A34A",
    "knowhow": "#7C3AED",
    "decision": "#EA580C",
    "workspace": "#0284C7",
    "index": "#0284C7",
    "handoff": "#0284C7",
    "other": "#0284C7",
    "asset": "#DB2777",
}

GRAPH_LEGEND: tuple[dict[str, Any], ...] = (
    {"key": "guide", "label": "Guide", "color": "#2563EB", "dashed": False},
    {"key": "status", "label": "Overview", "color": "#0D9488", "dashed": False},
    {"key": "concept", "label": "Concept", "color": "#1D4ED8", "dashed": False},
    {"key": "entity", "label": "Entity", "color": "#16A34A", "dashed": False},
    {"key": "knowhow", "label": "Know-how", "color": "#7C3AED", "dashed": False},
    {"key": "decision", "label": "Decision", "color": "#EA580C", "dashed": False},
    {"key": "workspace", "label": "Workspace / Other", "color": "#0284C7", "dashed": False},
    {"key": "asset", "label": "Asset (_assets)", "color": "#DB2777", "dashed": False},
    {"key": "legacy", "label": "Legacy (legacy)", "color": "#CBD5E1", "dashed": True},
)

_WIKI_LINK_RE = re.compile(r"\[\[wiki://([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_PLAIN_WIKI_RE = re.compile(r"(?<![A-Za-z0-9_-])wiki://([^\s`<>\"'()\[\]{}]+)")


def is_legacy_doc(rel_path: str, meta: dict[str, Any]) -> bool:
    norm = f"/{rel_path.strip('/')}"
    return "/legacy/" in norm or str(meta.get("lifecycle", "")).strip().lower() == "legacy"


def resolve_node_style(doc_type: str, lifecycle: str, rel_path: str = "") -> tuple[str, bool]:
    """Return (hex_color, dashed) for a graph node."""
    norm = f"/{rel_path.strip('/')}" if rel_path else ""
    if lifecycle.strip().lower() == "legacy" or "/legacy/" in norm:
        return LEGACY_COLOR, True
    dt = doc_type.strip().lower()
    return DOC_TYPE_COLORS.get(dt, DEFAULT_DOC_COLOR), False


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _extract_title(rel_path: str, body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip()
            if title:
                return title
    return rel_path.rsplit("/", 1)[-1]


def _extract_summary(meta: dict[str, Any], body: str) -> str:
    explicit = str(meta.get("summary") or "").strip()
    if explicit:
        text = explicit
    else:
        text = next(
            (
                ln.strip().lstrip("-*> ").strip()
                for ln in body.splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ),
            "",
        )
    text = re.sub(r"\s+", " ", text).strip()
    return text[:140] + ("..." if len(text) > 140 else "")


def _extract_tags(meta: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    tags: list[str] = []
    for key in ("tags", "pattern_tags"):
        for item in _as_str_list(meta.get(key)):
            if item not in seen:
                seen.add(item)
                tags.append(item)
    return tags


def _extract_doc_wiki_targets(doc: Document) -> list[str]:
    sources_text = "\n".join([*_as_str_list(doc.meta.get("sources")), *_as_str_list(doc.meta.get("related"))])
    combined = f"{sources_text}\n{doc.body}"
    found: list[str] = []
    seen: set[str] = set()
    for pattern in (_WIKI_LINK_RE, _PLAIN_WIKI_RE):
        for match in pattern.finditer(combined):
            raw = re.sub(r"/+", "/", match.group(1).strip().rstrip(").,;:]\"'").split("#", 1)[0]).strip("/")
            if raw and raw not in seen:
                seen.add(raw)
                found.append(raw)
    return found


def _extract_doc_asset_targets(doc: Document) -> list[tuple[str, str]]:
    sources_text = "\n".join([*_as_str_list(doc.meta.get("sources")), *_as_str_list(doc.meta.get("related"))])
    return extract_asset_refs(f"{sources_text}\n{doc.body}")


def _lookup_siyuan_doc_id(service: DocsGatewayService, rel_path: str) -> str:
    if service.siyuan_sync is None:
        return ""
    try:
        state = service.siyuan_sync._get_state(rel_path)
    except Exception:
        return ""
    return str(state.get("doc_id") or "") if state else ""


def _build_doc_node(service: DocsGatewayService, rec: ProjectRecord, doc: Document) -> dict[str, Any]:
    meta = doc.meta
    legacy = is_legacy_doc(doc.rel_path, meta)
    raw_dt = str(meta.get("doc_type") or "").strip().lower()
    doc_type = raw_dt or "other"
    lifecycle = "legacy" if legacy else str(meta.get("lifecycle") or rec.lifecycle or "active").strip().lower()
    color, dashed = resolve_node_style(doc_type, lifecycle, doc.rel_path)
    confidence = str(meta.get("confidence") or "").strip().lower() if "/knowledge/" in f"/{doc.rel_path}" else ""
    canonical_ref = f"wiki://{doc.rel_path[:-3]}" if doc.rel_path.endswith(".md") else f"wiki://{doc.rel_path}"
    return {
        "id": doc.rel_path,
        "label": _extract_title(doc.rel_path, doc.body),
        "doc_type": doc_type,
        "tier": str(meta.get("tier") or rec.tier),
        "lifecycle": lifecycle,
        "confidence": confidence,
        "color": color,
        "dashed": dashed,
        "summary": _extract_summary(meta, doc.body),
        "tags": _extract_tags(meta),
        "canonical_ref": canonical_ref,
        "siyuan_doc_id": _lookup_siyuan_doc_id(service, doc.rel_path),
    }


def _build_asset_node(rec: ProjectRecord, entry: dict[str, Any]) -> dict[str, Any]:
    fname = str(entry.get("filename") or "")
    rel_path = str(entry.get("rel_path") or f"{rec.normalized_root()}/_assets/{fname}")
    ctype = str(entry.get("content_type") or "application/octet-stream")
    size_bytes = int(entry.get("size_bytes") or 0)
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    return {
        "id": rel_path,
        "label": fname,
        "doc_type": "asset",
        "tier": rec.tier,
        "lifecycle": rec.lifecycle,
        "confidence": "",
        "color": DOC_TYPE_COLORS["asset"],
        "dashed": False,
        "summary": f"{ctype} ({size_bytes} bytes)",
        "tags": [ext] if ext else [],
        "canonical_ref": str(entry.get("asset_ref") or f"wiki-asset://{rec.project}/{fname}"),
        "siyuan_doc_id": "",
        "filename": fname,
        "asset_url": f"/dash/api/projects/{quote(rec.project, safe='')}/assets/{quote(fname, safe='')}",
    }


def _collect_graph_edges(
    docs: list[Document],
    rec: ProjectRecord,
    node_ids: set[str],
    asset_id_by_name: dict[str, str],
    *,
    include_assets: bool,
) -> list[dict[str, str]]:
    edges: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for doc in docs:
        if doc.rel_path not in node_ids:
            continue
        for ref in _extract_doc_wiki_targets(doc):
            target = ref if ref.endswith(".md") else f"{ref}.md"
            if target in node_ids and target != doc.rel_path:
                key = (doc.rel_path, target, "wiki")
                if key not in seen:
                    seen.add(key)
                    edges.append({"source": doc.rel_path, "target": target, "kind": "wiki", "ref": f"wiki://{ref}"})
        if include_assets:
            for proj, fname in _extract_doc_asset_targets(doc):
                if proj == rec.project and fname in asset_id_by_name:
                    target_id = asset_id_by_name[fname]
                    key = (doc.rel_path, target_id, "asset")
                    if key not in seen:
                        seen.add(key)
                        edges.append({
                            "source": doc.rel_path,
                            "target": target_id,
                            "kind": "asset",
                            "ref": f"wiki-asset://{proj}/{fname}",
                        })
    return edges


def build_project_graph(
    service: DocsGatewayService,
    rec: ProjectRecord,
    *,
    include_legacy: bool = False,
    include_assets: bool = True,
    visibility_filter: Callable[[str, dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Build color-coded nodes and wiki:// + wiki-asset:// edges for one project."""
    root = rec.normalized_root()
    nodes: list[dict[str, Any]] = []
    included_docs: list[Document] = []
    legacy_hidden = 0

    for rel in sorted(service.storage.list_files(root, suffix=".md")):
        doc = service.storage.read_document(rel)
        if visibility_filter is not None and not visibility_filter(rel, doc.meta):
            continue
        legacy = is_legacy_doc(rel, doc.meta)
        if legacy and not include_legacy:
            legacy_hidden += 1
            continue
        included_docs.append(doc)
        nodes.append(_build_doc_node(service, rec, doc))

    asset_id_by_name: dict[str, str] = {}
    asset_count = 0
    if include_assets:
        for entry in service.assets.list_assets(rec):
            node = _build_asset_node(rec, entry)
            nodes.append(node)
            asset_id_by_name[node["filename"]] = node["id"]
            asset_count += 1

    node_ids = {n["id"] for n in nodes}
    edges = _collect_graph_edges(
        included_docs, rec, node_ids, asset_id_by_name, include_assets=include_assets
    )
    return {
        "project": rec.project,
        "filters": {
            "include_legacy": include_legacy,
            "include_assets": include_assets,
        },
        "legend": list(GRAPH_LEGEND),
        "counts": {
            "nodes": len(nodes),
            "edges": len(edges),
            "legacy_hidden": legacy_hidden,
            "assets": asset_count,
        },
        "nodes": nodes,
        "edges": edges,
    }
