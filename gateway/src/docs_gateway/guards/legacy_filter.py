"""guard_legacy_filter: excludes legacy/ and _archive from search by default."""

from __future__ import annotations

from typing import Any

from docs_gateway.guards.base import GuardContext, GuardDecision, GuardRequest


class LegacyFilterGuard:
    """Enforces default include_legacy=False and include_archive=False on docs_search."""

    name = "guard_legacy_filter"

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options = options or {}

    def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
        if req.action not in ("docs_search", "knowhow_search", "semantic_search"):
            return GuardDecision.ok()
        ctx.extra["legacy_filter_enforced"] = True
        ctx.extra["include_legacy"] = bool(req.payload.get("include_legacy", False))
        ctx.extra["include_archive"] = bool(req.payload.get("include_archive", False))
        return GuardDecision.ok()
