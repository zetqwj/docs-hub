"""guard_private_auth: _private lock, TTL grants, and pluggable owner verifier."""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from docs_gateway.core.private_store import PrivateAuthStore
from docs_gateway.guards.base import GuardContext, GuardDecision, GuardRequest

_PRESET_DURATIONS = {
    "1h": 3600,
    "24h": 86400,
    "1d": 86400,
    "3d": 3 * 86400,
    "7d": 7 * 86400,
}
_CUSTOM_DURATION_RE = re.compile(r"^(\d+)\s*([hd])$", re.IGNORECASE)
MAX_GRANT_SECONDS = 30 * 86400
MIN_GRANT_SECONDS = 60


def parse_duration_seconds(
    preset: str | None = None,
    *,
    custom_hours: int | float | None = None,
    custom_days: int | float | None = None,
) -> int:
    """Parse preset ('1h','24h','1d','3d','7d') or custom hours/days into bounded seconds."""
    seconds: int | None = None
    if custom_hours is not None and str(custom_hours).strip() != "":
        seconds = int(float(custom_hours) * 3600)
    elif custom_days is not None and str(custom_days).strip() != "":
        seconds = int(float(custom_days) * 86400)
    elif preset:
        key = preset.strip().lower()
        if key in _PRESET_DURATIONS:
            seconds = _PRESET_DURATIONS[key]
        else:
            match = _CUSTOM_DURATION_RE.match(key)
            if match:
                val, unit = int(match.group(1)), match.group(2).lower()
                seconds = val * (3600 if unit == "h" else 86400)
    if seconds is None or seconds < MIN_GRANT_SECONDS or seconds > MAX_GRANT_SECONDS:
        raise ValueError("Duration must be between 1 minute and 30 days")
    return seconds


@dataclass(frozen=True)
class OwnerVerificationResult:
    ok: bool
    status_code: int = 200
    code: str = "OK"
    owner_identity: str = ""
    message: str = ""


class SignatureVerifier(Protocol):
    def verify(self, challenge: str, assertion: str) -> bool:
        ...


class HmacSignatureVerifier:
    """Stdlib HMAC-SHA256 challenge verifier (zero external dependencies)."""

    def __init__(self, shared_key: str) -> None:
        self._key = shared_key.encode("utf-8")

    def sign(self, challenge: str) -> str:
        return hmac.new(self._key, challenge.encode("utf-8"), hashlib.sha256).hexdigest()

    def verify(self, challenge: str, assertion: str) -> bool:
        expected = self.sign(challenge)
        return hmac.compare_digest(expected, assertion.strip())


