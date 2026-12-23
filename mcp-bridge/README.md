# Docs Hub MCP bridge

This Python stdio server provides 26 tools over JSON-RPC. See [installation](INSTALL_GUIDE.md).

| Use | Tools |
| --- | --- |
| Explore | `workspace_info`, `docs_tree`, `docs_read`, `docs_graph` |
| Edit | `docs_create`, `docs_update`, `docs_patch`, `docs_append` |
| Find | `docs_search`, `semantic_search`, `knowledge_map`, `knowhow_search` |
| Transfer | `asset_upload`, `asset_list`, `asset_fetch`, `inbox_list`, `inbox_fetch` |
| Collaborate | `dispatch_send`, `dispatch_list`, `dispatch_ack` |
| Recover | `draft_save`, `draft_list`, `draft_discard` |
| Evaluate | `knowledge_feedback` |
| Check | `doc_lint_run`, `wiki_request_access` |

Use `tools/list` to discover argument schemas. The server uses the project in `.docs-hub.json` as the default target. An explicit target does not grant additional access.

The [HTTP transport](INSTALL_GUIDE.md#local-http-and-sse) exposes 22 tools. It omits `workspace_info`, `asset_upload`, `asset_fetch` and `inbox_fetch` to keep the bridge host's filesystem outside remote requests.

## Reading and editing

- `docs_read` accepts a project-relative path or a canonical `wiki://` document. Choose `outline_only`, `heading` or an inclusive `start_line` / `end_line` range. Line numbers start at 1 in the body. Partial views omit the full source unless `include_raw` is true. The returned SHA-256 always covers the full document.
- `docs_search` and `semantic_search` accept inclusive `from_date` and `to_date` in YYYY-MM-DD format. `semantic_search` supports `rerank: false`.
- On a 409 conflict, review conflict_details under details (HTTP clients receive it under error.extra). To keep proposed edits, call `draft_save` with `path`, `base_sha256` and `markdown` for an existing document in your project. Up to 50 drafts of 512 KiB each are indexed by caller identity. List metadata with `draft_list` or supply `id` to retrieve one body. Read the latest document, reconcile the changes and submit `docs_update` with the current `expected_sha256`. Remove the recovery copy with `draft_discard` and its `id`.
- `knowledge_feedback` takes `path` and `result` (`hit` or `miss`). The response gives both totals. A vote has no effect on publication or ranking.
