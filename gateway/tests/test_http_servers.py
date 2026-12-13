"""End-to-end HTTP tests for Agent API (:8780) and Owner Passkey UI (:8781)."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from docs_gateway.server.approval_ui import create_owner_ui_server
from docs_gateway.server.http_app import create_agent_api_server
from tests.helpers import GatewayTestEnv


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    form_body: dict[str, str] | None = None,
) -> tuple[int, str]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read().decode("utf-8")
        finally:
            err.close()


class TestDualHTTPServers(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True)
        self.env.storage.write_text(
            "projects/alpha/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: guide\n---\n# Alpha\n",
        )
        self.env.storage.write_text(
            "projects/alpha/README.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: overview\n---\n# Head\n\nAll green.\n",
        )
        self.env.storage.write_text(
            "projects/alpha/pages/tasks.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: todo\n---\n# TODO\n\n- [ ] Task A\n",
        )
        self.env.storage.write_text(
            "_private/memo.md",
            "---\nschema_version: docs-hub.v1\ndoc_type: private\n---\n# Owner Private Memo\n",
        )
        self.env.indexer.rebuild_index()

        self.api_server = create_agent_api_server(self.env.service, host="127.0.0.1", port=0)
        self.ui_server = create_owner_ui_server(self.env.service, host="127.0.0.1", port=0)
        self.api_url = f"http://127.0.0.1:{self.api_server.server_address[1]}"
        self.ui_url = f"http://127.0.0.1:{self.ui_server.server_address[1]}"

        self.t_api = threading.Thread(target=self.api_server.serve_forever, daemon=True)
        self.t_ui = threading.Thread(target=self.ui_server.serve_forever, daemon=True)
        self.t_api.start()
        self.t_ui.start()

    def tearDown(self) -> None:
        self.api_server.shutdown()
        self.api_server.server_close()
        self.ui_server.shutdown()
        self.ui_server.server_close()
        self.env.cleanup()

    def test_healthz_auth_tools_and_reserved_summary_endpoint(self) -> None:
        code, raw = _http_request(f"{self.api_url}/healthz")
        self.assertEqual(code, 200)
        hz = json.loads(raw)
        self.assertEqual(hz["status"], "ok")
        self.assertEqual(hz["schema_version"], "docs-hub.v1")
        self.assertEqual(hz["supported_schemas"], ["docs-hub.v1"])

        # Missing token -> 401
        code, _ = _http_request(
            f"{self.api_url}/api/v1/tools/docs_search",
            method="POST",
            json_body={"query": "Alpha"},
        )
        self.assertEqual(code, 401)

        # Authenticated tool call + reserved project summary endpoint
        auth = {"Authorization": f"Bearer {self.env.alpha_token}"}
        code, raw = _http_request(
            f"{self.api_url}/api/v1/tools/docs_append",
            method="POST",
            headers=auth,
            json_body={"target": "alpha", "path": "README.md", "markdown": "\nHello"},
        )
        self.assertEqual(code, 200)

        code, raw = _http_request(f"{self.api_url}/api/v1/projects/alpha/summary", headers=auth)
        self.assertEqual(code, 200)
        summary = json.loads(raw)["data"]
        self.assertEqual(summary["project"], "alpha")
        self.assertIn("Hello", summary["overview"])

        # Live /dash and /dash/<project> require owner identity (403) and serve 200 OK HTML
        code, raw = _http_request(f"{self.ui_url}/dash/alpha")
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(raw)["error"]["code"], "OWNER_AUTH_REQUIRED")
        owner_hdr = {"Tailscale-User-Login": "owner@tailnet.local"}
        code, raw = _http_request(f"{self.ui_url}/dash", headers=owner_hdr)
        self.assertEqual(code, 200)
        self.assertIn("Docs Hub", raw)
        self.assertIn("alpha", raw)
        code, raw = _http_request(f"{self.ui_url}/dash/alpha", headers=owner_hdr)
        self.assertEqual(code, 200)
        self.assertIn("개요 · Overview", raw)
        self.assertIn("지식 그래프 · Graph", raw)

    def test_owner_approval_ui_revoke_and_direct_provision_retire(self) -> None:
        bot_auth = {"Authorization": f"Bearer {self.env.bot_token}"}
        # 1. Bot blocked on _private and receives request_id
        code, raw = _http_request(
            f"{self.api_url}/api/v1/tools/docs_read",
            method="POST",
            headers=bot_auth,
            json_body={"target": "_private", "path": "memo.md"},
        )
        self.assertEqual(code, 403)
        req_id = json.loads(raw)["error"]["extra"]["request_id"]

        # 2. Agent Bearer token rejected on Owner UI GET and POST
        code, _ = _http_request(f"{self.ui_url}/approve/{req_id}", headers=bot_auth)
        self.assertEqual(code, 403)

        # 3. Owner views HTML UI with duration buttons and Revoke UI
        owner_hdr = {"Tailscale-User-Login": "owner@tailnet.local"}
        code, html_body = _http_request(f"{self.ui_url}/approve/{req_id}", headers=owner_hdr)
        self.assertEqual(code, 200)
        self.assertIn("1시간", html_body)
        self.assertIn("3일", html_body)
        self.assertIn("Revoke", html_body)

        # 4. Owner submits Passkey assertion for 24h grant
        req = self.env.state_store.get_request(req_id)
        assert req is not None
        assertion = self.env.sig_verifier.sign(req.challenge)
        code, raw = _http_request(
            f"{self.ui_url}/approve/{req_id}",
            method="POST",
            headers=owner_hdr,
            form_body={"challenge": req.challenge, "assertion": assertion, "duration": "24h"},
        )
        self.assertEqual(code, 200)
        grant_id = json.loads(raw)["data"]["grant_id"]

        # 5. Bot can now read private memo
        code, raw = _http_request(
            f"{self.api_url}/api/v1/tools/docs_read",
            method="POST",
            headers=bot_auth,
            json_body={"target": "_private", "path": "memo.md"},
        )
        self.assertEqual(code, 200)
        self.assertIn("Owner Private Memo", json.loads(raw)["data"]["body"])

        # 6. Owner revokes grant via 1-click Revoke endpoint -> bot immediately blocked
        _, ch_raw = _http_request(
            f"{self.ui_url}/approve/challenge?purpose=revoke:{grant_id}", headers=owner_hdr
        )
        rev_ch = json.loads(ch_raw)["data"]["challenge"]
        code, _ = _http_request(
            f"{self.ui_url}/approve/grants/{grant_id}/revoke",
            method="POST",
            headers=owner_hdr,
            json_body={"challenge": rev_ch, "assertion": self.env.sig_verifier.sign(rev_ch)},
        )
        self.assertEqual(code, 200)
        code, _ = _http_request(
            f"{self.api_url}/api/v1/tools/docs_read",
            method="POST",
            headers=bot_auth,
            json_body={"target": "_private", "path": "memo.md"},
        )
        self.assertEqual(code, 403)

        # 7. Owner directly provisions & retires a project
        _, ch_raw = _http_request(
            f"{self.ui_url}/approve/challenge?purpose=admin:provision", headers=owner_hdr
        )
        prov_ch = json.loads(ch_raw)["data"]["challenge"]
        code, prov_raw = _http_request(
            f"{self.ui_url}/approve/admin/projects/provision",
            method="POST",
            headers=owner_hdr,
            json_body={
                "challenge": prov_ch,
                "assertion": self.env.sig_verifier.sign(prov_ch),
                "project": "newproj",
                "owner_scope": "personal",
                "parent_project": "alpha",
                "depends_on": ["nas"],
            },
        )
        self.assertEqual(code, 201)
        new_token = json.loads(prov_raw)["data"]["token"]
        self.assertEqual(self.env.storage.list_files("projects/newproj"), [])
        self.env.storage.create_text("projects/newproj/note.md", "# Hello")
        self.assertIsNotNone(self.env.tokens.authenticate(new_token))

        _, ch_raw = _http_request(
            f"{self.ui_url}/approve/challenge?purpose=admin:retire", headers=owner_hdr
        )
        ret_ch = json.loads(ch_raw)["data"]["challenge"]
        code, ret_raw = _http_request(
            f"{self.ui_url}/approve/admin/projects/newproj/retire",
            method="POST",
            headers=owner_hdr,
            json_body={"challenge": ret_ch, "assertion": self.env.sig_verifier.sign(ret_ch)},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(ret_raw)["data"]["revoked_tokens"], 1)
        self.assertIsNone(self.env.tokens.authenticate(new_token))
        self.assertTrue(self.env.storage.exists("_archive/newproj/note.md"))


if __name__ == "__main__":
    unittest.main()
