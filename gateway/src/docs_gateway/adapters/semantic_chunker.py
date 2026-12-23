"""Deterministic heading-aware Markdown chunker for Qdrant semantic search."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from docs_gateway.core.date_filter import date_ymd_to_int, extract_doc_date_ymd
from docs_gateway.core.registry import ProjectRecord

SEMANTIC_UUID_NAMESPACE = uuid.UUID("7f3b9c42-4e2c-5c56-9a35-1d97f5c41001")
TARGET_CHUNK_CHARS = 1200
MAX_CHUNK_CHARS = 1400
OVERLAP_CHARS = 150
MAX_SNIPPET_CHARS = 400

_SKIP_BASENAMES = frozenset({"KNOWLEDGE_MAP.md"})
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class SemanticChunk:
    """Single deterministic chunk ready for embedding and Qdrant upsert."""

    point_id: str
    text: str
    payload: dict[str, Any]


def deterministic_point_id(rel_path: str, chunk_index: int) -> str:
    """Return a stable UUIDv5 string derived from (rel_path, chunk_index)."""
    norm = rel_path.strip().lstrip("/")
    return str(uuid.uuid5(SEMANTIC_UUID_NAMESPACE, f"{norm}::{chunk_index}"))


def is_static_excluded_path(rel_path: str) -> bool:
    """Return True if a Track A relative path must NEVER be semantically indexed."""
    norm = rel_path.strip().lstrip("/")
    if not norm or not norm.lower().endswith(".md"):
        return True
    if norm == "_private" or norm.startswith("_private/"):
        return True
    if norm == "_shared/_vault" or norm.startswith("_shared/_vault/"):
        return True
    if "/_dispatch/" in f"/{norm}" or "/_drafts/" in f"/{norm}":
        return True
    return Path(norm).name in _SKIP_BASENAMES


def _iter_tag_values(meta: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("tags", "pattern_tags"):
        raw = meta.get(key)
        if isinstance(raw, list):
            found.extend(str(item).strip().lower() for item in raw if str(item).strip())
        elif isinstance(raw, str) and raw.strip():
            found.append(raw.strip().lower())
    return found


def is_never_ai_metadata(meta: dict[str, Any] | None) -> bool:
    """Return True if document metadata marks never-ai via any supported field or tag."""
    if not meta:
        return False
    never_flag = meta.get("never_ai")
    if never_flag is True or str(never_flag or "").strip().lower() == "true":
        return True
    if str(meta.get("ai_policy", "")).strip().lower() == "never-ai":
        return True
    if str(meta.get("privacy", "")).strip().lower() == "never-ai":
        return True
    return "never-ai" in _iter_tag_values(meta)


def is_full_isolated(meta: dict[str, Any] | None, record: ProjectRecord | None = None) -> bool:
    """Either source can deny indexing, even if the other is absent or stale."""
    return (record is not None and record.visibility == "full_isolated") or (
        str((meta or {}).get("visibility") or "").strip().lower() == "full_isolated"
    )


def should_exclude_document(
    rel_path: str,
    meta: dict[str, Any] | None,
    project_record: ProjectRecord | None = None,
) -> tuple[bool, str]:
    """Check all hard exclusion rules before chunking or indexing a document."""
    if is_full_isolated(meta, project_record):
        return True, "full_isolated"
    norm = rel_path.strip().lstrip("/")
    if not norm or not norm.lower().endswith(".md"):
        return True, "non_markdown"
    if norm == "_private" or norm.startswith("_private/"):
        return True, "private_notes"
    if norm == "_shared/_vault" or norm.startswith("_shared/_vault/"):
        return True, "profile_vault"
    if "/_dispatch/" in f"/{norm}":
        return True, "dispatch_mailbox"
    if "/_drafts/" in f"/{norm}":
        return True, "workspace_staging"
    if Path(norm).name in _SKIP_BASENAMES:
        return True, "generated_rollup"
    meta_scope = str((meta or {}).get("owner_scope") or "").strip().lower()
    rec_scope = str(project_record.owner_scope if project_record else "").strip().lower()
    if meta_scope == "private" or rec_scope == "private":
        return True, "private_scope"
    if is_never_ai_metadata(meta):
        return True, "never_ai"
    area = norm.split("/", 1)[0]
    if area in ("_bots", "_ops") and project_record is None:
        return True, "unregistered_system_area"
    return False, ""


def _resolve_lifecycle(rel_path: str, meta: dict[str, Any], rec: ProjectRecord | None) -> str:
    norm = rel_path.strip().lstrip("/")
    meta_lc = str(meta.get("lifecycle") or "").strip().lower()
    if norm.startswith("_archive/") or (rec is not None and rec.lifecycle == "retired") or meta_lc == "retired":
        return "retired"
    if "/legacy/" in f"/{norm}" or meta_lc == "legacy":
        return "legacy"
    return "active"


def _resolve_project_and_visibility(
    rel_path: str, meta: dict[str, Any], rec: ProjectRecord | None
) -> tuple[str, str]:
    norm = rel_path.strip().lstrip("/")
    area = norm.split("/", 1)[0] if norm else ""
    if area == "_shared":
        return "_shared", "shared"
    if rec is not None:
        return rec.project, rec.visibility
    if area in ("_bots", "_ops"):
        parts = norm.split("/")
        sub = parts[1] if len(parts) >= 2 and "." not in parts[1] else ""
        return (f"{area}/{sub}" if sub else area), "isolated"
    fallback_proj = str(meta.get("project") or area or "unregistered").strip()
    if fallback_proj == "_shared":
        fallback_proj = area or "unregistered"
    fallback_vis = str(meta.get("visibility") or "shared").strip().lower()
    if fallback_vis not in ("shared", "isolated", "full_isolated"):
        fallback_vis = "shared"
    return fallback_proj, fallback_vis


def _build_heading_path(h1: str, h2: str, h3: str) -> str:
    parts = [part for part in (h1, h2, h3) if part]
    return " > ".join(parts)


def split_markdown_sections(body: str) -> list[tuple[str, str]]:
    """Split markdown body into (heading_path, content) sections on ## and ### headings."""
    sections: list[tuple[str, str]] = []
    h1, h2, h3 = "", "", ""
    current_heading = ""
    buf: list[str] = []
    in_fence = False

    def _flush() -> None:
        text = "\n".join(buf).strip()
        if text:
            sections.append((current_heading, text))
        buf.clear()

    for line in body.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence:
            match = _HEADING_RE.match(line)
            if match:
                level, title = len(match.group(1)), match.group(2).strip()
                if level == 1:
                    if buf:
                        _flush()
                    h1, h2, h3 = title, "", ""
                    current_heading = _build_heading_path(h1, h2, h3)
                    continue
                _flush()
                if level == 2:
                    h2, h3 = title, ""
                else:
                    h3 = title
                current_heading = _build_heading_path(h1, h2, h3)
                continue
        buf.append(line)

    _flush()
    if not sections and h1:
        sections.append((h1, h1))
    return sections


