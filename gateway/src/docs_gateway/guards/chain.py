"""Policy-driven pluggable GuardChain loader (toggleable, reorderable, swappable)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from docs_gateway.guards.base import Guard, GuardContext, GuardDecision, GuardRequest
from docs_gateway.guards.dispatch_lock import DispatchLockGuard
from docs_gateway.guards.knowledge_lint import KnowledgeGuard
from docs_gateway.guards.legacy_filter import LegacyFilterGuard
from docs_gateway.guards.document_policy import DocumentPolicyGuard
from docs_gateway.guards.private_auth import PrivateAuthGuard
from docs_gateway.guards.rbac import RBACGuard

GuardFactory = Callable[[dict[str, Any]], Guard]

DEFAULT_GUARD_ORDER: list[str] = [
    "guard_rbac",
    "guard_private_auth",
    "guard_dispatch_lock",
    "guard_document_policy",
    "guard_knowledge",
    "guard_legacy_filter",
]

BUILTIN_GUARDS: dict[str, GuardFactory] = {
    "guard_rbac": lambda opts: RBACGuard(opts),
    "guard_private_auth": lambda opts: PrivateAuthGuard(opts),
    "guard_dispatch_lock": lambda opts: DispatchLockGuard(opts),
    "guard_document_policy": lambda opts: DocumentPolicyGuard(opts),
    "guard_knowledge": lambda opts: KnowledgeGuard(opts),
    "guard_legacy_filter": lambda opts: LegacyFilterGuard(opts),
}


def default_policy_config() -> dict[str, Any]:
    return {
        "schema_version": "docs-hub-policy.v1",
        "order": list(DEFAULT_GUARD_ORDER),
        "guards": {name: {"enabled": True} for name in DEFAULT_GUARD_ORDER},
    }


def load_policy_config(source: dict[str, Any] | str | Path | None) -> dict[str, Any]:
    """Load central policy config from a dict or a `policy.json` file path."""
    if source is None:
        return default_policy_config()
    if isinstance(source, dict):
        return source
    path = Path(source)
    raw = path.read_text(encoding="utf-8")
    return json.loads(raw)


class GuardChain:
    """Runs configured pluggable guards in policy-defined order."""

    def __init__(self, guards: list[Guard], policy: dict[str, Any]) -> None:
        self.guards = list(guards)
        self.policy = policy

    @classmethod
    def from_config(
        cls,
        policy_config: dict[str, Any] | str | Path | None = None,
        *,
        guard_registry: dict[str, GuardFactory] | None = None,
    ) -> "GuardChain":
        policy = load_policy_config(policy_config)
        factories = dict(BUILTIN_GUARDS)
        if guard_registry:
            factories.update(guard_registry)

        order = list(policy.get("order") or DEFAULT_GUARD_ORDER)
        guards_cfg = policy.get("guards") or {}
        active: list[Guard] = []
        for name in order:
            cfg = guards_cfg.get(name, {"enabled": True})
            if isinstance(cfg, bool):
                enabled, options = cfg, {}
            else:
                enabled = bool(cfg.get("enabled", True))
                options = {k: v for k, v in cfg.items() if k != "enabled"}
            if not enabled:
                continue
            factory = factories.get(name)
            if factory is None:
                raise KeyError(f"Unknown guard in policy config: {name}")
            active.append(factory(options))
        return cls(active, policy)

    def enabled_names(self) -> list[str]:
        return [g.name for g in self.guards]

    def get_guard(self, name: str) -> Guard | None:
        for guard in self.guards:
            if guard.name == name:
                return guard
        return None

    def evaluate(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
        combined_extra: dict[str, Any] = {}
        for guard in self.guards:
            decision = guard.check(req, ctx)
            if not decision.allow:
                return decision
            if decision.extra:
                combined_extra.update(decision.extra)
        return GuardDecision.ok(combined_extra)
