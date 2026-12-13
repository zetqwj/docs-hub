"""Clickable SiYuan folder-index page generator (Track B only; zero Track A files)."""

from __future__ import annotations

from collections import defaultdict
from typing import Protocol

from docs_gateway.adapters.siyuan_client import SiYuanDocSummary, normalize_hpath


class _IndexClient(Protocol):
    def list_docs(self, notebook: str) -> list[SiYuanDocSummary]:
        ...

    def update_doc_body(
        self, doc_id: str, markdown: str, *, readonly: bool = True, rel_path: str = ""
    ) -> None:
        ...


def _escape_ref_title(title: str) -> str:
    return title.replace('"', "'").replace("\n", " ").strip()


def _parent_hpath(hpath: str) -> str | None:
    parts = [p for p in normalize_hpath(hpath).split("/") if p]
    if len(parts) <= 1:
        return None
    return "/" + "/".join(parts[:-1])


def _leaf_name(hpath: str) -> str:
    parts = [p for p in normalize_hpath(hpath).split("/") if p]
    return parts[-1] if parts else "/"


def build_folder_index_markdown(
    notebook: str,
    folder_hpath: str,
    *,
    subfolders: list[SiYuanDocSummary],
    leaves: list[SiYuanDocSummary],
) -> str:
    """Render a crisp SiYuan folder index with native clickable `((id "Title"))` links."""
    title = _leaf_name(folder_hpath)
    lines = [
        f"# 📁 {title}",
        "",
        f"> `wiki://{notebook}{folder_hpath}` · 하위 폴더 {len(subfolders)} · 문서 {len(leaves)}",
        "",
    ]
    for child in sorted(subfolders, key=lambda d: _leaf_name(d.hpath).lower()):
        name = _escape_ref_title(_leaf_name(child.hpath))
        lines.append(f'- 📁 (({child.doc_id} "{name}"))')
    for child in sorted(leaves, key=lambda d: _leaf_name(d.hpath).lower()):
        name = _escape_ref_title(_leaf_name(child.hpath))
        lines.append(f'- 📄 (({child.doc_id} "{name}"))')
    return "\n".join(lines) + "\n"


def sync_notebook_folder_indexes(
    client: _IndexClient,
    notebook: str,
    *,
    existing_leaf_hpaths: set[str] | None = None,
    readonly: bool = True,
) -> int:
    """Populate clickable index pages for every non-leaf folder doc in `notebook`.

    Returns the number of folder-index pages updated. Writes zero files to Track A.
    """
    docs = client.list_docs(notebook)
    if not docs:
        return 0

    leaf_guard = {normalize_hpath(p) for p in (existing_leaf_hpaths or set())}
    by_hpath: dict[str, SiYuanDocSummary] = {}
    children_map: dict[str, list[SiYuanDocSummary]] = defaultdict(list)

    for doc in docs:
        norm = normalize_hpath(doc.hpath)
        by_hpath[norm] = SiYuanDocSummary(doc_id=doc.doc_id, hpath=norm, updated=doc.updated)

    for norm, doc in by_hpath.items():
        parent = _parent_hpath(norm)
        if parent and parent in by_hpath:
            children_map[parent].append(doc)

    updated = 0
    for folder_hpath in sorted(children_map.keys()):
        if folder_hpath in leaf_guard:
            continue
        folder_doc = by_hpath[folder_hpath]
        direct_children = children_map[folder_hpath]
        subfolders = [c for c in direct_children if c.hpath in children_map]
        leaves = [c for c in direct_children if c.hpath not in children_map]
        md = build_folder_index_markdown(
            notebook,
            folder_hpath,
            subfolders=subfolders,
            leaves=leaves,
        )
        client.update_doc_body(folder_doc.doc_id, md, readonly=readonly)
        updated += 1
    return updated
