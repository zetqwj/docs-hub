"""Client-side binary HTTP helpers and MCP tool handlers for multi-format original assets."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from docs_hub_mcp.transport import open_gateway
from pathlib import Path
from typing import Any, Mapping

from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.token_store import TokenStore, TokenStoreError, redact_obj, redact_secrets

ASSET_TOOL_NAMES = frozenset({"asset_upload", "asset_list", "asset_fetch"})
_INLINE_B64_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_ASSET_BYTES = 200 * 1024 * 1024
MAX_ASSET_BYTES_ENV = "DOCS_HUB_MAX_ASSET_BYTES"


def _resolve_max_asset_bytes() -> int:
    raw = os.environ.get(MAX_ASSET_BYTES_ENV, "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_ASSET_BYTES


ASSET_TOOL_DEFS: tuple[dict[str, Any], ...] = (
    {
        "name": "asset_upload",
        "description": "Upload an original multi-format asset (png/jpg/webp/gif/pdf/html/hwpx/hwp/docx/xlsx/pptx/doc/xls/csv) to <project>/_assets/ via raw binary streaming (no forced Markdown conversion).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "local_path": {"type": "string", "description": "Local path to the file to upload."},
                "filename": {"type": "string", "description": "Optional filename (defaults to local basename)."},
                "target": {"type": "string", "description": "Optional target project slug (defaults to local .docs-hub.json project)."},
            },
            "required": ["local_path"],
        },
    },
    {
        "name": "asset_list",
        "description": "List original multi-format assets registered in a project's _assets/MANIFEST.json.",
        "inputSchema": {
            "type": "object",
            "properties": {"target": {"type": "string", "description": "Optional target project slug (defaults to local .docs-hub.json project)."}},
        },
    },
    {
        "name": "asset_fetch",
        "description": "Download an original multi-format asset from <project>/_assets/. Provide output_path to save directly to disk, or omit to return base64/text inline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "Asset filename in _assets/."},
                "target": {"type": "string", "description": "Optional target project slug (defaults to local .docs-hub.json project)."},
                "output_path": {"type": "string", "description": "Optional local file path to save the downloaded bytes."},
            },
            "required": ["filename"],
        },
    },
)


def _validate_slug_and_token(project: str, token: str) -> tuple[str, str]:
    from docs_hub_mcp.client import GatewayError, PROJECT_SLUG_RE

    clean_proj = str(project or "").strip()
    if not PROJECT_SLUG_RE.match(clean_proj):
        raise GatewayError(f"Invalid project slug: {project!r}", code="INVALID_PROJECT")
    clean_tok = (token or "").strip()
    if not clean_tok:
        raise GatewayError("Missing authentication token.", code="MISSING_TOKEN")
    return clean_proj, clean_tok


def _open_http_or_raise(
    request: urllib.request.Request,
    *,
    base_url: str,
    timeout: float,
    label: str,
    known_tokens: tuple[str, ...],
) -> tuple[bytes, dict[str, str]]:
    from docs_hub_mcp.client import GatewayError, _translate_http_error

    try:
        with open_gateway(request, timeout=timeout) as resp:
            raw = resp.read()
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return raw, headers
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
        raise GatewayError(f"Gateway request timed out after {timeout:.1f}s for {label}.", code="GATEWAY_TIMEOUT") from None
    except urllib.error.URLError as exc:
        reason = redact_secrets(str(exc.reason), known_tokens)
        raise GatewayError(f"Unable to reach Docs Gateway at {base_url}: {reason}", code="GATEWAY_UNREACHABLE") from None


def _parse_json_response(raw: bytes, known: tuple[str, ...]) -> dict[str, Any]:
    from docs_hub_mcp.client import GatewayError

    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        raise GatewayError("Docs Gateway returned invalid JSON response.", code="INVALID_GATEWAY_RESPONSE") from None
    redacted = redact_obj(parsed, known)
    return redacted if isinstance(redacted, dict) else {"result": redacted}


def http_upload_asset(
    client: Any, project: str, filename: str, data: bytes | Path, token: str
) -> dict[str, Any]:
    """Stream raw binary bytes or file handle to POST /api/v1/projects/{project}/assets."""
    clean_proj, clean_tok = _validate_slug_and_token(project, token)
    known = (clean_tok,)
    base_headers = {
        "Authorization": f"Bearer {clean_tok}",
        "Content-Type": "application/octet-stream",
        "X-Asset-Filename": urllib.parse.quote(filename, safe=""),
        "Accept": "application/json",
        "User-Agent": client.user_agent,
    }
    url = f"{client.base_url}/api/v1/projects/{clean_proj}/assets"
    timeout, label = client.timeout_for("asset_upload"), f"asset_upload '{clean_proj}/{filename}'"
    if isinstance(data, Path):
        with data.open("rb") as handle:
            req = urllib.request.Request(
                url=url, data=handle, method="POST",
                headers={**base_headers, "Content-Length": str(data.stat().st_size)},
            )
            raw, _ = _open_http_or_raise(req, base_url=client.base_url, timeout=timeout, label=label, known_tokens=known)
    else:
        req = urllib.request.Request(
            url=url, data=data, method="POST",
            headers={**base_headers, "Content-Length": str(len(data))},
        )
        raw, _ = _open_http_or_raise(req, base_url=client.base_url, timeout=timeout, label=label, known_tokens=known)
    return _parse_json_response(raw, known)


def http_list_assets(client: Any, project: str, token: str) -> dict[str, Any]:
    """Call GET /api/v1/projects/{project}/assets."""
    clean_proj, clean_tok = _validate_slug_and_token(project, token)
    known = (clean_tok,)
    req = urllib.request.Request(
        url=f"{client.base_url}/api/v1/projects/{clean_proj}/assets",
        method="GET",
        headers={"Authorization": f"Bearer {clean_tok}", "Accept": "application/json", "User-Agent": client.user_agent},
    )
    raw, _ = _open_http_or_raise(
        req, base_url=client.base_url, timeout=client.timeout_for("asset_list"),
        label=f"asset_list '{clean_proj}'", known_tokens=known,
    )
    return _parse_json_response(raw, known)


def http_download_asset(client: Any, project: str, filename: str, token: str) -> tuple[bytes, dict[str, str]]:
    """Download raw asset bytes from GET /api/v1/projects/{project}/assets/{filename}."""
    from docs_hub_mcp.client import GatewayError

    clean_proj, clean_tok = _validate_slug_and_token(project, token)
    clean_name = str(filename or "").strip()
    if not clean_name or any(ch in clean_name for ch in ("/", "\\", "\x00")) or ".." in clean_name:
        raise GatewayError(f"Invalid asset filename: {filename!r}", code="INVALID_ASSET_FILENAME")
    quoted = urllib.parse.quote(clean_name, safe="")
    req = urllib.request.Request(
        url=f"{client.base_url}/api/v1/projects/{clean_proj}/assets/{quoted}",
        method="GET",
        headers={"Authorization": f"Bearer {clean_tok}", "User-Agent": client.user_agent},
    )
    return _open_http_or_raise(
        req, base_url=client.base_url, timeout=client.timeout_for("asset_fetch"),
        label=f"asset_fetch '{clean_proj}/{clean_name}'", known_tokens=(clean_tok,),
    )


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


def _atomic_write_output(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".tmp_fetch_")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def execute_asset_tool(
    *,
    tool_name: str,
    client: Any,
    token_store: TokenStore,
    pointer: WorkspacePointer | None,
    workspace_dir: Path | None,
    arguments: Mapping[str, Any],
) -> tuple[Any, bool, tuple[str, ...]]:
    """Execute asset_upload, asset_list, or asset_fetch MCP tool calls."""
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
    ws_root = pointer.workspace_root if (pointer and pointer.workspace_root) else workspace_dir
    try:
        if tool_name == "asset_list":
            return (client.list_assets(project, token), False, known)
        if tool_name == "asset_upload":
            raw_local = str(arguments.get("local_path") or "").strip()
            if not raw_local:
                return ({"error": "INVALID_ARGUMENTS", "message": "local_path is required"}, True, known)
            local_file = _resolve_local_file(raw_local, ws_root)
            if not local_file.is_file():
                return ({"error": "LOCAL_FILE_NOT_FOUND", "message": f"Local file not found: {raw_local}"}, True, known)
            size_bytes = local_file.stat().st_size
            max_bytes = _resolve_max_asset_bytes()
            if size_bytes == 0:
                return ({"error": "EMPTY_ASSET", "message": "Asset file must not be empty"}, True, known)
            if size_bytes > max_bytes:
                return ({"error": "ASSET_TOO_LARGE", "message": f"Local file size {size_bytes} exceeds limit of {max_bytes} bytes"}, True, known)
            fname = str(arguments.get("filename") or "").strip() or local_file.name
            return (client.upload_asset(project, fname, local_file, token), False, known)
        if tool_name == "asset_fetch":
            fname = str(arguments.get("filename") or "").strip()
            if not fname:
                return ({"error": "INVALID_ARGUMENTS", "message": "filename is required"}, True, known)
            data, headers = client.download_asset(project, fname, token)
            digest = hashlib.sha256(data).hexdigest()
            res: dict[str, Any] = {
                "project": project,
                "filename": fname,
                "asset_ref": f"wiki-asset://{project}/{fname}",
                "content_type": headers.get("content-type", "application/octet-stream"),
                "size_bytes": len(data),
                "sha256": digest,
            }
            out_raw = str(arguments.get("output_path") or "").strip()
            if out_raw:
                dest = _resolve_local_file(out_raw, ws_root)
                _atomic_write_output(dest, data)
                res["saved_path"] = str(dest)
            elif len(data) <= _INLINE_B64_MAX_BYTES:
                res["content_base64"] = base64.b64encode(data).decode("ascii")
            else:
                res["truncated"] = True
                res["hint"] = "Asset exceeds 5 MB inline limit; pass output_path to save to disk."
            return (res, False, known)
    except GatewayError as exc:
        return (exc.to_payload(), True, known)
    except Exception as exc:
        return ({"error": "INTERNAL_BRIDGE_ERROR", "message": redact_secrets(str(exc), known)}, True, known)
    return ({"error": "UNKNOWN_TOOL", "message": f"Unknown asset tool: {tool_name}"}, True, known)
