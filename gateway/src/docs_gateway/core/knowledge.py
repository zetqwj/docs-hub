"""Akashic Records x LLM Wiki core (knowledge/, validation, KNOWLEDGE_MAP, lint)."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from docs_gateway.core.asset_validation import extract_asset_refs, lint_asset_links
from docs_gateway.core.frontmatter import serialize_frontmatter
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.core.storage import Document, StorageCore

KST = ZoneInfo("Asia/Seoul")
GLOBAL_KNOWLEDGE_ROOT = "_shared/knowledge"
VALID_KNOWLEDGE_DOC_TYPES = frozenset({"concept", "entity", "knowhow"})
VALID_KNOWLEDGE_CONFIDENCES = frozenset({"draft", "verified", "canonical"})
KNOWHOW_REQUIRED_SECTIONS = ("situation", "goal", "method", "outcome", "sources")

_H2_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_WIKI_REF_RE = re.compile(r"(?<![A-Za-z0-9_-])wiki://([^\s`<>\"'()\[\]{}]+)")
_VALID_SOURCE_URI_RE = re.compile(
    r"^(?:wiki://[^\s`<>\"'()\[\]{}#]+(?:#[^\s`<>\"'()\[\]{}#]+)?|wiki-asset://[A-Za-z0-9_.-]+/[^/\s`<>\"'()\[\]{};?#]+)\Z"
)
_PLACEHOLDER_RE = re.compile(r"(?:\.\.\.|<[^>]+>)")


def default_kst_clock() -> datetime:
    return datetime.now(KST)


def is_knowledge_map_path(rel_path: str) -> bool:
    norm = rel_path.strip("/")
    return norm == f"{GLOBAL_KNOWLEDGE_ROOT}/KNOWLEDGE_MAP.md" or norm.endswith("/knowledge/KNOWLEDGE_MAP.md")


def is_global_knowledge_path(rel_path: str) -> bool:
    norm = rel_path.strip("/")
    return norm == GLOBAL_KNOWLEDGE_ROOT or norm.startswith(f"{GLOBAL_KNOWLEDGE_ROOT}/")


def resolve_knowledge_scope_root(rel_path: str, registry: ProjectRegistry) -> str | None:
    """Only the project root and the shared area may own a card collection."""
    norm = rel_path.strip("/")
    if not norm.endswith(".md"):
        return None
    if is_global_knowledge_path(norm):
        root = GLOBAL_KNOWLEDGE_ROOT
    else:
        rec = registry.resolve_project_for_path(norm)
        if rec is None:
            return None
        root = f"{rec.normalized_root()}/knowledge"
    if norm.startswith(f"{root}/") and norm != f"{root}/KNOWLEDGE_MAP.md":
        return root
    return None


def _as_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(v).strip() for v in val if str(v).strip()]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return []


def extract_h2_sections(body: str) -> dict[str, str]:
    """Return mapping of lowercased H2 heading text -> section body content."""
    matches = list(_H2_RE.finditer(body))
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        heading = match.group(1).strip().lower()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        sections[heading] = body[start:end].strip()
    return sections


def validate_knowledge_node(rel_path: str, meta: dict[str, Any], body: str) -> list[str]:
    """Validate knowledge/ or _shared/knowledge/ node frontmatter and OpenAkashic sections."""
    errors: list[str] = []
    doc_type = str(meta.get("doc_type") or "").strip().lower()
    if doc_type not in VALID_KNOWLEDGE_DOC_TYPES:
        errors.append(f"doc_type must be one of {sorted(VALID_KNOWLEDGE_DOC_TYPES)}, got {doc_type!r}")
    confidence = str(meta.get("confidence") or "").strip().lower()
    if confidence not in VALID_KNOWLEDGE_CONFIDENCES:
        errors.append(f"confidence must be one of {sorted(VALID_KNOWLEDGE_CONFIDENCES)}, got {confidence!r}")
    sources = _as_str_list(meta.get("sources"))
    if not sources:
        errors.append("sources must be a non-empty list of wiki:// or wiki-asset:// refs")
    else:
        bad = [
            s for s in sources
            if not _VALID_SOURCE_URI_RE.match(s) or ".." in s or any(ord(c) < 32 or ord(c) == 127 for c in s)
        ]
        if bad:
            errors.append(f"invalid sources ref(s): {', '.join(bad)}")
    if doc_type == "knowhow":
        headings = list(extract_h2_sections(body).keys())
        missing = [sec for sec in KNOWHOW_REQUIRED_SECTIONS if not any(h.startswith(sec) for h in headings)]
        if missing:
            errors.append(f"knowhow node missing required H2 section(s): {', '.join(s.title() for s in missing)}")
    return errors


def _collect_text_for_ref_scan(meta: dict[str, Any], body: str) -> str:
    parts = [*_as_str_list(meta.get("sources")), *_as_str_list(meta.get("related")), body]
    return "\n".join(parts)


def find_private_notes_refs(meta: dict[str, Any], body: str) -> list[str]:
    """Detect any reference to _private in frontmatter sources/related or body."""
    combined = _collect_text_for_ref_scan(meta, body)
    hits: list[str] = []
    if "_private" in combined:
        hits.append("_private")
    return hits


def find_isolated_project_refs(
    meta: dict[str, Any], body: str, registry: ProjectRegistry, *, allow_project: str | None = None
) -> list[str]:
    """Detect references to any isolated/full_isolated project in sources, related, meta, or body."""
    leaks: list[str] = []
    seen: set[str] = set()

    def _check_rec(rec: ProjectRecord | None, label: str) -> None:
        if rec is None or rec.visibility not in ("isolated", "full_isolated"):
            return
        if allow_project and rec.project == allow_project:
            return
        if label not in seen:
            seen.add(label)
            leaks.append(label)

    for key in ("project", "source_project"):
        val = str(meta.get(key) or "").strip()
        if val:
            _check_rec(registry.get(val), val)

    combined = _collect_text_for_ref_scan(meta, body)
    for match in _WIKI_REF_RE.finditer(combined):
        raw = re.sub(r"/+", "/", match.group(1).rstrip(").,;:]\"'").split("#", 1)[0]).strip("/")
        if not raw:
            continue
        rec = registry.resolve_project_for_path(raw) or registry.get(raw.split("/", 1)[0])
        _check_rec(rec, f"wiki://{raw}")
    for proj, fname in extract_asset_refs(combined):
        _check_rec(registry.get(proj), f"wiki-asset://{proj}/{fname}")
    return leaks


def collect_active_knowledge_docs(storage: StorageCore, scope_root: str) -> tuple[list[Document], str]:
    """Collect active knowledge nodes under scope_root and compute deterministic source_digest."""
    docs: list[Document] = []
    for rel in sorted(storage.list_files(scope_root, suffix=".md")):
        if rel == f"{scope_root}/KNOWLEDGE_MAP.md" or "/legacy/" in f"/{rel}":
            continue
        doc = storage.read_document(rel)
        if str(doc.meta.get("lifecycle", "")).strip().lower() == "legacy":
            continue
        if str(doc.meta.get("ai_policy", "")).strip().lower() == "never-ai":
            continue
        docs.append(doc)
    payload = "\n".join(f"{d.rel_path}:{d.sha256}" for d in docs)
    return docs, hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _node_one_line_summary(doc: Document) -> str:
    explicit = str(doc.meta.get("summary") or "").strip()
    if explicit:
        text = explicit
    else:
        text = next(
            (ln.strip().lstrip("-* ").strip() for ln in doc.body.splitlines() if ln.strip() and not ln.strip().startswith("#")),
            "(no summary)",
        )
    text = re.sub(r"\s+", " ", text).replace("|", "/")
    return text[:100] + ("..." if len(text) > 100 else "")


def render_knowledge_map(
    storage: StorageCore, registry: ProjectRegistry, scope_root: str,
    *, clock: Callable[[], datetime] = default_kst_clock, write: bool = True,
) -> Document:
    """Deterministically build (and optionally persist) KNOWLEDGE_MAP.md for a knowledge scope."""
    docs, source_digest = collect_active_knowledge_docs(storage, scope_root)
    now = clock()
    now_kst = now.replace(tzinfo=KST) if now.tzinfo is None else now.astimezone(KST)
    rec = registry.resolve_project_for_path(scope_root)
    scope_label = rec.project if rec else "_shared"
    by_type = {k: 0 for k in ("concept", "entity", "knowhow")}
    by_conf = {k: 0 for k in ("canonical", "verified", "draft")}
    for d in docs:
        dt, cf = str(d.meta.get("doc_type") or "").strip().lower(), str(d.meta.get("confidence") or "").strip().lower()
        if dt in by_type:
            by_type[dt] += 1
        if cf in by_conf:
            by_conf[cf] += 1
    lines = [
        f"# KNOWLEDGE MAP — {scope_label}", "",
        "> [AUTO-GENERATED by Docs Gateway — manual edit blocked (403)]", "",
        "## Summary", f"- total_nodes: {len(docs)}",
        f"- by_type: concept={by_type['concept']}, entity={by_type['entity']}, knowhow={by_type['knowhow']}",
        f"- by_confidence: canonical={by_conf['canonical']}, verified={by_conf['verified']}, draft={by_conf['draft']}", "",
        "## Nodes", "| Node | Type | Confidence | Tags | Summary | Updated |", "| --- | --- | --- | --- | --- | --- |",
    ]
    if not docs:
        lines.append("| (none) | - | - | - | No active knowledge nodes yet | - |")
    else:
        for d in docs:
            tags = ", ".join(_as_str_list(d.meta.get("tags")) or _as_str_list(d.meta.get("pattern_tags"))) or "-"
            lines.append(
                f"| `wiki://{d.rel_path[:-3]}` | {d.meta.get('doc_type') or '-'} | {d.meta.get('confidence') or '-'} "
                f"| {tags.replace('|', '/')} | {_node_one_line_summary(d)} | {d.meta.get('updated') or '-'} |"
            )
    meta: dict[str, Any] = {
        "schema_version": "docs-hub.v1", "project": scope_label, "doc_type": "knowledge_map",
        "source_mode": "native", "generated_by": "docs-gateway", "source_digest": source_digest,
        "updated": now_kst.strftime("%Y-%m-%d"), "canonical_ref": f"wiki://{scope_root}/KNOWLEDGE_MAP",
    }
    if rec is not None:
        meta.update({
            "owner_scope": rec.owner_scope, "tier": rec.tier, "project_group": rec.project_group,
            "parent_project": rec.parent_project, "visibility": rec.visibility, "lifecycle": rec.lifecycle,
        })
    map_rel = f"{scope_root}/KNOWLEDGE_MAP.md"
    raw = serialize_frontmatter(meta, "\n".join(lines) + "\n")
    if write:
        return storage.write_text(map_rel, raw, commit_message=f"knowledge-map({scope_label}): regenerate KNOWLEDGE_MAP.md")
    return Document(rel_path=map_rel, raw=raw, meta=meta, body="\n".join(lines) + "\n", sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest())


def lint_knowledge_scope(
    storage: StorageCore, registry: ProjectRegistry, rec: ProjectRecord | None,
    *, now_kst: datetime, wiki_ref_exists: Callable[[str], bool],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Lint knowledge/ or _shared/knowledge/ nodes, refs, and KNOWLEDGE_MAP digest."""
    scope_root = GLOBAL_KNOWLEDGE_ROOT if rec is None else f"{rec.normalized_root()}/knowledge"
    docs, current_digest = collect_active_knowledge_docs(storage, scope_root)
    issues: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    if not docs:
        return issues, warnings
    for doc in docs:
        for err in validate_knowledge_node(doc.rel_path, doc.meta, doc.body):
            issues.append({"code": "INVALID_KNOWLEDGE_NODE", "path": doc.rel_path, "detail": err})
        for field_name in ("sources", "related"):
            for ref in _as_str_list(doc.meta.get(field_name)):
                if ref.startswith("wiki://"):
                    target = ref[len("wiki://"):].split("#", 1)[0]
                    if target and not _PLACEHOLDER_RE.search(target) and not wiki_ref_exists(target):
                        if registry.is_planned_root(target):
                            warnings.append({"code": "UNMIGRATED_PROJECT_LINK", "path": doc.rel_path, "detail": ref})
                        else:
                            issues.append({"code": "BROKEN_WIKI_LINK", "path": doc.rel_path, "detail": ref})
        if rec is None and "wiki-asset://" in doc.raw:
            issues.extend(lint_asset_links(doc, None, storage, registry))
    map_rel = f"{scope_root}/KNOWLEDGE_MAP.md"
    if not storage.exists(map_rel) or storage.read_document(map_rel).meta.get("source_digest") != current_digest:
        issues.append({"code": "STALE_KNOWLEDGE_MAP", "path": map_rel})
    return issues, warnings
