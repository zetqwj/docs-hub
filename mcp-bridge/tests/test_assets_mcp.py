"""Tests for MCP bridge asset tools (asset_upload, asset_list, asset_fetch)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from docs_hub_mcp.client import GatewayClient
from docs_hub_mcp.detector import POINTER_FILENAME, SUPPORTED_SCHEMA, detect_workspace_pointer
from docs_hub_mcp.server import McpStdioServer
from docs_hub_mcp.token_store import InMemoryTokenStore

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class _AssetGatewayHandler(BaseHTTPRequestHandler):
    store: dict[tuple[str, str], bytes] = {}
    last_auth: str = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        self.__class__.last_auth = self.headers.get("Authorization", "")
        parts = self.path.strip("/").split("/")
        # api/v1/projects/<proj>/assets
        proj = parts[3]
        fname = unquote(self.headers.get("X-Asset-Filename", ""))
        length = int(self.headers.get("Content-Length", "0"))
        data = self.rfile.read(length)
        self.__class__.store[(proj, fname)] = data
        self._send_json(
            201,
            {
                "ok": True,
                "data": {
                    "filename": fname,
                    "asset_ref": f"wiki-asset://{proj}/{fname}",
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size_bytes": len(data),
                    "created": True,
                },
            },
        )

    def do_GET(self) -> None:
        self.__class__.last_auth = self.headers.get("Authorization", "")
        parts = self.path.strip("/").split("/")
        proj = parts[3]
        if len(parts) == 5:
            items = [
                {"filename": f, "asset_ref": f"wiki-asset://{p}/{f}", "size_bytes": len(b)}
                for (p, f), b in self.__class__.store.items()
                if p == proj
            ]
            self._send_json(200, {"ok": True, "data": {"project": proj, "count": len(items), "assets": items}})
            return
        fname = unquote(parts[5])
        data = self.__class__.store.get((proj, fname))
        if data is None:
            self._send_json(404, {"ok": False, "error": {"code": "ASSET_NOT_FOUND", "message": "not found"}})
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TestMcpAssets(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _AssetGatewayHandler)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        _AssetGatewayHandler.store = {}

    def test_mcp_asset_upload_list_fetch_inline_and_output_file(self) -> None:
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
            src = root / "mock.png"
            src.write_bytes(PNG_BYTES)

            pointer = detect_workspace_pointer(root, home_dir=root)
            tok = "tok-alpha-asset-secret-999"
            server = McpStdioServer(
                client=GatewayClient(self.base_url),
                token_store=InMemoryTokenStore({"alpha": tok}),
                pointer=pointer,
                workspace_dir=root,
            )

            # 1) asset_upload
            up_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "asset_upload", "arguments": {"local_path": "mock.png"}},
            })
            assert up_resp is not None
            self.assertFalse(up_resp["result"]["isError"])
            up_text = up_resp["result"]["content"][0]["text"]
            self.assertNotIn(tok, up_text)
            self.assertEqual(json.loads(up_text)["data"]["asset_ref"], "wiki-asset://alpha/mock.png")

            # 2) asset_list
            list_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "asset_list", "arguments": {}},
            })
            assert list_resp is not None
            self.assertEqual(json.loads(list_resp["result"]["content"][0]["text"])["data"]["count"], 1)

            # 3) asset_fetch inline base64
            fetch_inline = server.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "asset_fetch", "arguments": {"filename": "mock.png"}},
            })
            assert fetch_inline is not None
            inline_data = json.loads(fetch_inline["result"]["content"][0]["text"])
            self.assertEqual(base64.b64decode(inline_data["content_base64"]), PNG_BYTES)

            # 4) asset_fetch to disk
            fetch_disk = server.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "asset_fetch", "arguments": {"filename": "mock.png", "output_path": "out/saved.png"}},
            })
            assert fetch_disk is not None
            disk_data = json.loads(fetch_disk["result"]["content"][0]["text"])
            self.assertEqual(Path(disk_data["saved_path"]).read_bytes(), PNG_BYTES)

            # local size pre-check rejects oversize before hitting gateway
            big_file = root / "big.png"
            big_file.write_bytes(PNG_BYTES + b"\x00" * 200)
            with mock.patch.dict(os.environ, {"DOCS_HUB_MAX_ASSET_BYTES": "64"}):
                big_resp = server.handle_message({
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "asset_upload", "arguments": {"local_path": "big.png"}},
                })
            assert big_resp is not None
            self.assertTrue(big_resp["result"]["isError"])
            self.assertEqual(json.loads(big_resp["result"]["content"][0]["text"])["error"], "ASSET_TOO_LARGE")
            self.assertNotIn(("alpha", "big.png"), _AssetGatewayHandler.store)

            # streaming upload of multi-chunk file via Path handle
            stream_file = root / "stream.png"
            stream_bytes = PNG_BYTES + b"\x55" * (140 * 1024)
            stream_file.write_bytes(stream_bytes)
            st_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "asset_upload", "arguments": {"local_path": "stream.png"}},
            })
            assert st_resp is not None
            self.assertFalse(st_resp["result"]["isError"])
            self.assertEqual(_AssetGatewayHandler.store[("alpha", "stream.png")], stream_bytes)


if __name__ == "__main__":
    unittest.main()
