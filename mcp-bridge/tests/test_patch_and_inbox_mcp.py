"""Standalone MCP tests for `docs_patch`, `inbox_list`, and streaming `inbox_fetch`."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from docs_hub_mcp.client import GatewayClient
from docs_hub_mcp.detector import POINTER_FILENAME, SUPPORTED_SCHEMA, detect_workspace_pointer
from docs_hub_mcp.server import McpStdioServer
from docs_hub_mcp.token_store import InMemoryTokenStore


class _PatchInboxGatewayHandler(BaseHTTPRequestHandler):
    requests_log: list[dict[str, Any]] = []
    inbox_files: dict[tuple[str, str], bytes] = {}
    blocked_projects: dict[str, tuple[int, str]] = {}

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        auth = self.headers.get("Authorization", "")
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        tool = self.path.rsplit("/", 1)[-1]
        self.__class__.requests_log.append({"method": "POST", "tool": tool, "auth": auth, "payload": payload})

        target = str(payload.get("target") or "")
        if target in self.__class__.blocked_projects:
            status, code = self.__class__.blocked_projects[target]
            self._send_json(status, {"ok": False, "error": {"code": code, "message": f"Denied; saw {auth}"}})
            return

        if tool == "docs_patch":
            edits = payload.get("edits") or [{"old_text": payload.get("old_text"), "new_text": payload.get("new_text")}]
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "rel_path": f"projects/{target}/{payload['path']}",
                        "sha256": "new-sha-54",
                        "edits_applied": len(edits),
                        "siyuan_sync": "queued",
                        "debug_auth": auth,
                    },
                },
            )
            return

        if tool == "inbox_list":
            prefix = str(payload.get("prefix") or "")
            entries = [
                {"rel_path": rel, "size_bytes": len(data), "mtime_iso": "2026-12-11T16:00:00+09:00", "inbox_ref": f"nas-inbox://{proj}/{rel}"}
                for (proj, rel), data in sorted(self.__class__.inbox_files.items())
                if proj == target and (not prefix or rel.startswith(prefix))
            ]
            self._send_json(
                200,
                {"ok": True, "data": {"project": target, "prefix": prefix, "entries": entries, "total_count": len(entries), "truncated": False}},
            )
            return

        self._send_json(404, {"ok": False, "error": {"code": "UNKNOWN_TOOL", "message": tool}})

    def do_GET(self) -> None:
        auth = self.headers.get("Authorization", "")
        # /api/v1/projects/<proj>/inbox/<rel_path...>
        parts = self.path.lstrip("/").split("/", 5)
        proj = parts[3]
        rel = unquote(parts[5]) if len(parts) > 5 else ""
        self.__class__.requests_log.append({"method": "GET", "project": proj, "rel": rel, "auth": auth})

        if proj in self.__class__.blocked_projects:
            status, code = self.__class__.blocked_projects[proj]
            self._send_json(status, {"ok": False, "error": {"code": code, "message": f"Denied; saw {auth}"}})
            return

        data = self.__class__.inbox_files.get((proj, rel))
        if data is None:
            self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": f"Missing {proj}/{rel}"}})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        for off in range(0, len(data), 32 * 1024):
            self.wfile.write(data[off : off + 32 * 1024])


class TestMcpPatchAndInbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _PatchInboxGatewayHandler)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        _PatchInboxGatewayHandler.requests_log = []
        self.korean_payload = "한글 인박스 원본 파일\n".encode("utf-8") * 20
        self.big_payload = os.urandom(200 * 1024 + 777)
        _PatchInboxGatewayHandler.inbox_files = {
            ("alpha", "big_stream.bin"): self.big_payload,
            ("alpha", "원본자료/견적서.pdf"): self.korean_payload,
        }
        _PatchInboxGatewayHandler.blocked_projects = {
            "corp-isolated-a": (403, "ISOLATED_PROJECT_FORBIDDEN"),
            "vault": (403, "FULL_ISOLATED_FORBIDDEN"),
        }

    def _make_mcp(self, ws_dir: Path, project: str, token: str, tier: str = "project", root_path: str | None = None) -> McpStdioServer:
        ptr = {
            "schema": SUPPORTED_SCHEMA,
            "tier": tier,
            "owner_scope": "personal" if tier == "project" else "system",
            "project": project,
            "project_group": project,
            "parent_project": None,
            "root_path": root_path or f"/projects/{project}",
            "mode": "wiki_remote",
        }
        (ws_dir / POINTER_FILENAME).write_text(json.dumps(ptr), encoding="utf-8")
        return McpStdioServer(
            client=GatewayClient(self.base_url),
            token_store=InMemoryTokenStore({project: token}),
            pointer=detect_workspace_pointer(ws_dir, home_dir=ws_dir),
            workspace_dir=ws_dir,
        )

    def test_mcp_20_tools_docs_patch_inbox_list_and_streaming_fetch(self) -> None:
        tok = "tok-alpha-secret--xyz"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            mcp = self._make_mcp(ws, "alpha", tok)

            # 1) Exactly 22 tools exposed via tools/list (20 guide + 3 dispatch + 1 semantic_search)
            tl = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            assert tl is not None
            tools_by_name = {t["name"]: t for t in tl["result"]["tools"]}
            self.assertEqual(len(tools_by_name), 22)
            for name in ("docs_patch", "inbox_list", "inbox_fetch"):
                self.assertIn(name, tools_by_name)
            self.assertIn("expected_sha256", tools_by_name["docs_patch"]["inputSchema"]["required"])
            self.assertIn("out_path", tools_by_name["inbox_fetch"]["inputSchema"]["required"])

            # 2) docs_patch auto-injects target and redacts token
            p_resp = mcp.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {
                    "name": "docs_patch",
                    "arguments": {
                        "path": "notes/mcp_patch.md",
                        "expected_sha256": "abc123",
                        "edits": [
                            {"old_text": "Line 1: old", "new_text": "Line 1: new"},
                            {"old_text": "Line 2: 기존", "new_text": "Line 2: 패치"},
                        ],
                    },
                },
            })
            assert p_resp is not None
            self.assertFalse(p_resp["result"]["isError"])
            p_text = p_resp["result"]["content"][0]["text"]
            self.assertNotIn(tok, p_text)
            self.assertEqual(json.loads(p_text)["data"]["edits_applied"], 2)
            self.assertEqual(_PatchInboxGatewayHandler.requests_log[-1]["payload"]["target"], "alpha")

            # 3) inbox_list auto-injects target
            l_resp = mcp.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "inbox_list", "arguments": {}},
            })
            assert l_resp is not None
            self.assertFalse(l_resp["result"]["isError"])
            l_data = json.loads(l_resp["result"]["content"][0]["text"])["data"]
            self.assertEqual(l_data["total_count"], 2)
            self.assertEqual([e["rel_path"] for e in l_data["entries"]], ["big_stream.bin", "원본자료/견적서.pdf"])

            # 4) inbox_fetch streams >200 KB file in 64 KB chunks to nested out_path
            f_big = mcp.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "inbox_fetch",
                    "arguments": {"path": "big_stream.bin", "out_path": "downloads/nested/big_stream.bin"},
                },
            })
            assert f_big is not None
            self.assertFalse(f_big["result"]["isError"], f_big["result"]["content"][0]["text"])
            fb_data = json.loads(f_big["result"]["content"][0]["text"])
            self.assertEqual(fb_data["size_bytes"], len(self.big_payload))
            self.assertEqual(fb_data["sha256"], hashlib.sha256(self.big_payload).hexdigest())
            self.assertEqual(fb_data["inbox_ref"], "nas-inbox://alpha/big_stream.bin")
            self.assertEqual(Path(fb_data["saved_path"]).read_bytes(), self.big_payload)

            # 5) inbox_fetch Korean nested filename
            f_kor = mcp.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {
                    "name": "inbox_fetch",
                    "arguments": {"path": "원본자료/견적서.pdf", "out_path": "downloads/견적서.pdf"},
                },
            })
            assert f_kor is not None
            self.assertFalse(f_kor["result"]["isError"], f_kor["result"]["content"][0]["text"])
            fk_data = json.loads(f_kor["result"]["content"][0]["text"])
            self.assertEqual(Path(fk_data["saved_path"]).read_bytes(), self.korean_payload)
            self.assertEqual(fk_data["inbox_ref"], "nas-inbox://alpha/원본자료/견적서.pdf")

            # 6) inbox_fetch rejects '..' traversal locally before hitting gateway
            before_count = len(_PatchInboxGatewayHandler.requests_log)
            f_tr = mcp.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {
                    "name": "inbox_fetch",
                    "arguments": {"path": "../vault/secret.txt", "out_path": "downloads/nope.txt"},
                },
            })
            assert f_tr is not None
            self.assertTrue(f_tr["result"]["isError"])
            self.assertEqual(json.loads(f_tr["result"]["content"][0]["text"])["error"], "INVALID_PATH")
            self.assertEqual(len(_PatchInboxGatewayHandler.requests_log), before_count)

            # 7) Isolated & full_isolated errors propagated with strict token redaction
            for target_slug, expected_code in (("corp-isolated-a", "ISOLATED_PROJECT_FORBIDDEN"), ("vault", "FULL_ISOLATED_FORBIDDEN")):
                f_den = mcp.handle_message({
                    "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                    "params": {
                        "name": "inbox_fetch",
                        "arguments": {"target": target_slug, "path": "secret.pdf", "out_path": "downloads/denied.pdf"},
                    },
                })
                assert f_den is not None
                self.assertTrue(f_den["result"]["isError"])
                err_txt = f_den["result"]["content"][0]["text"]
                self.assertIn(expected_code, err_txt)
                self.assertNotIn(tok, err_txt)

            # 8) Direct GatewayClient.download_inbox_file check
            direct_dest = ws / "direct" / "copy.bin"
            direct_res = GatewayClient(self.base_url).download_inbox_file("alpha", "big_stream.bin", tok, direct_dest)
            self.assertEqual(direct_res["sha256"], hashlib.sha256(self.big_payload).hexdigest())
            self.assertEqual(direct_dest.read_bytes(), self.big_payload)


if __name__ == "__main__":
    unittest.main()
