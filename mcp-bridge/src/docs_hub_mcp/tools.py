"""MCP tool definitions and argument normalization for docs-hub-mcp."""

from __future__ import annotations

import copy
from typing import Any, Mapping

from docs_hub_mcp.activity import ACTIVITY_DEFS
from docs_hub_mcp.assets import ASSET_TOOL_DEFS, ASSET_TOOL_NAMES
from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.dispatch import DISPATCH_TOOL_DEFS, DISPATCH_TOOL_NAMES
from docs_hub_mcp.inbox import INBOX_GATEWAY_TOOL_NAMES, INBOX_STREAM_TOOL_NAMES, INBOX_TOOL_DEFS
from docs_hub_mcp.knowledge import KNOWLEDGE_TOOL_DEFS, KNOWLEDGE_TOOL_NAMES
from docs_hub_mcp.semantic import SEMANTIC_TOOL_DEFS, SEMANTIC_TOOL_NAMES

TARGET_SCOPED_TOOLS = frozenset({
    "docs_tree", "docs_read", "docs_create", "docs_update", "docs_patch",
    "docs_append", "doc_lint_run", "inbox_list", "draft_save", "knowledge_feedback",
})

GATEWAY_TOOL_NAMES = frozenset({
    "docs_search", "docs_graph", "docs_tree", "docs_read", "docs_create",
    "docs_update", "docs_patch", "docs_append",
    "wiki_request_access", "doc_lint_run",
}) | frozenset(d["name"] for d in ACTIVITY_DEFS) | KNOWLEDGE_TOOL_NAMES | INBOX_GATEWAY_TOOL_NAMES

LOCAL_TOOL_NAMES = frozenset({"workspace_info"})
ALL_TOOL_NAMES = GATEWAY_TOOL_NAMES | LOCAL_TOOL_NAMES | ASSET_TOOL_NAMES | INBOX_STREAM_TOOL_NAMES | DISPATCH_TOOL_NAMES | SEMANTIC_TOOL_NAMES

TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "docs_search",
        "description": "Search Track A canonical wiki documents via FTS5 and YAML metadata filters (legacy/ excluded unless include_legacy=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Full-text search query."},
                "scope": {"type": "string", "description": "Optional search scope (e.g. current, all, _ops)."},
                "project": {"type": "string", "description": "Optional project slug filter."},
                "owner_scope": {"type": "string", "enum": ["system", "personal", "business", "external"]},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "lifecycle": {"type": "string", "enum": ["active", "paused", "retired", "legacy"]},
                "doc_type": {"type": "string"},
                "from_date": {"type": "string", "format": "date"},
                "to_date": {"type": "string", "format": "date"},
                "pattern_tags": {"type": "array", "items": {"type": "string"}},
                "include_archive": {"type": "boolean", "default": False},
                "include_legacy": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "required": ["query"],
        },
    },
    {
        "name": "docs_graph",
        "description": "Inspect parent_project hierarchy, depends_on edges, and wikilink backlinks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filter": {
                    "oneOf": [{"type": "string"}, {"type": "object"}],
                    "description": "Optional target project slug or filter object (e.g. {\"project\": \"...\"}).",
                },
                "project": {"type": "string", "description": "Optional root project slug."},
                "depth": {"type": "integer", "minimum": 1, "maximum": 10},
                "enriched": {"type": "boolean", "default": False, "description": "Include color-coded project graph payload."},
                "include_legacy": {"type": "boolean", "default": False},
                "include_assets": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "docs_tree",
        "description": "List the document tree for a target project (defaults to detected .docs-hub.json project).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Project slug or wiki root path (optional when .docs-hub.json is present)."},
                "prefix": {"type": "string", "description": "Optional relative path prefix inside the project."},
                "include_legacy": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "docs_read",
        "description": "Read a canonical markdown document and YAML frontmatter (defaults target to local .docs-hub.json project).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Target project slug (defaults to local .docs-hub.json project)."},
                "path": {"type": "string", "description": "Relative document or canonical wiki:// URI."},
                "outline_only": {"type": "boolean"},
                "heading": {"type": "string"},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
                "include_raw": {"type": "boolean", "description": "Include complete raw Markdown."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "docs_create",
        "description": "Create a new canonical markdown document (fails with 409 if it already exists).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Target project slug."},
                "path": {"type": "string", "description": "Relative document path to create."},
                "markdown": {"type": "string", "description": "Full markdown content including YAML frontmatter."},
            },
            "required": ["path", "markdown"],
        },
    },
    {
        "name": "docs_update",
        "description": "Update an existing canonical markdown document within your own tier (protected by document policies).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Target project slug."},
                "path": {"type": "string", "description": "Relative document path to update."},
                "markdown": {"type": "string", "description": "Updated markdown content."},
                "expected_sha256": {"type": "string", "description": "Optional optimistic concurrency SHA256."},
            },
            "required": ["path", "markdown"],
        },
    },
    {
        "name": "docs_patch",
        "description": "Atomically apply one or more unique exact string replacements to an existing canonical markdown document with required optimistic SHA256 locking.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Target project slug (defaults to local .docs-hub.json project)."},
                "path": {"type": "string", "description": "Relative .md document path to patch."},
                "expected_sha256": {"type": "string", "description": "Required SHA256 of the current document from docs_read."},
                "old_text": {"type": "string", "description": "Non-empty exact text to replace (single-edit mode; mutually exclusive with edits)."},
                "new_text": {"type": "string", "description": "Replacement text (single-edit mode)."},
                "edits": {
                    "type": "array",
                    "description": "Ordered non-empty list of {old_text, new_text} patches applied atomically (mutually exclusive with old_text/new_text).",
                    "items": {"type": "object", "properties": {"old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["old_text", "new_text"]},
                },
            },
            "required": ["path", "expected_sha256"],
        },
    },
    {
        "name": "docs_append",
        "description": "Append literal Markdown to an existing editable or append-only document. Include any needed newlines.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "path": {"type": "string", "description": "Project-relative Markdown path"},
                "markdown": {"type": "string", "minLength": 1},
                "expected_sha256": {"type": "string", "description": "Reject concurrent changes"},
            },
            "required": ["path", "markdown"],
        },
    },
    {
        "name": "wiki_request_access",
        "description": "Request an owner Passkey approval link for temporary read-only access to _private.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Clear reason for requesting private notes access."},
                "requested_duration": {"type": "string", "description": "Optional suggested duration (e.g. 1h, 1d, 3d, 7d)."},
            },
            "required": ["reason"],
        },
    },
    {
        "name": "doc_lint_run",
        "description": "Check document metadata, internal links and knowledge cards.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Project slug (defaults to local .docs-hub.json project unless all_projects=true)."},
                "all_projects": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "workspace_info",
        "description": "Inspect locally detected .docs-hub.json workspace pointer and token source metadata without revealing any secrets.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    *ACTIVITY_DEFS,
    *ASSET_TOOL_DEFS,
    *KNOWLEDGE_TOOL_DEFS,
    *INBOX_TOOL_DEFS,
    *DISPATCH_TOOL_DEFS,
    *SEMANTIC_TOOL_DEFS,
)


