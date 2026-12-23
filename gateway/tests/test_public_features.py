import os
import json
import time
import unittest
from unittest.mock import patch

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord
from tests.helpers import GatewayTestEnv


class PublicTests(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, DOCS_HUB_USAGE="1", DOCS_HUB_AUDIT_DAYS="2",
                        DOCS_HUB_AUDIT_FIELDS="action,status"):
            self.env = env = GatewayTestEnv(enable_siyuan=True)
        self.addCleanup(env.cleanup)
        self.svc, self.a, self.b = env.service, env.alpha_principal, env.peer_principal
        self.rec = env.registry.get("alpha")
        self.path = "projects/alpha/note.md"
        self.doc = env.storage.write_text(self.path, "---\nupdated: 2025-04-12\n---\n# Sun\n## Orbit\nangular\n## Moon\nlunar\n")
        env.indexer.index_document(self.path)

    def call(self, tool, who=None, **kwargs):
        return self.svc.dispatch_tool(tool, who or self.a, kwargs)

    def test_partial_reads_and_dates(self):
        data = self.call("docs_read", path="wiki://projects/alpha/note", heading="orbit").data
        self.assertEqual(data["body"], "## Orbit\nangular\n")
        self.assertNotIn("raw", data)
        self.assertEqual(self.call("docs_read", path=self.path, start_line=3, end_line=3).data["body"], "angular\n")
        self.assertEqual(len(self.call("docs_read", path=self.path, outline_only=True).data["outline"]), 3)
        self.assertEqual(self.call("docs_read", path=self.path, start_line=4, end_line=3).status_code, 400)
        self.assertEqual(self.call("docs_search", query="angular", to_date="2025-04-11").data["count"], 0)
        self.assertEqual(self.call("docs_search", query="angular", from_date="2025-04-12").data["count"], 1)
        self.assertEqual(self.call("docs_search", query="angular", to_date="2025-02-29").status_code, 400)
        self.assertEqual(self.call("docs_read", path="wiki://projects/alpha/note", target="peer").status_code, 403)

    def test_private_draft_and_conflict(self):
        args = dict(path=self.path, markdown="changed", expected_sha256="0"*64)
        conflict = self.call("docs_update", **args)
        self.assertEqual(conflict.status_code, 409, conflict)
        self.assertIn("conflict_details", conflict.extra)
        self.assertNotIn("conflict_details", self.call("docs_update", self.b, **args).extra)
        args["base_sha256"] = args.pop("expected_sha256")
        key = self.call("draft_save", **args).data["id"]
        self.assertEqual(self.call("draft_list", self.b, id=key).data["drafts"], [])
        self.assertEqual(self.call("draft_discard", self.b, id=key).data["removed"], 0)
        self.assertNotIn("markdown", self.call("draft_list").data["drafts"][0])
        self.assertEqual(self.call("draft_list", id=key).data["drafts"][0]["markdown"], "changed")
        self.assertEqual(self.env.storage.read_document(self.path).sha256, self.doc.sha256)
        self.assertEqual(self.call("draft_discard", id=key).data["removed"], 1)

    def test_policy_aliases_protect_raw_and_diff(self):
        for flag in ("privacy: never-ai", "never_ai: true", "tags: [never-ai]"):
            self.env.storage.write_text(self.path, f"---\n{flag}\n---\nprivate")
            self.assertEqual(self.call("docs_read", path=self.path).status_code, 403)
            response = self.call("docs_update", path=self.path, markdown="x", expected_sha256="0"*64)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("conflict_details", response.extra)

    def test_aggregate_feedback(self):
        path = "projects/alpha/knowledge/test.md"
        self.env.storage.write_text(path, "# test")
        self.assertEqual(self.call("knowledge_feedback", path=path, result="hit").data, {"hit": 1, "miss": 0})
        self.assertEqual(self.call("knowledge_feedback", path=path, result="miss", note="test").status_code, 400)
        self.assertEqual(self.call("docs_read", path=self.path).data["usage"]["views"], 1)
        self.assertEqual(self.env.storage.read_document(path).raw, "# test")

    def test_audit(self):
        activity = self.svc.activity
        activity.audit("/api/v1/tools/docs_read?text=secret", 403, "bot")
        activity.audit("/api/v1/projects/secret", 200, "owner")
        rows = activity.events()
        self.assertEqual(rows[-1]["action"], "docs_read")
        self.assertNotIn("secret", json.dumps(rows))
        self.assertNotIn("tier", rows[0])
        with activity.connection() as db:
            db.execute("UPDATE events SET ts=?", (time.time()-3*86400,))
        self.assertEqual(activity.events(), [])

    def test_vault_exact_card(self):
        path = "_shared/_vault/cards/item.md"
        self.env.storage.write_text(path, "# hiddenvector")
        self.assertEqual(self.call("docs_read", path=path).status_code, 403)
        self.rec.vault_grants = ("cards/item.md",)
        self.assertNotIn("vault_grants", self.rec.to_dict())
        self.assertEqual(self.call("docs_read", path=path).data["body"], "# hiddenvector")
        self.assertEqual(self.call("docs_read", path=path+"x.md").status_code, 403)
        self.assertEqual(self.call("docs_update", path=path, markdown="x").status_code, 403)
        self.assertEqual(self.call("docs_read", self.b, path=path).status_code, 403)
        self.assertNotIn(path, self.call("docs_tree", prefix="_shared").data["files"])
        self.env.indexer.rebuild_index()
        self.assertEqual(self.call("docs_search", query="hiddenvector").data["count"], 0)
        self.assertEqual(self.env.siyuan_sync.sync_track_a_to_siyuan(path).status, "disabled")
        with self.assertRaises(ValueError):
            ProjectRecord("q", "projects/q", vault_grants=["../cards/item.md"])

    def test_shared_spaces(self):
        path = "_shared/common/guide.md"
        args = dict(path=path, markdown="test")
        self.assertEqual(self.call("docs_create", **args).status_code, 403)
        self.rec.common_write = True
        self.assertTrue(self.call("docs_create", **args).ok)
        self.assertTrue(self.call("docs_read", self.b, path=path).ok)
        bot_path = "_bots/_shared/a.md"
        self.env.storage.write_text(bot_path, "# bot")
        self.assertEqual(self.call("docs_read", path=bot_path).status_code, 403)
        self.assertTrue(self.call("docs_read", self.env.bot_principal, path=bot_path).ok)

    def test_ack_checks_current_sender_scope(self):
        peer_bot = Principal("bot:peer", "bot", "peer")
        res = self.call("dispatch_send", self.a, target_project="peer", title="Notice", body="example")
        self.assertTrue(res.ok, res)
        self.rec.visibility = "isolated"
        reply = self.call("dispatch_ack", peer_bot, msg_id=res.data["msg_id"])
        self.assertEqual(reply.status_code, 403)
        self.assertNotIn("body", reply.data)

    def test_scoped_bot(self):
        bot = Principal("bot:helper", "bot", "alpha")
        path = "clients/corp-isolated-a/a.md"
        self.env.storage.write_text(path, "test")
        self.assertEqual(self.call("docs_read", bot, path=path).status_code, 403)
        self.assertEqual(self.call("asset_list", bot, target="corp-isolated-a").status_code, 403)
        group = Principal("bot:group", "bot", project_group="alpha-grp")
        self.assertEqual(self.call("docs_read", group, path=path).status_code, 403)
        self.rec.allow_read_from = ("corp-isolated-a",)
        self.assertTrue(self.call("docs_read", bot, path=path).ok)
        self.assertEqual(self.call("docs_create", bot, path=path+"x.md", markdown="test").status_code, 403)
        self.assertEqual(self.svc.asset_upload(bot, "corp-isolated-a", filename="test.txt", data=b"text").status_code, 403)

    def test_offline_eval(self):
        from evals.__main__ import run, compare
        report = run()
        self.assertEqual(report["metrics"]["gate"], "PASS")
        self.assertTrue(compare(report, report))
