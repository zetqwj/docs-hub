"""Tests for guard_rbac invariants and pluggable GuardChain hot-disable/swap."""

from __future__ import annotations

import unittest

from docs_gateway.guards.base import GuardContext, GuardDecision, GuardRequest
from docs_gateway.guards.chain import GuardChain
from tests.helpers import GatewayTestEnv


class TestRBACInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv()
        # Seed guide docs across areas
        self.env.storage.write_text(
            "projects/alpha/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: guide\n---\n# Alpha\n",
        )
        self.env.storage.write_text(
            "projects/delta/notes/spec.md",
            "---\nschema_version: docs-hub.v1\nproject: delta\ndoc_type: workspace\n---\n# Delta Spec\n",
        )
        self.env.storage.write_text(
            "clients/corp-isolated-a/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: corp-isolated-a\nvisibility: isolated\ndoc_type: guide\n---\n# Isolated Secret\n",
        )
        self.env.storage.write_text(
            "_ops/hub-ops/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: hub-ops\ndoc_type: guide\n---\n# Infra Doc\n",
        )
        self.env.storage.write_text(
            "_bots/curator_notes.md",
            "---\nschema_version: docs-hub.v1\nproject: bot\ndoc_type: guide\n---\n# Bot Doc\n",
        )
        self.env.storage.write_text(
            "projects/alpha/notes/secret_never.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\nai_policy: never-ai\ndoc_type: workspace\n---\n# Never AI\n",
        )
        self.env.indexer.rebuild_index()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_own_area_read_create_update(self) -> None:
        svc = self.env.service
        res = svc.docs_create(
            self.env.alpha_principal,
            {"target": "alpha", "path": "notes/new.md", "markdown": "# New\n"},
        )
        self.assertEqual(res.status_code, 201)
        res = svc.docs_read(self.env.alpha_principal, {"target": "alpha", "path": "notes/new.md"})
        self.assertEqual(res.status_code, 200)
        res = svc.docs_update(
            self.env.alpha_principal,
            {"target": "alpha", "path": "notes/new.md", "markdown": "# Updated\n"},
        )
        self.assertEqual(res.status_code, 200)

    def test_multilevel_descendant_create_only_and_update_403(self) -> None:
        svc = self.env.service
        # alpha -> beta -> gamma -> delta (3 hops down)
        r_read = svc.docs_read(self.env.alpha_principal, {"target": "delta", "path": "notes/spec.md"})
        self.assertEqual(r_read.status_code, 200)

        r_create = svc.docs_create(
            self.env.alpha_principal,
            {"target": "delta", "path": "notes/from_ancestor.md", "markdown": "# From Alpha\n"},
        )
        self.assertEqual(r_create.status_code, 201)

        r_update = svc.docs_update(
            self.env.alpha_principal,
            {"target": "delta", "path": "notes/spec.md", "markdown": "# Overwrite\n"},
        )
        self.assertEqual(r_update.status_code, 403)
        self.assertEqual(r_update.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

        # Bot -> Infra & Bot -> Project: create allowed, update 403
        self.assertEqual(
            svc.docs_create(
                self.env.bot_principal,
                {"target": "hub-ops", "path": "notes/bot_note.md", "markdown": "# Note\n"},
            ).status_code,
            201,
        )
        bot_upd = svc.docs_update(
            self.env.bot_principal,
            {"target": "hub-ops", "path": "guides/intro.md", "markdown": "# Bad\n"},
        )
        self.assertEqual(bot_upd.status_code, 403)
        self.assertEqual(bot_upd.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

        # Infra -> Project: create allowed, update 403
        self.assertEqual(
            svc.docs_create(
                self.env.infra_principal,
                {"target": "alpha", "path": "notes/infra_note.md", "markdown": "# Infra\n"},
            ).status_code,
            201,
        )
        infra_upd = svc.docs_update(
            self.env.infra_principal,
            {"target": "alpha", "path": "guides/intro.md", "markdown": "# Bad\n"},
        )
        self.assertEqual(infra_upd.status_code, 403)
        self.assertEqual(infra_upd.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

    def test_peer_readonly_and_isolated_403(self) -> None:
        svc = self.env.service
        # Peer can read alpha (shared) but cannot create or update
        self.assertEqual(
            svc.docs_read(self.env.peer_principal, {"target": "alpha", "path": "guides/intro.md"}).status_code,
            200,
        )
        self.assertEqual(
            svc.docs_create(
                self.env.peer_principal,
                {"target": "alpha", "path": "notes/hijack.md", "markdown": "# No\n"},
            ).status_code,
            403,
        )
        # Peer blocked from isolated project (read + search + graph)
        iso_read = svc.docs_read(self.env.peer_principal, {"target": "corp-isolated-a", "path": "guides/intro.md"})
        self.assertEqual(iso_read.status_code, 403)
        self.assertEqual(iso_read.error_code, "ISOLATED_PROJECT_FORBIDDEN")

        search = svc.docs_search(self.env.peer_principal, {"query": "Isolated"})
        self.assertEqual(search.data["count"], 0)

        # Own isolated project principal can read itself
        self.assertEqual(
            svc.docs_read(self.env.isolated_a_principal, {"target": "corp-isolated-a", "path": "guides/intro.md"}).status_code,
            200,
        )

    def test_project_tier_blocked_from_infra_bot_private(self) -> None:
        svc = self.env.service
        for target, path in (
            ("_ops", "hub-ops/guides/intro.md"),
            ("_bots", "curator_notes.md"),
            ("_private", "diary.md"),
        ):
            res = svc.docs_read(self.env.peer_principal, {"target": target, "path": path})
            self.assertEqual(res.status_code, 403)

    def test_never_ai_blocked_for_all_agents(self) -> None:
        svc = self.env.service
        for principal in (self.env.bot_principal, self.env.infra_principal, self.env.alpha_principal):
            res = svc.docs_read(principal, {"target": "alpha", "path": "notes/secret_never.md"})
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.error_code, "NEVER_AI_FORBIDDEN")
        search = svc.docs_search(self.env.bot_principal, {"query": "Never"})
        self.assertEqual(search.data["count"], 0)

    def test_guard_hot_disable_reorder_and_swap(self) -> None:
        # Hot-disable guard_rbac via policy config -> peer write succeeds!
        disabled_env = GatewayTestEnv(
            policy_config={
                "order": ["guard_rbac", "guard_document_policy", "guard_legacy_filter"],
                "guards": {
                    "guard_rbac": {"enabled": False},
                    "guard_document_policy": {"enabled": True},
                    "guard_legacy_filter": {"enabled": False},
                },
            }
        )
        try:
            self.assertNotIn("guard_rbac", disabled_env.guard_chain.enabled_names())
            res = disabled_env.service.docs_create(
                disabled_env.peer_principal,
                {"target": "alpha", "path": "notes/allowed_when_disabled.md", "markdown": "# OK\n"},
            )
            self.assertEqual(res.status_code, 201)
            # Legacy filter hot-disabled -> legacy included by default!
            disabled_env.storage.write_text(
                "projects/alpha/legacy/old.md",
                "---\nschema_version: docs-hub.v1\nproject: alpha\nlifecycle: legacy\n---\n# LegacyMarker\n",
            )
            disabled_env.indexer.rebuild_index()
            hits = disabled_env.service.docs_search(disabled_env.alpha_principal, {"query": "LegacyMarker"})
            self.assertEqual(hits.data["count"], 1)
        finally:
            disabled_env.cleanup()

        # Swap custom guard via guard_registry
        class CustomBlockGuard:
            name = "guard_custom"

            def check(self, req: GuardRequest, ctx: GuardContext) -> GuardDecision:
                return GuardDecision.deny(418, "CUSTOM_TEAPOT", "Swapped guard active")

        chain = GuardChain.from_config(
            {"order": ["guard_custom"], "guards": {"guard_custom": {"enabled": True}}},
            guard_registry={"guard_custom": lambda _opts: CustomBlockGuard()},
        )
        decision = chain.evaluate(
            GuardRequest(action="docs_read", principal=self.env.bot_principal),
            self.env.service.make_ctx(),
        )
        self.assertFalse(decision.allow)
        self.assertEqual(decision.code, "CUSTOM_TEAPOT")


if __name__ == "__main__":
    unittest.main()
