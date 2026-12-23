"""Agent HTTP API server (:8780) exposing /healthz, /api/v1/tools/<tool>, and summary hook."""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from docs_gateway.core.auth import Principal
from docs_gateway.core.version import hub_version_info
from docs_gateway.service import DocsGatewayService
from docs_gateway.service_assets import (
    handle_asset_download_stream,
    handle_asset_upload_precheck,
    handle_asset_upload_stream,
)
from docs_gateway.service_inbox import handle_inbox_download_stream

_TOOL_PATH_RE = re.compile(r"^/api/v1/tools/([a-z0-9_]+)$")
_SUMMARY_PATH_RE = re.compile(r"^/api/v1/projects/([A-Za-z0-9_.-]+)/summary$")
_ASSETS_LIST_RE = re.compile(r"^/api/v1/projects/([A-Za-z0-9_.-]+)/assets$")
_ASSET_ITEM_RE = re.compile(r"^/api/v1/projects/([A-Za-z0-9_.-]+)/assets/([^/]+)$")
_INBOX_ITEM_RE = re.compile(r"^/api/v1/projects/([A-Za-z0-9_.-]+)/inbox/(.+)$")
MAX_BODY_BYTES = 4 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024


class _IncompleteUploadError(ValueError):
    """Raised when the HTTP client disconnects before Content-Length bytes arrive."""


def _extract_bearer(auth_header: str | None) -> str | None:
    if not auth_header:
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def public_stats(stats):
    return {**stats, "last_error": "failed" if stats.get("last_error") else None,
            "retrying_paths": [], "in_flight": "busy" if stats.get("in_flight") else None}


