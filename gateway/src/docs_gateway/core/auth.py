"""Token hashing and principal authentication for Docs Gateway."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Principal:
    principal_id: str
    tier: str  # bot | infra | project | mirror | owner
    project: str | None = None
    project_group: str | None = None
    token_role: str = "agent"  # agent | mirror | sync | owner
    allowed_targets: tuple[str, ...] = ()


class TokenRegistry:
    """Stores SHA256 token hashes mapped to Principals (never plaintext on disk)."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path else None
        self._entries: dict[str, Principal] = {}

    @classmethod
    def load(cls, path: str | Path) -> "TokenRegistry":
        file_path = Path(path)
        reg = cls(path=file_path)
        if not file_path.exists():
            return reg
        raw = json.loads(file_path.read_text(encoding="utf-8"))
        for item in raw.get("tokens", []):
            principal = Principal(
                principal_id=item["principal_id"],
                tier=item["tier"],
                project=item.get("project"),
                project_group=item.get("project_group"),
                token_role=item.get("token_role", "agent"),
                allowed_targets=tuple(item.get("allowed_targets") or ()),
            )
            reg._entries[item["token_sha256"]] = principal
        return reg

    def save(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "docs-hub-tokens.v1",
            "tokens": [
                {
                    "token_sha256": digest,
                    "principal_id": p.principal_id,
                    "tier": p.tier,
                    "project": p.project,
                    "project_group": p.project_group,
                    "token_role": p.token_role,
                    "allowed_targets": list(p.allowed_targets),
                }
                for digest, p in self._entries.items()
            ],
        }
        self._path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def register_token(self, plaintext_token: str, principal: Principal) -> str:
        digest = hash_token(plaintext_token)
        self._entries[digest] = principal
        self.save()
        return digest

    def issue_token(self, principal: Principal) -> str:
        token = secrets.token_urlsafe(32)
        self.register_token(token, principal)
        return token

    def authenticate(self, plaintext_token: str | None) -> Principal | None:
        if not plaintext_token:
            return None
        candidate = hash_token(plaintext_token)
        for stored_digest, principal in self._entries.items():
            if hmac.compare_digest(stored_digest, candidate):
                return principal
        return None

    def revoke_principal(self, principal_id: str) -> int:
        to_remove = [
            digest
            for digest, p in self._entries.items()
            if p.principal_id == principal_id
        ]
        for digest in to_remove:
            del self._entries[digest]
        if to_remove:
            self.save()
        return len(to_remove)

    def revoke_project_tokens(self, project: str) -> int:
        to_remove = [
            digest
            for digest, p in self._entries.items()
            if p.tier == "project" and p.project == project
        ]
        for digest in to_remove:
            del self._entries[digest]
        if to_remove:
            self.save()
        return len(to_remove)

    def list_principals(self) -> list[dict[str, Any]]:
        return [
            {
                "principal_id": p.principal_id,
                "tier": p.tier,
                "project": p.project,
                "project_group": p.project_group,
                "token_role": p.token_role,
            }
            for p in self._entries.values()
        ]
