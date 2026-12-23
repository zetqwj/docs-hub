"""Tests for GatewayClient HTTP calls, error translation, and token redaction."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import tempfile
import threading
from typing import Any
import unittest
from unittest import mock

from docs_hub_mcp.cli import create_server
from docs_hub_mcp.client import (
    DEFAULT_HEAVY_TIMEOUT_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    GatewayClient,
    GatewayError,
    PrivateNotesLockedError,
)


class _ClientTestGatewayHandler(BaseHTTPRequestHandler):
    recorded: list[dict[str, Any]] = []
    next_status: int = 200
    next_body: dict[str, Any] = {"ok": True}

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        self.__class__.recorded.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": json.loads(body) if body else {},
            }
        )
        payload = json.dumps(self.__class__.next_body).encode("utf-8")
        self.send_response(self.__class__.next_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class GatewayClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _ClientTestGatewayHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        _ClientTestGatewayHandler.recorded = []
        _ClientTestGatewayHandler.next_status = 200
        _ClientTestGatewayHandler.next_body = {"ok": True}

    def _client(self) -> GatewayClient:
        return GatewayClient(f"http://127.0.0.1:{self.port}", timeout_seconds=5.0)

    def test_successful_tool_call_and_bearer_header(self) -> None:
        tok = "proj-tok-hub-ops-112233"
        _ClientTestGatewayHandler.next_body = {"ok": True, "echo": f"leaked {tok}"}
        result = self._client().call_tool("docs_read", {"target": "hub-ops", "path": "a.md"}, tok)
        self.assertTrue(result["ok"])
        self.assertNotIn(tok, result["echo"])
        self.assertEqual(len(_ClientTestGatewayHandler.recorded), 1)
        req = _ClientTestGatewayHandler.recorded[0]
        self.assertEqual(req["path"], "/api/v1/tools/docs_read")
        self.assertEqual(req["auth"], f"Bearer {tok}")
        self.assertEqual(req["body"], {"target": "hub-ops", "path": "a.md"})

    def test_private_notes_locked_relays_approval_url_without_token_leak(self) -> None:
        tok = "bot-tok-curator-secret-556677"
        approve_url = "https://docs-hub.example.ts.net/approve/req-abc-123"
        _ClientTestGatewayHandler.next_status = 403
        _ClientTestGatewayHandler.next_body = {
            "error": {
                "code": "PRIVATE_NOTES_LOCKED",
                "message": f"Locked for Bearer {tok}",
                "approval_url": approve_url,
                "request_id": "req-abc-123",
            }
        }
        with self.assertRaises(PrivateNotesLockedError) as ctx:
            self._client().call_tool("docs_read", {"target": "_private", "path": "note.md"}, tok)
        err = ctx.exception
        self.assertEqual(err.status_code, 403)
        self.assertEqual(err.code, "PRIVATE_NOTES_LOCKED")
        self.assertEqual(err.approval_url, approve_url)
        self.assertIn(approve_url, err.message)
        self.assertNotIn(tok, err.message)
        self.assertNotIn(tok, json.dumps(err.to_payload()))

    def test_http_errors_redact_echoed_tokens(self) -> None:
        tok = "secret-tok-should-never-appear-889900"
        _ClientTestGatewayHandler.next_status = 403
        _ClientTestGatewayHandler.next_body = {
            "code": "DOCUMENT_PROTECTED",
            "message": f"Denied for token {tok}",
        }
        with self.assertRaises(GatewayError) as ctx:
            self._client().call_tool("docs_update", {"target": "hub-ops", "path": "notes/old.md"}, tok)
        self.assertEqual(ctx.exception.code, "DOCUMENT_PROTECTED")
        self.assertIn("write mode", ctx.exception.message.lower())
        self.assertNotIn(tok, ctx.exception.message)

    def test_rejects_invalid_url_and_tool_name(self) -> None:
        with self.assertRaises(ValueError):
            GatewayClient("ftp://127.0.0.1:8780")
        with self.assertRaises(GatewayError):
            self._client().call_tool("../etc/passwd", {}, "tok-1234")

    def test_translates_unauthorized_and_guard_error_codes(self) -> None:
        tok = "tok-guard-test-334455"
        for status, body, expected_code in (
            (401, {"message": f"bad {tok}"}, "UNAUTHORIZED"),
            (403, {"code": "GENERATED_DOC_READONLY", "message": "readonly"}, "GENERATED_DOC_READONLY"),
            (403, {"code": "DOWNSTREAM_MODIFY_FORBIDDEN", "message": "no edit"}, "DOWNSTREAM_MODIFY_FORBIDDEN"),
        ):
            _ClientTestGatewayHandler.next_status = status
            _ClientTestGatewayHandler.next_body = body
            with self.assertRaises(GatewayError) as ctx:
                self._client().call_tool("docs_update", {"target": "hub-ops", "path": "x.md"}, tok)
            self.assertEqual(ctx.exception.code, expected_code)
            self.assertNotIn(tok, ctx.exception.message)

    def test_timeout_defaults_heavy_tools_and_http_timeout_env_override(self) -> None:
        default_client = GatewayClient(f"http://127.0.0.1:{self.port}")
        self.assertEqual(default_client.timeout_seconds, 30.0)
        self.assertEqual(default_client.timeout_seconds, DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(default_client.heavy_timeout_seconds, 60.0)
        self.assertEqual(default_client.heavy_timeout_seconds, DEFAULT_HEAVY_TIMEOUT_SECONDS)
        self.assertEqual(default_client.timeout_for("docs_read"), 30.0)
        self.assertEqual(default_client.timeout_for("docs_append"), 30.0)
        for heavy in ("asset_fetch", "doc_lint_run", "asset_upload"):
            self.assertEqual(default_client.timeout_for(heavy), 60.0)

        seen_timeouts: list[float] = []
        from docs_hub_mcp.transport import open_gateway as orig_urlopen

        def _spy_urlopen(req: Any, timeout: float = 0.0) -> Any:
            seen_timeouts.append(timeout)
            return orig_urlopen(req, timeout=timeout)

        with mock.patch("docs_hub_mcp.client.open_gateway", side_effect=_spy_urlopen):
            default_client.call_tool("docs_read", {"target": "hub-ops", "path": "a.md"}, "tok-1")
            default_client.call_tool("asset_fetch", {"target": "hub-ops"}, "tok-1")
            default_client.call_tool("asset_upload", {"target": "hub-ops"}, "tok-1")
        self.assertEqual(seen_timeouts, [30.0, 60.0, 60.0])

        with tempfile.TemporaryDirectory() as tmp:
            base_env = {"DOCS_HUB_GATEWAY_URL": f"http://127.0.0.1:{self.port}", "DOCS_HUB_TOKEN": "tok-1"}
            srv_default = create_server(workspace=tmp, env=base_env, home_dir=tmp)
            assert srv_default.client is not None
            self.assertEqual(srv_default.client.timeout_seconds, 30.0)
            self.assertEqual(srv_default.client.heavy_timeout_seconds, 60.0)

            srv_http = create_server(
                workspace=tmp,
                env={
                    **base_env,
                    "DOCS_HUB_HTTP_TIMEOUT": "45.0",
                    "DOCS_HUB_GATEWAY_TIMEOUT": "20.0",
                    "DOCS_HUB_TIMEOUT": "10.0",
                },
                home_dir=tmp,
            )
            assert srv_http.client is not None
            self.assertEqual(srv_http.client.timeout_seconds, 45.0)
            self.assertEqual(srv_http.client.heavy_timeout_seconds, 60.0)

            srv_large = create_server(
                workspace=tmp,
                env={**base_env, "DOCS_HUB_HTTP_TIMEOUT": "90.0"},
                home_dir=tmp,
            )
            assert srv_large.client is not None
            self.assertEqual(srv_large.client.timeout_seconds, 90.0)
            self.assertEqual(srv_large.client.heavy_timeout_seconds, 90.0)


if __name__ == "__main__":
    unittest.main()
