"""Tests for 3-tier visibility (shared/isolated/full_isolated) and _bots namespace isolation."""

from __future__ import annotations

import unittest

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord, RegistryError
from tests.helpers import GatewayTestEnv


class TestFullIsolatedAndBotNamespace(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True)
        # Register full_isolated project (with parent=alpha to verify even ancestor is blocked!)
        self.env.registry.register(
            ProjectRecord(
                "vault-x",
                "clients/vault-x",
                owner_scope="external",
                tier="project",
                project_group="vault",
                parent_project="alpha",
                depends_on=["nas"],
                visibility="full_isolated",
                lifecycle="active",
            ),
            persist=False,
        )
        self.env.registry.register(
            ProjectRecord(
                "vault-retired",
                "_archive/vault-retired",
                owner_scope="external",
                tier="project",
                project_group="vault",
                visibility="full_isolated",
                lifecycle="retired",
            ),
            persist=False,
        )
        self.vault_principal = Principal("project:vault-x", "project", "vault-x", "vault")
        self.owner_principal = Principal("owner:self", "owner", token_role="owner")
        self.helper_a_principal = Principal("bot:assistant-a", "bot")
        self.helper_b_principal = Principal("bot:assistant-b", "bot")

        self.env.storage.write_text(
            "projects/alpha/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: guide\n---\n# AlphaShared\n",
        )
        self.env.storage.write_text(
            "clients/corp-isolated-a/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: corp-isolated-a\nvisibility: isolated\ndoc_type: guide\n---\n# IsolatedNeedle\n",
        )
        self.env.storage.write_text(
            "clients/vault-x/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: vault-x\nvisibility: full_isolated\ndoc_type: guide\n---\n# FullIsolatedNeedle\n",
        )
        self.env.storage.write_text(
            "clients/vault-x/README.md",
            "---\nschema_version: docs-hub.v1\nproject: vault-x\nvisibility: full_isolated\ndoc_type: overview\n---\n# Head\n",
        )
        self.env.storage.write_text(
            "_archive/vault-retired/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: vault-retired\nvisibility: full_isolated\nlifecycle: retired\ndoc_type: guide\n---\n# RetiredVaultNeedle\n",
        )
        self.env.storage.write_text(
            "_bots/curator/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: curator\ntier: bot\ndoc_type: guide\n---\n# Curator Drawer\n",
        )
        self.env.storage.write_text(
            "_bots/assistant-a/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: assistant-a\ntier: bot\ndoc_type: guide\n---\n# AssistantA Drawer\n",
        )
        self.env.indexer.rebuild_index()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_registry_validates_three_visibility_values_and_system_map_excludes_both(self) -> None:
        with self.assertRaises(RegistryError):
            self.env.registry.register(
                ProjectRecord("bad-vis", "projects/bad-vis", visibility="top_secret"),
                persist=False,
            )
        sysmap = self.env.indexer.generate_system_map()
        self.assertIn("alpha", sysmap.raw)
        self.assertNotIn("corp-isolated-a", sysmap.raw)
        self.assertNotIn("vault-x", sysmap.raw)

    def test_full_isolated_blocks_bot_infra_peer_and_ancestor_across_all_actions(self) -> None:
        svc = self.env.service
        blocked_principals = (
            self.env.bot_principal,
            self.helper_a_principal,
            self.env.infra_principal,
            self.env.peer_principal,
            self.env.alpha_principal,  # parent_project of vault-x!
        )
        for principal in blocked_principals:
            checks = (
                svc.docs_read(principal, {"target": "vault-x", "path": "guides/intro.md"}),
                svc.docs_tree(principal, {"target": "vault-x"}),
                svc.docs_search(principal, {"query": "FullIsolatedNeedle", "scope": "vault-x"}),
                svc.docs_graph(principal, {"project": "vault-x"}),
                svc.project_summary(principal, "vault-x"),
                svc.doc_lint_run(principal, {"target": "vault-x"}),
                svc.docs_create(principal, {"target": "vault-x", "path": "notes/x.md", "markdown": "# X\n"}),
                svc.docs_update(principal, {"target": "vault-x", "path": "guides/intro.md", "markdown": "# X\n"}),
                svc.docs_append(principal, {"target": "vault-x", "path": "guides/intro.md", "markdown": "x"}),
                svc.docs_read(principal, {"target": "vault-retired", "path": "guides/intro.md"}),
            )
            for res in checks:
                self.assertEqual(res.status_code, 403, f"Expected 403 for {principal.principal_id}: {res}")
                self.assertEqual(res.error_code, "FULL_ISOLATED_FORBIDDEN", f"Wrong code for {principal.principal_id}: {res}")

            # Unscoped search / graph / lint return ZERO mentions of vault-x
            s_all = svc.docs_search(principal, {"query": "FullIsolatedNeedle", "scope": "all", "include_archive": True})
            self.assertEqual(s_all.data["count"], 0, principal.principal_id)
            g_all = svc.docs_graph(principal, {})
            self.assertFalse(any(p["project"] == "vault-x" for p in g_all.data["projects"]), principal.principal_id)
            l_all = svc.doc_lint_run(principal, {})
            self.assertFalse(any(r["project"] == "vault-x" for r in l_all.data["reports"]), principal.principal_id)

    def test_full_isolated_allows_own_token_and_owner(self) -> None:
        svc = self.env.service
        for principal in (self.vault_principal, self.owner_principal):
            self.assertEqual(
                svc.docs_read(principal, {"target": "vault-x", "path": "guides/intro.md"}).status_code,
                200,
            )
            self.assertEqual(svc.docs_tree(principal, {"target": "vault-x"}).status_code, 200)
            s = svc.docs_search(principal, {"query": "FullIsolatedNeedle", "scope": "vault-x"})
            self.assertEqual(s.status_code, 200)
            self.assertEqual(s.data["count"], 1)
            self.assertEqual(svc.project_summary(principal, "vault-x").status_code, 200)

        self.assertEqual(
            svc.docs_create(
                self.vault_principal,
                {"target": "vault-x", "path": "notes/own.md", "markdown": "# Own\n"},
            ).status_code,
            201,
        )
        self.assertEqual(
            svc.docs_update(
                self.vault_principal,
                {"target": "vault-x", "path": "notes/own.md", "markdown": "# Own v2\n"},
            ).status_code,
            200,
        )

    def test_isolated_allows_bot_read_create_append_but_blocks_peer_and_infra(self) -> None:
        svc = self.env.service
        self.assertEqual(
            svc.docs_read(self.helper_a_principal, {"target": "corp-isolated-a", "path": "guides/intro.md"}).status_code,
            200,
        )
        s_bot = svc.docs_search(self.helper_a_principal, {"query": "IsolatedNeedle"})
        self.assertEqual(s_bot.data["count"], 1)
        self.assertEqual(
            svc.docs_create(
                self.helper_a_principal,
                {"target": "corp-isolated-a", "path": "notes/bot_note.md", "markdown": "# Bot Note\n"},
            ).status_code,
            201,
        )
        upd_bot = svc.docs_update(
            self.helper_a_principal,
            {"target": "corp-isolated-a", "path": "guides/intro.md", "markdown": "# No\n"},
        )
        self.assertEqual(upd_bot.status_code, 403)
        self.assertEqual(upd_bot.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

        # Infra and peer project tokens are blocked from isolated corp-isolated-a
        for blocked in (self.env.peer_principal, self.env.infra_principal):
            r = svc.docs_read(blocked, {"target": "corp-isolated-a", "path": "guides/intro.md"})
            self.assertEqual(r.status_code, 403, blocked.principal_id)
            self.assertEqual(r.error_code, "ISOLATED_PROJECT_FORBIDDEN", blocked.principal_id)
            s = svc.docs_search(blocked, {"query": "IsolatedNeedle"})
            self.assertEqual(s.data["count"], 0, blocked.principal_id)

    def test_bot_namespace_own_read_write_and_cross_bot_write_isolation(self) -> None:
        svc = self.env.service
        self.assertEqual(
            svc.docs_read(self.helper_a_principal, {"target": "_bots/assistant-a", "path": "guides/intro.md"}).status_code,
            200,
        )
        self.assertEqual(
            svc.docs_tree(self.helper_a_principal, {"target": "_bots/assistant-a"}).status_code,
            200,
        )
        self.assertEqual(
            svc.docs_create(
                self.helper_a_principal,
                {"target": "_bots/assistant-a", "path": "notes/memo.md", "markdown": "# Memo\n"},
            ).status_code,
            201,
        )
        self.assertEqual(
            svc.docs_update(
                self.helper_a_principal,
                {"target": "_bots/assistant-a", "path": "notes/memo.md", "markdown": "# Memo v2\n"},
            ).status_code,
            200,
        )

        self.assertEqual(
            svc.docs_read(self.helper_a_principal, {"target": "_bots/curator", "path": "guides/intro.md"}).status_code,
            200,
        )
        for bad in (
            svc.docs_create(
                self.helper_a_principal,
                {"target": "_bots/curator", "path": "notes/hijack.md", "markdown": "# No\n"},
            ),
            svc.docs_update(
                self.helper_a_principal,
                {"target": "_bots/curator", "path": "guides/intro.md", "markdown": "# Tamper\n"},
            ),
        ):
            self.assertEqual(bad.status_code, 403)
            self.assertEqual(bad.error_code, "BOT_PEER_WRITE_FORBIDDEN")

        # Non-bot tiers remain blocked from _bots
        for non_bot in (self.env.peer_principal, self.env.infra_principal):
            r = svc.docs_read(non_bot, {"target": "_bots/assistant-a", "path": "guides/intro.md"})
            self.assertEqual(r.status_code, 403)
            self.assertEqual(r.error_code, "SYSTEM_AREA_FORBIDDEN")


if __name__ == "__main__":
    unittest.main()
