"""Standalone MCP tests for 0.2.0 Adaptive Retrieval tool (`semantic_search`)."""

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


class _SemanticMockHandler(BaseHTTPRequestHandler):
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
        if parsed.path == "/api/v1/semantic_search":
            if qs.get("target") == "corp-isolated-a":
                self._send_json(
                    403,
                    {"ok": False, "error": {"code": "ISOLATED_PROJECT_FORBIDDEN", "message": f"Denied; saw {auth}"}},
                )
                return
            if qs.get("q") == "offline":
                self._send_json(
                    503,
                    {"ok": False, "error": {"code": "SEMANTIC_UNAVAILABLE", "message": f"Use docs_search; saw {auth}"}},
                )
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "query": qs.get("q", ""),
                        "reranked": True,
                        "count": 1,
                        "results": [
                            {
                                "score": 0.9123,
                                "reranked": True,
                                "project": "alpha",
                                "rel_path": "projects/alpha/knowledge/knowhow/retry.md",
                                "canonical_ref": "wiki://projects/alpha/knowledge/knowhow/retry",
                                "doc_type": "knowhow",
                                "heading": "Retry Pattern > Method",
                                "snippet": "Use exponential backoff with bounded retries.",
                                "lifecycle": "active",
                                "updated": "2026-12-13",
                            }
                        ],
                        "debug_auth": auth,
                    },
                },
            )
            return
        self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": parsed.path}})


class TestSemanticMcpTool(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SemanticMockHandler)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        _SemanticMockHandler.log = []

    def test_tools_and_semantic_search_e2e_with_redaction(self) -> None:
        tok = "tok-semantic-secret-88888"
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
            tools_by_name = {t["name"]: t for t in tl["result"]["tools"]}
            self.assertEqual(len(tools_by_name), 26)
            self.assertIn("semantic_search", tools_by_name)
            desc = tools_by_name["semantic_search"]["description"]
            self.assertIn("knowledge_map", desc)
            self.assertIn("docs_search", desc)
            self.assertIn("semantic_search", desc)

            r_ok = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "semantic_search",
                        "arguments": {
                            "query": "bounded backoff retry pattern",
                            "target": "alpha",
                            "doc_type": "knowhow",
                            "include_legacy": True,
                            "top_k": 5,
                        },
                    },
                }
            )
            assert r_ok is not None
            self.assertFalse(r_ok["result"]["isError"])
            ok_txt = r_ok["result"]["content"][0]["text"]
            self.assertNotIn(tok, ok_txt)
            self.assertIn("wiki://projects/alpha/knowledge/knowhow/retry", ok_txt)
            self.assertEqual(
                _SemanticMockHandler.log[0]["qs"],
                {
                    "q": "bounded backoff retry pattern",
                    "target": "alpha",
                    "doc_type": "knowhow",
                    "include_legacy": "true",
                    "top_k": "5",
                },
            )

            r_forb = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "semantic_search",
                        "arguments": {"query": "secret", "target": "corp-isolated-a"},
                    },
                }
            )
            assert r_forb is not None
            self.assertTrue(r_forb["result"]["isError"])
            forb_txt = r_forb["result"]["content"][0]["text"]
            self.assertNotIn(tok, forb_txt)
            self.assertIn("ISOLATED_PROJECT_FORBIDDEN", forb_txt)

            r_down = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "semantic_search", "arguments": {"query": "offline"}},
                }
            )
            assert r_down is not None
            self.assertTrue(r_down["result"]["isError"])
            down_txt = r_down["result"]["content"][0]["text"]
            self.assertNotIn(tok, down_txt)
            self.assertIn("SEMANTIC_UNAVAILABLE", down_txt)

            # stringified boolean coercion ("false"/"0"/"no" -> "false") and include_archive forwarding
            r_str_bool = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "semantic_search",
                        "arguments": {
                            "query": "bool check",
                            "include_legacy": "false",
                            "include_archive": "0",
                        },
                    },
                }
            )
            assert r_str_bool is not None
            self.assertFalse(r_str_bool["result"]["isError"])
            self.assertEqual(_SemanticMockHandler.log[-1]["qs"]["include_legacy"], "false")
            self.assertEqual(_SemanticMockHandler.log[-1]["qs"]["include_archive"], "false")

            r_str_true = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "semantic_search",
                        "arguments": {
                            "query": "bool check 2",
                            "include_legacy": "no",
                            "include_archive": "yes",
                        },
                    },
                }
            )
            assert r_str_true is not None
            self.assertEqual(_SemanticMockHandler.log[-1]["qs"]["include_legacy"], "false")
            self.assertEqual(_SemanticMockHandler.log[-1]["qs"]["include_archive"], "true")


if __name__ == "__main__":
    unittest.main()
