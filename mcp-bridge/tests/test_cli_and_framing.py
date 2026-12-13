"""Tests for stdio JSON-RPC framing (newline + Content-Length) and CLI fail-closed behavior."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from docs_hub_mcp.cli import create_server
from docs_hub_mcp.client import GatewayClient
from docs_hub_mcp.detector import POINTER_FILENAME, SUPPORTED_SCHEMA
from docs_hub_mcp.server import (
    McpStdioServer,
    read_jsonrpc_message,
    resolve_current_host,
    write_jsonrpc_message,
)
from docs_hub_mcp.token_store import EnvTokenStore
from test_server_e2e import MockGatewayHandler


class CliAndFramingTests(unittest.TestCase):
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

    def test_newline_and_content_length_stdio_framing(self) -> None:
        bot_tok = "bot-env-tok-curator-665544"
        server = McpStdioServer(
            client=GatewayClient(self.base_url),
            token_store=EnvTokenStore(env={"DOCS_HUB_TOKEN": bot_tok}),
            pointer=None,
        )

        in_buf = io.BytesIO()
        write_jsonrpc_message(
            in_buf,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            framing="newline",
        )
        write_jsonrpc_message(
            in_buf,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "docs_search", "arguments": {"query": "tailscale"}},
            },
            framing="content-length",
        )
        in_buf.seek(0)
        out_buf = io.BytesIO()
        server.serve_forever(in_buf, out_buf)

        out_buf.seek(0)
        m1, f1 = read_jsonrpc_message(out_buf)
        m2, f2 = read_jsonrpc_message(out_buf)
        self.assertEqual(f1, "newline")
        self.assertEqual(m1["id"], 1)
        self.assertEqual(f2, "content-length")
        self.assertEqual(m2["id"], 2)
        self.assertFalse(m2["result"]["isError"])
        self.assertNotIn(bot_tok, m2["result"]["content"][0]["text"])

    def test_cli_subprocess_ping_and_fail_closed_on_secret_pointer(self) -> None:
        bot_tok = "bot-env-tok-cli-778811"
        src_dir = Path(__file__).resolve().parents[1] / "src"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(src_dir)
        env["DOCS_HUB_GATEWAY_URL"] = self.base_url
        env["DOCS_HUB_TOKEN"] = bot_tok

        req_line = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "docs_hub_mcp"],
            input=req_line,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip()), {"jsonrpc": "2.0", "id": 99, "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            bad_dir = Path(tmp) / "bad_ws"
            bad_dir.mkdir()
            (bad_dir / POINTER_FILENAME).write_text(
                json.dumps({"schema": SUPPORTED_SCHEMA, "project": "x", "token": "leaked-999"}),
                encoding="utf-8",
            )
            bad_proc = subprocess.run(
                [sys.executable, "-m", "docs_hub_mcp", "--workspace", str(bad_dir), "--check"],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertEqual(bad_proc.returncode, 2)
            self.assertIn("Security violation", bad_proc.stderr)
            self.assertNotIn("leaked-999", bad_proc.stderr)

    def test_current_host_in_workspace_info_and_check_cli(self) -> None:
        self.assertEqual(resolve_current_host({"DOCS_HUB_HOST_ID": "workstation-a"}), "workstation-a")
        self.assertEqual(resolve_current_host({}), "client")

        with tempfile.TemporaryDirectory() as tmp:
            srv = create_server(
                workspace=tmp,
                gateway_url=self.base_url,
                env={"DOCS_HUB_HOST_ID": "workstation-a", "DOCS_HUB_TOKEN": "tok-host-test"},
                home_dir=tmp,
            )
            info = srv.build_workspace_info()
            self.assertEqual(info["current_host"], "workstation-a")

            resp = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "workspace_info", "arguments": {}},
                }
            )
            assert resp is not None
            tool_payload = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(tool_payload["current_host"], "workstation-a")

            src_dir = Path(__file__).resolve().parents[1] / "src"
            env = dict(os.environ)
            env["PYTHONPATH"] = str(src_dir)
            env["DOCS_HUB_GATEWAY_URL"] = self.base_url
            env["DOCS_HUB_TOKEN"] = "tok-host-test"
            env["DOCS_HUB_HOST_ID"] = "workstation-a"
            proc = subprocess.run(
                [sys.executable, "-m", "docs_hub_mcp", "--workspace", tmp, "--check"],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            cli_payload = json.loads(proc.stdout)
            self.assertEqual(cli_payload["current_host"], "workstation-a")


if __name__ == "__main__":
    unittest.main()
