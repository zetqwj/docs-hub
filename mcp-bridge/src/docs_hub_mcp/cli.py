"""Command-line entrypoint for the docs-hub-mcp stdio bridge."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Mapping, Sequence

from docs_hub_mcp.client import (
    DEFAULT_TIMEOUT_SECONDS,
    GATEWAY_TIMEOUT_ENV_VAR,
    GATEWAY_TIMEOUT_FALLBACK_ENV_VAR,
    GATEWAY_URL_ENV_VAR,
    HTTP_TIMEOUT_ENV_VAR,
    GatewayClient,
)
from docs_hub_mcp.detector import (
    PointerError,
    detect_workspace_pointer,
    resolve_start_dir,
)
from docs_hub_mcp.server import McpStdioServer, resolve_current_host
from docs_hub_mcp.token_store import redact_secrets, resolve_token_store


def _parse_timeout(raw: str | None, default: float = DEFAULT_TIMEOUT_SECONDS) -> float:
    if raw is None or not raw.strip():
        return default
    value = float(raw.strip())
    if value <= 0:
        raise ValueError("Gateway timeout must be a positive number.")
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="docs-hub-mcp",
        description="Local stdio MCP bridge for Docs Hub Gateway.",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Workspace directory to start upward .docs-hub.json detection (default: DOCS_HUB_WORKSPACE or cwd).",
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help=f"Docs Gateway base URL (default: ${GATEWAY_URL_ENV_VAR}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=(
            f"HTTP timeout in seconds (default: ${HTTP_TIMEOUT_ENV_VAR}, "
            f"${GATEWAY_TIMEOUT_ENV_VAR}, fallback ${GATEWAY_TIMEOUT_FALLBACK_ENV_VAR}, "
            f"or {DEFAULT_TIMEOUT_SECONDS})."
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Print detected workspace pointer & token source metadata as JSON (no secrets) and exit.",
    )
    return parser


def create_server(
    *,
    workspace: str | Path | None = None,
    gateway_url: str | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: str | Path | None = None,
) -> McpStdioServer:
    """Wire detector, token store, and gateway client into an McpStdioServer."""
    source_env = os.environ if env is None else env
    workspace_dir = resolve_start_dir(workspace, env=source_env)
    pointer = detect_workspace_pointer(workspace_dir, env=source_env, home_dir=home_dir)
    token_store = resolve_token_store(source_env)

    resolved_url = (
        gateway_url
        or source_env.get(GATEWAY_URL_ENV_VAR, "")
        or source_env.get("DOCS_HUB_URL", "")
    ).strip() or None
    raw_timeout = (
        source_env.get(HTTP_TIMEOUT_ENV_VAR, "").strip()
        or source_env.get(GATEWAY_TIMEOUT_ENV_VAR, "").strip()
        or source_env.get(GATEWAY_TIMEOUT_FALLBACK_ENV_VAR, "").strip()
        or None
    )
    resolved_timeout = timeout if timeout is not None else _parse_timeout(raw_timeout)
    client = (
        GatewayClient(resolved_url, timeout_seconds=resolved_timeout)
        if resolved_url
        else None
    )

    return McpStdioServer(
        client=client,
        token_store=token_store,
        pointer=pointer,
        workspace_dir=workspace_dir,
        gateway_url=resolved_url,
        current_host=resolve_current_host(source_env),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        server = create_server(
            workspace=args.workspace,
            gateway_url=args.gateway_url,
            timeout=args.timeout,
        )
    except (PointerError, ValueError) as exc:
        sys.stderr.write(f"docs-hub-mcp configuration error: {redact_secrets(str(exc))}\n")
        return 2

    if args.check:
        info = server.build_workspace_info()
        sys.stdout.write(json.dumps(info, ensure_ascii=False, indent=2) + "\n")
        return 0

    try:
        server.serve_forever(sys.stdin.buffer, sys.stdout.buffer)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
