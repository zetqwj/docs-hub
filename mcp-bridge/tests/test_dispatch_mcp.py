"""Standalone MCP tests for 0.1.0 Dispatch Mailbox tools (22 tools total)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from docs_hub_mcp.client import GatewayClient
from docs_hub_mcp.detector import POINTER_FILENAME, SUPPORTED_SCHEMA, detect_workspace_pointer
from docs_hub_mcp.server import McpStdioServer
from docs_hub_mcp.token_store import InMemoryTokenStore


class _DispatchMockHandler(BaseHTTPRequestHandler):
    log: list[dict[str, Any]] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        auth = self.headers.get("Authorization", "")
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.__class__.log.append({"method": "GET", "path": parsed.path, "qs": qs, "auth": auth})
        if parsed.path == "/api/v1/dispatch/list":
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "scope": qs.get("target") or "alpha",
                        "box": qs.get("box", "inbox"),
                        "status": qs.get("status", "unread"),
                        "count": 1,
                        "messages": [{"msg_id": "261213-152000-assistant-a-a1b2c3", "status": "unread", "title": "Handoff"}],
                        "debug_auth": auth,
                    },
                },
            )
            return
        self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": parsed.path}})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        auth = self.headers.get("Authorization", "")
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.__class__.log.append({"method": "POST", "path": parsed.path, "body": body, "auth": auth})
        if parsed.path == "/api/v1/dispatch/send":
            self._send_json(
                201,
                {
                    "ok": True,
                    "data": {
                        "msg_id": "261213-152000-alpha-112233",
                        "target_project": body["target_project"],
                        "status": "unread",
                        "debug_auth": auth,
                    },
                },
            )
            return
        if parsed.path == "/api/v1/dispatch/ack":
            if body.get("msg_id") == "forbidden":
                self._send_json(403, {"ok": False, "error": {"code": "DISPATCH_ACK_FORBIDDEN", "message": f"Denied; saw {auth}"}})
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "msg_id": body["msg_id"],
                        "status": "checked",
                        "ack_note": body.get("note"),
                        "debug_auth": auth,
                    },
                },
            )
            return
        self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": parsed.path}})


class TestDispatchMcpTools(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _DispatchMockHandler)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        _DispatchMockHandler.log = []

    def test_tools_and_dispatch_roundtrip_with_redaction(self) -> None:
        tok = "tok-dispatch-secret-99999"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / POINTER_FILENAME).write_text(
                json.dumps(
                    {
                        "schema": SUPPORTED_SCHEMA,
                        "tier": "project",
                        "owner_scope": "personal",
                        "project": "alpha",
                        "project_group": "alpha",
                        "parent_project": None,
                        "root_path": "/projects/alpha",
                        "mode": "wiki_remote",
                    }
                ),
                encoding="utf-8",
            )
            pointer = detect_workspace_pointer(ws, home_dir=ws)
            mcp = McpStdioServer(
                client=GatewayClient(self.base_url),
                token_store=InMemoryTokenStore({"alpha": tok}),
                pointer=pointer,
                workspace_dir=ws,
            )

            tl = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            assert tl is not None
            names = {t["name"] for t in tl["result"]["tools"]}
            self.assertEqual(len(names), 22)
            self.assertTrue({"dispatch_send", "dispatch_list", "dispatch_ack"}.issubset(names))

            r_send = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "dispatch_send",
                        "arguments": {
                            "target_project": "beta",
                            "title": "Handoff spec",
                            "body": "Please review.",
                            "refs": ["wiki://projects/alpha/notes/spec"],
                        },
                    },
                }
            )
            assert r_send is not None
            self.assertFalse(r_send["result"]["isError"])
            send_txt = r_send["result"]["content"][0]["text"]
            self.assertNotIn(tok, send_txt)
            self.assertIn("261213-152000-alpha-112233", send_txt)

            r_list = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "dispatch_list", "arguments": {"box": "inbox", "status": "unread", "limit": 10}},
                }
            )
            assert r_list is not None
            self.assertFalse(r_list["result"]["isError"])
            list_txt = r_list["result"]["content"][0]["text"]
            self.assertNotIn(tok, list_txt)
            self.assertIn("261213-152000-assistant-a-a1b2c3", list_txt)

            r_ack = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "dispatch_ack",
                        "arguments": {"msg_id": "261213-152000-assistant-a-a1b2c3", "note": "Picked up"},
                    },
                }
            )
            assert r_ack is not None
            self.assertFalse(r_ack["result"]["isError"])
            self.assertNotIn(tok, r_ack["result"]["content"][0]["text"])

            r_forb = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "dispatch_ack", "arguments": {"msg_id": "forbidden"}},
                }
            )
            assert r_forb is not None
            self.assertTrue(r_forb["result"]["isError"])
            self.assertNotIn(tok, r_forb["result"]["content"][0]["text"])
            self.assertIn("DISPATCH_ACK_FORBIDDEN", r_forb["result"]["content"][0]["text"])

            self.assertEqual([entry["path"] for entry in _DispatchMockHandler.log], [
                "/api/v1/dispatch/send",
                "/api/v1/dispatch/list",
                "/api/v1/dispatch/ack",
                "/api/v1/dispatch/ack",
            ])


if __name__ == "__main__":
    unittest.main()
