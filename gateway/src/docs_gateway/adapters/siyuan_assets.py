"""Track B SiYuan asset uploader, SHA256 dedup cache, and wiki-asset:// link rewriter."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import urllib.request
import uuid
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Callable

from docs_gateway.core.assets import ASSET_CONTENT_TYPES, IMAGE_EXTENSIONS
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry, TOP_AREAS
from docs_gateway.core.storage import PathContainmentError, StorageCore

LOGGER = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_ASSET_TOKEN_RE = re.compile(
    r"`([^`\r\n]+)`"
    r"|(!?)\[([^\]]*)\]\(<?(wiki-asset://([A-Za-z0-9_.-]+)/([^)\s>]+))>?\)"
    r"|(wiki-asset://([A-Za-z0-9_.-]+)/([^\s`<>\"'()\[\]{}]+))"
)
_TRAILING_PUNCT = ".,;:!?"


def init_asset_map_schema(conn: sqlite3.Connection) -> None:
    """Create the SHA256-deduplicated siyuan_asset_map table in siyuan_sync.db."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS siyuan_asset_map ("
        "project TEXT NOT NULL, filename TEXT NOT NULL, sha256 TEXT NOT NULL, "
        "siyuan_asset_path TEXT NOT NULL, uploaded_at TEXT NOT NULL, "
        "PRIMARY KEY (project, filename, sha256))"
    )


def encode_multipart_upload(
    filename: str,
    data: bytes,
    content_type: str,
    *,
    assets_dir_path: str = "/assets/",
) -> tuple[bytes, str]:
    """Build a pure-stdlib multipart/form-data payload for SiYuan /api/asset/upload."""
    boundary = f"----NasDocsAsset{uuid.uuid4().hex}"
    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    parts = [
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="assetsDirPath"\r\n\r\n',
        assets_dir_path.encode("utf-8"),
        b"\r\n",
        f"--{boundary}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="file[]"; filename="{safe_name}"\r\n'.encode("utf-8"),
        f"Content-Type: {content_type}\r\n\r\n".encode("ascii"),
        data,
        b"\r\n",
        f"--{boundary}--\r\n".encode("ascii"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def upload_asset_http(
    base_url: str,
    api_token: str,
    timeout: float,
    filename: str,
    data: bytes,
    content_type: str,
) -> str:
    """Upload one binary asset to SiYuan POST /api/asset/upload and return assets/... path."""
    body, ctype = encode_multipart_upload(filename, data, content_type)
    headers = {"Content-Type": ctype, "Content-Length": str(len(body))}
    if api_token:
        headers["Authorization"] = f"Token {api_token}"
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/asset/upload",
        data=body,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=max(timeout, 30.0)) as resp:
        parsed = json.loads(resp.read().decode("utf-8"))
    if parsed.get("code", 0) != 0:
        raise RuntimeError(f"SiYuan API error on /api/asset/upload: {parsed.get('msg')}")
    succ_map = (parsed.get("data") or {}).get("succMap") or {}
    if isinstance(succ_map, dict):
        if filename in succ_map and succ_map[filename]:
            return str(succ_map[filename])
        for val in succ_map.values():
            if val:
                return str(val)
    raise RuntimeError(f"SiYuan /api/asset/upload returned no asset path for {filename!r}")


def _locate_asset_file(
    storage: StorageCore,
    registry: ProjectRegistry | None,
    project: str,
    filename: str,
    *,
    source_rec: ProjectRecord | None = None,
) -> tuple[Path, str] | None:
    if any(bad in filename for bad in ("/", "\\", "..", "\x00")):
        return None
    candidates: list[str] = []
    if registry is not None:
        target_rec = registry.get(project)
        if target_rec is None:
            LOGGER.warning("Skipping SiYuan asset mirror for unregistered project %r (%s)", project, filename)
            return None
        if target_rec.visibility in ("isolated", "full_isolated") and (
            source_rec is None or target_rec.project != source_rec.project
        ):
            LOGGER.warning(
                "Blocked cross-project SiYuan asset mirror: source=%r -> target=%r (%s)",
                source_rec.project if source_rec is not None else None,
                target_rec.project,
                target_rec.visibility,
            )
            return None
        candidates.append(f"{target_rec.normalized_root()}/_assets/{filename}")
    else:
        for area in sorted(TOP_AREAS):
            candidates.append(f"{area}/{project}/_assets/{filename}")
    for rel in candidates:
        try:
            _, full = storage.resolve_safe_path(rel)
        except PathContainmentError:
            continue
        if full.is_file():
            ext = full.suffix.lower()
            ctype = ASSET_CONTENT_TYPES.get(ext, "application/octet-stream")
            return full, ctype
    return None


def _ensure_siyuan_asset(
    project: str,
    filename: str,
    *,
    storage: StorageCore,
    registry: ProjectRegistry | None,
    client: Any,
    connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
    now_iso: str,
    source_rec: ProjectRecord | None = None,
) -> str | None:
    if not hasattr(client, "upload_asset"):
        return None
    found = _locate_asset_file(storage, registry, project, filename, source_rec=source_rec)
    if found is None:
        return None
    full_path, content_type = found
    data = full_path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    with connect() as conn:
        row = conn.execute(
            "SELECT siyuan_asset_path FROM siyuan_asset_map WHERE project = ? AND filename = ? AND sha256 = ?",
            (project, filename, digest),
        ).fetchone()
    if row is not None and row["siyuan_asset_path"]:
        return str(row["siyuan_asset_path"])
    uploaded_path = str(client.upload_asset(filename, data, content_type))
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO siyuan_asset_map "
            "(project, filename, sha256, siyuan_asset_path, uploaded_at) VALUES (?, ?, ?, ?, ?)",
            (project, filename, digest, uploaded_path, now_iso),
        )
    return uploaded_path


