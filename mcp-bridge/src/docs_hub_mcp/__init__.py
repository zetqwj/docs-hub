"""Global stdio MCP bridge for Docs Hub Gateway."""

from __future__ import annotations

from docs_hub_mcp.client import (
    GatewayClient,
    GatewayError,
    PrivateNotesLockedError,
)
from docs_hub_mcp.detector import (
    POINTER_FILENAME,
    SUPPORTED_SCHEMA,
    PointerError,
    PointerSecurityError,
    PointerValidationError,
    WorkspacePointer,
    detect_workspace_pointer,
    load_workspace_pointer,
)
from docs_hub_mcp.server import McpStdioServer
from docs_hub_mcp.token_store import (
    EnvTokenStore,
    InMemoryTokenStore,
    MacOSKeychainStore,
    TokenNotFoundError,
    TokenStore,
    TokenStoreError,
    redact_obj,
    redact_secrets,
    resolve_token_store,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "POINTER_FILENAME",
    "SUPPORTED_SCHEMA",
    "WorkspacePointer",
    "PointerError",
    "PointerSecurityError",
    "PointerValidationError",
    "detect_workspace_pointer",
    "load_workspace_pointer",
    "TokenStore",
    "TokenStoreError",
    "TokenNotFoundError",
    "EnvTokenStore",
    "MacOSKeychainStore",
    "InMemoryTokenStore",
    "resolve_token_store",
    "redact_secrets",
    "redact_obj",
    "GatewayClient",
    "GatewayError",
    "PrivateNotesLockedError",
    "McpStdioServer",
]
