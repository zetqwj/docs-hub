"""Owner Passkey Approval & Admin UI server (127.0.0.1:8781 via Tailscale Serve)."""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from docs_gateway.core.registry import RegistryError
from docs_gateway.server.approval_html import (
    render_approval_html,
    render_owner_dashboard_html,
)
from docs_gateway.server.dashboard_api import dispatch_dashboard_get
from docs_gateway.service import DocsGatewayService

_APPROVE_ID_RE = re.compile(r"^/approve/([A-Za-z0-9_-]+)$")
_REVOKE_RE = re.compile(r"^/approve/grants/([A-Za-z0-9_-]+)/revoke$")
_RETIRE_RE = re.compile(r"^/approve/admin/projects/([A-Za-z0-9_.-]+)/retire$")
_DASH_RE = re.compile(r"^/dash(?:/.*)?$")
MAX_BODY_BYTES = 1024 * 1024
_CHUNK_BYTES = 64 * 1024


class OwnerUIHandler(BaseHTTPRequestHandler):
    service: DocsGatewayService

    def log_message(self, fmt: str, *args: Any) -> None:
        return None

    def _require_owner_identity(self, *, dash_route: bool = False) -> str | None:
        ver = self.service.owner_verifier.verify_owner_identity(self.headers)
        if not ver.ok:
            code = "OWNER_AUTH_REQUIRED" if dash_route else ver.code
            extra = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"} if dash_route else None
            self._send_json(
                403 if dash_route else ver.status_code,
                {"ok": False, "error": {"code": code, "message": ver.message}},
                extra_headers=extra,
            )
            return None
        return ver.owner_identity

    def _send_json(
        self,
        status_code: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(
        self,
        status_code: int,
        markup: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = markup.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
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

    def _read_body_dict(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY_BYTES:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        form = parse_qs(raw, keep_blank_values=False)
        return {k: v[0] for k, v in form.items() if v}

    def _verify_owner_action(
        self, data: dict[str, Any], expected_purpose: str
    ) -> tuple[bool, str]:
        challenge = str(data.get("challenge") or self.headers.get("X-Owner-Challenge") or "")
        assertion = str(data.get("assertion") or self.headers.get("X-Owner-Assertion") or "")
        ver = self.service.owner_verifier.verify_owner(
            self.headers,
            challenge,
            assertion,
            expected_purpose=expected_purpose,
        )
        if not ver.ok:
            self._send_json(
                ver.status_code,
                {"ok": False, "error": {"code": ver.code, "message": ver.message}},
            )
            return False, ""
        return True, ver.owner_identity

    def _issue_grant_challenges(self, grants: list[Any]) -> dict[str, str]:
        return {
            g.grant_id: self.service.state_store.issue_owner_challenge(f"revoke:{g.grant_id}")
            for g in grants
        }

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        is_dash = bool(_DASH_RE.match(path))
        if self._require_owner_identity(dash_route=is_dash) is None:
            return

        if path == "/dash/wiki":
            from docs_gateway.wiki.reader import render
            wiki = getattr(self.service, "wiki", None)
            self._send_html(200 if wiki else 404, render(wiki, parsed.query) if wiki else
                            "<a href='/dash'>Docs Hub</a><p>docs-wiki is disabled. Set DOCS_WIKI_CONFIG to enable.</p>",
                            extra_headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                           "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                                                      "form-action 'self'; frame-ancestors 'none'"})
            return
        if path == "/dash/audit":
            import html
            rows = html.escape(json.dumps(self.service.activity.events(), indent=2))
            self._send_html(200, "<a href='/dash'>Docs Hub</a><h1>Access audit</h1><pre>" + rows + "</pre>",
                            extra_headers={"Cache-Control": "no-store"})
            return
        if is_dash:
            dispatch_dashboard_get(self, path, parsed.query)
            return

        if path in ("/approve", "/approve/"):
            pending = self.service.state_store.list_pending_requests()
            grants = self.service.state_store.list_active_grants()
            audit = self.service.state_store.list_audit_log(limit=20)
            self._send_html(
                200,
                render_owner_dashboard_html(pending, grants, self._issue_grant_challenges(grants), audit),
            )
            return

        if path == "/approve/grants":
            grants = [
                {
                    "grant_id": g.grant_id,
                    "principal_id": g.principal_id,
                    "expires_at": g.expires_at,
                    "duration_seconds": g.duration_seconds,
                    "owner_identity": g.owner_identity,
                }
                for g in self.service.state_store.list_active_grants()
            ]
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "active_grants": grants,
                        "audit_log": self.service.state_store.list_audit_log(limit=50),
                    },
                },
            )
            return

        if path == "/approve/challenge":
            qs = parse_qs(parsed.query)
            purpose = (qs.get("purpose") or ["admin"])[0]
            challenge = self.service.state_store.issue_owner_challenge(purpose)
            self._send_json(200, {"ok": True, "data": {"challenge": challenge, "purpose": purpose}})
            return

        match = _APPROVE_ID_RE.match(path)
        if match:
            req = self.service.state_store.get_request(match.group(1))
            if req is None:
                self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "Request not found"}})
                return
            grants = self.service.state_store.list_active_grants()
            self._send_html(200, render_approval_html(req, grants, self._issue_grant_challenges(grants)))
            return

        self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": f"Unknown route: {path}"}})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        is_dash = bool(_DASH_RE.match(path))
        if self._require_owner_identity(dash_route=is_dash) is None:
            return
        data = self._read_body_dict()

        revoke_match = _REVOKE_RE.match(path)
        if revoke_match:
            grant_id = revoke_match.group(1)
            ok, owner = self._verify_owner_action(data, f"revoke:{grant_id}")
            if not ok:
                return
            revoked = self.service.state_store.revoke_grant(grant_id, owner_identity=owner)
            if not revoked:
                self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "Active grant not found"}})
                return
            self._send_json(200, {"ok": True, "data": {"grant_id": grant_id, "revoked": True}})
            return

        if path == "/approve/admin/projects/provision":
            ok, _ = self._verify_owner_action(data, "admin:provision")
            if not ok:
                return
            try:
                result = self.service.owner_provision_project(data)
            except (ValueError, KeyError, RegistryError) as exc:
                self._send_json(400, {"ok": False, "error": {"code": "PROVISION_ERROR", "message": str(exc)}})
                return
            self._send_json(201, {"ok": True, "data": result})
            return

        retire_match = _RETIRE_RE.match(path)
        if retire_match:
            ok, _ = self._verify_owner_action(data, "admin:retire")
            if not ok:
                return
            try:
                result = self.service.owner_retire_project(retire_match.group(1))
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": str(exc)}})
                return
            self._send_json(200, {"ok": True, "data": result})
            return

        approve_match = _APPROVE_ID_RE.match(path)
        if approve_match:
            req_id = approve_match.group(1)
            ok, owner = self._verify_owner_action(data, f"approve:{req_id}")
            if not ok:
                return
            try:
                grant = self.service.owner_approve_request(
                    req_id,
                    owner_identity=owner,
                    preset=data.get("duration") or data.get("preset"),
                    custom_hours=data.get("custom_hours"),
                    custom_days=data.get("custom_days"),
                )
            except (KeyError, ValueError) as exc:
                self._send_json(400, {"ok": False, "error": {"code": "APPROVAL_ERROR", "message": str(exc)}})
                return
            self._send_json(200, {"ok": True, "data": grant})
            return

        self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": f"Unknown route: {path}"}})


class OwnerThreadingHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


def create_owner_ui_server(
    service: DocsGatewayService,
    host: str = "127.0.0.1",
    port: int = 8781,
) -> ThreadingHTTPServer:
    handler_cls = type("BoundOwnerUIHandler", (OwnerUIHandler,), {"service": service})
    return OwnerThreadingHTTPServer((host, port), handler_cls)
