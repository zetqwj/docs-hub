# Docs Hub MCP bridge

This Python stdio server provides 22 tools over JSON-RPC. See [installation](INSTALL_GUIDE.md).

| Use | Tools |
| --- | --- |
| Explore | `workspace_info`, `docs_tree`, `docs_read`, `docs_graph` |
| Edit | `docs_create`, `docs_update`, `docs_patch`, `docs_append` |
| Find | `docs_search`, `semantic_search`, `knowledge_map`, `knowhow_search` |
| Transfer | `asset_upload`, `asset_list`, `asset_fetch`, `inbox_list`, `inbox_fetch` |
| Collaborate | `dispatch_send`, `dispatch_list`, `dispatch_ack` |
| Check | `doc_lint_run`, `wiki_request_access` |

Use `tools/list` to discover argument schemas. The server uses the project in `.docs-hub.json` as the default target. An explicit target does not grant additional access.
