"""SQLite state store for _private approval requests, TTL grants, and audit log."""

from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


def default_clock() -> datetime:
    return datetime.now(KST)


@dataclass(frozen=True)
class ApprovalRequest:
    request_id: str
    principal_id: str
    reason: str
    target_path: str
    status: str
    created_at: str
    expires_at: str
    challenge: str
    requested_duration: str = ""
    grant_id: str | None = None


@dataclass(frozen=True)
class PrivateGrant:
    grant_id: str
    principal_id: str
    scope_prefix: str
    granted_at: str
    expires_at: str
    duration_seconds: int
    owner_identity: str
    revoked_at: str | None = None


class PrivateAuthStore:
    """SQLite persistence for private-notes requests, grants, challenges, and audits."""

    def __init__(
        self, db_path: str | Path, *, clock: Callable[[], datetime] = default_clock
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _now(self) -> datetime:
        now = self.clock()
        return now.replace(tzinfo=KST) if now.tzinfo is None else now.astimezone(KST)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS approval_requests (
                    request_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL,
                    reason TEXT NOT NULL, target_path TEXT NOT NULL, status TEXT NOT NULL,
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                    challenge TEXT NOT NULL, requested_duration TEXT NOT NULL DEFAULT '',
                    decided_at TEXT, grant_id TEXT
                );
                CREATE TABLE IF NOT EXISTS grants (
                    grant_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL,
                    scope_prefix TEXT NOT NULL, granted_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL, duration_seconds INTEGER NOT NULL,
                    owner_identity TEXT NOT NULL, revoked_at TEXT
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
                    event TEXT NOT NULL, principal_id TEXT NOT NULL,
                    target_path TEXT NOT NULL, decision TEXT NOT NULL, detail_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owner_challenges (
                    challenge TEXT PRIMARY KEY, purpose TEXT NOT NULL,
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT
                );
                """
            )

    def create_request(
        self,
        principal_id: str,
        reason: str,
        target_path: str = "_private",
        ttl_seconds: int = 900,
        requested_duration: str = "",
    ) -> ApprovalRequest:
        now = self._now()
        request_id = secrets.token_urlsafe(18)
        challenge = secrets.token_urlsafe(24)
        expires = now + timedelta(seconds=ttl_seconds)
        req = ApprovalRequest(
            request_id=request_id,
            principal_id=principal_id,
            reason=reason.strip() or "Private notes access requested",
            target_path=target_path,
            status="pending",
            created_at=now.isoformat(),
            expires_at=expires.isoformat(),
            challenge=challenge,
            requested_duration=requested_duration.strip(),
        )
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO approval_requests (request_id, principal_id, reason, target_path, status, created_at, expires_at, challenge, requested_duration) VALUES (?,?,?,?,?,?,?,?,?)",
                (req.request_id, req.principal_id, req.reason, req.target_path, req.status, req.created_at, req.expires_at, req.challenge, req.requested_duration),
            )
            conn.execute(
                "INSERT INTO owner_challenges (challenge, purpose, created_at, expires_at) VALUES (?,?,?,?)",
                (challenge, f"approve:{request_id}", req.created_at, req.expires_at),
            )
        self.record_audit("request_created", principal_id, target_path, "pending", {"request_id": request_id, "requested_duration": req.requested_duration})
        return req

    def issue_owner_challenge(self, purpose: str, ttl_seconds: int = 300) -> str:
        now = self._now()
        challenge = secrets.token_urlsafe(24)
        expires = now + timedelta(seconds=ttl_seconds)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO owner_challenges (challenge, purpose, created_at, expires_at) VALUES (?,?,?,?)",
                (challenge, purpose, now.isoformat(), expires.isoformat()),
            )
        return challenge

    def consume_challenge(self, challenge: str, expected_purpose: str | None = None) -> bool:
        now_iso = self._now().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT challenge, purpose, expires_at, used_at FROM owner_challenges WHERE challenge = ?",
                (challenge,),
            ).fetchone()
            if not row or row["used_at"] is not None or row["expires_at"] < now_iso:
                return False
            if expected_purpose and row["purpose"] != expected_purpose:
                return False
            conn.execute("UPDATE owner_challenges SET used_at = ? WHERE challenge = ?", (now_iso, challenge))
            return True

    def get_request(self, request_id: str) -> ApprovalRequest | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM approval_requests WHERE request_id = ?", (request_id,)).fetchone()
        return self._row_to_request(row) if row else None

    def list_pending_requests(self) -> list[ApprovalRequest]:
        now_iso = self._now().isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM approval_requests WHERE status = 'pending' AND expires_at > ? ORDER BY created_at DESC",
                (now_iso,),
            ).fetchall()
        return [self._row_to_request(r) for r in rows]

    def _row_to_request(self, row: sqlite3.Row) -> ApprovalRequest:
        return ApprovalRequest(
            request_id=row["request_id"], principal_id=row["principal_id"], reason=row["reason"],
            target_path=row["target_path"], status=row["status"], created_at=row["created_at"],
            expires_at=row["expires_at"], challenge=row["challenge"],
            requested_duration=row["requested_duration"], grant_id=row["grant_id"],
        )

    def approve_request(
        self,
        request_id: str,
        duration_seconds: int,
        owner_identity: str,
        scope_prefix: str = "_private",
    ) -> PrivateGrant:
        now = self._now()
        now_iso = now.isoformat()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM approval_requests WHERE request_id = ?", (request_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown approval request: {request_id}")
            if row["status"] != "pending":
                raise ValueError(f"Approval request already {row['status']}")
            if row["expires_at"] < now_iso:
                conn.execute("UPDATE approval_requests SET status = 'expired' WHERE request_id = ?", (request_id,))
                raise ValueError("Approval request expired")
            grant_id = secrets.token_urlsafe(16)
            grant = PrivateGrant(
                grant_id=grant_id,
                principal_id=row["principal_id"],
                scope_prefix=scope_prefix,
                granted_at=now_iso,
                expires_at=(now + timedelta(seconds=duration_seconds)).isoformat(),
                duration_seconds=duration_seconds,
                owner_identity=owner_identity,
            )
            conn.execute(
                "INSERT INTO grants (grant_id, principal_id, scope_prefix, granted_at, expires_at, duration_seconds, owner_identity) VALUES (?,?,?,?,?,?,?)",
                (grant.grant_id, grant.principal_id, grant.scope_prefix, grant.granted_at, grant.expires_at, grant.duration_seconds, grant.owner_identity),
            )
            conn.execute(
                "UPDATE approval_requests SET status = 'approved', decided_at = ?, grant_id = ? WHERE request_id = ?",
                (now_iso, grant_id, request_id),
            )
        self.record_audit(
            "grant_approved", grant.principal_id, scope_prefix, "allow",
            {"request_id": request_id, "grant_id": grant_id, "duration_seconds": duration_seconds, "owner": owner_identity},
        )
        return grant

    def get_active_grant(self, principal_id: str) -> PrivateGrant | None:
        now_iso = self._now().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM grants WHERE principal_id = ? AND revoked_at IS NULL AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                (principal_id, now_iso),
            ).fetchone()
        return self._row_to_grant(row) if row else None

    def list_active_grants(self) -> list[PrivateGrant]:
        now_iso = self._now().isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM grants WHERE revoked_at IS NULL AND expires_at > ? ORDER BY granted_at DESC",
                (now_iso,),
            ).fetchall()
        return [self._row_to_grant(r) for r in rows]

    def revoke_grant(self, grant_id: str, owner_identity: str = "owner") -> bool:
        now_iso = self._now().isoformat()
        with self._connect() as conn:
            row = conn.execute("SELECT principal_id, scope_prefix, revoked_at FROM grants WHERE grant_id = ?", (grant_id,)).fetchone()
            if not row or row["revoked_at"] is not None:
                return False
            conn.execute("UPDATE grants SET revoked_at = ? WHERE grant_id = ?", (now_iso, grant_id))
        self.record_audit("grant_revoked", row["principal_id"], row["scope_prefix"], "revoked", {"grant_id": grant_id, "owner": owner_identity})
        return True

    def record_audit(
        self, event: str, principal_id: str, target_path: str, decision: str, detail: dict[str, Any] | None = None
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (ts, event, principal_id, target_path, decision, detail_json) VALUES (?,?,?,?,?,?)",
                (self._now().isoformat(), event, principal_id, target_path, decision, json.dumps(detail or {}, ensure_ascii=False)),
            )

    def list_audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [
            {
                "id": r["id"], "ts": r["ts"], "event": r["event"],
                "principal_id": r["principal_id"], "target_path": r["target_path"],
                "decision": r["decision"], "detail": json.loads(r["detail_json"]),
            }
            for r in rows
        ]

    def _row_to_grant(self, row: sqlite3.Row) -> PrivateGrant:
        return PrivateGrant(
            grant_id=row["grant_id"], principal_id=row["principal_id"], scope_prefix=row["scope_prefix"],
            granted_at=row["granted_at"], expires_at=row["expires_at"],
            duration_seconds=int(row["duration_seconds"]), owner_identity=row["owner_identity"],
            revoked_at=row["revoked_at"],
        )
