"""Tests for FTS5 search, legacy exclusion, SYSTEM_MAP, STATUS, doc_lint, and mirror_push."""

from __future__ import annotations

import unittest

from tests.helpers import GatewayTestEnv


class TestIndexerStatusLintAndMirror(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv()
        self.env.storage.write_text(
            "projects/alpha/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\nowner_scope: personal\ndoc_type: guide\n"
            "lifecycle: active\npattern_tags: [docker, retry-gate]\n---\n# Alpha Guide\n\n"
            "See [[wiki://projects/beta/guides/intro]] for details.\n",
        )
        self.env.storage.write_text(
            "projects/beta/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: beta\nowner_scope: personal\ndoc_type: guide\n"
            "lifecycle: active\n---\n# Beta Guide\n",
        )
        self.env.storage.write_text(
            "projects/alpha/legacy/old_design.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\nlifecycle: legacy\n---\n"
            "# Old Legacy Architecture\n\nContains QuantumLegacyToken.\n",
        )
        self.env.storage.write_text(
            "_archive/legacy-archive/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: legacy-archive\ndoc_type: guide\nlifecycle: retired\n---\n"
            "# Retired LegacyArchive\n\nContains RetiredArchiveToken.\n",
        )
        self.env.storage.write_text(
            "projects/alpha/README.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: overview\nlifecycle: active\n---\n"
            "# Head\n\nactive.\n",
        )
        self.env.storage.write_text(
            "projects/alpha/pages/tasks.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: todo\nlifecycle: active\n---\n"
            "# TODO\n\n- [ ] Ship gateway\n- [x] Write storage\n",
        )
        self.env.storage.write_text(
            "projects/alpha/records/DECISIONS.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: note\nlifecycle: active\n---\n"
            "# Decisions\n\n- D1: Keep core policy-free.\n",
        )
        self.env.indexer.rebuild_index()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_fts5_search_filters_and_default_legacy_archive_exclusion(self) -> None:
        svc = self.env.service
        # legacy excluded by default
        res_default = svc.docs_search(self.env.alpha_principal, {"query": "QuantumLegacyToken"})
        self.assertEqual(res_default.data["count"], 0)
        res_with_legacy = svc.docs_search(
            self.env.alpha_principal, {"query": "QuantumLegacyToken", "include_legacy": True}
        )
        self.assertEqual(res_with_legacy.data["count"], 1)

        # _archive excluded by default
        res_arch_default = svc.docs_search(self.env.alpha_principal, {"query": "RetiredArchiveToken"})
        self.assertEqual(res_arch_default.data["count"], 0)
        res_arch_inc = svc.docs_search(
            self.env.alpha_principal, {"query": "RetiredArchiveToken", "include_archive": True}
        )
        self.assertEqual(res_arch_inc.data["count"], 1)

        # Metadata filters: pattern_tags + depends_on + doc_type
        tagged = svc.docs_search(
            self.env.alpha_principal,
            {"query": "Alpha", "doc_type": "guide", "depends_on": "nas", "pattern_tags": ["docker"]},
        )
        self.assertEqual(tagged.data["count"], 1)
        self.assertEqual(tagged.data["results"][0]["project"], "alpha")

        # Backlinks graph
        g = svc.docs_graph(self.env.alpha_principal, {})
        self.assertTrue(
            any(e["target_ref"] == "wiki://projects/beta/guides/intro" for e in g.data["backlinks"])
        )
        # Isolated project not leaked in alpha's graph
        self.assertFalse(any(p["project"] == "corp-isolated-a" for p in g.data["projects"]))

    def test_system_map_and_manual_edit_403(self) -> None:
        svc = self.env.service
        sysmap = self.env.indexer.generate_system_map()
        self.assertEqual(sysmap.rel_path, "_shared/SYSTEM_MAP.md")
        self.assertIn("`alpha`", sysmap.body)
        self.assertIn("`delta`", sysmap.body)
        self.assertIn("`nas` <-", sysmap.body)

        # Manual edit to SYSTEM_MAP blocked (403)
        sys_upd = svc.dispatch_tool(
            "docs_update",
            self.env.bot_principal,
            {"target": "_shared", "path": "SYSTEM_MAP.md", "markdown": "# Hacked\n"},
        )
        self.assertEqual(sys_upd.status_code, 403)
        self.assertEqual(sys_upd.error_code, "GENERATED_DOC_READONLY")


    def test_mirror_push_token_separation_and_readonly_protection(self) -> None:
        svc = self.env.service
        # Regular agent token rejected for mirror_push
        denied = svc.dispatch_tool(
            "mirror_push",
            self.env.alpha_principal,
            {"target": "alpha", "path": "notes/reference.md", "markdown": "# Mirror\n"},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.error_code, "MIRROR_TOKEN_REQUIRED")

        # MIRROR_TOKEN succeeds and marks source_mode=mirror_readonly
        ok = svc.dispatch_tool(
            "mirror_push",
            self.env.mirror_principal,
            {
                "target": "alpha",
                "path": "notes/reference.md",
                "markdown": "# Mirror Copy\n",
                "source_sha256": "abc123",
            },
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.data["source_mode"], "mirror_readonly")

        # Regular agent cannot manually overwrite mirror_readonly document
        upd = svc.dispatch_tool(
            "docs_update",
            self.env.alpha_principal,
            {"target": "alpha", "path": "notes/reference.md", "markdown": "# Edited\n"},
        )
        self.assertEqual(upd.status_code, 403)
        self.assertEqual(upd.error_code, "READONLY_MIRROR_FORBIDDEN")

    def test_lint_allows_4scheme_uris_dir_wiki_links_and_planned_roots(self) -> None:
        svc = self.env.service
        self.env.registry.planned_roots = ["projects/future-proj"]
        self.env.storage.write_text(
            "projects/alpha/notes/links.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\nlifecycle: active\n---\n"
            "# 4-Scheme URI Check\n"
            "- dir link: wiki://projects/alpha/guides\n"
            "- root link: wiki://projects/alpha/\n"
            "- code: https://example.com/sample/alpha/repo/app.py\n"
            "- inbox: nas-inbox://alpha/raw.pdf\n"
            "- freeze: https://example.com/files/alpha/repo/app.py\n"
            "- planned: wiki://projects/future-proj/guides/intro\n"
        )
        rebuilt = self.env.indexer.rebuild_index()
        self.assertGreaterEqual(rebuilt, 5)
        lint_res = svc.doc_lint_run(self.env.alpha_principal, {"target": "alpha"})
        report = lint_res.data["reports"][0]
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["issues"], [])
        self.assertTrue(any(w["code"] == "UNMIGRATED_PROJECT_LINK" for w in report["warnings"]))

    def test_rebuild_index_skips_per_row_fts_deletes(self) -> None:
        from contextlib import contextmanager
        import sqlite3

        executed_sql: list[str] = []
        orig_connect = self.env.indexer._connect

        @contextmanager
        def _traced_connect():
            with orig_connect() as conn:
                conn.set_trace_callback(executed_sql.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        self.env.indexer._connect = _traced_connect  # type: ignore[method-assign]
        try:
            count = self.env.indexer.rebuild_index()
        finally:
            self.env.indexer._connect = orig_connect  # type: ignore[method-assign]

        self.assertGreaterEqual(count, 6)
        per_row_fts_deletes = [s for s in executed_sql if "DELETE FROM docs_fts WHERE" in s]
        per_row_link_deletes = [s for s in executed_sql if "DELETE FROM docs_links WHERE" in s]
        self.assertEqual(per_row_fts_deletes, [])
        self.assertEqual(per_row_link_deletes, [])
        res = self.env.service.docs_search(self.env.alpha_principal, {"query": "Alpha"})
        self.assertGreaterEqual(res.data["count"], 1)


if __name__ == "__main__":
    unittest.main()
