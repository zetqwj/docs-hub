# Architecture

```text
MCP client ── stdio ── bridge ── HTTP ── gateway ── Markdown + optional Git
                                           │      ├── attachments + manifest
                                           │      ├── SQLite search and link index
                                           │      └── optional SiYuan and semantic queues
Owner ── private identity proxy ── owner UI ─┘
```

## Projects and documents

A registry entry maps a project slug to a relative directory under `DOCS_ROOT`. Ordinary documents can be plain UTF-8 Markdown. Use any project-relative subfolders outside the reserved paths. Project names and directories should be distinct. For example, these two entries need no common set of pages.

```json
{
  "projects": [
    {"project": "studio", "root_path": "projects/studio", "overview": "about.md"},
    {"project": "garden", "root_path": "projects/garden", "overview": "seasons/spring.md"}
  ]
}
```

The optional `overview` path defaults to `README.md`. The dashboard shows an empty state if the page does not exist. Creating a project does not seed documents. The API accepts paths relative to the project. Reserved top-level names such as `projects`, `teams`, `clients`, `_shared`, `_ops`, `_bots`, `_private` and `_archive` select a library area. Use `projects/<slug>` for a normal project.

## Documents and policies

```markdown
---
write_mode: append_only
doc_type: note
---
# Reading list
```

Supported modes are `editable` (default), `append_only` and `read_only`. On an existing protected page, the document API also blocks rewriting the header to change its mode. A storage administrator can change it offline. Project access rules still apply. `docs_append` takes a literal Markdown fragment and preserves the previous header. `docs_update` and `docs_append` accept an optional `expected_sha256`. `docs_patch` requires that value and unique text matches.

The built-in frontmatter reader supports flat keys, scalar values and simple lists. Nested YAML is outside this format. Use `wiki://projects/studio/about` for a document link or `wiki-asset://studio/sketch.png` for a file. The graph uses these references. The linter checks simple metadata and internal references without imposing a page template.

## Optional features

- `knowledge/` contains structured cards. Use the [concept example](skills/knowledge-example/SKILL.md) as a starting point. A `knowhow` card uses the headings Situation, Goal, Method, Outcome and Sources. These headings follow the [OpenAkashic](https://github.com/szara7678/OpenAkashic) approach. The gateway maintains `KNOWLEDGE_MAP.md` after card edits. The shared collection lives in `_shared/knowledge/`.
- `_dispatch/` contains messages managed by the dispatch API. The gateway checks references for sender and recipient. The message state changes from `unread` to `checked` on acknowledgement.
- `_assets/` stores original files. Git tracks the manifest separately from the binary files. Back up the full directory and gateway state.
- `legacy/` and documents marked `lifecycle: legacy` are omitted by default from search. The archive is also excluded by default.
- SQLite indexes titles and body text. For semantic search, a background worker sends eligible changes to the configured services. The [quickstart](QUICKSTART.md) describes how to index existing material.
- SiYuan is an optional viewing copy. Only the separate `_private` notebook supports importing edits back into the library.

The gateway uses a configurable chain of access, document, search, message and knowledge checks. See [Security](SECURITY.md) for the trust boundaries.
