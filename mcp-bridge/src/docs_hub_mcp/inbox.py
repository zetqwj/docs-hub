"""Read-only `nas-inbox://` streaming HTTP helper and MCP tool definitions."""

from __future__ import annotations

import hashlib
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from docs_hub_mcp.transport import open_gateway
from pathlib import Path
from typing import Any, Mapping

from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.token_store import TokenStore, TokenStoreError, redact_secrets

INBOX_GATEWAY_TOOL_NAMES = frozenset({"inbox_list"})
INBOX_STREAM_TOOL_NAMES = frozenset({"inbox_fetch"})
_STREAM_CHUNK_BYTES = 64 * 1024

INBOX_TOOL_DEFS: tuple[dict[str, Any], ...] = (
    {
        "name": "inbox_list",
        "description": (
            "List read-only files in a project's isolated nas-inbox:// directory "
            "(defaults to local .docs-hub.json project; strictly read-only)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Optional target project slug (defaults to local .docs-hub.json project)."},
                "prefix": {"type": "string", "description": "Optional relative subdirectory prefix inside the project inbox."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
            },
        },
    },
    {
        "name": "inbox_fetch",
        "description": (
            "Stream a read-only file from a project's isolated nas-inbox:// directory directly to a local disk path "
            "in 64 KB chunks with incremental SHA256 verification."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Optional target project slug (defaults to local .docs-hub.json project)."},
                "path": {"type": "string", "description": "Relative file path inside the project inbox (no '..' traversal)."},
                "out_path": {"type": "string", "description": "Local destination path where the downloaded file will be saved."},
            },
            "required": ["path", "out_path"],
        },
    },
)


def _validate_inbox_rel_path(rel_path: str) -> tuple[str, list[str]]:
    from docs_hub_mcp.client import GatewayError

    if not isinstance(rel_path, str) or not rel_path:
        raise GatewayError("Inbox path must be a non-empty string.", code="INVALID_PATH")
    if "\x00" in rel_path or "\\" in rel_path or any(ord(ch) < 32 or ord(ch) == 127 for ch in rel_path):
        raise GatewayError(f"Unsafe characters in inbox path: {rel_path!r}", code="INVALID_PATH")
    if rel_path.startswith("/") or rel_path.endswith("/"):
        raise GatewayError(f"Leading or trailing slash forbidden in inbox path: {rel_path!r}", code="INVALID_PATH")
    parts = rel_path.split("/")
    if any(not p or p in (".", "..") for p in parts):
        raise GatewayError(f"Path traversal forbidden in inbox path: {rel_path!r}", code="INVALID_PATH")
    return "/".join(parts), parts


def http_download_inbox_file(
    client: Any, project: str, rel_path: str, token: str, dest_path: str | Path
) -> dict[str, Any]:
    """Stream GET /api/v1/projects/{project}/inbox/{rel_path} in 64 KB chunks to dest_path."""
    from docs_hub_mcp.client import GatewayError, PROJECT_SLUG_RE, _translate_http_error

    clean_proj = str(project or "").strip()
    if not PROJECT_SLUG_RE.match(clean_proj):
        raise GatewayError(f"Invalid project slug: {project!r}", code="INVALID_PROJECT")
    clean_tok = (token or "").strip()
    if not clean_tok:
        raise GatewayError("Missing authentication token.", code="MISSING_TOKEN")
    clean_rel, parts = _validate_inbox_rel_path(rel_path)

    quoted_rel = "/".join(urllib.parse.quote(seg, safe="") for seg in parts)
    url = f"{client.base_url}/api/v1/projects/{clean_proj}/inbox/{quoted_rel}"
    req = urllib.request.Request(
        url=url,
        method="GET",
        headers={"Authorization": f"Bearer {clean_tok}", "User-Agent": client.user_agent},
    )
    timeout = client.timeout_for("inbox_fetch")
    known_tokens = (clean_tok,)
    dest = Path(dest_path)
    tmp_name: str | None = None
    hasher = hashlib.sha256()
    total_bytes = 0
    try:
        with open_gateway(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "application/octet-stream")
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".tmp_inbox_")
            with os.fdopen(fd, "wb") as handle:
                while chunk := resp.read(_STREAM_CHUNK_BYTES):
                    hasher.update(chunk)
                    total_bytes += len(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, dest)
            tmp_name = None
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except OSError:
            err_body = ""
        finally:
            exc.close()
        raise _translate_http_error(exc.code, err_body, known_tokens) from None
    except TimeoutError:
        raise GatewayError(f"Gateway request timed out after {timeout:.1f}s for inbox_fetch '{clean_proj}/{clean_rel}'.", code="GATEWAY_TIMEOUT") from None
    except urllib.error.URLError as exc:
        reason = redact_secrets(str(exc.reason), known_tokens)
        raise GatewayError(f"Unable to reach Docs Gateway at {client.base_url}: {reason}", code="GATEWAY_UNREACHABLE") from None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)

    return {
        "project": clean_proj,
        "path": clean_rel,
        "saved_path": str(dest),
        "size_bytes": total_bytes,
        "sha256": hasher.hexdigest(),
        "inbox_ref": f"nas-inbox://{clean_proj}/{clean_rel}",
        "content_type": content_type,
    }


def _resolve_target_project(arguments: Mapping[str, Any], pointer: WorkspacePointer | None) -> str:
    raw = arguments.get("target") or arguments.get("project")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return pointer.project if pointer is not None else ""


def _resolve_local_file(raw_path: str, ws_root: Path | None) -> Path:
    path = Path(raw_path).expanduser()
    if not path.is_absolute() and ws_root is not None:
        path = ws_root / path
    return path


def execute_inbox_fetch(
    *,
    client: Any,
    token_store: TokenStore,
    pointer: WorkspacePointer | None,
    workspace_dir: Path | None,
    arguments: Mapping[str, Any],
) -> tuple[Any, bool, tuple[str, ...]]:
    """Execute the streaming `inbox_fetch` MCP tool call."""
    from docs_hub_mcp.client import GatewayError

    if client is None:
        return ({"error": "GATEWAY_NOT_CONFIGURED", "message": "DOCS_HUB_GATEWAY_URL is not configured."}, True, ())
    project = _resolve_target_project(arguments, pointer)
    if not project:
        return ({"error": "MISSING_TARGET", "message": "Target project slug could not be determined."}, True, ())

    auth_project = pointer.project if pointer else None
    try:
        token = token_store.get_token(auth_project)
    except TokenStoreError as exc:
        return ({"error": "TOKEN_UNAVAILABLE", "message": redact_secrets(str(exc)), "token_source": token_store.source_name(auth_project)}, True, ())

    known = (token,)
    rel_path = arguments.get("path")
    out_raw = str(arguments.get("out_path") or "").strip()
    if not isinstance(rel_path, str) or not rel_path.strip():
        return ({"error": "INVALID_ARGUMENTS", "message": "Non-empty string 'path' is required"}, True, known)
    if not out_raw:
        return ({"error": "INVALID_ARGUMENTS", "message": "Non-empty string 'out_path' is required"}, True, known)

    ws_root = pointer.workspace_root if (pointer and pointer.workspace_root) else workspace_dir
    dest = _resolve_local_file(out_raw, ws_root)
    try:
        result = client.download_inbox_file(project, rel_path, token, dest)
        return (result, False, known)
    except GatewayError as exc:
        return (exc.to_payload(), True, known)
    except Exception as exc:
        return ({"error": "INTERNAL_BRIDGE_ERROR", "message": redact_secrets(str(exc), known)}, True, known)
