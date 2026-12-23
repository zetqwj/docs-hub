"""Cross-bot and cross-project Dispatch Mailbox HTTP helpers and MCP tool definitions."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from docs_hub_mcp.transport import open_gateway
from typing import Any, Mapping

from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.token_store import TokenStore, TokenStoreError, redact_obj, redact_secrets

DISPATCH_TOOL_NAMES = frozenset({"dispatch_send", "dispatch_list", "dispatch_ack"})

DISPATCH_TOOL_DEFS: tuple[dict[str, Any], ...] = (
    {
        "name": "dispatch_send",
        "description": (
            "Send an async tagged dispatch message (stored in sender's _dispatch/) to an active project or bot "
            "with optional wiki:// and wiki-asset:// attachments and reply_to threading."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_project": {"type": "string", "description": "Active target project or bot slug."},
                "title": {"type": "string", "description": "Concise single-line subject (<= 200 chars)."},
                "body": {"type": "string", "description": "Markdown handoff/request summary (<= 16 KB)."},
                "kind": {"type": "string", "enum": ["handoff", "request", "notice", "reply"], "default": "handoff"},
                "refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional wiki:// and/or wiki-asset:// URIs readable by the sender.",
                },
                "reply_to": {"type": "string", "description": "Optional parent dispatch msg_id."},
            },
            "required": ["target_project", "title", "body"],
        },
    },
    {
        "name": "dispatch_list",
        "description": (
            "List dispatch mailbox messages for your own project/bot (or a lead_bot's managed project via target) "
            "filtered by box (inbox|outbox|all) and status (unread|checked|all)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "box": {"type": "string", "enum": ["inbox", "outbox", "all"], "default": "inbox"},
                "status": {"type": "string", "enum": ["unread", "checked", "all"], "default": "unread"},
                "target": {"type": "string", "description": "Optional managed project slug (for lead_bot/curator)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
        },
    },
    {
        "name": "dispatch_ack",
        "description": (
            "Acknowledge a received dispatch message (Unread -> Check) with optional 1-line note and wiki:// document reference. "
            "Strictly restricted to the target project or its lead_bot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "msg_id": {"type": "string", "description": "Unique dispatch message ID to acknowledge."},
                "note": {"type": "string", "description": "Optional concise 1-line acknowledgment note."},
                "ref": {"type": "string", "description": "Optional wiki:// or wiki-asset:// URI to resulting document."},
            },
            "required": ["msg_id"],
        },
    },
)


def http_dispatch_list(client: Any, params: Mapping[str, Any], token: str) -> dict[str, Any]:
    """GET /api/v1/dispatch/list with Bearer auth and strict secret redaction."""
    from docs_hub_mcp.client import GatewayError, _translate_http_error

    clean_token = (token or "").strip()
    if not clean_token:
        raise GatewayError("Missing authentication token.", code="MISSING_TOKEN")
    known_tokens = (clean_token,)
    query_pairs: list[tuple[str, str]] = []
    for key in ("box", "status", "target", "limit"):
        val = params.get(key)
        if val is not None and str(val).strip():
            query_pairs.append((key, str(val).strip()))
    qs = urllib.parse.urlencode(query_pairs)
    url = f"{client.base_url}/api/v1/dispatch/list" + (f"?{qs}" if qs else "")
    req = urllib.request.Request(
        url=url,
        method="GET",
        headers={
            "Authorization": f"Bearer {clean_token}",
            "Accept": "application/json",
            "User-Agent": client.user_agent,
        },
    )
    timeout = client.timeout_for("dispatch_list")
    try:
        with open_gateway(req, timeout=timeout) as resp:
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
        raise GatewayError(f"Gateway request timed out after {timeout:.1f}s for dispatch_list.", code="GATEWAY_TIMEOUT") from None
    except urllib.error.URLError as exc:
        reason = redact_secrets(str(exc.reason), known_tokens)
        raise GatewayError(f"Unable to reach Docs Gateway at {client.base_url}: {reason}", code="GATEWAY_UNREACHABLE") from None
    try:
        parsed = json.loads(raw_text) if raw_text.strip() else {}
    except json.JSONDecodeError:
        raise GatewayError("Docs Gateway returned invalid JSON response.", code="INVALID_GATEWAY_RESPONSE") from None
    redacted = redact_obj(parsed, known_tokens)
    return redacted if isinstance(redacted, dict) else {"result": redacted}


def execute_dispatch_tool(
    *,
    tool_name: str,
    client: Any,
    token_store: TokenStore,
    pointer: WorkspacePointer | None,
    arguments: Mapping[str, Any],
) -> tuple[Any, bool, tuple[str, ...]]:
    """Execute dispatch_send, dispatch_list, or dispatch_ack via dedicated REST endpoints."""
    from docs_hub_mcp.client import GatewayError

    if client is None:
        return ({"error": "GATEWAY_NOT_CONFIGURED", "message": "DOCS_HUB_GATEWAY_URL is not configured."}, True, ())
    auth_project = pointer.project if pointer else None
    try:
        token = token_store.get_token(auth_project)
    except TokenStoreError as exc:
        return (
            {
                "error": "TOKEN_UNAVAILABLE",
                "message": redact_secrets(str(exc)),
                "token_source": token_store.source_name(auth_project),
            },
            True,
            (),
        )
    known = (token,)
    payload = dict(arguments or {})
    try:
        if tool_name == "dispatch_send":
            res = client._post_json(f"{client.base_url}/api/v1/dispatch/send", payload, token, label="dispatch_send")
        elif tool_name == "dispatch_list":
            res = http_dispatch_list(client, payload, token)
        elif tool_name == "dispatch_ack":
            res = client._post_json(f"{client.base_url}/api/v1/dispatch/ack", payload, token, label="dispatch_ack")
        else:
            return ({"error": "UNKNOWN_TOOL", "message": f"Unknown dispatch tool: {tool_name}"}, True, known)
        return (res, False, known)
    except GatewayError as exc:
        return (exc.to_payload(), True, known)
    except Exception as exc:
        return ({"error": "INTERNAL_BRIDGE_ERROR", "message": redact_secrets(str(exc), known)}, True, known)
