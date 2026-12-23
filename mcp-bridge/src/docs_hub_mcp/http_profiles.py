"""Fixed identities for the optional local HTTP transport."""
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from docs_hub_mcp.client import GatewayClient
from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.server import McpStdioServer, _jsonrpc_error
from docs_hub_mcp.token_store import InMemoryTokenStore

_LOCAL = {"workspace_info", "asset_upload", "asset_fetch", "inbox_fetch"}


class Profile(McpStdioServer):
    def __init__(self, name, project, root, url, token, bearer):
        pointer = WorkspacePointer(project, "project", "personal", None, None, root, "remote")
        super().__init__(client=GatewayClient(url), token_store=InMemoryTokenStore(default_token=token),
                         pointer=pointer, current_host="client")
        self.bearer = bearer
        self._tools = [t for t in self._tools if t["name"] not in _LOCAL]

    def _handle_tools_call(self, req_id, params):
        if not isinstance(params, dict) or params.get("name") in _LOCAL:
            return _jsonrpc_error(req_id, -32602, "Tool unavailable over HTTP")
        return super()._handle_tools_call(req_id, params)


def load_profiles(filename, url):
    parsed = urlsplit(url)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not (parsed.scheme == "https" or
                    parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"})):
        raise ValueError("Use HTTPS or local HTTP")
    config = json.loads(Path(filename).read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not config:
        raise ValueError("Expected named profiles")
    profiles, clients, upstream = {}, set(), set()
    for name, row in config.items():
        if (name == "healthz" or not re.fullmatch(r"[a-zA-Z0-9_-]+", name)
                or set(row) != {"project", "root_path", "token_env", "client_env"}
                or not all(isinstance(v, str) and v.strip() for v in row.values())):
            raise ValueError("Invalid profile")
        token, bearer = os.environ[row["token_env"]].strip(), os.environ[row["client_env"]].strip()
        clients.add(bearer)
        upstream.add(token)
        if (not token or not re.fullmatch(r"[a-zA-Z0-9._~-]{32,}", bearer)
                or len(clients) <= len(profiles) or clients & upstream):
            raise ValueError("Provide independent, high entropy client and gateway secrets")
        profiles[name] = Profile(name, row["project"], row["root_path"], url, token, bearer)
    return profiles
