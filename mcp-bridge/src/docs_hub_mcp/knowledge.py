"""MCP tool definitions for Akashic knowledge_map and knowhow_search."""

from __future__ import annotations

from typing import Any

KNOWLEDGE_TOOL_NAMES = frozenset({"knowledge_map", "knowhow_search"})

KNOWLEDGE_TOOL_DEFS: tuple[dict[str, Any], ...] = (
    {
        "name": "knowledge_map",
        "description": (
            "Read the lightweight auto-generated KNOWLEDGE_MAP.md for a project's knowledge/ "
            "or _shared/knowledge/ (Progressive Disclosure entry point)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Project slug or '_shared' (defaults to local project for project tier, '_shared' for bot/infra).",
                },
            },
        },
    },
    {
        "name": "knowhow_search",
        "description": (
            "Search and rank distilled knowledge/ and _shared/knowledge/ nodes "
            "(concept/entity/knowhow) by doc_type, confidence, tag, and Situation/Goal/Method/Outcome keywords."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional keywords matching title, tags, or S->G->M->O sections."},
                "target": {"type": "string", "description": "Optional project slug or '_shared' to narrow scope."},
                "doc_type": {"type": "string", "enum": ["concept", "entity", "knowhow"]},
                "confidence": {"type": "string", "enum": ["draft", "verified", "canonical"]},
                "tag": {"type": "string", "description": "Optional tag filter."},
                "include_legacy": {"type": "boolean", "default": False},
                "include_archive": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
        },
    },
)
