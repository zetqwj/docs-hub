"""Track-B-only Markdown `wiki://` -> native SiYuan `((doc-id "label"))` resolver."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from docs_gateway.adapters.siyuan_client import normalize_hpath

PUBLIC_MIRROR_NOTEBOOKS: tuple[str, ...] = (
    "_shared",
    "_bots",
    "_ops",
    "projects",
    "teams",
    "clients",
    "_archive",
)

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_SINGLE_WIKI_URI_RE = re.compile(r"^wiki://[^\s`<>\"'()\[\]{}]+$")
_LINE_SUFFIX_RE = re.compile(r"^(.*)(:\d+)$")
_TOKEN_RE = re.compile(
    r"`([^`\r\n]+)`"
    r"|\[([^\]]+)\]\(<?(wiki://[^)\s>]+)>?\)"
    r"|(wiki://[^\s`<>\"'()\[\]{}]+)"
)
_FOOTNOTE_DEF_RE = re.compile(r"^([ ]{0,3})\[\^([^\r\n\]]+)\]:")
_FOOTNOTE_REF_RE = re.compile(r"`[^`\r\n]+`|\[\^([^\r\n\]]+)\]")
_TRAILING_PUNCT = ".,;:!?"


def _escape_ref_label(label: str) -> str:
    return label.replace('"', "'").replace("\n", " ").strip()


def _short_label_for_uri(uri: str) -> str:
    body = uri.strip()
    if body.startswith("wiki://"):
        body = body[len("wiki://") :]
    parts = [p for p in body.strip("/").split("/") if p]
    if not parts:
        return "wiki"
    leaf = parts[-1]
    if leaf.lower().endswith(".md") and len(leaf) > 3:
        leaf = leaf[:-3]
    return _escape_ref_label(leaf) or "wiki"


def register_wiki_doc_in_map(
    path_to_doc_id: dict[str, str],
    notebook: str,
    doc_path: str,
    doc_id: str,
) -> None:
    """Register canonical `wiki://` URI variants (with/without `.md` and `/`) for a public doc."""
    if not doc_id or notebook == "_private":
        return
    hpath = normalize_hpath(doc_path)
    if hpath == "/":
        return
    base = f"wiki://{notebook}{hpath}"
    path_to_doc_id[base] = doc_id
    path_to_doc_id[f"{base}.md"] = doc_id
    path_to_doc_id[f"{base}/"] = doc_id


def build_wiki_link_map(
    client: Any,
    *,
    notebooks: tuple[str, ...] = PUBLIC_MIRROR_NOTEBOOKS,
) -> dict[str, str]:
    """Build normalized `wiki://... -> doc_id` map across all non-private SiYuan notebooks."""
    if not hasattr(client, "list_docs"):
        return {}
    mapping: dict[str, str] = {}
    for notebook in notebooks:
        if notebook == "_private":
            continue
        for doc in client.list_docs(notebook):
            register_wiki_doc_in_map(mapping, notebook, doc.hpath, doc.doc_id)
    return mapping


def _lookup_doc_id(uri: str, path_to_doc_id: Mapping[str, str]) -> str | None:
    candidates = [uri]
    trimmed = uri.rstrip("/")
    if trimmed != uri:
        candidates.append(trimmed)
    else:
        candidates.append(f"{trimmed}/")
    if trimmed.lower().endswith(".md") and len(trimmed) > 3:
        candidates.append(trimmed[:-3])
    else:
        candidates.append(f"{trimmed}.md")
    for cand in candidates:
        found = path_to_doc_id.get(cand)
        if found:
            return found
    return None


def _format_ref(doc_id: str, uri: str) -> str:
    return f'(({doc_id} "{_short_label_for_uri(uri)}"))'


def _replace_line_links(
    line: str,
    path_to_doc_id: Mapping[str, str],
    self_doc_id: str | None,
) -> str:
    def _sub(match: re.Match[str]) -> str:
        code_inner, _md_label, md_uri, bare_uri = match.groups()
        if code_inner is not None:
            cand = code_inner.strip()
            if not _SINGLE_WIKI_URI_RE.match(cand):
                return match.group(0)
            doc_id = _lookup_doc_id(cand, path_to_doc_id)
            if not doc_id or doc_id == self_doc_id:
                return match.group(0)
            return _format_ref(doc_id, cand)

        if md_uri is not None:
            base_uri, line_suffix = md_uri, ""
            doc_id = _lookup_doc_id(base_uri, path_to_doc_id)
            if not doc_id:
                m_line = _LINE_SUFFIX_RE.match(md_uri)
                if m_line:
                    base_uri, line_suffix = m_line.group(1), m_line.group(2)
                    doc_id = _lookup_doc_id(base_uri, path_to_doc_id)
            if not doc_id or doc_id == self_doc_id:
                return match.group(0)
            return f"{_format_ref(doc_id, base_uri)}{line_suffix}"

        assert bare_uri is not None
        stripped = bare_uri.rstrip(_TRAILING_PUNCT)
        trailing = bare_uri[len(stripped) :]
        doc_id = _lookup_doc_id(stripped, path_to_doc_id)
        if not doc_id or doc_id == self_doc_id:
            return match.group(0)
        return f"{_format_ref(doc_id, stripped)}{trailing}"

    return _TOKEN_RE.sub(_sub, line)


def _escape_line_footnotes(line: str) -> str:
    line = _FOOTNOTE_DEF_RE.sub(lambda m: f"{m.group(1)}\\[fn:{m.group(2)}]:", line)
    return _FOOTNOTE_REF_RE.sub(
        lambda m: m.group(0) if m.group(1) is None else f"\\[fn:{m.group(1)}]",
        line,
    )


def resolve_wiki_links_for_siyuan(
    markdown: str,
    path_to_doc_id: Mapping[str, str],
    *,
    self_doc_id: str | None = None,
) -> str:
    """Render Track B Markdown for SiYuan: `wiki://` refs + footnote escaping.

    Never alters fenced code blocks (``` / ~~~), YAML `canonical_ref:` lines,
    unmatched `wiki://` URIs, inline code spans, or `local://` / `nas-inbox://` / `snapshot://` URIs.
    Strictly intended for `read_only=True` Track B mirrors only.
    """
    has_wiki = bool(path_to_doc_id) and "wiki://" in markdown
    has_footnotes = "[^" in markdown
    if not has_wiki and not has_footnotes:
        return markdown

    lines = markdown.splitlines(keepends=True)
    out: list[str] = []
    fence: tuple[str, int] | None = None
    in_frontmatter = bool(lines and lines[0].strip() == "---")

    for idx, line in enumerate(lines):
        if in_frontmatter:
            if idx > 0 and line.strip() == "---":
                in_frontmatter = False
                out.append(line)
                continue
            if line.lstrip().startswith("canonical_ref:"):
                out.append(line)
                continue

        m_fence = _FENCE_RE.match(line.rstrip("\r\n"))
        if fence is None:
            if m_fence:
                marker = m_fence.group(1)
                fence = (marker[0], len(marker))
                out.append(line)
                continue
        else:
            if m_fence and m_fence.group(1)[0] == fence[0] and len(m_fence.group(1)) >= fence[1] and not m_fence.group(2).strip():
                fence = None
            out.append(line)
            continue

        updated = line
        if has_wiki and "wiki://" in updated:
            updated = _replace_line_links(updated, path_to_doc_id, self_doc_id)
        if has_footnotes and "[^" in updated:
            updated = _escape_line_footnotes(updated)
        out.append(updated)

    return "".join(out)