class CryptographyWebAuthnVerifier:
    """Optional WebAuthn/ES256 verifier hook using `cryptography` when installed."""

    def __init__(self, public_key_pem: bytes) -> None:
        self.public_key_pem = public_key_pem

    def verify(self, challenge: str, assertion: str) -> bool:
        try:
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import ec
        except ImportError as exc:
            raise RuntimeError("Install optional `cryptography` extra for WebAuthn ECDSA") from exc
        pub = serialization.load_pem_public_key(self.public_key_pem)
        try:
            sig = bytes.fromhex(assertion.strip())
            pub.verify(sig, challenge.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
            return True
        except Exception:
            return False


class OwnerVerifier(Protocol):
    def verify_owner_identity(self, headers: Mapping[str, str]) -> OwnerVerificationResult:
        ...

    def verify_owner(
        self,
        headers: Mapping[str, str],
        challenge: str,
        assertion: str,
        *,
        expected_purpose: str | None = None,
    ) -> OwnerVerificationResult:
        ...


class TailscalePasskeyVerifier:
    """Verifies local Tailscale Serve owner header + single-use cryptographic challenge."""

    def __init__(
        self,
        state_store: PrivateAuthStore,
        *,
        allowed_owner_logins: set[str] | list[str],
        signature_verifier: SignatureVerifier,
        identity_header: str = "Tailscale-User-Login",
    ) -> None:
        self.state_store = state_store
        self.allowed_owner_logins = {x.strip().lower() for x in allowed_owner_logins}
        self.signature_verifier = signature_verifier
        self.identity_header = identity_header.lower()

    def verify_owner_identity(self, headers: Mapping[str, str]) -> OwnerVerificationResult:
        lowered = {k.lower(): v for k, v in headers.items()}
        if lowered.get("authorization", "").strip().lower().startswith("bearer "):
            return OwnerVerificationResult(
                ok=False,
                status_code=403,
                code="AGENT_SELF_APPROVAL_FORBIDDEN",
                message="Agent Bearer tokens are strictly forbidden on owner endpoints",
            )
        owner_login = lowered.get(self.identity_header, "").strip().lower()
        if not owner_login or owner_login not in self.allowed_owner_logins:
            return OwnerVerificationResult(
                ok=False,
                status_code=403,
                code="OWNER_IDENTITY_REQUIRED",
                message="Verified Tailscale owner identity header required",
            )
        return OwnerVerificationResult(ok=True, owner_identity=owner_login)

    def verify_owner(
        self,
        headers: Mapping[str, str],
        challenge: str,
        assertion: str,
        *,
        expected_purpose: str | None = None,
    ) -> OwnerVerificationResult:
        identity = self.verify_owner_identity(headers)
        if not identity.ok:
            return identity

        if not challenge or not assertion:
            return OwnerVerificationResult(
                ok=False,
                status_code=403,
                code="PASSKEY_ASSERTION_REQUIRED",
                message="Single-use challenge and Passkey assertion are required",
            )

        if not self.signature_verifier.verify(challenge, assertion):
            return OwnerVerificationResult(
                ok=False,
                status_code=403,
                code="PASSKEY_VERIFICATION_FAILED",
                message="Passkey signature verification failed",
            )

        if not self.state_store.consume_challenge(challenge, expected_purpose=expected_purpose):
            return OwnerVerificationResult(
                ok=False,
                status_code=403,
                code="CHALLENGE_INVALID_OR_REPLAYED",
                message="Challenge is invalid, expired, or already used",
            )

        return identity


class PrivateAuthGuard:
    """Locks _private by default and enforces per-bot TTL grants + audit log."""

    name = "guard_private_auth"

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options = options or {}
        self.approval_base_url = str(self.options.get("approval_base_url", "")).rstrip("/")

    def _targets_private(self, req: GuardRequest, ctx: GuardContext) -> bool:
        if req.rel_path and ctx.registry.resolve_area(req.rel_path) == "_private":
            return True
        if req.target and ctx.registry.resolve_area(req.target) == "_private":
            return True
        return False

    def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
        if req.principal.tier == "owner":
            return GuardDecision.ok()

        if req.action == "wiki_request_access":
            return GuardDecision.ok()

        if not self._targets_private(req, ctx):
            return GuardDecision.ok()

        store = ctx.state_store
        target_ref = req.rel_path or req.target or "_private"

        if str(req.document_meta.get("ai_policy", "")).strip().lower() == "never-ai":
            if store:
                store.record_audit(
                    "private_never_ai_blocked",
                    req.principal.principal_id,
                    target_ref,
                    "deny",
                )
            return GuardDecision.deny(
                403,
                "NEVER_AI_FORBIDDEN",
                "Document marked ai_policy: never-ai is permanently blocked",
            )

        if req.principal.tier != "bot":
            return GuardDecision.deny(
                403,
                "PRIVATE_NOTES_FORBIDDEN",
                "Only bot tier may access _private with owner approval",
            )

        if store is None:
            return GuardDecision.deny(
                403,
                "PRIVATE_NOTES_LOCKED",
                "Private notes store unavailable; access locked",
            )

        grant = store.get_active_grant(req.principal.principal_id)
        if grant is not None:
            store.record_audit(
                "private_access_allowed",
                req.principal.principal_id,
                target_ref,
                "allow",
                {"grant_id": grant.grant_id, "action": req.action},
            )
            return GuardDecision.ok({"grant_id": grant.grant_id, "expires_at": grant.expires_at})

        reason = str(req.payload.get("reason") or f"{req.action} on {target_ref}")
        approval_req = store.create_request(
            principal_id=req.principal.principal_id,
            reason=reason,
            target_path=target_ref,
        )
        base_url = (
            self.approval_base_url or ctx.approval_base_url or "http://127.0.0.1:8781"
        ).rstrip("/")
        approval_url = f"{base_url}/approve/{approval_req.request_id}"
        store.record_audit(
            "private_access_locked",
            req.principal.principal_id,
            target_ref,
            "deny",
            {"request_id": approval_req.request_id, "action": req.action},
        )
        return GuardDecision.deny(
            403,
            "PRIVATE_NOTES_LOCKED",
            "Private notes are locked; ask owner to approve via single-use URL",
            extra={
                "request_id": approval_req.request_id,
                "approval_url": approval_url,
            },
        )
