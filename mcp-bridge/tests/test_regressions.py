"""Client error handling, query options and timeouts."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
from typing import Any
import unittest

from docs_hub_mcp.cli import create_server
from docs_hub_mcp.client import GatewayClient, PrivateNotesLockedError
from docs_hub_mcp.detector import WorkspacePointer
from docs_hub_mcp.server import McpStdioServer
from docs_hub_mcp.token_store import InMemoryTokenStore
from docs_hub_mcp.tools import prepare_gateway_arguments


class _ExtraEnvelopeGatewayHandler(BaseHTTPRequestHandler):
    recorded: list[dict[str, Any]] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        auth = self.headers.get("Authorization", "")
        tool = self.path.rsplit("/", 1)[-1]
        self.__class__.recorded.append({"tool": tool, "auth": auth, "payload": payload})

        if tool == "docs_read" and payload.get("target") == "_private":
            body = {
                "ok": False,
                "error": {
                    "code": "PRIVATE_NOTES_LOCKED",
                    "message": f"Owner Passkey approval required ({auth})",
                    "extra": {
                        "request_id": "req-extra-909",
                        "approval_url": "https://docs-hub.custom.ts.net/approve/req-extra-909",
                    },
                },
            }
            encoded = json.dumps(body).encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return

        encoded = json.dumps({"ok": True, "data": {"received": payload}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def _sample_pointer(project: str = "demo-space") -> WorkspacePointer:
    return WorkspacePointer(
        project=project,
        tier="project",
        owner_scope="personal",
        project_group=project,
        parent_project=None,
        root_path=f"/projects/{project}",
        mode="wiki_remote",
    )


class ARegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _ExtraEnvelopeGatewayHandler)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        _ExtraEnvelopeGatewayHandler.recorded = []

    def test_private_notes_locked_extracts_error_extra_envelope(self) -> None:
        tok = "bot-tok-p02-secret-112233"
        expected_url = "https://docs-hub.custom.ts.net/approve/req-extra-909"
        client = GatewayClient(self.base_url, timeout_seconds=5.0)

        with self.assertRaises(PrivateNotesLockedError) as ctx:
            client.call_tool("docs_read", {"target": "_private", "path": "note.md"}, tok)
        err = ctx.exception
        self.assertEqual(err.approval_url, expected_url)
        self.assertEqual(err.request_id, "req-extra-909")
        self.assertIn(expected_url, err.message)
        self.assertNotIn(tok, err.message)

        server = McpStdioServer(
            client=client,
            token_store=InMemoryTokenStore({"demo-space": tok}),
            pointer=_sample_pointer("demo-space"),
        )
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {
                    "name": "docs_read",
                    "arguments": {"target": "_private", "path": "note.md"},
                },
            }
        )
        assert resp is not None
        self.assertTrue(resp["result"]["isError"])
        text = resp["result"]["content"][0]["text"]
        self.assertNotIn(tok, text)
        parsed = json.loads(text)
        self.assertEqual(parsed["error"], "PRIVATE_NOTES_LOCKED")
        self.assertIn(expected_url, parsed["message"])
        self.assertEqual(parsed["details"]["approval_url"], expected_url)
        self.assertEqual(parsed["details"]["request_id"], "req-extra-909")

    def test_docs_search_scope_and_depends_on_normalization(self) -> None:
        ptr = _sample_pointer("demo-space")

        cur = prepare_gateway_arguments(
            "docs_search",
            {"query": "smoke", "scope": "current", "depends_on": ["infra"]},
            ptr,
        )
        self.assertEqual(cur["scope"], "demo-space")
        self.assertEqual(cur["depends_on"], ["infra"])
        self.assertFalse(cur["include_legacy"])

        proj_scope = prepare_gateway_arguments(
            "docs_search",
            {"query": "smoke", "scope": "project"},
            ptr,
        )
        self.assertEqual(proj_scope["scope"], "demo-space")

        all_scope = prepare_gateway_arguments(
            "docs_search",
            {"query": "smoke", "scope": "all", "depends_on": [" infra "]},
            ptr,
        )
        self.assertNotIn("scope", all_scope)
        self.assertEqual(all_scope["depends_on"], ["infra"])

        no_ptr = prepare_gateway_arguments("docs_search", {"query": "smoke", "scope": "current"}, None)
        self.assertNotIn("scope", no_ptr)

        explicit_proj = prepare_gateway_arguments(
            "docs_search",
            {"query": "smoke", "project": "project-alpha"},
            ptr,
        )
        self.assertEqual(explicit_proj["scope"], "project-alpha")

    def test_docs_graph_filter_normalization(self) -> None:
        ptr = _sample_pointer("demo-space")

        by_dict_proj = prepare_gateway_arguments(
            "docs_graph",
            {"filter": {"project": "project-alpha"}},
            ptr,
        )
        self.assertEqual(by_dict_proj["project"], "project-alpha")
        self.assertEqual(by_dict_proj["filter"], {"project": "project-alpha"})

        by_dict_scope = prepare_gateway_arguments(
            "docs_graph",
            {"filter": {"owner_scope": "personal"}},
            ptr,
        )
        self.assertEqual(by_dict_scope["filter"], {"owner_scope": "personal"})

        by_current = prepare_gateway_arguments("docs_graph", {"filter": "current"}, ptr)
        self.assertEqual(by_current["filter"], "demo-space")

        by_all = prepare_gateway_arguments("docs_graph", {"filter": "all"}, ptr)
        self.assertNotIn("filter", by_all)

        by_empty = prepare_gateway_arguments("docs_graph", {"filter": {}}, ptr)
        self.assertNotIn("filter", by_empty)

    def test_timeout_env_vars_precedence_and_install_guide_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_env = {
                "DOCS_HUB_GATEWAY_URL": self.base_url,
                "DOCS_HUB_TOKEN": "bot-tok-timeout-1122",
            }
            s_primary = create_server(
                workspace=tmp,
                home_dir=tmp,
                env={**base_env, "DOCS_HUB_GATEWAY_TIMEOUT": "22.5", "DOCS_HUB_TIMEOUT": "7.5"},
            )
            assert s_primary.client is not None
            self.assertEqual(s_primary.client.timeout_seconds, 22.5)

            s_fallback = create_server(
                workspace=tmp,
                home_dir=tmp,
                env={**base_env, "DOCS_HUB_TIMEOUT": "9.5"},
            )
            assert s_fallback.client is not None
            self.assertEqual(s_fallback.client.timeout_seconds, 9.5)

            s_explicit = create_server(
                workspace=tmp,
                home_dir=tmp,
                timeout=4.0,
                env={**base_env, "DOCS_HUB_GATEWAY_TIMEOUT": "22.5", "DOCS_HUB_TIMEOUT": "9.5"},
            )
            assert s_explicit.client is not None
            self.assertEqual(s_explicit.client.timeout_seconds, 4.0)

        guide_path = Path(__file__).resolve().parents[1] / "INSTALL_GUIDE.md"
        guide_text = guide_path.read_text(encoding="utf-8")
        self.assertIn("DOCS_HUB_GATEWAY_TIMEOUT", guide_text)
        self.assertNotIn('"DOCS_HUB_TIMEOUT"', guide_text)
        self.assertNotIn("DOCS_HUB_TIMEOUT =", guide_text)


if __name__ == "__main__":
    unittest.main()
