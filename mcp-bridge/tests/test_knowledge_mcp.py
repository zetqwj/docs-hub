"""Tests for MCP bridge knowledge tools (knowledge_map, knowhow_search)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from docs_hub_mcp.client import GatewayClient
from docs_hub_mcp.detector import POINTER_FILENAME, SUPPORTED_SCHEMA, detect_workspace_pointer
from docs_hub_mcp.server import McpStdioServer
from docs_hub_mcp.token_store import InMemoryTokenStore
from test_server_e2e import MockGatewayHandler


class TestMcpKnowledgeTools(unittest.TestCase):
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

    def test_knowledge_map_and_knowhow_search_project_and_bot_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pointer_data = {
                "schema": SUPPORTED_SCHEMA,
                "tier": "project",
                "owner_scope": "personal",
                "project": "alpha",
                "project_group": "alpha",
                "parent_project": None,
                "root_path": "/projects/alpha",
                "mode": "wiki_remote",
            }
            (root / POINTER_FILENAME).write_text(json.dumps(pointer_data), encoding="utf-8")
            pointer = detect_workspace_pointer(root, home_dir=root)
            server = McpStdioServer(
                client=GatewayClient(self.base_url),
                token_store=InMemoryTokenStore({"alpha": "tok-alpha-k-123"}),
                pointer=pointer,
                workspace_dir=root,
            )

            # 1) knowledge_map defaults target to local project for project tier
            r1 = server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "knowledge_map", "arguments": {}},
            })
            assert r1 is not None
            self.assertFalse(r1["result"]["isError"])
            self.assertEqual(MockGatewayHandler.requests_log[-1]["tool"], "knowledge_map")
            self.assertEqual(MockGatewayHandler.requests_log[-1]["payload"]["target"], "alpha")

            # 2) knowhow_search forwards filters & defaults include_legacy=False without forcing target
            r2 = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {
                    "name": "knowhow_search",
                    "arguments": {"query": "siyuan", "doc_type": "knowhow", "confidence": "verified", "tag": "sync"},
                },
            })
            assert r2 is not None
            self.assertFalse(r2["result"]["isError"])
            req = MockGatewayHandler.requests_log[-1]
            self.assertEqual(req["tool"], "knowhow_search")
            self.assertEqual(req["payload"]["query"], "siyuan")
            self.assertEqual(req["payload"]["doc_type"], "knowhow")
            self.assertEqual(req["payload"]["confidence"], "verified")
            self.assertEqual(req["payload"]["tag"], "sync")
            self.assertFalse(req["payload"]["include_legacy"])
            self.assertFalse(req["payload"]["include_archive"])
            self.assertNotIn("target", req["payload"])

            # Verify include_archive on knowhow_search and fields on docs_graph schema
            tools_list = server.handle_message({"jsonrpc": "2.0", "id": 22, "method": "tools/list", "params": {}})
            assert tools_list is not None
            tools_by_name = {t["name"]: t for t in tools_list["result"]["tools"]}
            self.assertIn("include_archive", tools_by_name["knowhow_search"]["inputSchema"]["properties"])
            graph_props = tools_by_name["docs_graph"]["inputSchema"]["properties"]
            for field in ("enriched", "include_legacy", "include_assets"):
                self.assertIn(field, graph_props)

        # 3) Bot tier omitting target in knowledge_map leaves target unset (gateway defaults to _shared)
        with tempfile.TemporaryDirectory() as tmp2:
            root2 = Path(tmp2)
            bot_ptr = {
                "schema": SUPPORTED_SCHEMA,
                "tier": "bot",
                "owner_scope": "system",
                "project": "curator",
                "project_group": "bots",
                "parent_project": None,
                "root_path": "/_bots/curator",
                "mode": "wiki_remote",
            }
            (root2 / POINTER_FILENAME).write_text(json.dumps(bot_ptr), encoding="utf-8")
            server2 = McpStdioServer(
                client=GatewayClient(self.base_url),
                token_store=InMemoryTokenStore({"curator": "tok-bot-k-123"}),
                pointer=detect_workspace_pointer(root2, home_dir=root2),
                workspace_dir=root2,
            )
            r3 = server2.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "knowledge_map", "arguments": {}},
            })
            assert r3 is not None
            self.assertFalse(r3["result"]["isError"])
            self.assertNotIn("target", MockGatewayHandler.requests_log[-1]["payload"])


if __name__ == "__main__":
    unittest.main()