class AgentAPIHandler(BaseHTTPRequestHandler):
    service: DocsGatewayService

    def send_response(self, code, message=None):
        self.service.activity.audit(getattr(self, "path", ""), code, getattr(self, "_tier", "anonymous"))
        super().send_response(code, message)

    def log_message(self, fmt: str, *args: Any) -> None:
        return None

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, status_code: int, file_path: Path, headers: dict[str, str]) -> None:
        size = file_path.stat().st_size
        self.send_response(status_code)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with file_path.open("rb") as handle:
            while chunk := handle.read(_CHUNK_BYTES):
                self.wfile.write(chunk)

    def _authenticate(self) -> Principal | None:
        principal = self.service.tokens.authenticate(_extract_bearer(self.headers.get("Authorization")))
        if principal is None:
            self._send_json(401, {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "Valid Bearer token required"}})
        self._tier = principal.tier if principal else "anonymous"
        return principal

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len else 0
        except ValueError:
            self._send_json(400, {"ok": False, "error": {"code": "BAD_REQUEST", "message": "Invalid Content-Length"}})
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": {"code": "PAYLOAD_TOO_LARGE", "message": "Body too large"}})
            return None
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": {"code": "INVALID_JSON", "message": "Malformed JSON body"}})
            return None
        if not isinstance(parsed, dict):
            self._send_json(400, {"ok": False, "error": {"code": "INVALID_JSON", "message": "JSON object required"}})
            return None
        return parsed

    def _read_exact_bytes(self, length: int) -> bytes:
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(_CHUNK_BYTES, remaining))
            if not chunk:
                raise _IncompleteUploadError(f"Truncated upload: expected {length} bytes, received {length - remaining}")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _handle_asset_post(self, project: str, principal: Principal) -> None:
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len is not None else -1
        except ValueError:
            self._send_json(400, {"ok": False, "error": {"code": "BAD_REQUEST", "message": "Invalid Content-Length"}})
            return
        if length < 0:
            self._send_json(400, {"ok": False, "error": {"code": "BAD_REQUEST", "message": "Content-Length required"}})
            return
        max_bytes = self.service.assets.max_asset_bytes
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        try:
            if ctype == "application/json":
                _, err = handle_asset_upload_precheck(self.service, principal, project, size_bytes=length)
                if err is not None:
                    self.close_connection = True
                    self._send_json(err.status_code, err.to_dict())
                    return
                max_json_raw = min(max_bytes, self.service.assets.max_json_asset_bytes)
                max_json = (max_json_raw * 4) // 3 + 65536
                if length > max_json:
                    self.close_connection = True
                    self._send_json(413, {"ok": False, "error": {"code": "ASSET_TOO_LARGE", "message": f"JSON base64 payload exceeds limit of {max_json_raw} bytes; use application/octet-stream streaming"}})
                    return
                raw = self._read_exact_bytes(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(400, {"ok": False, "error": {"code": "INVALID_JSON", "message": "Malformed JSON body"}})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"ok": False, "error": {"code": "INVALID_JSON", "message": "JSON object required"}})
                    return
                resp = self.service.asset_upload_json(principal, project, payload)
            else:
                raw_name = self.headers.get("X-Asset-Filename") or ""
                filename = unquote(raw_name.strip())
                _, err = handle_asset_upload_precheck(self.service, principal, project, filename=filename, size_bytes=length)
                if err is not None:
                    self.close_connection = True
                    self._send_json(err.status_code, err.to_dict())
                    return
                if length > max_bytes:
                    self.close_connection = True
                    self._send_json(413, {"ok": False, "error": {"code": "ASSET_TOO_LARGE", "message": f"Asset size {length} exceeds limit of {max_bytes} bytes"}})
                    return
                resp = handle_asset_upload_stream(
                    self.service, principal, project, filename=filename, stream=self.rfile, expected_length=length
                )
        except _IncompleteUploadError as exc:
            self._send_json(400, {"ok": False, "error": {"code": "INCOMPLETE_UPLOAD", "message": str(exc)}})
            return
        except Exception:
            self._send_json(500, {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "internal server error"}})
            return
        self._send_json(resp.status_code, resp.to_dict())

    def _handle_workspace_info(self) -> None:
        principal = self._authenticate()
        if principal is None:
            return
        self._send_json(200, {"ok": True, "data": {
            **hub_version_info(), "schema_version": "docs-hub.v1", "supported_schemas": ["docs-hub.v1"],
            "principal_id": principal.principal_id, "tier": principal.tier,
        }})

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(200, {
                "status": "ok", **hub_version_info(), "schema_version": "docs-hub.v1",
                "supported_schemas": ["docs-hub.v1"],
                "siyuan_queue": public_stats(self.service.siyuan_queue_stats()),
                "semantic_queue": public_stats(self.service.semantic_queue_stats()),
            })
            return
        if path == "/api/v1/workspace_info":
            self._handle_workspace_info()
            return
        if path == "/api/v1/semantic_search":
            if (principal := self._authenticate()) is not None:
                qs = parse_qs(urlparse(self.path).query)
                params = {k: vals[0] for k, vals in qs.items() if vals}
                try:
                    resp = self.service.semantic_search(principal, params)
                except Exception:
                    self._send_json(500, {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "internal server error"}})
                    return
                self._send_json(resp.status_code, resp.to_dict())
            return
        if path == "/api/v1/dispatch/list":
            if (principal := self._authenticate()) is not None:
                qs = parse_qs(urlparse(self.path).query)
                params = {k: vals[0] for k, vals in qs.items() if vals}
                try:
                    resp = self.service.dispatch_list(principal, params)
                except Exception:
                    self._send_json(500, {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "internal server error"}})
                    return
                self._send_json(resp.status_code, resp.to_dict())
            return

        if (m_list := _ASSETS_LIST_RE.match(path)) is not None:
            if (principal := self._authenticate()) is not None:
                resp = self.service.asset_list(principal, {"target": m_list.group(1)})
                self._send_json(resp.status_code, resp.to_dict())
            return

        if (m_item := _ASSET_ITEM_RE.match(path)) is not None:
            if (principal := self._authenticate()) is not None:
                resp, file_path, headers = handle_asset_download_stream(
                    self.service, principal, m_item.group(1), unquote(m_item.group(2))
                )
                self._send_file(200, file_path, headers) if (resp.ok and file_path is not None) else self._send_json(resp.status_code, resp.to_dict())
            return

        if (m_inbox := _INBOX_ITEM_RE.match(path)) is not None:
            if (principal := self._authenticate()) is not None:
                resp, file_path, headers = handle_inbox_download_stream(
                    self.service, principal, m_inbox.group(1), unquote(m_inbox.group(2))
                )
                self._send_file(200, file_path, headers) if (resp.ok and file_path is not None) else self._send_json(resp.status_code, resp.to_dict())
            return

        if (match := _SUMMARY_PATH_RE.match(path)) is not None:
            if (principal := self._authenticate()) is None:
                return
            try:
                resp = self.service.project_summary(principal, match.group(1))
            except Exception:
                self._send_json(500, {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "internal server error"}})
                return
            self._send_json(resp.status_code, resp.to_dict())
            return

        self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": f"Unknown route: {path}"}})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if (asset_match := _ASSETS_LIST_RE.match(path)) is not None:
            if (principal := self._authenticate()) is not None:
                self._handle_asset_post(asset_match.group(1), principal)
            return

        is_dispatch_send = path == "/api/v1/dispatch/send"
        is_dispatch_ack = path == "/api/v1/dispatch/ack"
        tool_match = _TOOL_PATH_RE.match(path) if not (is_dispatch_send or is_dispatch_ack) else None
        if not (is_dispatch_send or is_dispatch_ack or tool_match):
            self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": f"Unknown route: {path}"}})
            return

        principal = self._authenticate()
        if principal is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            if is_dispatch_send:
                resp = self.service.dispatch_send(principal, payload)
            elif is_dispatch_ack:
                resp = self.service.dispatch_ack(principal, payload)
            elif tool_match:
                resp = self.service.dispatch_tool(tool_match.group(1), principal, payload)
        except Exception:
            self._send_json(500, {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "internal server error"}})
            return
        self._send_json(resp.status_code, resp.to_dict())


class AgentThreadingHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


def create_agent_api_server(
    service: DocsGatewayService,
    host: str = "127.0.0.1",
    port: int = 8780,
) -> ThreadingHTTPServer:
    handler_cls = type("BoundAgentAPIHandler", (AgentAPIHandler,), {"service": service})
    return AgentThreadingHTTPServer((host, port), handler_cls)
