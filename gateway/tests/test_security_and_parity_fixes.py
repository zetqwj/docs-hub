"""Regression tests covering all P0, P1, and P2 security & contract-parity fixes."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.guards.base import GuardContext, GuardDecision, GuardRequest
from docs_gateway.guards.chain import GuardChain
from docs_gateway.server.approval_ui import create_owner_ui_server
from docs_gateway.server.http_app import create_agent_api_server
from docs_gateway.server.main import build_service_from_env, read_secret_env
from tests.helpers import GatewayTestEnv
from tests.test_http_servers import _http_request


class TestP0AndP1Fixes(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True)
        self.env.storage.write_text(
            "projects/alpha/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: guide\n"
            "depends_on: [infra, nas]\n---\n# Alpha Base\n",
        )
        self.env.storage.write_text(
            "clients/corp-isolated-a/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: corp-isolated-a\nvisibility: isolated\ndoc_type: guide\n---\n# IsolatedA\n",
        )
        self.env.storage.write_text(
            "projects/alpha/notes/secret_never.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\nai_policy: NEVER-AI\ndoc_type: workspace\n---\n"
            "Links to [[wiki://projects/alpha/guides/intro]].\n",
        )
        self.env.storage.write_text(
            "projects/alpha/notes/links_to_never.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\n---\n"
            "Points to [[wiki://projects/alpha/notes/secret_never]].\n",
        )
        self.env.storage.write_text(
            "projects/alpha/legacy/old_doc.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\nlifecycle: legacy\ndoc_type: workspace\n---\n# Old\n",
        )
        self.env.storage.write_text(
            "_private/diary.md",
            "---\nschema_version: docs-hub.v1\ndoc_type: private\n---\n# PrivateSearchNeedle\n",
        )
        self.env.indexer.rebuild_index()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_env_secret_files_approval_url_parity_and_healthcheck(self) -> None:
        dockerfile_text = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("HEALTHCHECK", dockerfile_text)
        self.assertIn("127.0.0.1:8780/healthz", dockerfile_text)

        with tempfile.TemporaryDirectory() as tmp:
            sec_file = Path(tmp) / "owner_secret"
            sec_file.write_text("  my-file-secret  \n", encoding="utf-8")
            sy_file = Path(tmp) / "siyuan_token"
            sy_file.write_text("siyuan-tok-123\n", encoding="utf-8")
            env_patch = {
                "DOCS_ROOT": str(Path(tmp) / "docs"),
                "STATE_DIR": str(Path(tmp) / "state"),
                "APPROVAL_BASE_URL": "https://docs-hub.custom.ts.net",
                "OWNER_TAILSCALE_LOGINS": "alice@example.ts.net",
                "OWNER_CHALLENGE_SECRET_FILE": str(sec_file),
                "SIYUAN_ENABLED": "true",
                "SIYUAN_URL": "http://127.0.0.1:6806",
                "SIYUAN_TOKEN_FILE": str(sy_file),
                "GIT_AUTO_COMMIT": "false",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                self.assertEqual(read_secret_env("OWNER_CHALLENGE_SECRET", "OWNER_CHALLENGE_SECRET_FILE"), "my-file-secret")
                svc = build_service_from_env()
                self.assertIsNotNone(svc.siyuan_sync)
                bot = Principal("bot:curator", "bot")
                req_res = svc.wiki_request_access(bot, {"reason": "test"})
                read_res = svc.docs_read(bot, {"target": "_private", "path": "note.md"})
                self.assertTrue(req_res.data["approval_url"].startswith("https://docs-hub.custom.ts.net/approve/"))
                self.assertTrue(read_res.extra["approval_url"].startswith("https://docs-hub.custom.ts.net/approve/"))

    def test_search_depends_on_list_scope_and_graph_dict_filter_plus_http_500(self) -> None:
        svc = self.env.service
        res = svc.docs_search(
            self.env.alpha_principal,
            {"query": "Alpha Base", "scope": "current", "project": "alpha", "depends_on": ["infra", "nas"]},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["count"], 1)

        res_miss = svc.docs_search(
            self.env.alpha_principal,
            {"query": "Alpha Base", "scope": "current", "project": "alpha", "depends_on": ["infra", "nonexistent"]},
        )
        self.assertEqual(res_miss.status_code, 200)
        self.assertEqual(res_miss.data["count"], 0)

        res_all = svc.docs_search(self.env.alpha_principal, {"query": "Alpha", "scope": "all"})
        self.assertEqual(res_all.status_code, 200)
        self.assertGreaterEqual(res_all.data["count"], 1)

        g_dict = svc.docs_graph(self.env.alpha_principal, {"filter": {"owner_scope": "personal"}})
        self.assertEqual(g_dict.status_code, 200)
        self.assertTrue(all(p["owner_scope"] == "personal" for p in g_dict.data["projects"]))

        # Verify http_app catches unexpected exceptions with clean JSON 500
        api = create_agent_api_server(svc, host="127.0.0.1", port=0)
        t = threading.Thread(target=api.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{api.server_address[1]}/api/v1/tools/docs_search"
            with mock.patch.object(svc, "dispatch_tool", side_effect=RuntimeError("db_secret_leak")):
                code, raw = _http_request(
                    url,
                    method="POST",
                    headers={"Authorization": f"Bearer {self.env.alpha_token}"},
                    json_body={"query": "boom"},
                )
            self.assertEqual(code, 500)
            body = json.loads(raw)
            self.assertEqual(body["error"]["code"], "INTERNAL_ERROR")
            self.assertNotIn("db_secret_leak", raw)
        finally:
            api.shutdown()
            api.server_close()

    def test_unscoped_doc_lint_run_hides_isolated_and_infra_from_project_tier(self) -> None:
        res = self.env.service.doc_lint_run(self.env.peer_principal, {})
        self.assertEqual(res.status_code, 200)
        reported = {r["project"] for r in res.data["reports"]}
        self.assertNotIn("corp-isolated-a", reported)
        self.assertNotIn("hub-ops", reported)
        self.assertIn("peer", reported)


    def test_same_group_parent_child_rbac_and_dedicated_group_session(self) -> None:
        # Register project-alpha (parent) & project-alpha-sub (child) sharing project_group="project-alpha"
        self.env.registry.register(
            ProjectRecord("project-alpha", "projects/project-alpha", "personal", "project", "project-alpha", None)
        )
        self.env.registry.register(
            ProjectRecord("project-alpha-sub", "projects/project-alpha-sub", "personal", "project", "project-alpha", "project-alpha")
        )
        self.env.storage.write_text("projects/project-alpha/guides/intro.md", "# Parent\n")
        self.env.storage.write_text("projects/project-alpha-sub/guides/intro.md", "# Child\n")

        parent_p = Principal("project:project-alpha", "project", "project-alpha", "project-alpha")
        child_p = Principal("project:project-alpha-sub", "project", "project-alpha-sub", "project-alpha")
        group_p = Principal("group:project-alpha", "project", None, "project-alpha")

        # Parent -> child: create allowed, update 403 DOWNSTREAM_MODIFY_FORBIDDEN
        self.assertEqual(
            self.env.service.docs_create(
                parent_p, {"target": "project-alpha-sub", "path": "notes/from_parent.md", "markdown": "# OK\n"}
            ).status_code,
            201,
        )
        p_upd = self.env.service.docs_update(
            parent_p, {"target": "project-alpha-sub", "path": "guides/intro.md", "markdown": "# Bad\n"}
        )
        self.assertEqual(p_upd.status_code, 403)
        self.assertEqual(p_upd.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

        # Child -> parent: read allowed, update 403 PEER_WRITE_FORBIDDEN
        self.assertEqual(
            self.env.service.docs_read(child_p, {"target": "project-alpha", "path": "guides/intro.md"}).status_code,
            200,
        )
        c_upd = self.env.service.docs_update(
            child_p, {"target": "project-alpha", "path": "guides/intro.md", "markdown": "# Overwrite\n"}
        )
        self.assertEqual(c_upd.status_code, 403)
        self.assertEqual(c_upd.error_code, "PEER_WRITE_FORBIDDEN")

        # Dedicated group session (project=None, project_group="project-alpha") can modify both
        self.assertEqual(
            self.env.service.docs_update(
                group_p, {"target": "project-alpha-sub", "path": "guides/intro.md", "markdown": "# Group OK\n"}
            ).status_code,
            200,
        )

    def test_system_map_excludes_isolated_and_graph_indexer_strip_never_ai(self) -> None:
        sysmap = self.env.indexer.generate_system_map()
        self.assertNotIn("corp-isolated-a", sysmap.raw)
        self.assertIn("alpha", sysmap.raw)

        # never-ai document must NOT exist in docs_fts or docs_links at all
        g = self.env.service.docs_graph(self.env.bot_principal, {})
        for link in g.data["backlinks"]:
            self.assertNotIn("secret_never", link["source"])
            self.assertNotIn("secret_never", link["target_path"])

    def test_owner_ui_get_auth_dashboard_and_non_empty_revoke_form(self) -> None:
        ui = create_owner_ui_server(self.env.service, host="127.0.0.1", port=0)
        t = threading.Thread(target=ui.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{ui.server_address[1]}"
        owner_hdr = {"Tailscale-User-Login": "owner@tailnet.local"}
        try:
            req = self.env.state_store.create_request("bot:curator", "Review note", requested_duration="3d")
            self.env.state_store.approve_request(req.request_id, 3600, "owner@tailnet.local")

            # Unauthenticated GETs rejected with 403
            for path in ("/approve", "/approve/grants", "/approve/challenge", f"/approve/{req.request_id}", "/dash"):
                code, _ = _http_request(f"{base}{path}")
                self.assertEqual(code, 403, f"Expected 403 without owner header on {path}")

            # Authenticated GET /approve dashboard renders WebAuthn hook and non-empty revoke form
            code, dash_html = _http_request(f"{base}/approve", headers=owner_hdr)
            self.assertEqual(code, 200)
            self.assertIn("navigator.credentials.get", dash_html)
            self.assertIn("/approve/grants/", dash_html)
            self.assertNotIn("name='assertion' value=''", dash_html)
        finally:
            ui.shutdown()
            ui.server_close()


    def test_expected_sha256_tree_legacy_private_search_audit_and_duck_typing(self) -> None:
        svc = self.env.service
        doc = self.env.storage.read_document("projects/alpha/guides/intro.md")

        # expected_sha256 mismatch -> 409 SHA256_MISMATCH; match -> 200
        bad_upd = svc.docs_update(
            self.env.alpha_principal,
            {"target": "alpha", "path": "guides/intro.md", "markdown": "# v2\n", "expected_sha256": "deadbeef"},
        )
        self.assertEqual(bad_upd.status_code, 409)
        self.assertEqual(bad_upd.error_code, "SHA256_MISMATCH")

        ok_upd = svc.docs_update(
            self.env.alpha_principal,
            {"target": "alpha", "path": "guides/intro.md", "markdown": "# v2\n", "expected_sha256": doc.sha256},
        )
        self.assertEqual(ok_upd.status_code, 200)

        # docs_tree excludes legacy by default, includes with include_legacy=True
        t_default = svc.docs_tree(self.env.alpha_principal, {"target": "alpha"})
        self.assertFalse(any("legacy" in f for f in t_default.data["files"]))
        t_inc = svc.docs_tree(self.env.alpha_principal, {"target": "alpha", "include_legacy": True})
        self.assertTrue(any("legacy" in f for f in t_inc.data["files"]))

        # requested_duration hint stored on wiki_request_access
        w_req = svc.wiki_request_access(
            self.env.bot_principal, {"reason": "Need memo", "requested_duration": "3d"}
        )
        self.assertEqual(w_req.data["requested_duration"], "3d")

        # private search hits audited for authorized bot
        svc.owner_approve_request(w_req.data["request_id"], owner_identity="owner@tailnet.local", preset="1h")
        p_search = svc.docs_search(self.env.bot_principal, {"query": "PrivateSearchNeedle"})
        self.assertEqual(p_search.data["count"], 1)
        audit_events = [a["event"] for a in self.env.state_store.list_audit_log(limit=20)]
        self.assertIn("private_search_hits", audit_events)

        # duck-typed custom guard_rbac honored by visibility_filter()
        class CustomDuckRBAC:
            name = "guard_rbac"

            def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
                return GuardDecision.ok()

            def is_doc_visible(self, principal: Principal, rel_path: str, meta: dict, registry: object) -> bool:
                return False

        duck_chain = GuardChain.from_config(
            {"order": ["guard_rbac"], "guards": {"guard_rbac": {"enabled": True}}},
            guard_registry={"guard_rbac": lambda _opts: CustomDuckRBAC()},
        )
        svc.guard_chain = duck_chain
        vis = svc.visibility_filter(self.env.alpha_principal)
        self.assertFalse(vis("projects/alpha/guides/intro.md", {}))


if __name__ == "__main__":
    unittest.main()
