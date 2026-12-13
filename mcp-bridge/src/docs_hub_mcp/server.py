"""MCP JSON-RPC 2.0 stdio server for docs-hub-mcp."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, BinaryIO, Mapping

from docs_hub_mcp.assets import ASSET_TOOL_NAMES, execute_asset_tool
from docs_hub_mcp.client import GatewayClient, GatewayError
from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.dispatch import DISPATCH_TOOL_NAMES, execute_dispatch_tool
from docs_hub_mcp.hub_info import build_workspace_info_payload
from docs_hub_mcp.inbox import INBOX_STREAM_TOOL_NAMES, execute_inbox_fetch
from docs_hub_mcp.semantic import SEMANTIC_TOOL_NAMES, execute_semantic_search
from docs_hub_mcp.token_store import TokenStore, TokenStoreError, redact_obj, redact_secrets
from docs_hub_mcp.tools import (
    ALL_TOOL_NAMES,
    LOCAL_TOOL_NAMES,
    get_tool_definitions,
    prepare_gateway_arguments,
)

SERVER_NAME = "docs-hub-mcp"
SERVER_VERSION = "0.1.0"
HOST_ID_ENV_VAR = "DOCS_HUB_HOST_ID"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})


def resolve_current_host(env: Mapping[str, str] | None = None) -> str:
    """Resolve current logical host ID from DOCS_HUB_HOST_ID or a generic client label."""
    source = os.environ if env is None else env
    configured = str(source.get(HOST_ID_ENV_VAR, "") or "").strip()
    if configured:
        return configured
    return "client"


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_result(payload: Any, *, is_error: bool = False, known_tokens: tuple[str, ...] = ()) -> dict[str, Any]:
    safe_payload = redact_obj(payload, known_tokens)
    text = (
        safe_payload
        if isinstance(safe_payload, str)
        else json.dumps(safe_payload, ensure_ascii=False, indent=2)
    )
    text = redact_secrets(text, known_tokens)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def read_jsonrpc_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message supporting both newline-delimited and Content-Length framing.

    Returns (message_dict_or_None_on_EOF, framing_mode) where framing_mode is
    'newline' or 'content-length'.
    """
    while True:
        raw_line = stream.readline()
        if not raw_line:
            return None, "newline"
        stripped = raw_line.strip()
        if not stripped:
            continue

        lower = stripped.lower()
        if lower.startswith(b"content-length:"):
            length_str = stripped.split(b":", 1)[1].strip()
            try:
                content_length = int(length_str)
            except ValueError as exc:
                raise ValueError(f"Invalid Content-Length header: {length_str!r}") from exc
            while True:
                header_line = stream.readline()
                if not header_line or header_line in {b"\r\n", b"\n"}:
                    break
            body = stream.read(content_length)
            if len(body) < content_length:
                return None, "content-length"
            parsed = json.loads(body.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON-RPC payload must be an object")
            return parsed, "content-length"

        parsed = json.loads(stripped.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON-RPC payload must be an object")
        return parsed, "newline"


def write_jsonrpc_message(
    stream: BinaryIO,
    message: Mapping[str, Any],
    *,
    framing: str = "newline",
) -> None:
    """Write one JSON-RPC message in newline-delimited or Content-Length framing."""
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


class McpStdioServer:
    """MCP JSON-RPC 2.0 server bridging local workspace context to Docs Gateway."""

    def __init__(
        self,
        *,
        client: GatewayClient | None,
        token_store: TokenStore,
        pointer: WorkspacePointer | None = None,
        workspace_dir: Path | None = None,
        gateway_url: str | None = None,
        current_host: str | None = None,
    ) -> None:
        self.client = client
        self.token_store = token_store
        self.pointer = pointer
        self.workspace_dir = workspace_dir
        self.gateway_url = gateway_url or (client.base_url if client else None)
        self.current_host = (current_host or "").strip() or resolve_current_host()
        self._tools = get_tool_definitions()

    def build_workspace_info(self) -> dict[str, Any]:
        """Return non-secret local pointer, hub version banner, and runtime metadata."""
        return build_workspace_info_payload(
            server_name=SERVER_NAME,
            server_version=SERVER_VERSION,
            current_host=self.current_host,
            client=self.client,
            token_store=self.token_store,
            pointer=self.pointer,
            workspace_dir=self.workspace_dir,
            gateway_url=self.gateway_url,
        )

    def _call_gateway_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if self.client is None:
            return _tool_result(
                {
                    "error": "GATEWAY_NOT_CONFIGURED",
                    "message": "DOCS_HUB_GATEWAY_URL is not configured.",
                },
                is_error=True,
            )

        auth_project = self.pointer.project if self.pointer else None
        try:
            token = self.token_store.get_token(auth_project)
        except TokenStoreError as exc:
            return _tool_result(
                {
                    "error": "TOKEN_UNAVAILABLE",
                    "message": redact_secrets(str(exc)),
                    "token_source": self.token_store.source_name(auth_project),
                },
                is_error=True,
            )

        known_tokens = (token,)
        payload = prepare_gateway_arguments(tool_name, arguments, self.pointer)
        try:
            result = self.client.call_tool(tool_name, payload, token)
        except GatewayError as exc:
            return _tool_result(exc.to_payload(), is_error=True, known_tokens=known_tokens)
        except Exception as exc:  # pragma: no cover - defensive boundary
            safe_err = redact_secrets(str(exc), known_tokens)
            return _tool_result(
                {"error": "INTERNAL_BRIDGE_ERROR", "message": safe_err},
                is_error=True,
                known_tokens=known_tokens,
            )

        return _tool_result(result, is_error=False, known_tokens=known_tokens)

    def _handle_tools_call(self, req_id: Any, params: Any) -> dict[str, Any]:
        if not isinstance(params, Mapping):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(tool_name, str) or tool_name not in ALL_TOOL_NAMES:
            return _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name!r}")
        if not isinstance(arguments, Mapping):
            return _jsonrpc_error(req_id, -32602, "Tool arguments must be a JSON object")

        if tool_name in LOCAL_TOOL_NAMES:
            return _jsonrpc_result(req_id, _tool_result(self.build_workspace_info(), is_error=False))

        if tool_name in ASSET_TOOL_NAMES:
            payload, is_err, known = execute_asset_tool(
                tool_name=tool_name, client=self.client, token_store=self.token_store,
                pointer=self.pointer, workspace_dir=self.workspace_dir, arguments=arguments,
            )
            return _jsonrpc_result(req_id, _tool_result(payload, is_error=is_err, known_tokens=known))
        if tool_name in INBOX_STREAM_TOOL_NAMES:
            payload, is_err, known = execute_inbox_fetch(
                client=self.client, token_store=self.token_store,
                pointer=self.pointer, workspace_dir=self.workspace_dir, arguments=arguments,
            )
            return _jsonrpc_result(req_id, _tool_result(payload, is_error=is_err, known_tokens=known))
        if tool_name in DISPATCH_TOOL_NAMES:
            payload, is_err, known = execute_dispatch_tool(
                tool_name=tool_name, client=self.client, token_store=self.token_store,
                pointer=self.pointer, arguments=arguments,
            )
            return _jsonrpc_result(req_id, _tool_result(payload, is_error=is_err, known_tokens=known))
        if tool_name in SEMANTIC_TOOL_NAMES:
            payload, is_err, known = execute_semantic_search(
                client=self.client, token_store=self.token_store, pointer=self.pointer, arguments=arguments,
            )
            return _jsonrpc_result(req_id, _tool_result(payload, is_error=is_err, known_tokens=known))
        return _jsonrpc_result(req_id, self._call_gateway_tool(tool_name, arguments))

    def handle_message(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request or notification."""
        if message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(message.get("id"), -32600, "Invalid Request: jsonrpc must be '2.0'")

        method = message.get("method")
        req_id = message.get("id")
        is_notification = "id" not in message

        if not isinstance(method, str) or not method:
            return None if is_notification else _jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if method == "initialize":
            params = message.get("params") or {}
            requested = params.get("protocolVersion") if isinstance(params, Mapping) else None
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": self._tools})

        if method == "tools/call":
            return self._handle_tools_call(req_id, message.get("params"))

        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def serve_forever(self, stdin: BinaryIO, stdout: BinaryIO) -> None:
        """Run the stdio loop until EOF on stdin."""
        while True:
            try:
                message, framing = read_jsonrpc_message(stdin)
            except (ValueError, json.JSONDecodeError) as exc:
                write_jsonrpc_message(
                    stdout,
                    _jsonrpc_error(None, -32700, f"Parse error: {redact_secrets(str(exc))}"),
                    framing="newline",
                )
                continue
            if message is None:
                return
            response = self.handle_message(message)
            if response is not None:
                write_jsonrpc_message(stdout, response, framing=framing)
