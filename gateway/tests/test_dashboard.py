"""Tests for Owner /dash Dashboard, Color-Coded Knowledge Graph, and Asset Preview."""

from __future__ import annotations

import http.client
import json
import threading
import unittest
from typing import Any
from urllib.parse import urlparse

from docs_gateway.core.registry import ProjectRecord
from docs_gateway.server.approval_ui import create_owner_ui_server
from docs_gateway.server.dashboard_html import safe_json_for_script
from tests.helpers import GatewayTestEnv

OWNER_HDR = {"Tailscale-User-Login": "owner@tailnet.local"}
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
HTML_BYTES = b"<!doctype html><html><body><script>alert('x')</script><p>Preview</p></body></html>"
HWPX_BYTES = b"PK\x03\x04" + b"\x14\x00" * 10


def _raw_http(
    base_url: str, path: str, *, method: str = "GET", headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, body
    finally:
        conn.close()


class TestOwnerDashboard(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=False, enable_siyuan=True)
        self.env.registry.register(
            ProjectRecord("curator", "_bots/curator", "system", "bot", "bot", None, [], visibility="shared"),
            persist=False,
        )
        self.env.registry.register(
            ProjectRecord("vault-x", "clients/vault-x", "external", "project", "secret", None, [], visibility="full_isolated"),
            persist=False,
        )
        self._seed_alpha()
        self.ui_server = create_owner_ui_server(self.env.service, host="127.0.0.1", port=0)
        self.ui_url = f"http://127.0.0.1:{self.ui_server.server_address[1]}"
        self.t_ui = threading.Thread(target=self.ui_server.serve_forever, daemon=True)
        self.t_ui.start()

    def tearDown(self) -> None:
        self.ui_server.shutdown()
        self.ui_server.server_close()
        self.env.cleanup()

    def _seed_alpha(self) -> None:
        self.env.registry.get("alpha").overview = "guides/intro.md"
        st = self.env.storage
        st.write_text(
            "projects/alpha/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: guide\ntags: [core]\n---\n"
            "# Alpha Guide <script>alert(1)</script> </script><img src=x onerror=alert(1)>\n\nSee [[wiki://projects/alpha/records/decisions]] and wiki-asset://alpha/diagram.png.\n",
        )
        st.write_text(
            "projects/alpha/records/decisions.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: decision\n---\n# Architecture Decision\n\nChosen Option B.\n",
        )
        st.write_text(
            "projects/alpha/notes/plan.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\n---\n# Build Plan\n\nSteps.\n",
        )
        st.write_text(
            "projects/alpha/knowledge/concept_hub.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\nconfidence: canonical\n"
            "tags: [wiki, graph]\nsources: [wiki://projects/alpha/guides/intro]\n"
            "summary: Core hub concept\n---\n# Hub Concept\n\nOverview.\n",
        )
        st.write_text(
            "projects/alpha/knowledge/entity_nas.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: entity\nconfidence: verified\n"
            "sources: [wiki://projects/alpha/guides/intro]\n---\n# NAS Entity\n\nHost specs.\n",
        )
        st.write_text(
            "projects/alpha/knowledge/knowhow_deploy.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: knowhow\nconfidence: draft\n"
            "tags: [deploy]\nsources: [wiki://projects/alpha/guides/intro, wiki-asset://alpha/diagram.png]\n"
            "---\n# Deploy <script>alert(1)</script> Knowhow\n\n## Situation\nNeed zero-touch deploy.\n"
            "## Goal\nKeep live untouched.\n## Method\nUse git worktree.\n## Outcome\nClean tests.\n## Sources\n- guide\n",
        )
        st.write_text(
            "projects/alpha/legacy/old_spec.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: guide\nlifecycle: legacy\n---\n# Old Spec\n\nDeprecated.\n",
        )
        alpha_rec = self.env.registry.get("alpha")
        assert alpha_rec is not None
        self.env.service.assets.upload(alpha_rec, "diagram.png", PNG_BYTES, uploaded_by="owner")
        self.env.service.assets.upload(alpha_rec, "report.pdf", PDF_BYTES, uploaded_by="owner")
        self.env.service.assets.upload(alpha_rec, "page.html", HTML_BYTES, uploaded_by="owner")
        self.env.service.assets.upload(alpha_rec, "contract.hwpx", HWPX_BYTES, uploaded_by="owner")
        self.env.service.assets.upload(alpha_rec, "한글보고서.hwpx", HWPX_BYTES, uploaded_by="owner")
        if self.env.siyuan_sync is not None:
            self.env.siyuan_sync.sync_track_a_to_siyuan("projects/alpha/guides/intro.md")
        self.env.indexer.rebuild_index()

    def test_unauthenticated_and_wrong_user_rejected_with_403_on_all_dash_routes(self) -> None:
        routes = [
            "/dash",
            "/dash/",
            "/dash/alpha",
            "/dash/api/overview",
            "/dash/api/projects/alpha/detail",
            "/dash/api/projects/alpha/graph",
            "/dash/api/projects/alpha/assets/diagram.png",
        ]
        bad_headers = [
            {},
            {"Tailscale-User-Login": "intruder@tailnet.local"},
            {"Authorization": f"Bearer {self.env.bot_token}", "Tailscale-User-Login": "owner@tailnet.local"},
        ]
        for path in routes:
            for hdrs in bad_headers:
                code, resp_hdrs, body = _raw_http(self.ui_url, path, headers=hdrs)
                self.assertEqual(code, 403, f"Expected 403 on {path} with {hdrs}")
                payload = json.loads(body.decode("utf-8"))
                self.assertEqual(payload["error"]["code"], "OWNER_AUTH_REQUIRED")
                self.assertEqual(resp_hdrs.get("x-content-type-options"), "nosniff")
                self.assertNotIn(b"vault-x", body)
                self.assertNotIn(b"corp-isolated-a", body)
                self.assertNotIn(PNG_BYTES, body)

    def test_fleet_overview_html_and_api_headers_badges_and_health(self) -> None:
        code, hdrs, body = _raw_http(self.ui_url, "/dash", headers=OWNER_HDR)
        self.assertEqual(code, 200)
        text = body.decode("utf-8")
        self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))
        self.assertIn("frame-ancestors 'none'", hdrs.get("content-security-policy", ""))
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        for expected in ("alpha", "curator", "corp-isolated-a", "vault-x", "isolated", "full_isolated", "SiYuan queue", "docs-hub.v1"):
            self.assertIn(expected, text)
        self.assertNotIn("legacy-archive", text)

        code, _, raw = _raw_http(self.ui_url, "/dash/api/overview", headers=OWNER_HDR)
        self.assertEqual(code, 200)
        data = json.loads(raw.decode("utf-8"))["data"]
        self.assertEqual(data["health"]["schema_version"], "docs-hub.v1")
        self.assertEqual(data["health"]["supported_schemas"], ["docs-hub.v1"])
        self.assertIn("siyuan_queue", data["health"])
        by_name = {p["project"]: p for p in data["projects"]}
        self.assertEqual(by_name["alpha"]["knowledge_count"], 3)
        self.assertEqual(by_name["alpha"]["asset_count"], 5)
        self.assertEqual(by_name["vault-x"]["visibility"], "full_isolated")

    def test_project_detail_html_four_tabs_xss_escaping_and_unknown_404(self) -> None:
        code, hdrs, body = _raw_http(self.ui_url, "/dash/alpha", headers=OWNER_HDR)
        self.assertEqual(code, 200)
        html_text = body.decode("utf-8")
        self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))
        for token in (
            "개요 · Overview", "지식 · Akashic", "첨부 원본 · Assets", "지식 그래프 · Graph",
            "data-filter-type='knowhow'", "data-filter-conf='canonical'",
            "diagram.png", "report.pdf", "page.html", "contract.hwpx",
            "sandbox", "toggle-legacy", "toggle-assets",
        ):
            self.assertIn(token, html_text)
        # XSS payloads MUST be escaped, never injected raw
        self.assertNotIn("<script>alert(1)</script>", html_text)
        self.assertNotIn("<img src=x onerror=alert(1)>", html_text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)
        self.assertEqual(safe_json_for_script({"x": "</script>"}), '{"x": "\\u003c/script>"}')
        self.assertEqual(safe_json_for_script({"x": "<!--comment-->"}), '{"x": "\\u003c!--comment-->"}')
        self.assertEqual(json.loads(safe_json_for_script({"x": "<!--</script>"})), {"x": "<!--</script>"})
        self.assertIn("if (!res.ok)", html_text)

        code, _, raw = _raw_http(self.ui_url, "/dash/api/projects/alpha/detail", headers=OWNER_HDR)
        self.assertEqual(code, 200)
        detail = json.loads(raw.decode("utf-8"))["data"]
        self.assertTrue(detail["overview"]["exists"])
        self.assertEqual(len(detail["knowledge_nodes"]), 3)
        self.assertEqual(len(detail["assets"]), 5)

        for missing in ("/dash/no-such-project", "/dash/api", "/dash/api/projects/no-such-project/detail", "/dash/api/projects/no-such-project/graph"):
            code, _, _ = _raw_http(self.ui_url, missing, headers=OWNER_HDR)
            self.assertEqual(code, 404)

    def test_graph_api_colors_edges_toggles_and_backward_compatible_docs_graph(self) -> None:
        code, _, raw = _raw_http(self.ui_url, "/dash/api/projects/alpha/graph", headers=OWNER_HDR)
        self.assertEqual(code, 200)
        g = json.loads(raw.decode("utf-8"))["data"]
        nodes_by_id = {n["id"]: n for n in g["nodes"]}
        self.assertEqual(nodes_by_id["projects/alpha/guides/intro.md"]["color"], "#2563EB")
        self.assertTrue(nodes_by_id["projects/alpha/guides/intro.md"]["siyuan_doc_id"])
        self.assertEqual(nodes_by_id["projects/alpha/records/decisions.md"]["color"], "#EA580C")
        self.assertEqual(nodes_by_id["projects/alpha/notes/plan.md"]["color"], "#0284C7")
        self.assertEqual(nodes_by_id["projects/alpha/knowledge/concept_hub.md"]["color"], "#1D4ED8")
        self.assertEqual(nodes_by_id["projects/alpha/knowledge/concept_hub.md"]["confidence"], "canonical")
        self.assertEqual(nodes_by_id["projects/alpha/knowledge/entity_nas.md"]["color"], "#16A34A")
        self.assertEqual(nodes_by_id["projects/alpha/knowledge/knowhow_deploy.md"]["color"], "#7C3AED")
        self.assertEqual(nodes_by_id["projects/alpha/_assets/diagram.png"]["color"], "#DB2777")
        self.assertNotIn("projects/alpha/legacy/old_spec.md", nodes_by_id)
        edge_kinds = {(e["source"], e["target"], e["kind"]) for e in g["edges"]}
        self.assertIn(("projects/alpha/guides/intro.md", "projects/alpha/records/decisions.md", "wiki"), edge_kinds)
        self.assertIn(("projects/alpha/guides/intro.md", "projects/alpha/_assets/diagram.png", "asset"), edge_kinds)
        self.assertIn(("projects/alpha/knowledge/knowhow_deploy.md", "projects/alpha/_assets/diagram.png", "asset"), edge_kinds)

        code, _, raw = _raw_http(
            self.ui_url,
            "/dash/api/projects/alpha/graph?include_legacy=1&include_assets=0",
            headers=OWNER_HDR,
        )
        self.assertEqual(code, 200)
        g2 = json.loads(raw.decode("utf-8"))["data"]
        n2 = {n["id"]: n for n in g2["nodes"]}
        self.assertEqual(n2["projects/alpha/legacy/old_spec.md"]["color"], "#CBD5E1")
        self.assertTrue(n2["projects/alpha/legacy/old_spec.md"]["dashed"])
        self.assertNotIn("projects/alpha/_assets/diagram.png", n2)
        self.assertFalse(any(e["kind"] == "asset" for e in g2["edges"]))

        # Backward-compatible docs_graph tool + optional enriched=True
        resp_plain = self.env.service.docs_graph(self.env.alpha_principal, {"project": "alpha"})
        self.assertTrue(resp_plain.ok)
        self.assertIn("projects", resp_plain.data)
        self.assertNotIn("enriched", resp_plain.data)
        resp_rich = self.env.service.docs_graph(self.env.alpha_principal, {"project": "alpha", "enriched": True})
        self.assertTrue(resp_rich.ok)
        self.assertEqual(resp_rich.data["enriched"]["project"], "alpha")

    def test_owner_asset_streaming_headers_and_path_traversal_blocked(self) -> None:
        cases: list[tuple[str, bytes, str, str | None]] = [
            ("diagram.png", PNG_BYTES, "inline", None),
            ("report.pdf", PDF_BYTES, "inline", None),
            ("page.html", HTML_BYTES, "attachment", "sandbox"),
            ("contract.hwpx", HWPX_BYTES, "attachment", None),
            ("%ED%95%9C%EA%B8%80%EB%B3%B4%EA%B3%A0%EC%84%9C.hwpx", HWPX_BYTES, "attachment", None),
        ]
        for fname, expected_bytes, disp, expected_csp in cases:
            code, hdrs, body = _raw_http(self.ui_url, f"/dash/api/projects/alpha/assets/{fname}", headers=OWNER_HDR)
            self.assertEqual(code, 200, fname)
            self.assertEqual(body, expected_bytes)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertTrue(hdrs.get("content-disposition", "").startswith(disp), (fname, hdrs))
            if expected_csp:
                self.assertEqual(hdrs.get("content-security-policy"), expected_csp)

        for traversal in (
            "/dash/api/projects/alpha/assets/..%2Fguides%2Fintro.md",
            "/dash/api/projects/alpha/assets/../guides/intro.md",
            "/dash/api/projects/alpha/assets/%2e%2e/secret.txt",
            "/dash/api/projects/alpha/assets/missing.png",
        ):
            code, _, body = _raw_http(self.ui_url, traversal, headers=OWNER_HDR)
            self.assertIn(code, (400, 404), traversal)
            self.assertNotIn(b"Alpha Guide <script>alert(1)</script> </script><img src=x onerror=alert(1)>", body)

    def test_chunked_dashboard_asset_stream_and_korean_anchor_graph_edges(self) -> None:
        # Multi-chunk (>150KB) asset streamed via /dash/api/projects/alpha/assets/...
        alpha_rec = self.env.registry.get("alpha")
        assert alpha_rec is not None
        large_png = PNG_BYTES + (b"\x77" * (160 * 1024))
        self.env.service.assets.upload(alpha_rec, "large.png", large_png, uploaded_by="owner")
        code, hdrs, body = _raw_http(self.ui_url, "/dash/api/projects/alpha/assets/large.png", headers=OWNER_HDR)
        self.assertEqual(code, 200)
        self.assertEqual(int(hdrs["content-length"]), len(large_png))
        self.assertEqual(body, large_png)

        # Korean wiki:// target with #anchor creates edge in color-coded graph
        self.env.storage.write_text(
            "projects/alpha/notes/한글설계.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\n---\n# 한글 설계\n\n내용.\n",
        )
        self.env.storage.write_text(
            "projects/alpha/notes/링크문서.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\n---\n"
            "# 링크 문서\n\n참고: wiki://projects/alpha/notes/한글설계#섹션1\n",
        )
        code_g, _, raw_g = _raw_http(self.ui_url, "/dash/api/projects/alpha/graph", headers=OWNER_HDR)
        self.assertEqual(code_g, 200)
        edges = {(e["source"], e["target"], e["kind"]) for e in json.loads(raw_g.decode("utf-8"))["data"]["edges"]}
        self.assertIn(
            ("projects/alpha/notes/링크문서.md", "projects/alpha/notes/한글설계.md", "wiki"),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
