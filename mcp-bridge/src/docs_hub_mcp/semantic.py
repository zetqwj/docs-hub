"""Adaptive Retrieval (`semantic_search`) MCP tool definition and HTTP helper."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from docs_hub_mcp.transport import open_gateway
from typing import Any, Mapping

from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.token_store import TokenStore, TokenStoreError, redact_obj, redact_secrets

SEMANTIC_TOOL_NAMES = frozenset({"semantic_search"})

SEMANTIC_TOOL_DEFS: tuple[dict[str, Any], ...] = (
    {
        "name": "semantic_search",
        "description": (
            "Adaptive Retrieval semantic vector search (Qdrant + bge-m3 + bge-reranker) across readable Track A wiki docs. "
            "Use knowledge_map for overview/knowhow, docs_search for exact keywords/filenames/codes, and semantic_search "
            "when searching by concept, meaning, or fuzzy memory. Strictly enforces RBAC/isolation/never-ai "
            "(legacy/ excluded unless include_legacy=true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Natural-language concept or meaning query."},
                "target": {"type": "string", "description": "Optional project slug or '_shared' to narrow scope."},
                "doc_type": {"type": "string", "description": "Optional doc_type filter (e.g. knowhow, guide, note)."},
                "from_date": {"type": "string", "format": "date"},
                "to_date": {"type": "string", "format": "date"},
                "rerank": {"type": "boolean"},
                "include_legacy": {"type": "boolean", "default": False},
                "include_archive": {"type": "boolean", "default": False},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
            },
            "required": ["query"],
        },
    },
)


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raw = str(value).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off", ""):
        return False
    return bool(value)


def http_semantic_search(client: Any, params: Mapping[str, Any], token: str) -> dict[str, Any]:
    """GET /api/v1/semantic_search with Bearer auth and strict secret redaction."""
    from docs_hub_mcp.client import GatewayError, _translate_http_error

    clean_token = (token or "").strip()
    if not clean_token:
        raise GatewayError("Missing authentication token.", code="MISSING_TOKEN")
    known_tokens = (clean_token,)

    query_val = str(params.get("query") or params.get("q") or "").strip()
    query_pairs: list[tuple[str, str]] = [("q", query_val)] if query_val else []
    for key in ("target", "doc_type", "top_k", "from_date", "to_date"):
        val = params.get(key)
        if val is not None and str(val).strip():
            query_pairs.append((key, str(val).strip()))
    for bkey in ("include_legacy", "include_archive", "rerank"):
        if bkey in params and params[bkey] is not None:
            query_pairs.append((bkey, "true" if _coerce_bool(params[bkey]) else "false"))

    qs = urllib.parse.urlencode(query_pairs)
    url = f"{client.base_url}/api/v1/semantic_search" + (f"?{qs}" if qs else "")
    req = urllib.request.Request(
        url=url,
        method="GET",
        headers={
            "Authorization": f"Bearer {clean_token}",
            "Accept": "application/json",
            "User-Agent": client.user_agent,
        },
    )
    timeout = client.timeout_for("semantic_search")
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
        raise GatewayError(f"Gateway request timed out after {timeout:.1f}s for semantic_search.", code="GATEWAY_TIMEOUT") from None
    except urllib.error.URLError as exc:
        reason = redact_secrets(str(exc.reason), known_tokens)
        raise GatewayError(f"Unable to reach Docs Gateway at {client.base_url}: {reason}", code="GATEWAY_UNREACHABLE") from None
    try:
        parsed = json.loads(raw_text) if raw_text.strip() else {}
    except json.JSONDecodeError:
        raise GatewayError("Docs Gateway returned invalid JSON response.", code="INVALID_GATEWAY_RESPONSE") from None
    redacted = redact_obj(parsed, known_tokens)
    return redacted if isinstance(redacted, dict) else {"result": redacted}


def execute_semantic_search(
    *,
    client: Any,
    token_store: TokenStore,
    pointer: WorkspacePointer | None,
    arguments: Mapping[str, Any],
) -> tuple[Any, bool, tuple[str, ...]]:
    """Execute MCP tool (`semantic_search`) via GET /api/v1/semantic_search."""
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
        res = http_semantic_search(client, payload, token)
        return (res, False, known)
    except GatewayError as exc:
        return (exc.to_payload(), True, known)
    except Exception as exc:
        return ({"error": "INTERNAL_BRIDGE_ERROR", "message": redact_secrets(str(exc), known)}, True, known)
