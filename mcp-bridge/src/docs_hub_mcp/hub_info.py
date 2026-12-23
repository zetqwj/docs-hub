"""Docs Hub version banner resolver and workspace_info payload builder."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request

from docs_hub_mcp.transport import open_gateway

from docs_hub_mcp.client import GatewayClient
from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.token_store import TokenStore, TokenStoreError, redact_secrets

DEFAULT_HUB_VERSION = "unknown"
_VERSION_FETCH_TIMEOUT_SECONDS = 2.0


def default_hub_banner() -> dict[str, str]:
    """Return bundled Docs Hub version banner defaults."""
    return {
        "hub_version": DEFAULT_HUB_VERSION,
    }


def fetch_hub_version_banner(
    client: GatewayClient | None,
    token: str | None,
) -> dict[str, str]:
    """Query GET /api/v1/workspace_info for the live version banner; fall back cleanly."""
    banner = default_hub_banner()
    if client is None or not token or not token.strip():
        return banner
    req = urllib.request.Request(
        url=f"{client.base_url}/api/v1/workspace_info",
        method="GET",
        headers={
            "Authorization": f"Bearer {token.strip()}",
            "Accept": "application/json",
            "User-Agent": client.user_agent,
        },
    )
    try:
        with open_gateway(req, timeout=min(client.timeout_seconds, _VERSION_FETCH_TIMEOUT_SECONDS)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        data = parsed.get("data") if isinstance(parsed, dict) else None
        if isinstance(data, dict):
            for key in ("hub_version",):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    banner[key] = val.strip()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return banner
    return banner


def build_workspace_info_payload(
    *,
    server_name: str,
    server_version: str,
    current_host: str,
    client: GatewayClient | None,
    token_store: TokenStore,
    pointer: WorkspacePointer | None,
    workspace_dir: Path | None,
    gateway_url: str | None,
) -> dict[str, Any]:
    """Assemble non-secret workspace_info payload including the hub version banner."""
    project = pointer.project if pointer else None
    token: str | None = None
    token_configured = False
    token_status = "missing"
    try:
        token = token_store.get_token(project)
        token_configured = True
        token_status = "configured"
    except TokenStoreError as exc:
        token_configured = False
        token_status = redact_secrets(str(exc))

    banner = fetch_hub_version_banner(client, token)
    return {
        "hub_version": banner["hub_version"],
        "server": {"name": server_name, "version": server_version},
        "current_host": current_host,
        "detected": pointer is not None,
        "token_source": token_store.source_name(project),
        "token_configured": token_configured,
        "token_status": token_status,
        "pointer": pointer.to_public_dict() if pointer else None,
    }
