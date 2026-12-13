"""Validation, magic-byte checks, HTTP headers, and doc_lint helpers for original assets."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.core.storage import Document, PathContainmentError, StorageCore

_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[\s`<>\"'()\[\]{};?#]")
ASSET_URI_RE = re.compile(r"wiki-asset://([A-Za-z0-9_.-]+)/([^/\s`<>\"'()\[\]{}]+)")
_PLACEHOLDER_RE = re.compile(r"(?:\.\.\.|<[^>]+>)")

INLINE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
HTML_EXTENSIONS = frozenset({".html", ".htm"})
ZIP_OFFICE_EXTENSIONS = frozenset({".hwpx", ".docx", ".xlsx", ".pptx"})
OLE2_OFFICE_EXTENSIONS = frozenset({".hwp", ".doc", ".xls"})
UTF8_TEXT_EXTENSIONS = frozenset({".html", ".htm", ".csv"})

ASSET_CONTENT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".hwpx": "application/vnd.hancom.hwpx",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".hwp": "application/x-hwp",
    ".doc": "application/msword",
    ".xls": "application/vnd.ms-excel",
    ".csv": "text/csv; charset=utf-8",
}

_ZIP_MAGIC = b"PK\x03\x04"
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class AssetError(ValueError):
    """Structured error raised by AssetStore validation or storage checks."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def validate_asset_filename(filename: str) -> str:
    """Validate a safe basename; return lowercase extension."""
    if not isinstance(filename, str) or not filename or filename != filename.strip():
        raise AssetError(400, "INVALID_ASSET_FILENAME", "Filename must be a non-empty trimmed basename")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in filename):
        raise AssetError(400, "INVALID_ASSET_FILENAME", f"Control characters not allowed in asset filename: {filename!r}")
    if _UNSAFE_FILENAME_CHARS_RE.search(filename):
        raise AssetError(400, "INVALID_ASSET_FILENAME", f"Whitespace or URI-breaking characters not allowed: {filename!r}")
    if any(bad in filename for bad in ("/", "\\", "\x00")) or filename.startswith(".") or ".." in filename:
        raise AssetError(400, "INVALID_ASSET_FILENAME", f"Unsafe asset filename rejected: {filename!r}")
    if "." not in filename or len(filename.encode("utf-8")) > 240:
        raise AssetError(400, "INVALID_ASSET_FILENAME", "Expected a basename with a file extension")
    ext = "." + filename.rsplit(".", 1)[1].lower()
    if ext not in ASSET_CONTENT_TYPES:
        raise AssetError(400, "UNSUPPORTED_ASSET_TYPE", f"Unsupported asset extension: {ext}")
    return ext


def validate_asset_magic(ext: str, data: bytes) -> str:
    """Validate file magic bytes (or UTF-8 non-binary text) and return canonical Content-Type."""
    if not data:
        raise AssetError(400, "EMPTY_ASSET", "Asset payload must not be empty")
    ok = False
    if ext == ".png":
        ok = data.startswith(b"\x89PNG\r\n\x1a\n")
    elif ext in (".jpg", ".jpeg"):
        ok = data.startswith(b"\xff\xd8\xff")
    elif ext == ".webp":
        ok = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    elif ext == ".gif":
        ok = data.startswith((b"GIF87a", b"GIF89a"))
    elif ext == ".pdf":
        ok = data.startswith(b"%PDF-")
    elif ext in ZIP_OFFICE_EXTENSIONS:
        ok = data.startswith(_ZIP_MAGIC)
    elif ext in OLE2_OFFICE_EXTENSIONS:
        ok = data.startswith(_OLE2_MAGIC)
    elif ext in UTF8_TEXT_EXTENSIONS and b"\x00" not in data:
        try:
            data.decode("utf-8")
            ok = True
        except UnicodeDecodeError:
            ok = False
    if not ok:
        raise AssetError(400, "INVALID_ASSET_CONTENT", f"Content magic bytes do not match extension {ext}")
    return ASSET_CONTENT_TYPES[ext]


