"""guard_dispatch_lock: blocks all direct writes under _dispatch/ (requires dispatch_send/dispatch_ack)."""

from __future__ import annotations

import re
from typing import Any

from docs_gateway.guards.base import GuardContext, GuardDecision, GuardRequest

_DISPATCH_DIR_RE = re.compile(r"(?:^|/)_dispatch(?:/|$)", re.IGNORECASE)
_DIRECT_WRITE_ACTIONS = frozenset(
    {
        "docs_create",
        "docs_update",
        "docs_append",
        "docs_patch",
        "docs_delete",
        "docs_rename",
        "mirror_push",
        "sync_readonly_push",
    }
)


class DispatchLockGuard:
    """Enforces dispatch_send/dispatch_ack-only writes under _dispatch/."""

    name = "guard_dispatch_lock"

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options = options or {}

    def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
        if req.action in _DIRECT_WRITE_ACTIONS and _DISPATCH_DIR_RE.search(req.rel_path):
            return GuardDecision.deny(
                403,
                "DISPATCH_DIRECT_WRITE_FORBIDDEN",
                "Direct create/update/patch/delete under _dispatch/ is forbidden; use dispatch_send or dispatch_ack",
            )
        return GuardDecision.ok()
