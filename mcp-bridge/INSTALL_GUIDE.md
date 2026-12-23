# Client setup

Use Python 3.11 or newer. The bridge needs no third-party Python packages.

1. Copy [the sample pointer](../examples/.docs-hub.example.json) into the client workspace as `.docs-hub.json`. Adjust the slug, tier, scope and root to match the project registry. Keep secrets out of this file.
2. Set `DOCS_HUB_GATEWAY_URL` for the agent process. Pass `DOCS_HUB_TOKEN` through the client's secret manager. On macOS, the alternative is a generic Keychain password with service `docs-hub-token:<project>`. The environment takes precedence.
3. Configure a stdio MCP server. Replace both absolute paths in this generic client example.

```json
{
  "mcpServers": {
    "docs-hub": {
      "command": "python3",
      "args": ["-B", "-m", "docs_hub_mcp", "--workspace", "/path/to/client-workspace"],
      "env": {
        "PYTHONPATH": "/path/to/docs-hub/mcp-bridge/src",
        "DOCS_HUB_GATEWAY_URL": "http://127.0.0.1:8780"
      }
    }
  }
}
```

When `--workspace` is omitted, discovery starts at `DOCS_HUB_WORKSPACE` or the current directory. Set `DOCS_HUB_GATEWAY_TIMEOUT` in seconds to adjust request timeouts. Set `DOCS_HUB_HOST_ID` only if a logical label is needed. It defaults to `client`.

Test discovery with `--check`, then use `docs_tree` to confirm the gateway accepts the credential. See [Quickstart](../QUICKSTART.md) for a temporary client and server.

## Local HTTP and SSE

Create a JSON file outside the checkout. Each profile uses a fixed upstream gateway credential and an independent client credential. The gateway token controls the permissions. The project field sets the default target. Use a dedicated project token with the intended scope.

```json
{
  "sample": {
    "project": "project-alpha",
    "root_path": "projects/project-alpha",
    "token_env": "DOCS_HUB_TOKEN",
    "client_env": "SAMPLE_CLIENT_KEY"
  }
}
```

Set `DOCS_HUB_PROFILES` to the file path. Supply `DOCS_HUB_GATEWAY_URL` (HTTPS or loopback HTTP), `DOCS_HUB_TOKEN` and `SAMPLE_CLIENT_KEY` via a secret manager. Use an independent random URL-safe client key of 32 or more characters for each profile. Run from the checkout root.

```sh
PYTHONPATH=mcp-bridge/src python3 -B -m docs_hub_mcp.http_server
```

The server binds to `127.0.0.1` on `DOCS_HUB_HTTP_PORT` (default 8790). Send the client key as a bearer header to `/sample/mcp` for JSON-RPC POST. For SSE, GET `/sample/sse` and POST to the returned messages endpoint with the same header. Sessions belong to one profile. The health check at `/healthz` is anonymous. Use stdio for file transfers.
