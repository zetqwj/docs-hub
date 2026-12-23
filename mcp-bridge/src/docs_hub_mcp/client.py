"""Stdlib HTTP client for Docs Hub Gateway."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Mapping
import urllib.error
import urllib.parse
import urllib.request

from docs_hub_mcp.transport import open_gateway

from docs_hub_mcp.token_store import redact_obj, redact_secrets

GATEWAY_URL_ENV_VAR = "DOCS_HUB_GATEWAY_URL"
HTTP_TIMEOUT_ENV_VAR = "DOCS_HUB_HTTP_TIMEOUT"
GATEWAY_TIMEOUT_ENV_VAR = "DOCS_HUB_GATEWAY_TIMEOUT"
GATEWAY_TIMEOUT_FALLBACK_ENV_VAR = "DOCS_HUB_TIMEOUT"
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_HEAVY_TIMEOUT_SECONDS = 60.0
HEAVY_TOOLS = frozenset({"doc_lint_run", "asset_upload", "asset_fetch", "inbox_fetch"})
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
PROJECT_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class GatewayError(RuntimeError):
    """Structured, token-redacted error returned by Docs Gateway."""

    def __init__(
        self, message: str, *, status_code: int | None = None,
        code: str = "GATEWAY_ERROR", details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message, self.status_code, self.code = message, status_code, code
        self.details = dict(details or {})

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.status_code is not None:
            payload["status_code"] = self.status_code
        if self.details:
            payload["details"] = self.details
        return payload


class PrivateNotesLockedError(GatewayError):
    """Raised when `_private` requires owner Passkey approval."""

    def __init__(
        self, message: str, *, approval_url: str | None = None,
        request_id: str | None = None, details: Mapping[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        if approval_url:
            merged["approval_url"] = approval_url
        if request_id:
            merged["request_id"] = request_id
        super().__init__(message, status_code=403, code="PRIVATE_NOTES_LOCKED", details=merged)
        self.approval_url, self.request_id = approval_url, request_id


def _validate_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            "Invalid DOCS_HUB_GATEWAY_URL: expected an http:// or https:// URL with host."
        )
    return cleaned


def _extract_error_envelope(body_text: str) -> tuple[str, str, dict[str, Any]]:
    """Extract (code, message, details) from flexible gateway JSON error shapes."""
    try:
        parsed = json.loads(body_text) if body_text.strip() else {}
    except json.JSONDecodeError:
        return "HTTP_ERROR", body_text.strip() or "Gateway returned a non-JSON error.", {}

    if not isinstance(parsed, dict):
        return "HTTP_ERROR", str(parsed), {}

    nested = parsed.get("error")
    if isinstance(nested, dict):
        code = str(nested.get("code") or parsed.get("code") or "HTTP_ERROR")
        message = str(nested.get("message") or parsed.get("message") or "")
        details = {k: v for k, v in nested.items() if k not in {"code", "message"}}
        if isinstance(nested.get("extra"), dict):
            for k, v in nested["extra"].items():
                details.setdefault(k, v)
        for extra_key in ("approval_url", "approve_url", "request_id", "details", "extra"):
            if extra_key in parsed and extra_key not in details:
                details[extra_key] = parsed[extra_key]
        return code, message, details

    code = str(parsed.get("code") or (nested if isinstance(nested, str) else "") or "HTTP_ERROR")
    message = str(parsed.get("message") or parsed.get("detail") or "")
    details = {
        k: v
        for k, v in parsed.items()
        if k not in {"code", "error", "message", "detail"}
    }
    if isinstance(parsed.get("extra"), dict):
        for k, v in parsed["extra"].items():
            details.setdefault(k, v)
    return code, message, details


def _extract_field_nested(details: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    containers: list[Mapping[str, Any]] = [details]
    for sub in ("extra", "details"):
        nested = details.get(sub)
        if isinstance(nested, Mapping):
            containers.append(nested)
    for container in containers:
        for key in keys:
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_approval_url(details: Mapping[str, Any]) -> str | None:
    return _extract_field_nested(details, ("approval_url", "approve_url", "url"))


def _translate_http_error(
    status_code: int,
    raw_body: str,
    known_tokens: tuple[str, ...],
) -> GatewayError:
    safe_body = redact_secrets(raw_body, known_tokens)
    code, raw_message, raw_details = _extract_error_envelope(safe_body)
    safe_details = redact_obj(raw_details, known_tokens)
    safe_msg = redact_secrets(raw_message, known_tokens)
    upper_code = code.upper()

    if status_code == 403 and upper_code == "PRIVATE_NOTES_LOCKED":
        approval_url = _extract_approval_url(safe_details)
        req_id_str = _extract_field_nested(safe_details, ("request_id",))
        if approval_url:
            msg = (
                "Private notes (_private) are locked. "
                f"Owner Passkey approval is required: {approval_url}"
            )
        else:
            msg = (
                safe_msg
                or "Private notes (_private) are locked; owner Passkey approval is required."
            )
        return PrivateNotesLockedError(
            redact_secrets(msg, known_tokens),
            approval_url=approval_url,
            request_id=req_id_str,
            details=safe_details,
        )

    friendly_hints = {
        "DOCUMENT_PROTECTED": "The document write mode does not allow this operation.",
        "GENERATED_DOC_READONLY": "Generated or sync_readonly documents cannot be modified directly.",
        "DOWNSTREAM_MODIFY_FORBIDDEN": "Downstream targets allow read and create only; modifying existing documents is forbidden.",
        "NEVER_AI_FORBIDDEN": "This document is marked ai_policy=never-ai and cannot be accessed by AI agents.",
        "FULL_ISOLATED_FORBIDDEN": "This project has visibility=full_isolated and is restricted strictly to its own token and the owner.",
        "BOT_PEER_WRITE_FORBIDDEN": "Bots cannot modify another bot's _bots/<other_bot>/ drawer.",
    }

    if status_code == 401:
        msg = "Gateway authentication failed (HTTP 401). Verify the configured token."
        return GatewayError(msg, status_code=401, code="UNAUTHORIZED")

    hint = friendly_hints.get(upper_code)
    if hint and safe_msg and safe_msg != hint:
        final_msg = f"{hint} ({safe_msg})"
    elif hint:
        final_msg = hint
    elif safe_msg:
        final_msg = f"Gateway error ({status_code} {upper_code}): {safe_msg}"
    else:
        final_msg = f"Gateway request failed with HTTP {status_code} ({upper_code})."

    return GatewayError(
        redact_secrets(final_msg, known_tokens),
        status_code=status_code,
        code=upper_code,
        details=safe_details if isinstance(safe_details, dict) else {},
    )


class GatewayClient:
    """Stdlib HTTP client calling `POST /api/v1/tools/<tool>` on Docs Gateway."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        heavy_timeout_seconds: float | None = None,
        user_agent: str = "docs-hub-mcp/0.2.0",
    ) -> None:
        self.base_url = _validate_base_url(base_url)
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.timeout_seconds = float(timeout_seconds)
        if heavy_timeout_seconds is not None:
            if heavy_timeout_seconds <= 0:
                raise ValueError("heavy_timeout_seconds must be positive")
            self.heavy_timeout_seconds = float(heavy_timeout_seconds)
        else:
            self.heavy_timeout_seconds = max(self.timeout_seconds, DEFAULT_HEAVY_TIMEOUT_SECONDS)
        self.user_agent = user_agent

    def timeout_for(self, tool_name: str) -> float:
        """Return effective HTTP timeout for `tool_name` (heavier tools get extended budget)."""
        return self.heavy_timeout_seconds if tool_name in HEAVY_TOOLS else self.timeout_seconds

    def call_tool(self, tool_name: str, payload: Mapping[str, Any], token: str) -> dict[str, Any]:
        """POST tool payload to Docs Gateway with Bearer auth and strict redaction."""
        if not TOOL_NAME_RE.match(tool_name):
            raise GatewayError(f"Invalid tool name: {tool_name!r}", code="INVALID_TOOL")
        return self._post_json(
            f"{self.base_url}/api/v1/tools/{tool_name}",
            payload,
            token,
            label=f"tool '{tool_name}'",
            timeout=self.timeout_for(tool_name),
        )

    def upload_asset(self, project: str, filename: str, data: bytes | Path, token: str) -> dict[str, Any]:
        from docs_hub_mcp.assets import http_upload_asset
        return http_upload_asset(self, project, filename, data, token)

    def list_assets(self, project: str, token: str) -> dict[str, Any]:
        from docs_hub_mcp.assets import http_list_assets
        return http_list_assets(self, project, token)

    def download_asset(self, project: str, filename: str, token: str) -> tuple[bytes, dict[str, str]]:
        from docs_hub_mcp.assets import http_download_asset
        return http_download_asset(self, project, filename, token)

    def download_inbox_file(self, project: str, rel_path: str, token: str, dest_path: str | Path) -> dict[str, Any]:
        from docs_hub_mcp.inbox import http_download_inbox_file
        return http_download_inbox_file(self, project, rel_path, token, dest_path)

    def _post_json(
        self, url: str, payload: Mapping[str, Any], token: str, *, label: str, timeout: float | None = None
    ) -> dict[str, Any]:
        if not token or not token.strip():
            raise GatewayError("Missing authentication token.", code="MISSING_TOKEN")
        clean_token = token.strip()
        known_tokens = (clean_token,)
        eff_timeout = self.timeout_seconds if timeout is None else float(timeout)
        encoded_body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url=url, data=encoded_body, method="POST",
            headers={"Authorization": f"Bearer {clean_token}", "Content-Type": "application/json; charset=utf-8", "Accept": "application/json", "User-Agent": self.user_agent},
        )
        try:
            with open_gateway(request, timeout=eff_timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                err_body = ""
            finally:
                exc.close()
            raise _translate_http_error(exc.code, err_body, known_tokens) from None
        except TimeoutError:
            raise GatewayError(f"Gateway request timed out after {eff_timeout:.1f}s for {label}.", code="GATEWAY_TIMEOUT") from None
        except urllib.error.URLError as exc:
            reason = redact_secrets(str(exc.reason), known_tokens)
            raise GatewayError(f"Unable to reach Docs Gateway at {self.base_url}: {reason}", code="GATEWAY_UNREACHABLE") from None
        try:
            parsed = json.loads(raw_text) if raw_text.strip() else {}
        except json.JSONDecodeError:
            raise GatewayError("Docs Gateway returned invalid JSON response.", code="INVALID_GATEWAY_RESPONSE") from None
        redacted = redact_obj(parsed, known_tokens)
        return redacted if isinstance(redacted, dict) else {"result": redacted}

    def __repr__(self) -> str:
        return (
            f"GatewayClient(base_url={self.base_url!r}, timeout_seconds={self.timeout_seconds!r}, "
            f"heavy_timeout_seconds={self.heavy_timeout_seconds!r})"
        )
