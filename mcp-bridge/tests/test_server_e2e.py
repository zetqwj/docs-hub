"""End-to-end MCP JSON-RPC 2.0 tests against a real local ThreadingHTTPServer mock gateway."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
from typing import Any
import unittest

from docs_hub_mcp.client import GatewayClient
from docs_hub_mcp.detector import POINTER_FILENAME, SUPPORTED_SCHEMA, detect_workspace_pointer
from docs_hub_mcp.server import McpStdioServer
from docs_hub_mcp.token_store import InMemoryTokenStore


class MockGatewayHandler(BaseHTTPRequestHandler):
    requests_log: list[dict[str, Any]] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _reply(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        if self.path == "/api/v1/workspace_info":
            self._reply(
                200,
                {
                    "ok": True,
                    "data": {
                        "hub_version": "0.2.0",
                    },
                },
            )
            return
        self._reply(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "not found"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        auth = self.headers.get("Authorization", "")
        tool = self.path.rsplit("/", 1)[-1]
        self.__class__.requests_log.append({"tool": tool, "auth": auth, "payload": payload})

        if tool == "docs_read" and payload.get("target") == "_private":
            self._reply(
                403,
                {
                    "code": "PRIVATE_NOTES_LOCKED",
                    "message": f"Locked; saw {auth}",
                    "approval_url": "https://docs-hub.example.ts.net/approve/req-777",
                    "request_id": "req-777",
                },
            )
            return

        self._reply(
            200,
            {
                "ok": True,
                "tool": tool,
                "received": payload,
                "echo_check": f"debug-header={auth}",
            },
        )


class McpServerEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockGatewayHandler)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        MockGatewayHandler.requests_log = []

    def _make_project_server(self, tmpdir: Path) -> tuple[McpStdioServer, str]:
        pointer_data = {
            "schema": SUPPORTED_SCHEMA,
            "tier": "project",
            "owner_scope": "personal",
            "project": "demo-space",
            "project_group": "demo-space",
            "parent_project": None,
            "root_path": "/projects/demo-space",
            "mode": "wiki_remote",
        }
        (tmpdir / POINTER_FILENAME).write_text(json.dumps(pointer_data), encoding="utf-8")
        pointer = detect_workspace_pointer(tmpdir, home_dir=tmpdir)
        local_tok = "tok-demo-space-local-12345"
        store = InMemoryTokenStore(
            {
                "demo-space": local_tok,
                "project-alpha": "tok-project-alpha-MUST-NOT-BE-USED",
            }
        )
        server = McpStdioServer(
            client=GatewayClient(self.base_url),
            token_store=store,
            pointer=pointer,
            workspace_dir=tmpdir,
        )
        return server, local_tok

    def test_mcp_lifecycle_tools_list_and_workspace_info_no_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, local_tok = self._make_project_server(Path(tmp))
            init_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                }
            )
            assert init_resp is not None
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "docs-hub-mcp")
            self.assertIsNone(
                server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
            )
            self.assertEqual(
                server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"],
                {},
            )

            tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            expected = {
                "docs_search",
                "docs_graph",
                "docs_tree",
                "docs_read",
                "docs_create",
                "docs_update",
                "docs_patch",
                "docs_append",
                "wiki_request_access",
                "doc_lint_run",
                "workspace_info",
                "asset_upload",
                "asset_list",
                "asset_fetch",
                "knowledge_map",
                "knowhow_search",
                "inbox_list",
                "inbox_fetch",
                "dispatch_send",
                "dispatch_list",
                "dispatch_ack",
                "semantic_search", "knowledge_feedback", "draft_save", "draft_list", "draft_discard",
            }
            self.assertEqual(len(tool_names), 26)
            self.assertEqual(tool_names, expected)

            info_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "workspace_info", "arguments": {}},
                }
            )
            text = info_resp["result"]["content"][0]["text"]
            self.assertFalse(info_resp["result"]["isError"])
            self.assertNotIn(local_tok, text)
            parsed = json.loads(text)
            self.assertEqual(parsed["hub_version"], "0.2.0")
            self.assertTrue(parsed["detected"])
            self.assertTrue(parsed["token_configured"])
            self.assertEqual(parsed["pointer"]["project"], "demo-space")

    def test_default_target_injection_and_cross_project_read_auth_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, local_tok = self._make_project_server(Path(tmp))

            r1 = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "docs_read", "arguments": {"path": "guides/intro.md"}},
                }
            )
            self.assertFalse(r1["result"]["isError"])
            self.assertNotIn(local_tok, r1["result"]["content"][0]["text"])
            self.assertEqual(MockGatewayHandler.requests_log[0]["payload"]["target"], "demo-space")
            self.assertEqual(MockGatewayHandler.requests_log[0]["auth"], f"Bearer {local_tok}")

            r2 = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "docs_read",
                        "arguments": {"target": "project-alpha", "path": "guides/intro.md"},
                    },
                }
            )
            self.assertFalse(r2["result"]["isError"])
            self.assertEqual(MockGatewayHandler.requests_log[1]["payload"]["target"], "project-alpha")
            self.assertEqual(MockGatewayHandler.requests_log[1]["auth"], f"Bearer {local_tok}")

    def test_private_notes_relay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, local_tok = self._make_project_server(Path(tmp))

            priv_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 21,
                    "method": "tools/call",
                    "params": {
                        "name": "docs_read",
                        "arguments": {"target": "_private", "path": "journal.md"},
                    },
                }
            )
            self.assertTrue(priv_resp["result"]["isError"])
            err_text = priv_resp["result"]["content"][0]["text"]
            self.assertIn("PRIVATE_NOTES_LOCKED", err_text)
            self.assertIn("https://docs-hub.example.ts.net/approve/req-777", err_text)
            self.assertNotIn(local_tok, err_text)

    def test_all_gateway_tools_and_doc_lint_all_projects_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, _ = self._make_project_server(Path(tmp))
            calls = [
                ("docs_graph", {"depth": 2}),
                ("docs_tree", {"prefix": "guides"}),
                ("docs_create", {"path": "notes/new.md", "markdown": "# hi"}),
                ("docs_update", {"path": "notes/new.md", "markdown": "# hi2"}),
                ("docs_append", {"path": "note.md", "markdown": "text"}),
                ("wiki_request_access", {"reason": "check owner note"}),
                ("doc_lint_run", {}),
                ("doc_lint_run", {"all_projects": True}),
            ]
            for idx, (name, args) in enumerate(calls, start=40):
                resp = server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    }
                )
                self.assertFalse(resp["result"]["isError"], msg=f"tool {name} failed")

            lint_default = MockGatewayHandler.requests_log[-2]["payload"]
            lint_all = MockGatewayHandler.requests_log[-1]["payload"]
            self.assertEqual(lint_default["target"], "demo-space")
            self.assertNotIn("target", lint_all)


if __name__ == "__main__":
    unittest.main()
