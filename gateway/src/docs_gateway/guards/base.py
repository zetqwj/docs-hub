"""Base protocols and data types for pluggable Docs Gateway guards."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Protocol

from docs_gateway.core.auth import Principal
from docs_gateway.core.private_store import PrivateAuthStore
from docs_gateway.core.registry import ProjectRegistry
from docs_gateway.core.storage import StorageCore


@dataclass
class GuardRequest:
    action: str
    principal: Principal
    target: str = ""
    rel_path: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    document_meta: dict[str, Any] = field(default_factory=dict)
    incoming_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardDecision:
    allow: bool
    status_code: int = 200
    code: str = "OK"
    message: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def ok(cls, extra: dict[str, Any] | None = None) -> "GuardDecision":
        return cls(allow=True, status_code=200, code="OK", extra=extra or {})

    @classmethod
    def deny(
        cls,
        status_code: int,
        code: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> "GuardDecision":
        return cls(
            allow=False,
            status_code=status_code,
            code=code,
            message=message,
            extra=extra or {},
        )


@dataclass
class GuardContext:
    storage: StorageCore
    registry: ProjectRegistry
    state_store: PrivateAuthStore | None = None
    policy: dict[str, Any] = field(default_factory=dict)
    clock: Callable[[], datetime] | None = None
    approval_base_url: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class Guard(Protocol):
    name: str

    def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
        """Evaluate request against this guard's policy."""
        ...
