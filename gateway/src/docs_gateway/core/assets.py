"""Multi-format original asset storage core (_assets/ + MANIFEST.json, zero forced MD conversion)."""

from __future__ import annotations

import codecs
import hashlib
import io
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable
from zoneinfo import ZoneInfo

from docs_gateway.core.asset_validation import (
    ASSET_CONTENT_TYPES,
    ASSET_URI_RE,
    HTML_EXTENSIONS,
    IMAGE_EXTENSIONS,
    INLINE_EXTENSIONS,
    UTF8_TEXT_EXTENSIONS,
    AssetError,
    asset_download_headers,
    extract_asset_refs,
    lint_asset_links,
    validate_asset_filename,
    validate_asset_magic,
)
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.core.storage import StorageCore

__all__ = [
    "ASSET_CONTENT_TYPES",
    "ASSET_MANIFEST_SCHEMA",
    "ASSET_URI_RE",
    "AssetError",
    "AssetStore",
    "DEFAULT_MAX_ASSET_BYTES",
    "DEFAULT_MAX_JSON_ASSET_BYTES",
    "HTML_EXTENSIONS",
    "IMAGE_EXTENSIONS",
    "INLINE_EXTENSIONS",
    "MAX_ASSET_BYTES_ENV",
    "MAX_JSON_ASSET_BYTES_ENV",
    "asset_download_headers",
    "ensure_assets_gitignore",
    "extract_asset_refs",
    "lint_asset_links",
    "resolve_max_asset_bytes",
    "resolve_max_json_asset_bytes",
    "validate_asset_filename",
    "validate_asset_magic",
]

KST = ZoneInfo("Asia/Seoul")
ASSET_MANIFEST_SCHEMA = "docs-hub-assets.v1"
DEFAULT_MAX_ASSET_BYTES = 200 * 1024 * 1024
MAX_ASSET_BYTES_ENV = "DOCS_HUB_MAX_ASSET_BYTES"
DEFAULT_MAX_JSON_ASSET_BYTES = 10 * 1024 * 1024
MAX_JSON_ASSET_BYTES_ENV = "DOCS_HUB_MAX_JSON_ASSET_BYTES"
_STREAM_CHUNK_BYTES = 64 * 1024
_GITIGNORE_RULES = ("**/_assets/*", "!**/_assets/MANIFEST.json")


def default_kst_clock() -> datetime:
    return datetime.now(KST)


def resolve_max_asset_bytes(override: int | None = None) -> int:
    if override is not None:
        if override <= 0:
            raise ValueError("max_asset_bytes must be positive")
        return int(override)
    raw = os.environ.get(MAX_ASSET_BYTES_ENV, "").strip()
    if raw:
        val = int(raw)
        if val > 0:
            return val
    return DEFAULT_MAX_ASSET_BYTES


def resolve_max_json_asset_bytes(override: int | None = None) -> int:
    if override is not None:
        if override <= 0:
            raise ValueError("max_json_asset_bytes must be positive")
        return int(override)
    raw = os.environ.get(MAX_JSON_ASSET_BYTES_ENV, "").strip()
    if raw:
        val = int(raw)
        if val > 0:
            return val
    return DEFAULT_MAX_JSON_ASSET_BYTES


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_STREAM_CHUNK_BYTES):
            hasher.update(chunk)
    return hasher.hexdigest()


def ensure_assets_gitignore(docs_root: Path) -> bool:
    """Idempotently ensure _assets binaries are gitignored while MANIFEST.json stays tracked."""
    gitignore_path = Path(docs_root) / ".gitignore"
    existing = gitignore_path.read_text(encoding="utf-8") if gitignore_path.is_file() else ""
    lines = [ln.strip() for ln in existing.splitlines()]
    missing = [rule for rule in _GITIGNORE_RULES if rule not in lines]
    if not missing:
        return False
    prefix = existing + ("\n" if existing and not existing.endswith("\n") else "")
    updated = prefix + "\n".join(missing) + "\n"
    gitignore_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=gitignore_path.parent, prefix=".tmp_gitignore_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o640)
        os.replace(tmp_name, gitignore_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return True


class AssetStore:
    """Manages original multi-format assets under <project_root>/_assets/ with MANIFEST.json."""

    def __init__(
        self,
        storage: StorageCore,
        registry: ProjectRegistry,
        *,
        clock: Callable[[], datetime] = default_kst_clock,
        max_asset_bytes: int | None = None,
        max_json_asset_bytes: int | None = None,
    ) -> None:
        self.storage = storage
        self.registry = registry
        self.clock = clock
        self.max_asset_bytes = resolve_max_asset_bytes(max_asset_bytes)
        self.max_json_asset_bytes = resolve_max_json_asset_bytes(max_json_asset_bytes)

    def _now_iso(self) -> str:
        now = self.clock()
        return (now.replace(tzinfo=KST) if now.tzinfo is None else now.astimezone(KST)).isoformat()

    def _manifest_rel(self, rec: ProjectRecord) -> str:
        return f"{rec.normalized_root()}/_assets/MANIFEST.json"

    def _resolve_asset_path(self, rec: ProjectRecord, filename: str) -> tuple[str, Path]:
        assets_dir_rel = f"{rec.normalized_root()}/_assets"
        _, assets_dir = self.storage.resolve_safe_path(assets_dir_rel)
        norm, full = self.storage.resolve_safe_path(f"{assets_dir_rel}/{filename}")
        if full.parent != assets_dir:
            raise AssetError(400, "INVALID_ASSET_FILENAME", f"Asset path escapes _assets/: {filename!r}")
        return norm, full

    def load_manifest(self, rec: ProjectRecord) -> dict[str, Any]:
        rel = self._manifest_rel(rec)
        if not self.storage.exists(rel):
            return {"schema_version": ASSET_MANIFEST_SCHEMA, "project": rec.project, "assets": []}
        data = json.loads(self.storage.read_text(rel))
        if not isinstance(data, dict) or not isinstance(data.get("assets"), list):
            return {"schema_version": ASSET_MANIFEST_SCHEMA, "project": rec.project, "assets": []}
        return data

    def list_assets(self, rec: ProjectRecord) -> list[dict[str, Any]]:
        return sorted(self.load_manifest(rec).get("assets", []), key=lambda item: str(item.get("filename", "")))

    def upload(
        self, rec: ProjectRecord, filename: str, data: bytes, *, uploaded_by: str
    ) -> tuple[dict[str, Any], bool]:
        return self.upload_from_stream(
            rec, filename, io.BytesIO(data), expected_length=len(data), uploaded_by=uploaded_by
        )

    def _stream_to_temp(
        self, target_dir: Path, ext: str, stream: BinaryIO, expected_length: int
    ) -> tuple[str, str, int, str]:
        target_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=".tmp_asset_")
        hasher = hashlib.sha256()
        head = bytearray()
        utf8_dec = codecs.getincrementaldecoder("utf-8")() if ext in UTF8_TEXT_EXTENSIONS else None
        received = 0
        try:
            with os.fdopen(fd, "wb") as handle:
                while received < expected_length:
                    chunk = stream.read(min(_STREAM_CHUNK_BYTES, expected_length - received))
                    if not chunk:
                        raise AssetError(
                            400, "INCOMPLETE_UPLOAD",
                            f"Truncated upload: expected {expected_length} bytes, received {received}",
                        )
                    received += len(chunk)
                    if received > self.max_asset_bytes:
                        raise AssetError(
                            413, "ASSET_TOO_LARGE",
                            f"Asset size {received} exceeds limit of {self.max_asset_bytes} bytes",
                        )
                    hasher.update(chunk)
                    if len(head) < 64:
                        head.extend(chunk[: 64 - len(head)])
                    if utf8_dec is not None:
                        if b"\x00" in chunk:
                            raise AssetError(400, "INVALID_ASSET_CONTENT", f"Content magic bytes do not match extension {ext}")
                        try:
                            utf8_dec.decode(chunk, final=False)
                        except UnicodeDecodeError as exc:
                            raise AssetError(400, "INVALID_ASSET_CONTENT", f"Content magic bytes do not match extension {ext}") from exc
                    handle.write(chunk)
                if utf8_dec is not None:
                    try:
                        utf8_dec.decode(b"", final=True)
                    except UnicodeDecodeError as exc:
                        raise AssetError(400, "INVALID_ASSET_CONTENT", f"Content magic bytes do not match extension {ext}") from exc
                    content_type = ASSET_CONTENT_TYPES[ext]
                else:
                    content_type = validate_asset_magic(ext, bytes(head))
                handle.flush()
                os.fsync(handle.fileno())
                os.fchmod(handle.fileno(), 0o640)
            return tmp_name, hasher.hexdigest(), received, content_type
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def upload_from_stream(
        self,
        rec: ProjectRecord,
        filename: str,
        stream: BinaryIO,
        *,
        expected_length: int,
        uploaded_by: str,
    ) -> tuple[dict[str, Any], bool]:
        ext = validate_asset_filename(filename)
        if expected_length == 0:
            raise AssetError(400, "EMPTY_ASSET", "Asset payload must not be empty")
        if expected_length > self.max_asset_bytes:
            raise AssetError(
                413, "ASSET_TOO_LARGE",
                f"Asset size {expected_length} exceeds limit of {self.max_asset_bytes} bytes",
            )
        rel_path, full_path = self._resolve_asset_path(rec, filename)
        tmp_name, digest, size_bytes, content_type = self._stream_to_temp(
            full_path.parent, ext, stream, expected_length
        )
        try:
            with self.storage.write_lock:
                entries: list[dict[str, Any]] = list(self.load_manifest(rec).get("assets", []))
                existing = next((e for e in entries if e.get("filename") == filename), None)
                if existing is not None:
                    if existing.get("sha256") == digest and full_path.is_file():
                        os.unlink(tmp_name)
                        return dict(existing), False
                    raise AssetError(409, "ASSET_EXISTS", f"Asset already exists with different content: {filename}")
                if full_path.is_file() and _sha256_file(full_path) != digest:
                    raise AssetError(409, "ASSET_EXISTS", f"Asset file exists with different content: {filename}")
                os.replace(tmp_name, full_path)
                entry = {
                    "filename": filename, "rel_path": rel_path, "asset_ref": f"wiki-asset://{rec.project}/{filename}",
                    "sha256": digest, "size_bytes": size_bytes, "content_type": content_type,
                    "uploaded_by": uploaded_by, "uploaded_at": self._now_iso(), "visibility": rec.visibility,
                }
                entries.append(entry)
                entries.sort(key=lambda item: str(item.get("filename", "")))
                if ensure_assets_gitignore(self.storage.root) and self.storage.git_enabled:
                    self.storage._git_commit([".gitignore"], "chore(assets): ensure _assets gitignore rules")
                manifest_payload = {"schema_version": ASSET_MANIFEST_SCHEMA, "project": rec.project, "assets": entries}
                self.storage.write_text(
                    self._manifest_rel(rec),
                    json.dumps(manifest_payload, indent=2, ensure_ascii=False) + "\n",
                    commit_message=f"asset({uploaded_by}): register {rec.project}/{filename}",
                )
                return entry, True
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def locate_asset(self, rec: ProjectRecord, filename: str) -> tuple[dict[str, Any], Path]:
        validate_asset_filename(filename)
        _, full_path = self._resolve_asset_path(rec, filename)
        entry = next((e for e in self.list_assets(rec) if e.get("filename") == filename), None)
        if entry is None or not full_path.is_file():
            raise AssetError(404, "ASSET_NOT_FOUND", f"Asset not found: {rec.project}/{filename}")
        return dict(entry), full_path

    def read_asset(self, rec: ProjectRecord, filename: str) -> tuple[dict[str, Any], bytes]:
        entry, full_path = self.locate_asset(rec, filename)
        return entry, full_path.read_bytes()
