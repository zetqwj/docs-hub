import http.client
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest.mock import patch

from docs_hub_mcp.http_profiles import load_profiles
from docs_hub_mcp.http_server import BridgeServer


class HttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name)/"profiles.json"
        self.file.write_text(json.dumps({name: {
            "project": name, "root_path": "projects/"+name,
            "token_env": "UP_"+name, "client_env": "IN_"+name,
        } for name in ("one", "two")}))
        self.url = "http://127.0.0.1:8780"
        self.env = {prefix+name: secrets.token_hex(32) for prefix in ("UP_", "IN_") for name in ("one", "two")}
        with patch.dict(os.environ, self.env):
            profiles = load_profiles(self.file, self.url)
        server = BridgeServer(("127.0.0.1", 0), profiles)
        self.port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def send(self, path, body=None, profile="one", **extra):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        self.addCleanup(conn.close)
        headers = {"Content-Type": "application/json", **extra}
        if profile:
            headers["Authorization"] = "Bearer "+self.env["IN_"+profile]
        conn.request("POST" if body else "GET", path, json.dumps(body) if body else None, headers)
        resp = conn.getresponse()
        self.addCleanup(resp.close)
        return resp

    def test_transport(self):
        req = dict(jsonrpc="2.0", method="tools/list", id=1)
        self.assertEqual(self.send("/one/mcp", req, None).status, 401)
        self.assertEqual(self.send("/two/mcp", req).status, 401)
        self.assertEqual(self.send("/one/mcp", req, Origin="https://example.invalid").status, 403)
        tools = json.load(self.send("/one/mcp", req))["result"]["tools"]
        self.assertEqual(len(tools), 22)
        self.assertNotIn("asset_upload", {t["name"] for t in tools})
        for name in ("asset_upload", "asset_fetch", "inbox_fetch", "workspace_info"):
            msg = {**req, "method": "tools/call", "params": {"name": name}}
            self.assertIn("error", json.load(self.send("/one/mcp", msg)))

    def test_sse(self):
        stream = self.send("/one/sse")
        self.assertEqual(stream.readline().strip(), b"event: endpoint")
        endpoint = stream.readline().decode().strip().split(" ",1)[1]
        stream.readline()
        req = dict(jsonrpc="2.0", method="ping", id=7)
        self.assertEqual(self.send(endpoint.replace("/one/", "/two/"), req, "two").status, 404)
        self.assertEqual(self.send(endpoint, req).status, 202)
        self.assertEqual(stream.readline().strip(), b"event: message")
        self.assertEqual(json.loads(stream.readline()[6:])["id"], 7)

    def test_separate_credentials(self):
        with patch.dict(os.environ, {**self.env, "IN_one": self.env["UP_two"]}):
            with self.assertRaises(ValueError):
                load_profiles(self.file, self.url)
