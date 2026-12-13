---
name: knowledge-example
description: Write a short, sourced concept card when requested.
---

# Example of a concept card

Choose a target project and a readable source document. In this example
the project is `project-alpha` and the source is its `README.md`.
Adapt the path and source to your workspace. Use `docs_create` with
`knowledge/concepts/markdown.md` and the following Markdown.

```markdown
---
project: project-alpha
doc_type: concept
confidence: draft
tags: [format]
sources: ["wiki://projects/project-alpha/README"]
updated: 2026-01-01
---
# Markdown

Markdown files can be read in a text editor.
```

Use `knowledge_map` to inspect the generated index.
