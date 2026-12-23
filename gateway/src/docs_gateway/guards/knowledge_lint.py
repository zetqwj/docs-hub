"""guard_knowledge: detachable Akashic knowledge schema & zero-leakage guard."""

from __future__ import annotations

import re
from typing import Any

from docs_gateway.core.frontmatter import parse_frontmatter
from docs_gateway.core.knowledge import (
    find_isolated_project_refs,
    find_private_notes_refs,
    resolve_knowledge_scope_root,
    is_global_knowledge_path,
    validate_knowledge_node,
)
from docs_gateway.core.registry import ProjectRegistry
from docs_gateway.guards.base import GuardContext, GuardDecision, GuardRequest

_KNOWLEDGE_WRITE_ACTIONS = frozenset({"docs_create", "docs_update", "docs_append", "mirror_push", "sync_readonly_push"})


def _collect_isolated_identifiers(registry: ProjectRegistry) -> list[str]:
    """Dynamically gather non-empty project, corp, and exclusive project_group terms for isolated projects."""
    shared_terms: set[str] = set()
    for rec in registry.all_projects():
        if rec.visibility == "shared":
            for raw in (rec.project, rec.corp, rec.project_group):
                if raw and raw.strip():
                    shared_terms.add(raw.strip().lower())
    idents: set[str] = set()
    for rec in registry.all_projects():
        if rec.visibility not in ("isolated", "full_isolated"):
            continue
        if rec.project and rec.project.strip():
            idents.add(rec.project.strip())
        if rec.corp and rec.corp.strip():
            idents.add(rec.corp.strip())
        if rec.project_group and rec.project_group.strip():
            grp = rec.project_group.strip()
            if grp.lower() not in shared_terms:
                idents.add(grp)
    return sorted((s for s in idents if len(s) >= 2), key=lambda s: (-len(s), s.lower()))


def _flatten_meta_strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj] if obj.strip() else []
    if isinstance(obj, dict):
        out: list[str] = []
        for val in obj.values():
            out.extend(_flatten_meta_strings(val))
        return out
    if isinstance(obj, (list, tuple, set)):
        out = []
        for item in obj:
            out.extend(_flatten_meta_strings(item))
        return out
    return []


def find_isolated_text_mentions(meta: dict[str, Any], body: str, registry: ProjectRegistry) -> list[str]:
    """Detect case-insensitive whole-word/path mentions of isolated/full_isolated slugs, groups, or corps."""
    idents = _collect_isolated_identifiers(registry)
    if not idents:
        return []
    combined = "\n".join([*_flatten_meta_strings(meta), body])
    hits: list[str] = []
    for ident in idents:
        pat = (
            re.compile(rf"(?<![A-Za-z0-9]){re.escape(ident)}(?![A-Za-z0-9])", re.IGNORECASE)
            if ident.isascii()
            else re.compile(re.escape(ident), re.IGNORECASE)
        )
        if pat.search(combined):
            hits.append(ident)
    return hits


class KnowledgeGuard:
    """Enforces knowledge/ & _shared/knowledge/ schema, OpenAkashic sections, and zero-leakage."""

    name = "guard_knowledge"

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options = options or {}

    def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
        if req.action not in _KNOWLEDGE_WRITE_ACTIONS:
            return GuardDecision.ok()
        if resolve_knowledge_scope_root(req.rel_path, ctx.registry) is None:
            return GuardDecision.ok()

        markdown = str(req.payload.get("markdown", ""))
        incoming_meta, body = parse_frontmatter(markdown)
        if not incoming_meta and req.incoming_meta:
            incoming_meta = dict(req.incoming_meta)

        from urllib.parse import unquote
        if "_shared/_vault" in unquote(markdown).casefold():
            return GuardDecision.deny(403, "VAULT_REFERENCE", "Cannot reference the vault")
        if find_private_notes_refs(incoming_meta, body):
            return GuardDecision.deny(
                403,
                "PRIVATE_NOTES_KNOWLEDGE_FORBIDDEN",
                "Knowledge nodes must NEVER reference _private",
            )

        if is_global_knowledge_path(req.rel_path):
            leaks = list(dict.fromkeys([
                *find_isolated_project_refs(incoming_meta, body, ctx.registry),
                *find_isolated_text_mentions(incoming_meta, body, ctx.registry),
            ]))
            if leaks:
                return GuardDecision.deny(
                    403,
                    "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN",
                    f"Global knowledge cannot reference isolated/full_isolated project(s) or corp(s): {', '.join(leaks)}",
                    extra={"leaks": leaks},
                )
        else:
            target_rec = ctx.registry.resolve_project_for_path(req.rel_path)
            allow_proj = target_rec.project if target_rec is not None else None
            leaks = find_isolated_project_refs(incoming_meta, body, ctx.registry, allow_project=allow_proj)
            if leaks:
                return GuardDecision.deny(
                    403,
                    "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN",
                    f"Knowledge node cannot reference another isolated/full_isolated project: {', '.join(leaks)}",
                    extra={"leaks": leaks},
                )

        if "/legacy/" in req.rel_path:
            return GuardDecision.ok()

        errors = validate_knowledge_node(req.rel_path, incoming_meta, body)
        if errors:
            return GuardDecision.deny(
                400,
                "INVALID_KNOWLEDGE_NODE",
                "; ".join(errors),
                extra={"errors": errors},
            )
        return GuardDecision.ok()
