"""Zero-policy Track A Markdown + YAML frontmatter + Git storage core."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from docs_gateway.core.frontmatter import parse_frontmatter, serialize_frontmatter


class PathContainmentError(ValueError):
    """Raised when a path escapes the storage root or touches a symlink."""


class GitOperationError(RuntimeError):
    """Raised when an optional Git commit command fails."""


class Sha256MismatchError(ValueError):
    """Raised when expected_sha256 does not match the current document SHA256."""

    def __init__(self, actual_sha256: str) -> None:
        super().__init__("Document changed concurrently; expected_sha256 mismatch")
        self.actual_sha256 = actual_sha256


@dataclass(frozen=True)
class Document:
    rel_path: str
    raw: str
    meta: dict[str, Any]
    body: str
    sha256: str


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class StorageCore:
    """Policy-free filesystem + Git storage for Track A Markdown documents."""

    def __init__(
        self,
        root: str | Path,
        *,
        git_enabled: bool = False,
        git_author_name: str = "docs-gateway",
        git_author_email: str = "docs-gateway@local",
    ) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.git_enabled = git_enabled
        self.git_author_name = git_author_name
        self.git_author_email = git_author_email
        self._lock = threading.RLock()
        if self.git_enabled and not (self.root / ".git").exists():
            self.init_git()

    @property
    def write_lock(self) -> threading.RLock:
        return self._lock

    def init_git(self) -> None:
        with self._lock:
            self._run_git("init")
            self._run_git("config", "user.name", self.git_author_name)
            self._run_git("config", "user.email", self.git_author_email)

    def normalize_rel_path(self, rel_path: str) -> str:
        """Normalize and strictly validate a relative path inside root."""
        if not rel_path or "\x00" in rel_path or "\\" in rel_path:
            raise PathContainmentError(f"Invalid path: {rel_path!r}")
        cleaned = rel_path.strip()
        if cleaned.startswith("/"):
            raise PathContainmentError(f"Absolute path forbidden: {rel_path!r}")
        parts = [p for p in cleaned.split("/") if p]
        if not parts or any(p in (".", "..", ".git") for p in parts):
            raise PathContainmentError(f"Path traversal forbidden: {rel_path!r}")
        return "/".join(parts)

    def resolve_safe_path(self, rel_path: str) -> tuple[str, Path]:
        """Resolve a relative path while rejecting escapes and symlinks."""
        norm = self.normalize_rel_path(rel_path)
        current = self.root
        for part in norm.split("/"):
            current = current / part
            if current.is_symlink():
                raise PathContainmentError(f"Symlink rejected: {norm}")
        resolved = current.resolve()
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise PathContainmentError(f"Path escapes root: {rel_path!r}") from exc
        return norm, resolved

    def exists(self, rel_path: str) -> bool:
        _, full = self.resolve_safe_path(rel_path)
        return full.is_file()

    def read_text(self, rel_path: str) -> str:
        _, full = self.resolve_safe_path(rel_path)
        if not full.is_file():
            raise FileNotFoundError(rel_path)
        return full.read_bytes().decode("utf-8")

    def read_document(self, rel_path: str) -> Document:
        norm, full = self.resolve_safe_path(rel_path)
        if not full.is_file():
            raise FileNotFoundError(norm)
        raw = full.read_bytes().decode("utf-8")
        meta, body = parse_frontmatter(raw)
        return Document(
            rel_path=norm,
            raw=raw,
            meta=meta,
            body=body,
            sha256=sha256_text(raw),
        )

    def write_text(
        self,
        rel_path: str,
        content: str,
        *,
        commit_message: str | None = None,
    ) -> Document:
        with self._lock:
            norm, full = self.resolve_safe_path(rel_path)
            full.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(full, content)
            if self.git_enabled:
                self._git_commit([norm], commit_message or f"update {norm}")
        meta, body = parse_frontmatter(content)
        return Document(
            rel_path=norm,
            raw=content,
            meta=meta,
            body=body,
            sha256=sha256_text(content),
        )

    def create_text(
        self,
        rel_path: str,
        content: str,
        *,
        commit_message: str | None = None,
    ) -> Document:
        with self._lock:
            norm, full = self.resolve_safe_path(rel_path)
            if full.exists():
                raise FileExistsError(norm)
            return self.write_text(
                norm,
                content,
                commit_message=commit_message or f"create {norm}",
            )

    def update_text(
        self,
        rel_path: str,
        content: str,
        *,
        expected_sha256: str | None = None,
        commit_message: str | None = None,
    ) -> Document:
        with self._lock:
            norm, full = self.resolve_safe_path(rel_path)
            if not full.is_file():
                raise FileNotFoundError(norm)
            if expected_sha256 is not None:
                current = self.read_document(norm)
                if current.sha256 != expected_sha256.strip():
                    raise Sha256MismatchError(current.sha256)
            return self.write_text(norm, content, commit_message=commit_message or f"update {norm}")

    def write_document(
        self,
        rel_path: str,
        meta: dict[str, Any],
        body: str,
        *,
        commit_message: str | None = None,
    ) -> Document:
        raw = serialize_frontmatter(meta, body)
        return self.write_text(rel_path, raw, commit_message=commit_message)

    def delete_file(
        self,
        rel_path: str,
        *,
        commit_message: str | None = None,
    ) -> None:
        with self._lock:
            norm, full = self.resolve_safe_path(rel_path)
            if not full.is_file():
                raise FileNotFoundError(norm)
            full.unlink()
            if self.git_enabled:
                self._run_git("add", "-A", "--", norm)
                self._commit_if_staged(commit_message or f"delete {norm}")

    def chmod_readonly(self, rel_path: str) -> None:
        with self._lock:
            _, full = self.resolve_safe_path(rel_path)
            if full.is_file():
                os.chmod(full, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

    def list_files(self, prefix: str = "", *, suffix: str | None = None) -> list[str]:
        base = self.root
        if prefix:
            _, base = self.resolve_safe_path(prefix)
            if not base.exists():
                return []
        results: list[str] = []
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d != ".git" and not (Path(dirpath) / d).is_symlink()
            )
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                if full.is_symlink():
                    continue
                if suffix and not fname.endswith(suffix):
                    continue
                rel = full.relative_to(self.root).as_posix()
                results.append(rel)
        return results

    def _atomic_write(self, target: Path, content: str) -> None:
        if target.exists() and not (target.stat().st_mode & stat.S_IWUSR):
            raise PermissionError(f"cannot overwrite read-only file: {target.name}")
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp_", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
                os.fchmod(handle.fileno(), 0o640)
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def _git_commit(self, rel_paths: list[str], message: str) -> None:
        for path in rel_paths:
            self._run_git("add", "--", path)
        self._commit_if_staged(message)

    def _commit_if_staged(self, message: str) -> None:
        diff = subprocess.run(
            ["git", "diff", "--cached", "--quiet"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        if diff.returncode == 0:
            return
        self._run_git("commit", "-m", message)

    def head_commit(self) -> str | None:
        """Return current Git HEAD commit SHA if git_enabled, else None."""
        if not self.git_enabled:
            return None
        try:
            return self._run_git("rev-parse", "HEAD").strip() or None
        except GitOperationError:
            return None

    def _run_git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            env={**os.environ, "GIT_AUTHOR_NAME": self.git_author_name, "GIT_AUTHOR_EMAIL": self.git_author_email,
                 "GIT_COMMITTER_NAME": self.git_author_name, "GIT_COMMITTER_EMAIL": self.git_author_email},
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise GitOperationError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout
