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
