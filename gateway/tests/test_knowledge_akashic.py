"""Unit tests for Akashic Records x LLM Wiki (knowledge/ & _shared/knowledge/)."""

from __future__ import annotations

import threading
import unittest

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord
from tests.helpers import GatewayTestEnv

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _knowhow_md(
    *,
    project: str = "alpha",
    confidence: str = "verified",
    tags: str = "[printing, queue]",
    sources: str = "[wiki://projects/alpha/guides/intro]",
    updated: str = "2026-12-09",
    extra_body: str = "",
    lifecycle: str = "active",
    include_outcome: bool = True,
) -> str:
    outcome = "## Outcome (결과)\nThe printer produced one copy.\n\n" if include_outcome else ""
    return (
        f"---\nschema_version: docs-hub.v1\nproject: {project}\ndoc_type: knowhow\n"
        f"confidence: {confidence}\nlifecycle: {lifecycle}\ntags: {tags}\n"
        f"summary: Check the print queue\nsources: {sources}\nupdated: {updated}\n---\n"
        "# Print Queue\n\n"
        "## Situation (상황)\nA print job appears to be pending.\n\n"
        "## Goal (목표)\nAvoid printing duplicate pages.\n\n"
        "## Method (해결 방법)\nInspect the printer queue before resending the document.\n\n"
        f"{outcome}"
        "## Sources (근거)\n- wiki://projects/alpha/guides/intro\n"
        f"{extra_body}"
    )