def _rewrite_line_assets(line: str, resolver: Callable[[str, str], str | None]) -> str:
    def _sub(match: re.Match[str]) -> str:
        code_inner, bang, label, _md_uri, md_proj, md_file, bare_uri, bare_proj, bare_file = match.groups()
        if code_inner is not None:
            return match.group(0)
        if md_proj is not None and md_file is not None:
            siyuan_path = resolver(md_proj, md_file)
            if not siyuan_path:
                return match.group(0)
            is_img = Path(md_file).suffix.lower() in IMAGE_EXTENSIONS
            prefix = "!" if (bang == "!" or is_img) else ""
            text = label or md_file
            return f"{prefix}[{text}]({siyuan_path})"
        assert bare_uri is not None and bare_proj is not None and bare_file is not None
        cleaned_file = bare_file.rstrip(_TRAILING_PUNCT)
        trailing = bare_file[len(cleaned_file) :]
        siyuan_path = resolver(bare_proj, cleaned_file)
        if not siyuan_path:
            return match.group(0)
        is_img = Path(cleaned_file).suffix.lower() in IMAGE_EXTENSIONS
        prefix = "!" if is_img else ""
        return f"{prefix}[{cleaned_file}]({siyuan_path}){trailing}"

    return _ASSET_TOKEN_RE.sub(_sub, line)


def rewrite_asset_links_for_siyuan(
    markdown: str,
    *,
    storage: StorageCore,
    registry: ProjectRegistry | None,
    client: Any,
    connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
    now_iso: str,
    source_rec: ProjectRecord | None = None,
) -> str:
    """Rewrite wiki-asset:// links in Track B Markdown only (never alters Track A or code fences)."""
    if "wiki-asset://" not in markdown:
        return markdown

    cache: dict[tuple[str, str], str | None] = {}

    def _resolve(proj: str, fname: str) -> str | None:
        key = (proj, fname)
        if key not in cache:
            cache[key] = _ensure_siyuan_asset(
                proj, fname, storage=storage, registry=registry, client=client,
                connect=connect, now_iso=now_iso, source_rec=source_rec,
            )
        return cache[key]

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
        out.append(_rewrite_line_assets(line, _resolve) if "wiki-asset://" in line else line)

    return "".join(out)
