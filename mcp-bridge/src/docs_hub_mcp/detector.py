"""Auto-detector and strict validator for `.docs-hub.json` pointers."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping

POINTER_FILENAME = ".docs-hub.json"
SUPPORTED_SCHEMA = "docs-hub-redirect.v1"
WORKSPACE_ENV_VAR = "DOCS_HUB_WORKSPACE"

VALID_TIERS = frozenset({"bot", "private", "infra", "project", "archive"})
VALID_OWNER_SCOPES = frozenset({"system", "personal", "business", "external"})
VALID_VISIBILITIES = frozenset({"shared", "isolated", "full_isolated"})
PROJECT_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")

FORBIDDEN_SECRET_EXACT = frozenset({
    "token", "api_key", "apikey", "password", "passwd", "secret", "private_key",
    "access_key", "auth_token", "bearer", "bearer_token", "credential", "credentials", "authorization",
})
FORBIDDEN_SECRET_TOKENS = (
    "token", "api_key", "apikey", "password", "passwd", "secret", "private_key", "access_key", "credential",
)


class PointerError(ValueError):
    """Base error for invalid `.docs-hub.json` pointer files."""


class PointerSecurityError(PointerError):
    """Raised when `.docs-hub.json` mistakenly contains secret fields."""


class PointerValidationError(PointerError):
    """Raised when `.docs-hub.json` fails schema or field validation."""


@dataclass(frozen=True)
class WorkspacePointer:
    """Typed representation of a validated `.docs-hub.json` redirect pointer."""

    project: str
    tier: str
    owner_scope: str
    project_group: str | None
    parent_project: str | None
    root_path: str
    mode: str
    schema: str = SUPPORTED_SCHEMA
    visibility: str = "shared"
    lifecycle: str = "active"
    depends_on: tuple[str, ...] = ()
    inbox_nas_path: str | None = None
    pointer_path: Path | None = None
    workspace_root: Path | None = None

    def to_public_dict(self) -> dict[str, Any]:
        """Return safe, JSON-serializable pointer metadata."""
        return {
            "schema": self.schema,
            "project": self.project,
            "tier": self.tier,
            "owner_scope": self.owner_scope,
            "project_group": self.project_group,
            "parent_project": self.parent_project,
            "root_path": self.root_path,
            "mode": self.mode,
            "visibility": self.visibility,
            "lifecycle": self.lifecycle,
            "depends_on": list(self.depends_on),
            "inbox_nas_path": self.inbox_nas_path,
        }


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


def _is_forbidden_secret_key(key: str) -> bool:
    norm = _normalize_key(key)
    if norm in FORBIDDEN_SECRET_EXACT:
        return True
    return any(marker in norm for marker in FORBIDDEN_SECRET_TOKENS)


def _find_secret_keys(data: Any, prefix: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(data, dict):
        for raw_key, value in data.items():
            key_str = str(raw_key)
            path = f"{prefix}.{key_str}" if prefix else key_str
            if _is_forbidden_secret_key(key_str):
                found.append(path)
            found.extend(_find_secret_keys(value, path))
    elif isinstance(data, list):
        for idx, item in enumerate(data):
            found.extend(_find_secret_keys(item, f"{prefix}[{idx}]"))
    return found


def _require_non_empty_str(data: Mapping[str, Any], field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise PointerValidationError(f"Missing or invalid required string field: '{field}'")
    return value.strip()


def _optional_str(data: Mapping[str, Any], field: str) -> str | None:
    value = data.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise PointerValidationError(f"Field '{field}' must be a string or null")
    stripped = value.strip()
    return stripped if stripped else None


def _validate_schema(data: Mapping[str, Any]) -> str:
    schema_val = data.get("schema")
    version_val = data.get("schema_version")
    if schema_val is not None and version_val is not None and schema_val != version_val:
        raise PointerValidationError(
            "Conflicting 'schema' and 'schema_version' values in .docs-hub.json"
        )
    resolved = schema_val if schema_val is not None else version_val
    if resolved != SUPPORTED_SCHEMA:
        raise PointerValidationError(
            f"Unsupported .docs-hub.json schema {resolved!r}; expected {SUPPORTED_SCHEMA!r}"
        )
    return SUPPORTED_SCHEMA


def _parse_depends_on(data: Mapping[str, Any]) -> tuple[str, ...]:
    raw = data.get("depends_on")
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise PointerValidationError("Field 'depends_on' must be a list of strings")
    return tuple(x.strip() for x in raw if x.strip())


def parse_workspace_pointer(
    data: Any,
    pointer_path: Path | None = None,
) -> WorkspacePointer:
    """Validate parsed JSON data and build a WorkspacePointer."""
    if not isinstance(data, dict):
        raise PointerValidationError(".docs-hub.json root must be a JSON object")

    secret_keys = _find_secret_keys(data)
    if secret_keys:
        joined = ", ".join(secret_keys)
        raise PointerSecurityError(
            f"Security violation: .docs-hub.json must never contain secret fields ({joined}). "
            "Store tokens in macOS Keychain (docs-hub-token:<project>) or DOCS_HUB_TOKEN."
        )

    schema = _validate_schema(data)
    project = _require_non_empty_str(data, "project")
    if not PROJECT_SLUG_RE.match(project):
        raise PointerValidationError(f"Invalid project slug: {project!r}")

    tier = _require_non_empty_str(data, "tier")
    if tier not in VALID_TIERS:
        raise PointerValidationError(f"Invalid tier {tier!r}; expected one of {sorted(VALID_TIERS)}")

    owner_scope = _require_non_empty_str(data, "owner_scope")
    if owner_scope not in VALID_OWNER_SCOPES:
        raise PointerValidationError(
            f"Invalid owner_scope {owner_scope!r}; expected one of {sorted(VALID_OWNER_SCOPES)}"
        )

    root_path = _require_non_empty_str(data, "root_path")
    if not root_path.startswith("/"):
        raise PointerValidationError("Field 'root_path' must start with '/'")

    mode = _optional_str(data, "mode") or _optional_str(data, "source_mode") or "wiki_remote"
    visibility = _optional_str(data, "visibility") or "shared"
    if visibility not in VALID_VISIBILITIES:
        raise PointerValidationError(
            f"Invalid visibility {visibility!r}; expected one of {sorted(VALID_VISIBILITIES)}"
        )
    lifecycle = _optional_str(data, "lifecycle") or "active"

    resolved_path = pointer_path.resolve() if pointer_path else None
    workspace_root = resolved_path.parent if resolved_path else None

    return WorkspacePointer(
        schema=schema,
        project=project,
        tier=tier,
        owner_scope=owner_scope,
        project_group=_optional_str(data, "project_group"),
        parent_project=_optional_str(data, "parent_project"),
        root_path=root_path,
        mode=mode,
        visibility=visibility,
        lifecycle=lifecycle,
        depends_on=_parse_depends_on(data),
        inbox_nas_path=_optional_str(data, "inbox_nas_path"),
        pointer_path=resolved_path,
        workspace_root=workspace_root,
    )


def load_workspace_pointer(pointer_path: Path | str) -> WorkspacePointer:
    """Read and validate a `.docs-hub.json` file from disk."""
    path = Path(pointer_path)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PointerValidationError(f"Failed to read {path}: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise PointerValidationError(f"Invalid JSON in {path}: {exc.msg}") from exc
    return parse_workspace_pointer(data, pointer_path=path)


def resolve_start_dir(
    start_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the starting directory for `.docs-hub.json` upward search."""
    if start_dir is not None:
        base = Path(start_dir)
    else:
        source_env = os.environ if env is None else env
        env_ws = source_env.get(WORKSPACE_ENV_VAR, "").strip()
        base = Path(env_ws) if env_ws else Path.cwd()
    resolved = base.expanduser().resolve()
    return resolved.parent if resolved.is_file() else resolved


def detect_workspace_pointer(
    start_dir: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home_dir: Path | str | None = None,
) -> WorkspacePointer | None:
    """Walk upward from start_dir (or DOCS_HUB_WORKSPACE/cwd) to find `.docs-hub.json`.

    Stops at `home_dir` (`$HOME` by default) or filesystem root.
    Returns None if no pointer file exists; raises PointerError if found but invalid.
    """
    current = resolve_start_dir(start_dir, env=env)
    stop_root = (
        Path(home_dir).expanduser().resolve()
        if home_dir is not None
        else Path.home().resolve()
    )

    while True:
        candidate = current / POINTER_FILENAME
        if candidate.is_file():
            return load_workspace_pointer(candidate)
        if current == stop_root or current == current.parent:
            return None
        current = current.parent