class TestKnowledgeAkashic(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True)
        self.env.registry.register(
            ProjectRecord("vault", "clients/vault", "external", "project", "vault", None, [], visibility="full_isolated")
        )
        self.vault_principal = Principal("project:vault", "project", "vault", "vault")
        for proj, root in (("alpha", "projects/alpha"), ("corp-isolated-a", "clients/corp-isolated-a"), ("vault", "clients/vault"), ("peer", "projects/peer")):
            self.env.storage.write_text(
                f"{root}/guides/intro.md",
                f"---\nschema_version: docs-hub.v1\nproject: {proj}\ndoc_type: guide\n---\n# {proj}\n",
            )

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_create_concept_entity_knowhow_and_auto_knowledge_map(self) -> None:
        # Upload asset and cite it in sources!
        up = self.env.service.asset_upload(self.env.alpha_principal, "alpha", filename="arch.png", data=PNG_BYTES)
        self.assertEqual(up.status_code, 201)

        concept_md = (
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\n"
            "confidence: canonical\ntags: [architecture]\nsummary: Dual-track storage concept\n"
            "sources: [wiki://projects/alpha/guides/intro, wiki-asset://alpha/arch.png]\n"
            "updated: 2026-12-09\n---\n# Two-Track Storage\n\nTrack A is canonical.\n"
        )
        r1 = self.env.service.docs_create(
            self.env.alpha_principal,
            {"target": "alpha", "path": "knowledge/concepts/two-track-storage.md", "markdown": concept_md},
        )
        self.assertEqual(r1.status_code, 201, r1.to_dict())
        self.assertEqual(r1.data["knowledge_map_path"], "projects/alpha/knowledge/KNOWLEDGE_MAP.md")

        entity_md = (
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: entity\n"
            "confidence: verified\ntags: [nas]\nsummary: Example storage server\n"
            "sources: [wiki://projects/alpha/guides/intro]\nupdated: 2026-12-09\n---\n"
            "# self-hosted NAS\n\nPrimary Track A host.\n"
        )
        r2 = self.env.service.docs_create(
            self.env.alpha_principal,
            {"target": "alpha", "path": "knowledge/entities/self-hosted-nas.md", "markdown": entity_md},
        )
        self.assertEqual(r2.status_code, 201, r2.to_dict())

        r3 = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/knowhow/print-queue.md",
                "markdown": _knowhow_md(
                    sources="[wiki://projects/alpha/guides/intro, wiki-asset://alpha/arch.png]"
                ),
            },
        )
        self.assertEqual(r3.status_code, 201, r3.to_dict())

        # Verify auto-generated KNOWLEDGE_MAP.md
        kmap = self.env.service.knowledge_map(self.env.alpha_principal, {"target": "alpha"})
        self.assertEqual(kmap.status_code, 200)
        self.assertTrue(kmap.data["exists"])
        self.assertIn("total_nodes: 3", kmap.data["body"])
        self.assertIn("concept=1, entity=1, knowhow=1", kmap.data["body"])
        self.assertIn("canonical=1, verified=2, draft=0", kmap.data["body"])
        self.assertIn("wiki://projects/alpha/knowledge/knowhow/print-queue", kmap.data["body"])

        # Direct manual edit to KNOWLEDGE_MAP.md blocked (403 GENERATED_DOC_READONLY)
        bad_edit = self.env.service.docs_update(
            self.env.alpha_principal,
            {"target": "alpha", "path": "knowledge/KNOWLEDGE_MAP.md", "markdown": "# hacked\n"},
        )
        self.assertEqual(bad_edit.status_code, 403)
        self.assertEqual(bad_edit.error_code, "GENERATED_DOC_READONLY")

        # Dual-read lint: v5 project with knowledge + wiki-asset:// AND untouched v4 project (peer) both pass 0/0!
        lint_alpha = self.env.service.lint.lint_project(self.env.registry.get("alpha"))  # type: ignore[arg-type]
        self.assertTrue(lint_alpha["ok"], lint_alpha)
        self.assertEqual(lint_alpha["warnings"], [])
        lint_peer = self.env.service.lint.lint_project(self.env.registry.get("peer"))  # type: ignore[arg-type]
        self.assertTrue(lint_peer["ok"], lint_peer)

    def test_guard_rejects_invalid_schema_missing_sections_private_and_isolated_leaks(self) -> None:
        # Missing sources -> 400 INVALID_KNOWLEDGE_NODE
        r_no_src = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/no-src.md",
                "markdown": "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\nconfidence: draft\n---\n# X\n",
            },
        )
        self.assertEqual(r_no_src.status_code, 400)
        self.assertEqual(r_no_src.error_code, "INVALID_KNOWLEDGE_NODE")

        # Bad confidence -> 400 INVALID_KNOWLEDGE_NODE
        r_bad_conf = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/bad-conf.md",
                "markdown": _knowhow_md(confidence="guess"),
            },
        )
        self.assertEqual(r_bad_conf.status_code, 400)
        self.assertEqual(r_bad_conf.error_code, "INVALID_KNOWLEDGE_NODE")

        # Missing OpenAkashic Outcome section on knowhow -> 400 INVALID_KNOWLEDGE_NODE
        r_no_out = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/knowhow/missing-sec.md",
                "markdown": _knowhow_md(include_outcome=False),
            },
        )
        self.assertEqual(r_no_out.status_code, 400)
        self.assertEqual(r_no_out.error_code, "INVALID_KNOWLEDGE_NODE")

        # Referencing _private -> 403 PRIVATE_NOTES_KNOWLEDGE_FORBIDDEN
        r_priv = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/priv-leak.md",
                "markdown": _knowhow_md(sources="[wiki://_private/diary]"),
            },
        )
        self.assertEqual(r_priv.status_code, 403)
        self.assertEqual(r_priv.error_code, "PRIVATE_NOTES_KNOWLEDGE_FORBIDDEN")

        # Global promotion referencing isolated (corp-isolated-a) or full_isolated (vault) -> 403 ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN
        for iso_ref in (
            "[wiki://clients/corp-isolated-a/guides/intro]",
            "[wiki://clients/vault/guides/intro]",
            "[wiki-asset://corp-isolated-a/doc.pdf]",
        ):
            r_leak = self.env.service.docs_create(
                self.env.bot_principal,
                {
                    "target": "_shared",
                    "path": "knowledge/knowhow/leak-attempt.md",
                    "markdown": _knowhow_md(project="_shared", sources=iso_ref),
                },
            )
            self.assertEqual(r_leak.status_code, 403, f"expected leak block for {iso_ref}")
            self.assertEqual(r_leak.error_code, "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN")

        # Shared promotion to _shared/knowledge/ succeeds for bot!
        r_ok_global = self.env.service.docs_create(
            self.env.bot_principal,
            {
                "target": "_shared",
                "path": "knowledge/knowhow/shared-pattern.md",
                "markdown": _knowhow_md(project="_shared", confidence="canonical", tags="[global, sync]"),
            },
        )
        self.assertEqual(r_ok_global.status_code, 201, r_ok_global.to_dict())
        self.assertEqual(r_ok_global.data["knowledge_map_path"], "_shared/knowledge/KNOWLEDGE_MAP.md")

    def test_search_rbac_filters_legacy_exclusion(self) -> None:
        # Seed shared, isolated, full_isolated, and legacy knowledge nodes
        self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/knowhow/alpha-queue.md",
                "markdown": _knowhow_md(project="alpha", confidence="canonical", tags="[queue, ops]"),
            },
        )
        self.env.service.docs_create(
            self.env.isolated_a_principal,
            {
                "target": "corp-isolated-a",
                "path": "knowledge/knowhow/corp-iso-a-secret.md",
                "markdown": _knowhow_md(
                    project="corp-isolated-a",
                    confidence="verified",
                    tags="[queue, clinical]",
                    sources="[wiki://clients/corp-isolated-a/guides/intro]",
                ),
            },
        )
        self.env.service.docs_create(
            self.vault_principal,
            {
                "target": "vault",
                "path": "knowledge/knowhow/vault-only.md",
                "markdown": _knowhow_md(
                    project="vault",
                    confidence="canonical",
                    tags="[queue, topsecret]",
                    sources="[wiki://clients/vault/guides/intro]",
                ),
            },
        )
        # Legacy knowhow node under legacy/
        self.env.storage.write_text(
            "projects/alpha/knowledge/legacy/old-queue.md",
            _knowhow_md(project="alpha", confidence="draft", tags="[queue]", lifecycle="legacy"),
        )
        # A draft example
        self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/sample-idea.md",
                "markdown": (
                    "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\n"
                    "confidence: draft\ntags: [draft-tag]\nsummary: Old draft\n"
                    "sources: [wiki://projects/alpha/guides/intro]\nupdated: 2026-08-01\n---\n# Old Draft\n"
                ),
            },
        )

        # Peer project searches globally: sees alpha, NEVER corp-isolated-a (isolated) or vault (full_isolated), NEVER legacy
        res_peer = self.env.service.knowhow_search(self.env.peer_principal, {"query": "queue", "doc_type": "knowhow"})
        self.assertEqual(res_peer.status_code, 200)
        paths_peer = [r["rel_path"] for r in res_peer.data["results"]]
        self.assertIn("projects/alpha/knowledge/knowhow/alpha-queue.md", paths_peer)
        self.assertNotIn("clients/corp-isolated-a/knowledge/knowhow/corp-iso-a-secret.md", paths_peer)
        self.assertNotIn("clients/vault/knowledge/knowhow/vault-only.md", paths_peer)
        self.assertNotIn("projects/alpha/knowledge/legacy/old-queue.md", paths_peer)

        # Bot sees alpha + corp-isolated-a, NEVER vault (full_isolated)
        res_bot = self.env.service.knowhow_search(self.env.bot_principal, {"query": "queue"})
        paths_bot = [r["rel_path"] for r in res_bot.data["results"]]
        self.assertIn("clients/corp-isolated-a/knowledge/knowhow/corp-iso-a-secret.md", paths_bot)
        self.assertNotIn("clients/vault/knowledge/knowhow/vault-only.md", paths_bot)

        # Vault own token sees vault-only
        res_vault = self.env.service.knowhow_search(self.vault_principal, {"target": "vault", "tag": "topsecret"})
        self.assertEqual(res_vault.status_code, 200)
        self.assertEqual(res_vault.data["count"], 1)

        # Bot blocked from vault knowledge_map (403 FULL_ISOLATED_FORBIDDEN)
        km_vault = self.env.service.knowledge_map(self.env.bot_principal, {"target": "vault"})
        self.assertEqual(km_vault.status_code, 403)
        self.assertEqual(km_vault.error_code, "FULL_ISOLATED_FORBIDDEN")

        # include_legacy=True reveals legacy node; confidence filter works
        res_leg = self.env.service.knowhow_search(
            self.env.alpha_principal, {"target": "alpha", "include_legacy": True, "confidence": "draft"}
        )
        paths_leg = [r["rel_path"] for r in res_leg.data["results"]]
        self.assertIn("projects/alpha/knowledge/legacy/old-queue.md", paths_leg)
        self.assertIn("projects/alpha/knowledge/concepts/sample-idea.md", paths_leg)

        lint_alpha = self.env.service.lint.lint_project(self.env.registry.get("alpha"))  # type: ignore[arg-type]
        self.assertTrue(lint_alpha["ok"], lint_alpha)

        # Tampering KNOWLEDGE_MAP source_digest triggers STALE_KNOWLEDGE_MAP issue
        self.env.storage.write_text(
            "projects/alpha/knowledge/KNOWLEDGE_MAP.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: knowledge_map\nsource_digest: bad\n---\n# stale\n",
        )
        lint_stale = self.env.service.lint.lint_project(self.env.registry.get("alpha"))  # type: ignore[arg-type]
        self.assertIn("STALE_KNOWLEDGE_MAP", [i["code"] for i in lint_stale["issues"]])

    def test_never_ai_excluded_from_knowledge_map(self) -> None:
        self.env.storage.write_text(
            "projects/alpha/knowledge/concepts/secret-never-ai.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\nconfidence: verified\n"
            "ai_policy: never-ai\ntags: [super-secret-tag]\nsummary: TOP SECRET OWNER-ONLY SUMMARY\n"
            "sources: [wiki://projects/alpha/guides/intro]\nupdated: 2026-12-09\n---\n# Secret\n",
        )
        r_pub = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/public-node.md",
                "markdown": (
                    "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\nconfidence: verified\n"
                    "tags: [public]\nsummary: Public concept\n"
                    "sources: [wiki://projects/alpha/guides/intro]\nupdated: 2026-12-09\n---\n# Public\n"
                ),
            },
        )
        self.assertEqual(r_pub.status_code, 201, r_pub.to_dict())
        kmap = self.env.service.knowledge_map(self.env.peer_principal, {"target": "alpha"})
        self.assertEqual(kmap.status_code, 200)
        self.assertIn("total_nodes: 1", kmap.data["body"])
        self.assertNotIn("TOP SECRET OWNER-ONLY SUMMARY", kmap.data["raw"])
        self.assertNotIn("super-secret-tag", kmap.data["raw"])
        self.assertNotIn("secret-never-ai", kmap.data["raw"])

    def test_all_three_knowledge_guard_bypasses_closed(self) -> None:
        # 1) legacy/ MUST still enforce _private and isolated-project leak checks
        r_leg_priv = self.env.service.docs_create(
            self.env.bot_principal,
            {
                "target": "_shared",
                "path": "knowledge/legacy/leaked-priv.md",
                "markdown": "---\nschema_version: docs-hub.v1\nlifecycle: legacy\n---\nSee wiki://_private/secret\n",
            },
        )
        self.assertEqual(r_leg_priv.status_code, 403)
        self.assertEqual(r_leg_priv.error_code, "PRIVATE_NOTES_KNOWLEDGE_FORBIDDEN")

        r_leg_iso = self.env.service.docs_create(
            self.env.bot_principal,
            {
                "target": "_shared",
                "path": "knowledge/legacy/leaked-iso.md",
                "markdown": "---\nschema_version: docs-hub.v1\nlifecycle: legacy\n---\nSee wiki://clients/vault/guides/intro\n",
            },
        )
        self.assertEqual(r_leg_iso.status_code, 403)
        self.assertEqual(r_leg_iso.error_code, "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN")

        # Clean legacy node without full schema is still allowed (exempt only from schema/sections)
        r_leg_ok = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/legacy/old-note.md",
                "markdown": "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\nlifecycle: legacy\n---\n# Old\n",
            },
        )
        self.assertEqual(r_leg_ok.status_code, 201, r_leg_ok.to_dict())

        # 2) Shared project knowledge/ cannot reference isolated or full_isolated projects
        r_shared_iso = self.env.service.docs_create(
            self.env.bot_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/cross-leak.md",
                "markdown": _knowhow_md(
                    project="alpha",
                    sources="[wiki://clients/corp-isolated-a/guides/intro]",
                ),
            },
        )
        self.assertEqual(r_shared_iso.status_code, 403)
        self.assertEqual(r_shared_iso.error_code, "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN")

        # 3) Double-slash URI bypass blocked in both global and shared scopes
        r_dbl_slash = self.env.service.docs_create(
            self.env.bot_principal,
            {
                "target": "_shared",
                "path": "knowledge/knowhow/dbl-slash.md",
                "markdown": _knowhow_md(
                    project="_shared",
                    sources="[wiki://clients//corp-isolated-a/guides/intro]",
                ),
            },
        )
        self.assertEqual(r_dbl_slash.status_code, 403)
        self.assertEqual(r_dbl_slash.error_code, "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN")

    def test_korean_wiki_sources_and_anchors(self) -> None:
        self.env.storage.write_text(
            "projects/alpha/notes/한글문서.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: note\n---\n# 한글 문서\n",
        )
        r_kr = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/korean-ref.md",
                "markdown": (
                    "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\nconfidence: verified\n"
                    "tags: [한글]\nsummary: Korean source URI support\n"
                    "sources: [wiki://projects/alpha/notes/한글문서, "
                    "wiki://projects/alpha/guides/intro#intro]\n"
                    "updated: 2026-12-09\n---\n# 한글 소스 참조\n"
                    "See wiki://projects/alpha/notes/한글문서#개요\n"
                ),
            },
        )
        self.assertEqual(r_kr.status_code, 201, r_kr.to_dict())
        lint_alpha = self.env.service.lint.lint_project(self.env.registry.get("alpha"))  # type: ignore[arg-type]
        self.assertTrue(lint_alpha["ok"], lint_alpha)

        # Reject traversal in source URI
        r_bad = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/bad-dotdot.md",
                "markdown": (
                    "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\nconfidence: draft\n"
                    "sources: [wiki://projects/alpha/../peer/guides/intro]\nupdated: 2026-12-09\n---\n# Bad\n"
                ),
            },
        )
        self.assertEqual(r_bad.status_code, 400)
        self.assertEqual(r_bad.error_code, "INVALID_KNOWLEDGE_NODE")

    def test_knowhow_search_respects_include_archive(self) -> None:
        self.env.storage.write_text(
            "_archive/legacy-archive/knowledge/concepts/retired-pattern.md",
            "---\nschema_version: docs-hub.v1\nproject: legacy-archive\ndoc_type: concept\nconfidence: canonical\n"
            "tags: [retired-needle]\nsummary: RetiredArchiveNeedle pattern\n"
            "sources: [wiki://_archive/legacy-archive/guides/intro]\nupdated: 2026-12-09\n---\n"
            "# RetiredArchiveNeedle\n",
        )
        res_default = self.env.service.knowhow_search(self.env.alpha_principal, {"query": "RetiredArchiveNeedle"})
        self.assertEqual(res_default.status_code, 200)
        self.assertEqual(res_default.data["count"], 0)

        res_with_arch = self.env.service.knowhow_search(
            self.env.alpha_principal, {"query": "RetiredArchiveNeedle", "include_archive": True}
        )
        self.assertEqual(res_with_arch.status_code, 200)
        self.assertEqual(res_with_arch.data["count"], 1)
        self.assertEqual(res_with_arch.data["results"][0]["project"], "legacy-archive")

    def test_dedup_asset_lint_global_lint_and_concurrent_map(self) -> None:
        # broken wiki-asset:// inside knowledge/ reported EXACTLY ONCE
        r_broken = self.env.service.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "knowledge/concepts/broken-asset.md",
                "markdown": (
                    "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: concept\nconfidence: verified\n"
                    "sources: [wiki-asset://alpha/missing.png]\nupdated: 2026-12-09\n---\n# Broken\n"
                ),
            },
        )
        self.assertEqual(r_broken.status_code, 201, r_broken.to_dict())
        lint_alpha = self.env.service.lint.lint_project(self.env.registry.get("alpha"))  # type: ignore[arg-type]
        broken_issues = [i for i in lint_alpha["issues"] if i["code"] == "BROKEN_ASSET_LINK"]
        self.assertEqual(len(broken_issues), 1, lint_alpha["issues"])

        # _shared/knowledge/ audited by run_doc_lint(None) and run_doc_lint("_shared")
        r_g = self.env.service.docs_create(
            self.env.bot_principal,
            {
                "target": "_shared",
                "path": "knowledge/concepts/global-broken.md",
                "markdown": (
                    "---\nschema_version: docs-hub.v1\nproject: _shared\ndoc_type: concept\nconfidence: verified\n"
                    "sources: [wiki://projects/alpha/notes/no_such_doc]\nupdated: 2026-12-09\n---\n# Global\n"
                ),
            },
        )
        self.assertEqual(r_g.status_code, 201, r_g.to_dict())
        lint_global = self.env.service.doc_lint_run(self.env.bot_principal, {"target": "_shared"})
        self.assertEqual(lint_global.status_code, 200)
        self.assertFalse(lint_global.data["ok"])
        self.assertEqual(lint_global.data["reports"][0]["project"], "_shared")
        self.assertIn("BROKEN_WIKI_LINK", [i["code"] for i in lint_global.data["reports"][0]["issues"]])

        lint_all = self.env.service.doc_lint_run(self.env.bot_principal, {})
        self.assertIn("_shared", [r["project"] for r in lint_all.data["reports"]])

        # concurrent docs_create into knowledge/ serializes KNOWLEDGE_MAP.md without stale digest
        errors: list[str] = []

        def _worker(idx: int) -> None:
            res = self.env.service.docs_create(
                self.env.peer_principal,
                {
                    "target": "peer",
                    "path": f"knowledge/concepts/conc-{idx}.md",
                    "markdown": (
                        f"---\nschema_version: docs-hub.v1\nproject: peer\ndoc_type: concept\nconfidence: verified\n"
                        f"sources: [wiki://projects/peer/guides/intro]\nupdated: 2026-12-09\n---\n# Conc {idx}\n"
                    ),
                },
            )
            if res.status_code != 201:
                errors.append(f"{idx}:{res.status_code}:{res.error_code}")

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(errors, [])
        lint_peer = self.env.service.lint.lint_project(self.env.registry.get("peer"))  # type: ignore[arg-type]
        self.assertTrue(lint_peer["ok"], lint_peer)


if __name__ == "__main__":
    unittest.main()
