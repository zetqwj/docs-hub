"""Document editing in an empty library and in optional collections."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from docs_gateway.core.registry import ProjectRecord, RegistryError
from docs_gateway.server.dashboard_api import build_project_detail
from tests.helpers import GatewayTestEnv


class TestDocuments(unittest.TestCase):
    def setUp(self):
        self.env = GatewayTestEnv(git_enabled=True)
        self.addCleanup(self.env.cleanup)
        self.svc = self.env.service
        self.user = self.env.alpha_principal
        self.path = "custom/one.md"

    def call(self, action, markdown="", **args):
        payload = {"target": "alpha", "path": self.path, "markdown": markdown, **args}
        return self.svc.dispatch_tool(action, self.user, payload)

    def test_plain_document_and_custom_overview(self):
        rec = self.env.registry.get("alpha")
        rec.overview = self.path
        self.assertFalse(build_project_detail(self.svc, rec)["overview"]["exists"])
        self.assertTrue(self.call("doc_lint_run").data["ok"])
        self.assertEqual(self.call("docs_create", "# Title").status_code, 201)
        self.assertEqual(self.call("docs_update", "# Changed").status_code, 200)
        self.assertEqual(build_project_detail(self.svc, rec)["overview"]["body"], "# Changed")
        self.assertEqual(self.svc.project_summary(self.user, "alpha").data["overview"], ["# Changed"])
        self.assertTrue(self.call("doc_lint_run").data["ok"])
        self.svc.owner_retire_project("alpha")
        self.assertEqual(self.env.registry.get("alpha").overview, self.path)

    def test_overview_must_stay_in_project(self):
        for path in ("/x.md", "folder/../x.md", "image.png", ".git/info.md"):
            with self.assertRaises(RegistryError):
                ProjectRecord("a", "projects/a", overview=path)

    def test_append_preserves_bytes_and_checks_digest(self):
        first = "---\r\nwrite_mode: append_only\r\n---\r\n# 제목\r\n"
        digest = self.call("docs_create", first).data["sha256"]
        edit = self.call("docs_append", "한 줄\n", expected_sha256=digest)
        self.assertTrue(edit.ok, edit.to_dict())
        raw = (self.env.docs_dir / "projects/alpha" / self.path).read_bytes()
        self.assertEqual(raw, (first + "한 줄\n").encode())
        self.assertEqual(edit.data["sha256"], sha256(raw).hexdigest())
        stale = self.call("docs_append", "new", expected_sha256=digest)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.call("docs_read").data["raw"], raw.decode())

    def test_update_patch_mirror_and_append_permissions(self):
        for mode in ("read_only", "append_only"):
            self.path = f"pages/{mode}.md"
            created = self.call("docs_create", f"---\nwrite_mode: {mode}\n---\nHello")
            self.assertEqual(self.call("docs_update", "replacement").status_code, 403)
            edit = self.call("docs_patch", old_text="Hello", new_text="changed", expected_sha256=created.data["sha256"])
            self.assertEqual(edit.status_code, 403)
            mirror = self.svc.mirror_push(self.env.mirror_principal, {
                "target": "alpha", "path": self.path, "markdown": "# import"
            })
            self.assertEqual(mirror.status_code, 403)
            self.assertEqual(self.call("docs_append", "!").status_code, 403 if mode == "read_only" else 200)

    def test_append_enforces_project_and_managed_paths(self):
        self.assertEqual(self.call("docs_append", "unknown").status_code, 404)
        self.assertEqual(self.call("docs_create", "---\nwrite_mode: typo\n---\n").status_code, 400)
        self.assertTrue(self.call("docs_create", "Text").ok)
        peer = self.svc.docs_append(self.env.peer_principal, {"target": "alpha", "path": self.path, "markdown": "!"})
        self.assertEqual(peer.status_code, 403)
        for path in ("_dispatch/message.md", "knowledge/KNOWLEDGE_MAP.md"):
            self.assertEqual(self.call("docs_append", "!", path=path).status_code, 403)
        self.assertEqual(self.call("docs_append", "!", path="_assets/example.md").status_code, 400)

    def test_no_implicit_metadata_change(self):
        self.assertTrue(self.call("docs_create", "---\nproject: alpha\n").ok)
        self.assertFalse(self.call("doc_lint_run").data["ok"])
        self.assertEqual(self.call("docs_append", "---\ntext").error_code, "METADATA_CHANGE")

    def test_concurrent_fragments_and_private_git_identity(self):
        with patch.dict("os.environ", {"GIT_AUTHOR_NAME": "Test Person", "GIT_COMMITTER_NAME": "Test Person"}):
            self.assertTrue(self.call("docs_create", "# List\n").ok)
            parts = [f"line-{i}\n" for i in range(6)]
            with ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(lambda s: self.call("docs_append", s), parts))
            self.assertTrue(all(r.ok for r in results))
            self.assertCountEqual(self.call("docs_read").data["raw"].splitlines(True)[1:], parts)
        history = subprocess.check_output(["git", "log", "--format=%an %cn"], cwd=self.env.docs_dir, text=True)
        self.assertNotIn("Test Person", history)

    def test_ordinary_nested_folder_and_sample_card(self):
        self.assertTrue(self.call("docs_create", "Hello", path="notes/knowledge/plain.md").ok)
        self.assertTrue(self.call("docs_create", "# Alpha", path="README.md").ok)
        sample = Path(__file__).resolve().parents[2] / "skills/knowledge-example/SKILL.md"
        text = sample.read_text(encoding="utf-8").split("```markdown\n")[1].split("```")[0]
        card = text.replace("project-alpha", "alpha")
        path = "knowledge/concepts/markdown.md"
        self.assertTrue(self.call("docs_create", card, path=path).ok)
        self.assertTrue(self.call("docs_append", "\nUseful.", path=path).ok)
        self.assertTrue(self.call("doc_lint_run").data["ok"])
        self.assertIn("Markdown", self.call("knowledge_map").data["body"])

    def test_private_import_respects_protected_modes(self):
        env = GatewayTestEnv(enable_siyuan=True)
        self.addCleanup(env.cleanup)
        for mode in ("read_only", "append_only"):
            path = f"_private/{mode}.md"
            doc = env.storage.write_text(path, f"---\nwrite_mode: {mode}\n---\n# Local")
            result = env.siyuan_sync.sync_private_from_siyuan(path, "# Edit", env.clock() - timedelta(seconds=30))
            self.assertEqual(result.status, "protected")
            self.assertEqual(env.storage.read_text(path), doc.raw)