def asset_download_headers(filename: str, content_type: str) -> dict[str, str]:
    """Build hardened HTTP response headers for downloading/displaying an original asset."""
    ext = Path(filename).suffix.lower()
    disposition = "inline" if ext in INLINE_EXTENSIONS else "attachment"
    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    if safe_name.isascii():
        cd_value = f'{disposition}; filename="{safe_name}"'
    else:
        ascii_fb = "".join(ch if ch.isascii() and ch not in "\\;" else "_" for ch in safe_name) or f"asset{ext}"
        cd_value = f"{disposition}; filename=\"{ascii_fb}\"; filename*=UTF-8''{quote(safe_name, safe='')}"
    headers = {
        "Content-Type": content_type,
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": cd_value,
    }
    if ext in HTML_EXTENSIONS:
        headers["Content-Security-Policy"] = "sandbox"
    return headers


def extract_asset_refs(text: str) -> list[tuple[str, str]]:
    """Extract unique (project, filename) pairs from wiki-asset://<project>/<filename> URIs."""
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in ASSET_URI_RE.finditer(text):
        proj = match.group(1).strip()
        fname = match.group(2).rstrip(").,;:]\"'")
        if not proj or not fname or _PLACEHOLDER_RE.search(proj) or _PLACEHOLDER_RE.search(fname):
            continue
        pair = (proj, fname)
        if pair not in seen:
            seen.add(pair)
            found.append(pair)
    return found


def lint_asset_links(
    doc: Document,
    source_rec: ProjectRecord | None,
    storage: StorageCore,
    registry: ProjectRegistry,
) -> list[dict[str, str]]:
    """Validate wiki-asset:// links in an active markdown document against manifests & isolation."""
    issues: list[dict[str, str]] = []
    manifest_cache: dict[str, set[str]] = {}
    for target_proj, fname in extract_asset_refs(doc.raw):
        ref = f"wiki-asset://{target_proj}/{fname}"
        target_rec = registry.get(target_proj)
        if target_rec is None:
            issues.append({"code": "BROKEN_ASSET_LINK", "path": doc.rel_path, "detail": ref})
            continue
        if (source_rec is None or target_rec.project != source_rec.project) and target_rec.visibility in ("isolated", "full_isolated"):
            dispatch_target = registry.get(str(doc.meta.get("target_project") or "").strip())
            allowed_collab = (
                source_rec is not None
                and target_rec.visibility == "isolated"
                and (
                    target_rec.project in source_rec.allow_read_from
                    or (
                        "/_dispatch/" in f"/{doc.rel_path}"
                        and str(doc.meta.get("doc_type") or "").strip().lower() == "dispatch"
                        and source_rec.tier == "bot"
                        and dispatch_target is not None
                        and (
                            dispatch_target.project == target_rec.project
                            or dispatch_target.tier == "bot"
                            or target_rec.project in dispatch_target.allow_read_from
                        )
                    )
                )
            )
            if not allowed_collab:
                issues.append({"code": "ISOLATED_ASSET_LINK_FORBIDDEN", "path": doc.rel_path, "detail": ref})
                continue
        if target_proj not in manifest_cache:
            manifest_rel = f"{target_rec.normalized_root()}/_assets/MANIFEST.json"
            names: set[str] = set()
            if storage.exists(manifest_rel):
                try:
                    raw: Any = json.loads(storage.read_text(manifest_rel))
                    names = {str(e.get("filename") or "") for e in raw.get("assets", []) if isinstance(e, dict)}
                except (ValueError, OSError):
                    names = set()
            manifest_cache[target_proj] = names
        asset_rel = f"{target_rec.normalized_root()}/_assets/{fname}"
        try:
            exists_on_disk = storage.exists(asset_rel)
        except PathContainmentError:
            exists_on_disk = False
        if fname not in manifest_cache[target_proj] or not exists_on_disk:
            issues.append({"code": "BROKEN_ASSET_LINK", "path": doc.rel_path, "detail": ref})
    return issues
