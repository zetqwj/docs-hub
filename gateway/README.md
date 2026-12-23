# Docs Gateway

The gateway serves the document API and a separate owner interface. Start with the [local example](../QUICKSTART.md). Python 3.11+, Git, SQLite FTS5 and timezone data are required for the default setup.

| Setting | Purpose |
| --- | --- |
| `DOCS_ROOT` | UTF-8 Markdown, attachments and optional Git history |
| `STATE_DIR` | Project registry, token digests, private approvals and SQLite indexes |
| `INBOX_ROOT` | Optional read-only file source |
| `GIT_AUTO_COMMIT` | Set to `false` to disable automatic Git commits |
| `API_HOST`, `API_PORT` | Document API, default loopback port 8780 when launched directly |
| `OWNER_UI_HOST`, `OWNER_UI_PORT` | Trusted owner listener, default loopback port 8781 |
| `POLICY_PATH` | Optional JSON configuration for the guard chain |

Send UTF-8 JSON to `POST /api/v1/tools/<tool>` with bearer authentication for document operations. File transfers, delivery of messages and semantic search also have specialized HTTP routes used by the [MCP bridge](../mcp-bridge/README.md). Owner endpoints use a separate identity check.

See [Architecture](../ARCHITECTURE.md) for document modes and reserved paths. Keep state and credentials outside the document tree.

## Optional settings

| Variable | Default and behavior |
| --- | --- |
| `DOCS_HUB_USAGE` | `false`. Set to `true` for document read counts and last read timestamps. Eligible reads return `usage`. |
| `DOCS_HUB_AUDIT_DAYS` | `0` disables the extra HTTP event log. Use 1–365 days. Expired rows are pruned on startup and event reads and writes. |
| `DOCS_HUB_AUDIT_FIELDS` | `action,status`. Optional `tier`. Event timestamps use Unix seconds. The owner can see the latest 100 events under `/dash/audit`. The existing private approval log is separate. |
| `DOCS_WIKI_CONFIG` | Unset. See [docs-wiki](../QUICKSTART.md#optional-docs-wiki) for the optional reader and compiler. |
| `DOCS_HUB_SEARCH_WEIGHTS` | Unset. See [search and evaluation](../ARCHITECTURE.md#search-and-evaluation). |