def get_tool_definitions() -> list[dict[str, Any]]:
    """Return MCP `tools/list` definitions matching Docs Gateway contracts."""
    return copy.deepcopy(list(TOOL_DEFINITIONS))


def prepare_gateway_arguments(
    tool_name: str,
    arguments: Mapping[str, Any] | None,
    pointer: WorkspacePointer | None,
) -> dict[str, Any]:
    """Normalize tool arguments and auto-inject default target/project when omitted."""
    payload: dict[str, Any] = dict(arguments or {})

    ref = payload.get("path") or payload.get("prefix") or ""
    if tool_name in TARGET_SCOPED_TOOLS and not str(ref).startswith("wiki://"):
        if "target" not in payload or not str(payload.get("target") or "").strip():
            explicit_project = payload.get("project")
            if isinstance(explicit_project, str) and explicit_project.strip():
                payload["target"] = explicit_project.strip()
            elif not (tool_name == "doc_lint_run" and payload.get("all_projects") is True):
                if pointer is not None:
                    payload["target"] = pointer.root_path.lstrip("/") if pointer.tier == "bot" else pointer.project

    if tool_name == "docs_search":
        _normalize_docs_search(payload, pointer)
    elif tool_name == "docs_graph":
        _normalize_docs_graph(payload, pointer)
    elif tool_name == "knowledge_map":
        if not str(payload.get("target") or "").strip() and pointer is not None and pointer.tier == "project":
            payload["target"] = pointer.project
    elif tool_name == "knowhow_search":
        payload.setdefault("include_legacy", False)
        payload.setdefault("include_archive", False)
    return payload


def _normalize_docs_search(payload: dict[str, Any], pointer: WorkspacePointer | None) -> None:
    payload.setdefault("include_legacy", False)
    raw_scope = payload.get("scope")
    scope_val = str(raw_scope).strip().lower() if isinstance(raw_scope, str) else ""
    explicit_project = str(payload.get("project") or "").strip()

    if scope_val in {"current", "project"}:
        resolved = explicit_project or (pointer.project if pointer is not None else "")
        if resolved:
            payload["scope"] = resolved
        else:
            payload.pop("scope", None)
    elif scope_val == "all":
        payload.pop("scope", None)
    elif not scope_val and explicit_project:
        payload["scope"] = explicit_project

    if isinstance(payload.get("depends_on"), list):
        payload["depends_on"] = [str(item).strip() for item in payload["depends_on"] if str(item).strip()]


def _normalize_docs_graph(payload: dict[str, Any], pointer: WorkspacePointer | None) -> None:
    raw_filter = payload.get("filter")
    if isinstance(raw_filter, Mapping):
        cleaned = dict(raw_filter)
        filter_project = cleaned.get("project")
        if isinstance(filter_project, str) and filter_project.strip() and not payload.get("project"):
            payload["project"] = filter_project.strip()
        if not cleaned:
            payload.pop("filter", None)
        else:
            payload["filter"] = cleaned
    elif isinstance(raw_filter, str):
        norm = raw_filter.strip()
        lower = norm.lower()
        if not norm or lower == "all":
            payload.pop("filter", None)
        elif lower in {"current", "project"} and pointer is not None:
            payload["filter"] = pointer.project
        else:
            payload["filter"] = norm
