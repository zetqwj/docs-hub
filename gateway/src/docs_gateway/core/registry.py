"""Project/tier registry with multi-level parent_project DAG and cycle detection."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from docs_gateway.core.registry_options import RegistryError, validate_options

TOP_AREAS = frozenset({
    "_shared", "_bots", "_private", "_ops", "projects", "teams", "clients", "_archive",
})

OWNER_SCOPE_TO_PREFIX = {
    "system": "_ops",
    "personal": "projects",
    "business": "teams",
    "external": "clients",
}

VALID_VISIBILITIES = frozenset({"shared", "isolated", "full_isolated"})


class CycleError(RegistryError):
    """Raised when parent_project links form a cycle."""


@dataclass
class ProjectRecord:
    project: str
    root_path: str
    owner_scope: str = "personal"
    tier: str = "project"
    project_group: str | None = None
    parent_project: str | None = None
    depends_on: list[str] = field(default_factory=list)
    visibility: str = "shared"
    lifecycle: str = "active"
    source_mode: str = "native"
    schema_version: str = "docs-hub.v1"
    inbox_nas_path: str | None = None
    corp: str | None = None
    lead_bot: str | None = None
    allow_read_from: tuple[str, ...] = ()
    host_id: str | None = None
    vault_grants: tuple[str, ...] = ()
    common_write: bool = False
    overview: str = "README.md"

    def __post_init__(self) -> None:
        validate_options(self)
        self.vault_grants = tuple(self.vault_grants)
        self.corp = str(self.corp).strip() if self.corp and str(self.corp).strip() else None
        self.lead_bot = str(self.lead_bot).strip() if self.lead_bot and str(self.lead_bot).strip() else None
        self.host_id = str(self.host_id).strip() if self.host_id and str(self.host_id).strip() else None
        if isinstance(self.allow_read_from, (str, bytes)):
            raise RegistryError(f"allow_read_from for {self.project} must be a list/tuple of project slugs")
        cleaned: list[str] = []
        for item in self.allow_read_from or ():
            slug = str(item).strip()
            if slug and slug not in cleaned:
                cleaned.append(slug)
        self.allow_read_from = tuple(cleaned)

    def normalized_root(self) -> str:
        return self.root_path.strip("/")

    def to_dict(self, *, persist: bool = False) -> dict[str, Any]:
        data = asdict(self)
        if not persist:
            data.pop("vault_grants", None)
        data["allow_read_from"] = list(self.allow_read_from)
        for opt_key in ("corp", "lead_bot", "host_id"):
            if data.get(opt_key) is None:
                data.pop(opt_key, None)
        if not data.get("allow_read_from"):
            data.pop("allow_read_from", None)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProjectRecord":
        root = str(data.get("root_path", "")).strip("/")
        slug = str(data["project"])
        if not root:
            prefix = OWNER_SCOPE_TO_PREFIX.get(
                str(data.get("owner_scope", "personal")), "projects"
            )
            root = f"{prefix}/{slug}"
        raw_allow = data.get("allow_read_from")
        if raw_allow is None:
            allow_read: tuple[str, ...] = ()
        elif isinstance(raw_allow, (list, tuple)):
            allow_read = tuple(str(x).strip() for x in raw_allow if str(x).strip())
        else:
            raise RegistryError(f"allow_read_from for {slug} must be a list of project slugs")
        return cls(
            project=slug,
            vault_grants=data.get("vault_grants", ()), common_write=data.get("common_write", False),
            overview=data.get("overview", "README.md"),
            root_path=root,
            owner_scope=str(data.get("owner_scope", "personal")),
            tier=str(data.get("tier", "project")),
            project_group=data.get("project_group"),
            parent_project=data.get("parent_project"),
            depends_on=list(data.get("depends_on") or []),
            visibility=str(data.get("visibility", "shared")),
            lifecycle=str(data.get("lifecycle", "active")),
            source_mode=str(data.get("source_mode", "native")),
            schema_version=str(data.get("schema_version", "docs-hub.v1")),
            inbox_nas_path=data.get("inbox_nas_path"),
            corp=str(data["corp"]).strip() if data.get("corp") else None,
            lead_bot=str(data["lead_bot"]).strip() if data.get("lead_bot") else None,
            allow_read_from=allow_read,
            host_id=str(data["host_id"]).strip() if data.get("host_id") else None,
        )


class ProjectRegistry:
    """In-memory and JSON-backed registry of projects, tiers, and DAG lineage."""

    def __init__(
        self,
        records: list[ProjectRecord] | None = None,
        *,
        path: str | Path | None = None,
        planned_roots: list[str] | None = None,
    ) -> None:
        self._path = Path(path) if path else None
        self._projects: dict[str, ProjectRecord] = {}
        self.planned_roots: list[str] = sorted({str(r).strip("/") for r in (planned_roots or []) if str(r).strip("/")})
        for rec in records or []:
            self._projects[rec.project] = rec
        self.validate()

    @classmethod
    def load(cls, path: str | Path) -> "ProjectRegistry":
        file_path = Path(path)
        if not file_path.exists():
            return cls([], path=file_path)
        raw = json.loads(file_path.read_text(encoding="utf-8"))
        items = raw.get("projects", raw) if isinstance(raw, dict) else raw
        planned = raw.get("planned_roots", []) if isinstance(raw, dict) else []
        if isinstance(items, dict):
            records = [
                ProjectRecord.from_dict({"project": k, **v})
                for k, v in items.items()
            ]
        else:
            records = [ProjectRecord.from_dict(item) for item in items]
        return cls(records, path=file_path, planned_roots=list(planned or []))

    def save(self, path: str | Path | None = None) -> None:
        target = Path(path) if path else self._path
        if target is None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "schema_version": "docs-hub-registry.v1",
            "projects": [rec.to_dict(persist=True) for rec in self.all_projects()],
        }
        if self.planned_roots:
            payload["planned_roots"] = list(self.planned_roots)
        target.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def is_planned_root(self, ref: str) -> bool:
        cleaned = ref.strip("/")
        return any(cleaned == root or cleaned.startswith(root + "/") for root in self.planned_roots)

    def register(self, record: ProjectRecord, *, persist: bool = True) -> None:
        prev = self._projects.get(record.project)
        self._projects[record.project] = record
        try:
            self.validate()
        except Exception:
            if prev is None:
                self._projects.pop(record.project, None)
            else:
                self._projects[record.project] = prev
            raise
        if persist:
            self.save()

    def _validate_collab_fields(self, slug: str, rec: ProjectRecord) -> None:
        if rec.lead_bot is not None:
            if rec.visibility == "full_isolated":
                raise RegistryError(f"Invalid lead_bot for {slug}: full_isolated project cannot have lead_bot")
            bot_slug = rec.lead_bot[4:] if rec.lead_bot.startswith("bot:") else ""
            if not bot_slug or any(ch.isspace() or ch == "/" for ch in bot_slug):
                raise RegistryError(f"Invalid lead_bot for {slug}: {rec.lead_bot!r} (must start with 'bot:')")
        for upstream in rec.allow_read_from:
            if upstream == slug:
                raise RegistryError(f"Invalid allow_read_from for {slug}: self-reference is forbidden")
            up_rec = self._projects.get(upstream)
            if up_rec is None:
                raise RegistryError(f"Invalid allow_read_from for {slug}: unknown project {upstream!r}")
            if up_rec.visibility == "full_isolated":
                raise RegistryError(
                    f"Invalid allow_read_from for {slug}: full_isolated project {upstream!r} cannot be opened"
                )

    def validate(self) -> None:
        """Validate parent_project DAG, visibility/lifecycle, lead_bot, and allow_read_from."""
        for slug, rec in self._projects.items():
            if rec.visibility not in VALID_VISIBILITIES:
                raise RegistryError(f"Invalid visibility for {slug}: {rec.visibility}")
            if rec.lifecycle not in ("active", "paused", "retired", "legacy"):
                raise RegistryError(f"Invalid lifecycle for {slug}: {rec.lifecycle}")
            self._validate_collab_fields(slug, rec)
            seen: set[str] = {slug}
            cur = rec.parent_project
            while cur:
                if cur in seen:
                    raise CycleError(f"parent_project cycle detected involving {slug} -> {cur}")
                seen.add(cur)
                parent_rec = self._projects.get(cur)
                if parent_rec is None:
                    break
                cur = parent_rec.parent_project

    def get(self, slug: str) -> ProjectRecord | None:
        return self._projects.get(slug)

    def all_projects(self) -> list[ProjectRecord]:
        return [self._projects[k] for k in sorted(self._projects)]

    def active_projects(self) -> list[ProjectRecord]:
        return [r for r in self.all_projects() if r.lifecycle == "active"]

    def ancestors(self, slug: str) -> list[str]:
        chain: list[str] = []
        rec = self._projects.get(slug)
        seen: set[str] = {slug}
        while rec and rec.parent_project:
            parent = rec.parent_project
            if parent in seen:
                raise CycleError(f"Cycle detected at {parent}")
            seen.add(parent)
            chain.append(parent)
            rec = self._projects.get(parent)
        return chain

    def is_descendant(self, ancestor: str, target: str) -> bool:
        if not ancestor or not target or ancestor == target:
            return False
        return ancestor in self.ancestors(target)

    def children(self, slug: str) -> list[ProjectRecord]:
        return [r for r in self.all_projects() if r.parent_project == slug]

    def descendants(self, slug: str) -> list[ProjectRecord]:
        return [r for r in self.all_projects() if self.is_descendant(slug, r.project)]

    def same_group(self, project_a: str | None, project_b: str | None) -> bool:
        if not project_a or not project_b:
            return False
        if project_a == project_b:
            return True
        rec_a = self._projects.get(project_a)
        rec_b = self._projects.get(project_b)
        if not rec_a or not rec_b:
            return False
        return bool(rec_a.project_group and rec_a.project_group == rec_b.project_group)

    def resolve_area(self, rel_path: str) -> str:
        cleaned = rel_path.strip("/")
        if not cleaned:
            return ""
        return cleaned.split("/", 1)[0]

    def resolve_project_for_path(self, rel_path: str) -> ProjectRecord | None:
        cleaned = rel_path.strip("/")
        best: ProjectRecord | None = None
        best_len = -1
        for rec in self._projects.values():
            root = rec.normalized_root()
            if cleaned == root or cleaned.startswith(root + "/"):
                if len(root) > best_len:
                    best = rec
                    best_len = len(root)
        return best

    def resolve_target_root(self, target: str) -> str:
        cleaned = target.strip("/")
        if cleaned in TOP_AREAS:
            return cleaned
        rec = self._projects.get(cleaned)
        if rec:
            return rec.normalized_root()
        if "/" in cleaned and cleaned.split("/", 1)[0] in TOP_AREAS:
            return cleaned
        raise RegistryError(f"Unknown target project or area: {target}")
