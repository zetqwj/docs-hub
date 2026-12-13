"""Lint optional document metadata and internal references."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Callable

from docs_gateway.core.assets import lint_asset_links
from docs_gateway.core.knowledge import GLOBAL_KNOWLEDGE_ROOT, lint_knowledge_scope
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.core.storage import StorageCore

_WIKI_LINK_RE = re.compile(r"(?<![A-Za-z0-9_-])wiki://([^\s`<>\"'()\[\]{}|:*…·,;\\]+)")
_ASCII_WIKI_PREFIX_RE = re.compile(r"^([A-Za-z0-9_./-]+)")
_TEMPLATE_PLACEHOLDER_RE = re.compile(r"(?:\.\.\.)")


def _extract_wiki_targets(text: str) -> list[str]:
    targets: list[str] = []
    for match in _WIKI_LINK_RE.finditer(text):
        raw = match.group(1).rstrip(").,;:]\"'").split("#", 1)[0]
        if raw and not _TEMPLATE_PLACEHOLDER_RE.search(raw):
            targets.append(raw)
    return targets


class DocumentLint:
    def __init__(self, storage: StorageCore, registry: ProjectRegistry, *, clock: Callable[[], datetime]):
        self.storage = storage
        self.registry = registry
        self.clock = clock

    def overview(self, rec: ProjectRecord) -> dict[str, Any]:
        path = f"{rec.normalized_root()}/{rec.overview}"
        doc = self.storage.read_document(path) if self.storage.exists(path) else None
        return {"rel_path": path, "exists": bool(doc), "body": doc.body if doc else "",
                "summary_lines": [s.strip() for s in doc.body.splitlines() if s.strip()][:8] if doc else []}

    def _wiki_ref_exists(self, ref: str) -> bool:
        cleaned = ref.strip("/")
        if not cleaned:
            return False
        candidates = [cleaned] if cleaned.endswith(".md") else [cleaned, f"{cleaned}.md"]
        for cand in candidates:
            try:
                _, full = self.storage.resolve_safe_path(cand)
                if full.is_file() or (cand == cleaned and full.is_dir()):
                    return True
            except Exception:
                continue
        return False

    def _wiki_ref_matches(self, ref: str) -> bool:
        if self._wiki_ref_exists(ref):
            return True
        m = None if ref.isascii() else _ASCII_WIKI_PREFIX_RE.match(ref)
        prefix = m.group(1).rstrip(".") if m else ""
        if not prefix or (ref.endswith(".md") and not prefix.endswith(".md")):
            return False
        return self._wiki_ref_exists(prefix)

    def lint_project(
        self, rec: ProjectRecord, *, visible: Callable | None = None
    ) -> dict[str, Any]:
        if rec.lifecycle == "retired" or rec.normalized_root().startswith("_archive"):
            return {"project": rec.project, "skipped": True, "reason": "retired_archive", "issues": [], "warnings": [], "ok": True}

        root = rec.normalized_root()
        issues: list[dict[str, str]] = []
        warnings: list[dict[str, str]] = []

        self._lint_docs_and_links(rec, root, issues, warnings, visible)
        k_issues, k_warnings = lint_knowledge_scope(
            self.storage, self.registry, rec, now_kst=self.clock(), wiki_ref_exists=self._wiki_ref_exists
        )
        for source, dest in ((k_issues, issues), (k_warnings, warnings)):
            for issue in source:
                path = issue.get("path", root)
                meta = self.storage.read_document(path).meta if path.endswith(".md") and self.storage.exists(path) else {}
                if not visible or visible(path, meta):
                    dest.append(issue)
        return {"project": rec.project, "skipped": False, "ok": len(issues) == 0, "issue_count": len(issues), "issues": issues, "warnings": warnings}

    def _lint_docs_and_links(
        self, rec: ProjectRecord, root: str, issues: list[dict[str, str]],
        warnings: list[dict[str, str]] | None = None,
        visible: Callable | None = None,
    ) -> None:
        for rel in self.storage.list_files(root, suffix=".md"):
            if "/legacy/" in rel:
                continue
            doc = self.storage.read_document(rel)
            if visible and not visible(rel, doc.meta):
                continue
            if doc.raw.startswith(("---\n", "---\r\n")) and not any(
                line.strip() == "---" for line in doc.raw.splitlines()[1:]
            ):
                issues.append({"code": "UNCLOSED_FRONTMATTER", "path": rel})
            if doc.meta.get("project", rec.project) != rec.project:
                issues.append({"code": "PROJECT_MISMATCH", "path": rel})
            if "/_dispatch/" not in f"/{rel}":
                for ref in _extract_wiki_targets(doc.body):
                    if not self._wiki_ref_matches(ref):
                        if self.registry.is_planned_root(ref):
                            if warnings is not None:
                                warnings.append({"code": "UNMIGRATED_PROJECT_LINK", "path": rel, "detail": f"wiki://{ref}"})
                        else:
                            issues.append({"code": "BROKEN_WIKI_LINK", "path": rel, "detail": f"wiki://{ref}"})
            if "wiki-asset://" in doc.raw:
                issues.extend(lint_asset_links(doc, rec, self.storage, self.registry))

    def lint_global_knowledge(self) -> dict[str, Any]:
        issues, warnings = lint_knowledge_scope(
            self.storage, self.registry, None, now_kst=self.clock(), wiki_ref_exists=self._wiki_ref_exists
        )
        return {
            "project": "_shared", "skipped": False, "ok": len(issues) == 0,
            "issue_count": len(issues), "issues": issues, "warnings": warnings,
        }

    def run_doc_lint(
        self, project: str | None = None, *,
        visibility_filter: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        def _visible(rec: ProjectRecord) -> bool:
            return visibility_filter is None or visibility_filter(
                rec.normalized_root(), rec.to_dict()
            )

        def _global_visible() -> bool:
            return visibility_filter is None or visibility_filter(
                f"{GLOBAL_KNOWLEDGE_ROOT}/KNOWLEDGE_MAP.md", {"project": "_shared"}
            )

        if project in ("_shared", GLOBAL_KNOWLEDGE_ROOT):
            reports = [self.lint_global_knowledge()] if _global_visible() else []
        elif project:
            rec = self.registry.get(project)
            if rec is None:
                raise KeyError(f"Unknown project: {project}")
            reports = [self.lint_project(rec, visible=visibility_filter)] if _visible(rec) else []
        else:
            reports = [self.lint_project(r, visible=visibility_filter) for r in self.registry.all_projects() if _visible(r)]
            if _global_visible() and self.storage.list_files(GLOBAL_KNOWLEDGE_ROOT, suffix=".md"):
                reports.append(self.lint_global_knowledge())
        active_reports = [r for r in reports if not r.get("skipped")]
        return {
            "checked_at": self.clock().isoformat(), "total_projects": len(reports),
            "checked_active": len(active_reports), "ok": all(r["ok"] for r in active_reports),
            "reports": reports,
        }

    def build_project_summary(self, project: str, visible: Callable) -> dict[str, Any]:
        """Reserved contract for GET /api/v1/projects/<project>/summary."""
        rec = self.registry.get(project)
        if rec is None:
            raise KeyError(f"Unknown project: {project}")
        path = f"{rec.normalized_root()}/{rec.overview}"
        with self.storage.write_lock:
            meta = self.storage.read_document(path).meta if self.storage.exists(path) else {}
            overview = self.overview(rec) if visible(path, meta) else {}
        return {"project": rec.project, "lifecycle": rec.lifecycle, "schema_version": rec.schema_version,
                "overview": overview.get("summary_lines", [])}
