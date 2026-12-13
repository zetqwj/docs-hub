"""Strictly read-only project-isolated `nas-inbox://` storage core."""

from __future__ import annotations

import mimetypes
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from docs_gateway.core.asset_validation import ASSET_CONTENT_TYPES, HTML_EXTENSIONS
from docs_gateway.core.registry import ProjectRecord

KST = ZoneInfo("Asia/Seoul")
_KNOWN_NAS_PREFIXES = (
    "/data/inbox/",
    "/srv/docs-inbox/",
    "nas-inbox://",
)
_SKIP_NAMES = frozenset({".DS_Store", "#recycle"})
_TEXT_UTF8_MIMES = frozenset({"text/plain", "text/html", "text/csv", "text/markdown", "application/json"})


class InboxError(ValueError):
    """Structured error raised by InboxStore (strictly read-only)."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class InboxNotConfiguredError(InboxError):
    """Raised when INBOX_ROOT or project's inbox_nas_path is not configured."""

    def __init__(self, message: str = "Project inbox is not configured") -> None:
        super().__init__(404, "INBOX_NOT_CONFIGURED", message)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_rel_segments(raw_path: str, *, allow_empty: bool) -> list[str]:
    if not isinstance(raw_path, str):
        raise InboxError(400, "INVALID_PATH", "Inbox path must be a string")
    if "\x00" in raw_path or "\\" in raw_path or _has_control_chars(raw_path):
        raise InboxError(400, "INVALID_PATH", f"Unsafe characters in inbox path: {raw_path!r}")
    if raw_path.startswith("/"):
        raise InboxError(400, "INVALID_PATH", f"Leading slash forbidden in inbox path: {raw_path!r}")
    if not allow_empty and raw_path.endswith("/"):
        raise InboxError(400, "INVALID_PATH", f"Trailing slash forbidden in inbox file path: {raw_path!r}")
    cleaned = raw_path.rstrip("/")
    if not cleaned:
        if allow_empty:
            return []
        raise InboxError(400, "INVALID_PATH", "Inbox path must not be empty")
    parts = cleaned.split("/")
    if any(not p or p in (".", "..") for p in parts):
        raise InboxError(400, "INVALID_PATH", f"Path traversal forbidden in inbox path: {raw_path!r}")
    return parts


def _detect_content_type(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in ASSET_CONTENT_TYPES:
        return ASSET_CONTENT_TYPES[ext]
    guessed, _ = mimetypes.guess_type(filename)
    if not guessed:
        return "application/octet-stream"
    if guessed in _TEXT_UTF8_MIMES and "charset=" not in guessed:
        return f"{guessed}; charset=utf-8"
    return guessed


def build_inbox_content_disposition(filename: str) -> str:
    """Build RFC 5987 attachment Content-Disposition header supporting UTF-8/Korean names."""
    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    ext = Path(safe_name).suffix.lower()
    if safe_name.isascii():
        return f'attachment; filename="{safe_name}"'
    ascii_fb = "".join(ch if ch.isascii() and ch not in "\\;" else "_" for ch in safe_name) or f"inbox_file{ext}"
    return f"attachment; filename=\"{ascii_fb}\"; filename*=UTF-8''{quote(safe_name, safe='')}"


def inbox_download_headers(filename: str, content_type: str, content_disposition: str) -> dict[str, str]:
    """Build hardened HTTP headers for read-only inbox file streaming."""
    headers = {
        "Content-Type": content_type,
        "Content-Disposition": content_disposition,
        "X-Content-Type-Options": "nosniff",
    }
    if Path(filename).suffix.lower() in HTML_EXTENSIONS:
        headers["Content-Security-Policy"] = "sandbox"
    return headers


def _extract_inbox_subpath(raw_nas_path: str, root_resolved: Path) -> list[str]:
    if "\x00" in raw_nas_path or "\\" in raw_nas_path or _has_control_chars(raw_nas_path):
        raise InboxError(400, "INVALID_PATH", f"Unsafe inbox_nas_path: {raw_nas_path!r}")
    raw = raw_nas_path.strip().rstrip("/")
    if not raw:
        raise InboxNotConfiguredError("Empty inbox_nas_path")
    if any(seg == ".." for seg in raw.split("/")):
        raise InboxError(400, "INVALID_PATH", f"Path traversal forbidden in inbox_nas_path: {raw_nas_path!r}")

    remainder = raw
    matched_prefix = False
    for prefix in _KNOWN_NAS_PREFIXES:
        if raw.startswith(prefix):
            remainder = raw[len(prefix):]
            matched_prefix = True
            break

    if not matched_prefix and raw.startswith("/"):
        root_str = str(root_resolved).rstrip("/") + "/"
        if raw.startswith(root_str):
            remainder = raw[len(root_str):]
        else:
            remainder = Path(raw).name

    parts = [p for p in remainder.strip("/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise InboxError(400, "INVALID_PATH", f"Invalid inbox subpath for {raw_nas_path!r}")
    return parts


class InboxStore:
    """Strictly read-only access to project-scoped `nas-inbox://` directories."""

    def __init__(self, inbox_root: str | Path | None = None) -> None:
        self.inbox_root: Path | None = Path(inbox_root) if inbox_root else None

    def resolve_project_inbox_dir(self, rec: ProjectRecord) -> Path:
        if self.inbox_root is None or not rec.inbox_nas_path:
            raise InboxNotConfiguredError(f"Inbox not configured for project: {rec.project}")
        root_resolved = self.inbox_root.resolve()
        subparts = _extract_inbox_subpath(rec.inbox_nas_path, root_resolved)
        candidate = root_resolved.joinpath(*subparts)
        resolved = candidate.resolve()
        try:
            rel = resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise InboxError(400, "INVALID_PATH", f"Project inbox escapes inbox_root: {rec.project}") from exc
        if not rel.parts:
            raise InboxError(400, "INVALID_PATH", f"Project inbox cannot resolve to inbox_root itself: {rec.project}")
        if not resolved.is_dir():
            raise InboxError(404, "INBOX_NOT_FOUND", f"Inbox directory not found on disk for project: {rec.project}")
        return resolved

    def _is_contained_file(self, full: Path, base_resolved: Path) -> bool:
        try:
            resolved = full.resolve()
            resolved.relative_to(base_resolved)
        except (OSError, ValueError):
            return False
        return resolved.is_file()

    def list_inbox(
        self, rec: ProjectRecord, *, prefix: str = "", limit: int = 200
    ) -> dict[str, Any]:
        project_dir = self.resolve_project_inbox_dir(rec)
        prefix_parts = _validate_rel_segments(prefix, allow_empty=True)
        capped_limit = max(1, min(int(limit), 1000))

        search_root = project_dir.joinpath(*prefix_parts) if prefix_parts else project_dir
        try:
            resolved_search = search_root.resolve()
            resolved_search.relative_to(project_dir)
        except ValueError as exc:
            raise InboxError(400, "INVALID_PATH", f"Inbox prefix escapes project root: {prefix!r}") from exc

        entries: list[dict[str, Any]] = []
        if resolved_search.is_dir():
            for dirpath, dirnames, filenames in os.walk(resolved_search, followlinks=False):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in _SKIP_NAMES and not d.startswith("._") and not (Path(dirpath) / d).is_symlink()
                )
                for fname in sorted(filenames):
                    if fname in _SKIP_NAMES or fname.startswith("._"):
                        continue
                    full = Path(dirpath) / fname
                    if not self._is_contained_file(full, project_dir):
                        continue
                    st = full.stat()
                    rel = full.relative_to(project_dir).as_posix()
                    entries.append({
                        "rel_path": rel,
                        "size_bytes": st.st_size,
                        "mtime_iso": datetime.fromtimestamp(st.st_mtime, tz=KST).isoformat(),
                        "inbox_ref": f"nas-inbox://{rec.project}/{rel}",
                    })

        entries.sort(key=lambda item: item["rel_path"])
        total_count = len(entries)
        return {
            "project": rec.project,
            "prefix": "/".join(prefix_parts),
            "entries": entries[:capped_limit],
            "total_count": total_count,
            "truncated": total_count > capped_limit,
        }

    def resolve_inbox_file(self, rec: ProjectRecord, rel_path: str) -> tuple[Path, int, str, str]:
        project_dir = self.resolve_project_inbox_dir(rec)
        parts = _validate_rel_segments(rel_path, allow_empty=False)
        candidate = project_dir.joinpath(*parts)
        resolved = candidate.resolve()
        try:
            rel = resolved.relative_to(project_dir)
        except ValueError as exc:
            raise InboxError(400, "INVALID_PATH", f"Inbox path escapes project root: {rel_path!r}") from exc
        if not rel.parts:
            raise InboxError(400, "INVALID_PATH", f"Invalid inbox file path: {rel_path!r}")
        if not resolved.is_file():
            raise InboxError(404, "NOT_FOUND", f"Inbox file not found: {rec.project}/{'/'.join(parts)}")
        filename = parts[-1]
        content_type = _detect_content_type(filename)
        content_disposition = build_inbox_content_disposition(filename)
        return resolved, resolved.stat().st_size, content_type, content_disposition
