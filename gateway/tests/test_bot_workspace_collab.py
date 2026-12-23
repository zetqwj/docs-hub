"""Tests for Docs Hub 0.2.0 Branch 1: Bot-Led Workspaces & allow_read_from Collaboration."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from docs_gateway.adapters.siyuan_assets import rewrite_asset_links_for_siyuan
from docs_gateway.adapters.system_map import render_system_map_markdown
from docs_gateway.core.auth import Principal
from docs_gateway.core.inbox import InboxStore
from docs_gateway.core.provisioning import provision_project
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry, RegistryError
from docs_gateway.guards.rbac import can_read_project
from docs_gateway.guards.rbac_policy import is_lead_bot
from docs_gateway.server.approval_ui import create_owner_ui_server
from docs_gateway.service_inbox import handle_inbox_download_stream
from tests.helpers import GatewayTestEnv

OWNER_HDR = {"Tailscale-User-Login": "owner@tailnet.local"}


def _raw_http(base_url: str, path: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(f"{base_url}{path}", headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read().decode("utf-8")
        finally:
            err.close()


def _md(project: str, doc_type: str, title: str, body: str, *, visibility: str = "shared") -> str:
    return (
        "---\n"
        "schema_version: docs-hub.v1\n"
        f"project: {project}\n"
        f"doc_type: {doc_type}\n"
        f"visibility: {visibility}\n"
        "lifecycle: active\n"
        "---\n\n"
        f"# {title}\n\n"
        f"{body}\n"
    )


def _knowhow_md(project: str, title: str, *, visibility: str = "isolated") -> str:
    return (
        "---\n"
        "schema_version: docs-hub.v1\n"
        f"project: {project}\n"
        "doc_type: knowhow\n"
        f"visibility: {visibility}\n"
        "lifecycle: active\n"
        "confidence: verified\n"
        "summary: Reusable collaboration pattern\n"
        "tags: [collab, upstream]\n"
        f"sources: [wiki://clients/{project}/notes/spec]\n"
        "updated: 2026-12-13\n"
        "---\n\n"
        f"# {title}\n\n"
        "## Situation\nNeed shared context.\n\n"
        "## Goal\nRead upstream cleanly.\n\n"
        "## Method\nUse allow_read_from.\n\n"
        "## Outcome\nRead-only access verified.\n\n"
        f"## Sources\n- wiki://clients/{project}/notes/spec\n"
    )


class BotWorkspaceAndCollabTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(enable_siyuan=True)
        self.inbox_root = self.env.root / "inbox"
        self.inbox_root.mkdir(parents=True, exist_ok=True)
        self.env.service.inbox = InboxStore(self.inbox_root)

        self.helper_a_bot = Principal("bot:assistant-a", "bot")
        self.helper_b_bot = Principal("bot:assistant-b", "bot")

        # Bot-led workspace (isolated on runtime-node-a)
        self.env.registry.register(
            ProjectRecord(
                "bot-lab",
                "projects/bot-lab",
                "personal",
                "project",
                "bot-lab",
                None,
                ["alpha"],
                visibility="isolated",
                schema_version="docs-hub.v1",
                lead_bot="bot:assistant-a",
                host_id="runtime-node-a",
            )
        )
        # Full-isolated project (lead_bot on full_isolated is rejected at registration time)
        self.env.registry.register(
            ProjectRecord(
                "vault-secret",
                "clients/vault-secret",
                "external",
                "project",
                "vault-secret",
                None,
                [],
                visibility="full_isolated",
                schema_version="docs-hub.v1",
            )
        )
        # Upstream & Downstream isolated collaboration pair
        self.env.registry.register(
            ProjectRecord(
                "iso-up",
                "clients/iso-up",
                "external",
                "project",
                "corp-a",
                None,
                [],
                visibility="isolated",
                schema_version="docs-hub.v1",
                inbox_nas_path=str(self.inbox_root / "iso-up"),
            )
        )
        self.env.registry.register(
            ProjectRecord(
                "iso-down",
                "clients/iso-down",
                "external",
                "project",
                "corp-b",
                None,
                ["iso-up"],
                visibility="isolated",
                schema_version="docs-hub.v1",
                allow_read_from=("iso-up",),
            )
        )
        self.env.registry.register(
            ProjectRecord(
                "iso-third",
                "clients/iso-third",
                "external",
                "project",
                "corp-c",
                None,
                [],
                visibility="isolated",
                schema_version="docs-hub.v1",
            )
        )
        # Shared upstream/downstream pair for SYSTEM_MAP & /dash tests
        self.env.registry.register(
            ProjectRecord(
                "shared-up",
                "projects/shared-up",
                "personal",
                "project",
                "shared-flow",
                None,
                [],
                visibility="shared",
                schema_version="docs-hub.v1",
            )
        )
        self.env.registry.register(
            ProjectRecord(
                "shared-down",
                "projects/shared-down",
                "personal",
                "project",
                "shared-flow",
                None,
                ["shared-up", "iso-up", "vault-secret"],
                visibility="shared",
                schema_version="docs-hub.v1",
                host_id="workstation-a",
            )
        )

        self.iso_up_principal = Principal("project:iso-up", "project", "iso-up", "corp-a")
        self.iso_down_principal = Principal("project:iso-down", "project", "iso-down", "corp-b")
        self.iso_third_principal = Principal("project:iso-third", "project", "iso-third", "corp-c")

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_registry_backward_compat_and_validation(self) -> None:
        # Backward-compat load without new fields
        legacy_path = self.env.state_dir / "legacy_projects.json"
        legacy_path.write_text(
            json.dumps(
                {
                    "schema_version": "docs-hub-registry.v1",
                    "projects": [
                        {"project": "old-p", "root_path": "projects/old-p", "visibility": "shared"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        loaded = ProjectRegistry.load(legacy_path)
        rec = loaded.get("old-p")
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertIsNone(rec.lead_bot)
        self.assertEqual(rec.allow_read_from, ())
        self.assertIsNone(rec.host_id)

        # Roundtrip save & load with new fields
        self.env.registry.save()
        reloaded = ProjectRegistry.load(self.env.state_dir / "projects.json")
        lab = reloaded.get("bot-lab")
        down = reloaded.get("iso-down")
        assert lab is not None and down is not None
        self.assertEqual(lab.lead_bot, "bot:assistant-a")
        self.assertEqual(lab.host_id, "runtime-node-a")
        self.assertEqual(down.allow_read_from, ("iso-up",))

        # Validation failures
        with self.assertRaises(RegistryError):
            ProjectRegistry([ProjectRecord("bad-lead", "projects/bad-lead", lead_bot="project:alpha")])
        with self.assertRaises(RegistryError):
            ProjectRegistry([ProjectRecord("bad-lead2", "projects/bad-lead2", lead_bot="bot:")])
        with self.assertRaises(RegistryError):
            ProjectRegistry([ProjectRecord("self-ref", "projects/self-ref", allow_read_from=("self-ref",))])
        with self.assertRaises(RegistryError):
            ProjectRegistry([ProjectRecord("ghost-ref", "projects/ghost-ref", allow_read_from=("no-such-proj",))])
        with self.assertRaises(RegistryError):
            ProjectRegistry(
                [
                    ProjectRecord("v", "clients/v", visibility="full_isolated"),
                    ProjectRecord("reader", "clients/reader", visibility="isolated", allow_read_from=("v",)),
                ]
            )
        with self.assertRaises(RegistryError):
            ProjectRecord("str-allow", "projects/str-allow", allow_read_from="iso-up")  # type: ignore[arg-type]
        # reject lead_bot on full_isolated at registration & load time
        with self.assertRaises(RegistryError):
            ProjectRegistry(
                [ProjectRecord("fi-lead", "clients/fi-lead", visibility="full_isolated", lead_bot="bot:assistant-a")]
            )
        bad_fi_path = self.env.state_dir / "bad_fi_projects.json"
        bad_fi_path.write_text(
            json.dumps(
                {
                    "schema_version": "docs-hub-registry.v1",
                    "projects": [
                        {
                            "project": "fi-lead",
                            "root_path": "clients/fi-lead",
                            "visibility": "full_isolated",
                            "lead_bot": "bot:assistant-a",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(RegistryError):
            ProjectRegistry.load(bad_fi_path)
        # Runtime defense-in-depth: is_lead_bot still returns False for full_isolated
        self.assertFalse(
            is_lead_bot(
                self.helper_a_bot,
                ProjectRecord("fi-raw", "clients/fi-raw", visibility="full_isolated", lead_bot="bot:assistant-a"),
            )
        )
        # provisioning rejects bare string allow_read_from
        with self.assertRaises(ValueError):
            provision_project(
                storage=self.env.storage,
                registry=self.env.registry,
                indexer=self.env.indexer,
                tokens=self.env.tokens,
                spec={"project": "bad-prov", "allow_read_from": "iso-up"},
                clock=self.env.clock,
            )

    def test_lead_bot_delegation_and_guards(self) -> None:
        svc = self.env.service
        r_base = svc.docs_create(
            self.helper_a_bot,
            {"target": "bot-lab", "path": "guides/intro.md", "markdown": _md("bot-lab", "guide", "Bot Lab", "Init", visibility="isolated")},
        )
        self.assertEqual(r_base.status_code, 201, r_base.to_dict())

        r_head = svc.docs_create(
            self.helper_a_bot,
            {"target": "bot-lab", "path": "README.md", "markdown": _md("bot-lab", "overview", "Head", "", visibility="isolated")},
        )
        self.assertEqual(r_head.status_code, 201, r_head.to_dict())

        r_ws = svc.docs_create(
            self.helper_a_bot,
            {"target": "bot-lab", "path": "notes/plan.md", "markdown": _md("bot-lab", "workspace", "Plan", "Draft v1", visibility="isolated")},
        )
        self.assertEqual(r_ws.status_code, 201, r_ws.to_dict())
        sha = r_ws.data["sha256"]

        # Update & Patch by lead_bot -> 200
        r_upd = svc.docs_update(
            self.helper_a_bot,
            {"target": "bot-lab", "path": "notes/plan.md", "markdown": _md("bot-lab", "workspace", "Plan", "Draft v2", visibility="isolated"), "expected_sha256": sha},
        )
        self.assertEqual(r_upd.status_code, 200, r_upd.to_dict())

        r_patch = svc.docs_patch(
            self.helper_a_bot,
            {
                "target": "bot-lab",
                "path": "notes/plan.md",
                "expected_sha256": r_upd.data["sha256"],
                "old_text": "Draft v2",
                "new_text": "Draft v3",
            },
        )
        self.assertEqual(r_patch.status_code, 200, r_patch.to_dict())

        r_asset = svc.asset_upload(self.helper_a_bot, "bot-lab", filename="chart.png", data=b"\x89PNG\r\n\x1a\n1234")
        self.assertEqual(r_asset.status_code, 201, r_asset.to_dict())

        r_peer_upd = svc.docs_update(
            self.helper_b_bot,
            {"target": "bot-lab", "path": "notes/plan.md", "markdown": _md("bot-lab", "workspace", "Plan", "Hijack", visibility="isolated")},
        )
        self.assertEqual(r_peer_upd.status_code, 403)
        self.assertEqual(r_peer_upd.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

        r_peer_patch = svc.docs_patch(
            self.helper_b_bot,
            {"target": "bot-lab", "path": "notes/plan.md", "expected_sha256": r_patch.data["sha256"], "old_text": "Draft v3", "new_text": "Hack"},
        )
        self.assertEqual(r_peer_patch.status_code, 403)
        self.assertEqual(r_peer_patch.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")


        # lead_bot on OTHER project (alpha) STILL gets 403 DOWNSTREAM_MODIFY_FORBIDDEN
        svc.docs_create(
            self.env.alpha_principal,
            {"target": "alpha", "path": "notes/note.md", "markdown": _md("alpha", "workspace", "Note", "Alpha")},
        )
        r_other_upd = svc.docs_update(
            self.helper_a_bot,
            {"target": "alpha", "path": "notes/note.md", "markdown": _md("alpha", "workspace", "Note", "Mutated")},
        )
        self.assertEqual(r_other_upd.status_code, 403)
        self.assertEqual(r_other_upd.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

        # full_isolated defense-in-depth: even though vault-secret has lead_bot=bot:assistant-a -> 403 FULL_ISOLATED_FORBIDDEN
        r_vault = svc.docs_create(
            self.helper_a_bot,
            {"target": "vault-secret", "path": "notes/x.md", "markdown": _md("vault-secret", "workspace", "X", "Secret", visibility="full_isolated")},
        )
        self.assertEqual(r_vault.status_code, 403)
        self.assertEqual(r_vault.error_code, "FULL_ISOLATED_FORBIDDEN")

        r_gen = svc.docs_update(
            self.helper_a_bot,
            {"target": "bot-lab", "path": "knowledge/KNOWLEDGE_MAP.md", "markdown": "# Manual\n"},
        )
        self.assertEqual(r_gen.status_code, 403)
        self.assertEqual(r_gen.error_code, "GENERATED_DOC_READONLY")


    def test_allow_read_from_isolated_readonly_collab(self) -> None:
        svc = self.env.service
        # Populate iso-up with doc, knowledge node, asset, and inbox file
        r_doc = svc.docs_create(
            self.iso_up_principal,
            {"target": "iso-up", "path": "notes/spec.md", "markdown": _md("iso-up", "workspace", "Upstream Spec", "SecretKeywordAlpha99", visibility="isolated")},
        )
        self.assertEqual(r_doc.status_code, 201, r_doc.to_dict())
        r_kh = svc.docs_create(
            self.iso_up_principal,
            {"target": "iso-up", "path": "knowledge/knowhow/collab.md", "markdown": _knowhow_md("iso-up", "Upstream Knowhow")},
        )
        self.assertEqual(r_kh.status_code, 201, r_kh.to_dict())
        r_up_asset = svc.asset_upload(self.iso_up_principal, "iso-up", filename="spec.pdf", data=b"%PDF-1.4\nhello")
        self.assertEqual(r_up_asset.status_code, 201, r_up_asset.to_dict())

        inbox_dir = self.inbox_root / "iso-up"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        (inbox_dir / "source.txt").write_text("upstream inbox data", encoding="utf-8")

        # Direct helper verification
        up_rec = self.env.registry.get("iso-up")
        self.assertTrue(can_read_project(self.iso_down_principal, up_rec, self.env.registry))
        self.assertFalse(can_read_project(self.iso_third_principal, up_rec, self.env.registry))

        # iso-down READ operations on iso-up -> ALL 200
        self.assertEqual(svc.docs_read(self.iso_down_principal, {"target": "iso-up", "path": "notes/spec.md"}).status_code, 200)

        r_search = svc.docs_search(self.iso_down_principal, {"query": "SecretKeywordAlpha99", "scope": "all"})
        self.assertEqual(r_search.status_code, 200)
        self.assertTrue(any("iso-up" in h["rel_path"] for h in r_search.data["results"]))

        r_tree = svc.docs_tree(self.iso_down_principal, {"target": "iso-up"})
        self.assertEqual(r_tree.status_code, 200)
        self.assertTrue(any("spec.md" in f for f in r_tree.data["files"]))

        r_graph = svc.docs_graph(self.iso_down_principal, {})
        self.assertEqual(r_graph.status_code, 200)
        self.assertIn("iso-up", {p["project"] for p in r_graph.data["projects"]})

        self.assertEqual(svc.asset_list(self.iso_down_principal, {"target": "iso-up"}).status_code, 200)
        dl_resp, dl_bytes, _ = svc.asset_download(self.iso_down_principal, "iso-up", "spec.pdf")
        self.assertEqual(dl_resp.status_code, 200)
        self.assertEqual(dl_bytes, b"%PDF-1.4\nhello")

        self.assertEqual(svc.inbox_list(self.iso_down_principal, {"target": "iso-up"}).status_code, 200)
        inb_resp, inb_path, _ = handle_inbox_download_stream(svc, self.iso_down_principal, "iso-up", "source.txt")
        self.assertEqual(inb_resp.status_code, 200)
        self.assertIsNotNone(inb_path)

        self.assertEqual(svc.knowledge_map(self.iso_down_principal, {"target": "iso-up"}).status_code, 200)
        r_kh_s = svc.knowhow_search(self.iso_down_principal, {"target": "iso-up", "query": "allow_read_from"})
        self.assertEqual(r_kh_s.status_code, 200)
        self.assertEqual(r_kh_s.data["count"], 1)

        # iso-down WRITE operations on iso-up -> ALL 403 ISOLATED_PROJECT_FORBIDDEN
        for resp in (
            svc.docs_create(self.iso_down_principal, {"target": "iso-up", "path": "notes/bad.md", "markdown": _md("iso-up", "workspace", "Bad", "No", visibility="isolated")}),
            svc.docs_update(self.iso_down_principal, {"target": "iso-up", "path": "notes/spec.md", "markdown": _md("iso-up", "workspace", "Mut", "No", visibility="isolated")}),
            svc.docs_patch(self.iso_down_principal, {"target": "iso-up", "path": "notes/spec.md", "expected_sha256": r_doc.data["sha256"], "old_text": "SecretKeywordAlpha99", "new_text": "X"}),
            svc.docs_append(self.iso_down_principal, {"target": "iso-up", "path": "file.md", "markdown": "x"}),
            svc.asset_upload(self.iso_down_principal, "iso-up", filename="x.png", data=b"\x89PNG\r\n\x1a\n1"),
        ):
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.error_code, "ISOLATED_PROJECT_FORBIDDEN")

        # 3rd project iso-third -> ALL 403 / invisible
        for resp in (
            svc.docs_read(self.iso_third_principal, {"target": "iso-up", "path": "notes/spec.md"}),
            svc.docs_tree(self.iso_third_principal, {"target": "iso-up"}),
            svc.asset_list(self.iso_third_principal, {"target": "iso-up"}),
            svc.inbox_list(self.iso_third_principal, {"target": "iso-up"}),
            svc.knowledge_map(self.iso_third_principal, {"target": "iso-up"}),
        ):
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.error_code, "ISOLATED_PROJECT_FORBIDDEN")

        r_third_search = svc.docs_search(self.iso_third_principal, {"query": "SecretKeywordAlpha99", "scope": "all"})
        self.assertEqual(r_third_search.data["count"], 0)
        r_third_graph = svc.docs_graph(self.iso_third_principal, {})
        self.assertNotIn("iso-up", {p["project"] for p in r_third_graph.data["projects"]})

        # SiYuan isolated asset protection remains intact across iso-down -> iso-up
        assert self.env.siyuan_sync is not None
        rewritten = rewrite_asset_links_for_siyuan(
            "See [spec](wiki-asset://iso-up/spec.pdf)",
            storage=self.env.storage,
            registry=self.env.registry,
            client=self.env.siyuan_client,
            connect=self.env.siyuan_sync._connect,
            now_iso="2026-12-13T15:00:00+09:00",
            source_rec=self.env.registry.get("iso-down"),
        )
        self.assertIn("wiki-asset://iso-up/spec.pdf", rewritten)
        self.assertEqual(len(self.env.siyuan_client.uploaded_assets), 0)

    def test_system_map_collab_flow_and_zero_isolated_mentions(self) -> None:
        md = render_system_map_markdown(self.env.registry)
        self.assertIn("## 선후 협업 흐름 (`depends_on`)", md)
        self.assertIn("`shared-up` ──▶ `shared-down`", md)
        # Zero mentions of ANY isolated or full_isolated project (even though shared-down listed them in depends_on!)
        for hidden in ("iso-up", "iso-down", "iso-third", "bot-lab", "corp-isolated-a", "vault-secret"):
            self.assertNotIn(hidden, md)

    def test_dashboard_exposes_lead_bot_host_and_collab_owner_only(self) -> None:
        server = create_owner_ui_server(self.env.service, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}"
            code_unauth, _ = _raw_http(url, "/dash/api/overview")
            self.assertEqual(code_unauth, 403)

            code_api, raw_api = _raw_http(url, "/dash/api/overview", headers=OWNER_HDR)
            self.assertEqual(code_api, 200)
            payload = json.loads(raw_api)["data"]
            by_proj = {p["project"]: p for p in payload["projects"]}

            self.assertEqual(by_proj["bot-lab"]["lead_bot"], "bot:assistant-a")
            self.assertEqual(by_proj["bot-lab"]["host_id"], "runtime-node-a")
            self.assertEqual(by_proj["iso-down"]["allow_read_from"], ["iso-up"])
            self.assertEqual(by_proj["shared-down"]["depends_on"], ["shared-up", "iso-up", "vault-secret"])
            self.assertEqual(by_proj["shared-down"]["host_id"], "workstation-a")

            code_html, html_body = _raw_http(url, "/dash", headers=OWNER_HDR)
            self.assertEqual(code_html, 200)
            self.assertIn("lead: bot:assistant-a", html_body)
            self.assertIn("runtime-node-a", html_body)
            self.assertIn("──▶ shared-down", html_body)
        finally:
            server.shutdown()
            server.server_close()

    def test_docs_graph_filters_isolated_slugs_in_metadata_and_edges(self) -> None:
        svc = self.env.service
        # Shared project with isolated parent, isolated depends_on, and allow_read_from
        self.env.registry.register(
            ProjectRecord(
                "shared-collab",
                "teams/shared-collab",
                "business",
                "project",
                "collab-grp",
                parent_project="iso-up",
                depends_on=["shared-up", "iso-up", "vault-secret"],
                visibility="shared",
                schema_version="docs-hub.v1",
                allow_read_from=("iso-up",),
            )
        )
        collab_principal = Principal("project:shared-collab", "project", "shared-collab", "collab-grp")
        unrelated_principal = self.env.alpha_principal

        # Unrelated shared caller MUST NOT see iso-up or vault-secret anywhere in unfiltered or filtered graph
        for payload in ({}, {"project": "shared-collab"}):
            g = svc.docs_graph(unrelated_principal, payload)
            self.assertEqual(g.status_code, 200)
            by_proj = {p["project"]: p for p in g.data["projects"]}
            self.assertIn("shared-collab", by_proj)
            sc = by_proj["shared-collab"]
            self.assertIsNone(sc["parent_project"])
            self.assertEqual(sc["depends_on"], ["shared-up"])
            self.assertNotIn("allow_read_from", sc)
            for edge in g.data["parent_edges"]:
                self.assertNotIn(edge["parent"], ("iso-up", "vault-secret"))
                self.assertNotIn(edge["child"], ("iso-up", "vault-secret"))
            for edge in g.data["depends_edges"]:
                self.assertNotIn(edge["depends_on"], ("iso-up", "vault-secret"))

        # Authorized allow_read_from caller DOES see iso-up, but STILL NOT vault-secret (full_isolated)
        g_collab = svc.docs_graph(collab_principal, {})
        self.assertEqual(g_collab.status_code, 200)
        sc_ok = {p["project"]: p for p in g_collab.data["projects"]}["shared-collab"]
        self.assertEqual(sc_ok["parent_project"], "iso-up")
        self.assertEqual(sc_ok["allow_read_from"], ["iso-up"])
        self.assertEqual(sc_ok["depends_on"], ["shared-up", "iso-up"])


    def test_system_map_hides_isolated_parent_and_keeps_shared_child_in_dag(self) -> None:
        self.env.registry.register(
            ProjectRecord(
                "shared-child",
                "teams/shared-child",
                "business",
                "project",
                "shared-child",
                parent_project="iso-up",
                depends_on=["shared-up", "iso-up"],
                visibility="shared",
                schema_version="docs-hub.v1",
            )
        )
        md = render_system_map_markdown(self.env.registry)
        self.assertNotIn("iso-up", md)
        self.assertIn("- `shared-child`", md)
        self.assertIn("| `shared-child` | project | business | shared-child | - | shared | active |", md)


if __name__ == "__main__":
    unittest.main()