def _split_long_text(
    text: str,
    *,
    target_chars: int = TARGET_CHUNK_CHARS,
    max_chars: int = MAX_CHUNK_CHARS,
    overlap_chars: int = OVERLAP_CHARS,
) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    total = len(cleaned)
    while start < total:
        if total - start <= max_chars:
            tail = cleaned[start:].strip()
            if tail:
                chunks.append(tail)
            break
        window_end = min(total, start + max_chars)
        soft_end = min(total, start + target_chars)
        split_at = cleaned.rfind("\n\n", soft_end - 200, window_end)
        if split_at <= start:
            split_at = cleaned.rfind("\n", soft_end - 150, window_end)
        if split_at <= start:
            split_at = cleaned.rfind(" ", soft_end - 100, window_end)
        if split_at <= start:
            split_at = soft_end
        piece = cleaned[start:split_at].strip()
        if piece:
            chunks.append(piece)
        next_start = max(start + 1, split_at - overlap_chars)
        if next_start <= start:
            next_start = split_at
        start = next_start
    return chunks


def _make_snippet(text: str, limit: int = MAX_SNIPPET_CHARS) -> str:
    compact = _WHITESPACE_RE.sub(" ", text).strip()
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 3)].rstrip() + "..."


def chunk_document(
    *, rel_path: str, meta: dict[str, Any] | None, body: str, content_sha256: str,
    project_record: ProjectRecord | None = None, file_path: Path | None = None,
    target_chars: int = TARGET_CHUNK_CHARS, max_chars: int = MAX_CHUNK_CHARS,
    overlap_chars: int = OVERLAP_CHARS,
) -> list[SemanticChunk]:
    """Deterministically chunk a Markdown document with mandatory Qdrant payloads."""
    safe_meta = dict(meta or {})
    excluded, _ = should_exclude_document(rel_path, safe_meta, project_record)
    if excluded:
        return []

    norm_path = rel_path.strip().lstrip("/")
    project, visibility = _resolve_project_and_visibility(norm_path, safe_meta, project_record)
    lifecycle = _resolve_lifecycle(norm_path, safe_meta, project_record)
    canonical_ref = str(safe_meta.get("canonical_ref") or "").strip()
    if not canonical_ref:
        stem = norm_path[:-3] if norm_path.lower().endswith(".md") else norm_path
        canonical_ref = f"wiki://{stem}"
    doc_type = str(safe_meta.get("doc_type") or "").strip().lower()
    updated = str(safe_meta.get("updated") or "").strip()
    date_ymd = extract_doc_date_ymd(safe_meta, file_path=file_path, rel_path=norm_path)
    date_int = date_ymd_to_int(date_ymd)

    sections = split_markdown_sections(body)
    chunks: list[SemanticChunk] = []
    chunk_index = 0
    for heading, section_text in sections:
        pieces = _split_long_text(
            section_text, target_chars=target_chars, max_chars=max_chars, overlap_chars=overlap_chars
        )
        for piece in pieces:
            embed_text = f"{heading}\n\n{piece}" if heading and piece != heading else piece
            payload: dict[str, Any] = {
                "project": project, "rel_path": norm_path, "canonical_ref": canonical_ref,
                "doc_type": doc_type, "visibility": visibility, "lifecycle": lifecycle,
                "never_ai": False, "heading": heading, "chunk_index": chunk_index,
                "content_sha256": content_sha256, "snippet": _make_snippet(piece),
                "updated": updated, "date_ymd": date_ymd,
            }
            if date_int is not None:
                payload["date_int"] = date_int
            chunks.append(SemanticChunk(point_id=deterministic_point_id(norm_path, chunk_index), text=embed_text, payload=payload))
            chunk_index += 1
    return chunks
