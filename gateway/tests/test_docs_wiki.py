import unittest
from unittest.mock import Mock, patch

from docs_gateway.wiki.compiler import LibrarianCompiler
from docs_gateway.wiki.reader import render
from docs_gateway.wiki.model import generate
from tests.helpers import GatewayTestEnv


class WikiTest(unittest.TestCase):
    def setUp(self):
        self.env = GatewayTestEnv()
        self.addCleanup(self.env.cleanup)
        self.path = "projects/alpha/sky.md"
        self.env.storage.write_text(self.path, "# Night\nPlanets are bright. test@example.org")
        self.env.storage.write_text("projects/alpha/space.md", "# Planets\nRock and ice.")
        self.config = {"pages": {
            "articles/night": {"title": "Night", "project": "alpha", "sources": ["sky.md"]},
            "concepts/planets": {"title": "Planets", "project": "alpha", "sources": ["space.md"]}}}
        self.generator = Mock(side_effect=generate)
        self.compiler = LibrarianCompiler(self.env.service, self.config, self.generator)

    def test_refresh(self):
        self.assertEqual(self.compiler.run()["updated"], 2)
        self.assertEqual(self.compiler.run()["unchanged"], 2)
        self.assertEqual(self.generator.call_count, 2)
        pages = self.compiler.visible()
        self.assertEqual(pages["articles/night"]["links"], ["concepts/planets"])
        self.assertEqual(pages["concepts/planets"]["backlinks"], ["articles/night"])
        markup = render(self.compiler, "q=bright")
        self.assertIn("sky.md", markup)
        self.assertNotIn("test@example.org", markup)
        self.env.storage.write_text(self.path, "<script>text</script>")
        self.assertNotIn("articles/night", self.compiler.visible())
        self.assertEqual(self.compiler.run()["updated"], 1)
        self.assertNotIn("<script>", render(self.compiler, "page=articles/night"))
        self.assertIn("&lt;script&gt;", render(self.compiler, "page=articles/night"))

    def test_revoke(self):
        self.compiler.run()
        self.env.storage.write_text(self.path, "---\nai_policy: never-ai\n---\nPlanets")
        self.assertNotIn("articles/night", self.compiler.visible())
        self.assertEqual(self.compiler.run()["skipped"], 1)
        self.env.registry.get("alpha").visibility = "isolated"
        self.assertEqual(self.compiler.visible(), {})
        self.assertEqual(self.compiler.run()["skipped"], 2)
        self.assertEqual(self.generator.call_count, 2)

    def test_scope(self):
        self.env.storage.write_text(self.path, "---\nowner_scope: private\n---\nPlanets")
        self.assertEqual(self.compiler.run()["skipped"], 1)
        self.env.registry.get("alpha").owner_scope = "private"
        self.assertEqual(self.compiler.visible(), {})
        self.assertEqual(self.compiler.run()["skipped"], 2)
        self.assertEqual(self.generator.call_count, 1)

    def test_source_limits(self):
        self.env.storage.write_text(self.path, "corp-isolated-a")
        self.assertEqual(self.compiler.run()["skipped"], 1)
        self.assertEqual(self.generator.call_count, 1)
        self.config["pages"]["articles/night"]["sources"] = ["../peer/readme.md"]
        with self.assertRaises(ValueError):
            LibrarianCompiler(self.env.service, self.config)

    def test_completion(self):
        self.config.update(model="demo", endpoint="https://example.invalid/complete", instructions="Use paragraphs")
        with patch("docs_gateway.wiki.model.urllib.request.build_opener") as factory:
            response = factory.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"choices":[{"message":{"content":"A short article"}}]}'
            self.assertEqual(self.compiler.run()["updated"], 2)
            self.assertIn("A short article", render(self.compiler, ""))
            request = factory.return_value.open.call_args_list[0].args[0]
            self.assertNotIn(b"test@example.org", request.data)
            self.assertIn(b"Use paragraphs", request.data)

    def test_mid_generation(self):
        def revoke(*args):
            self.env.registry.get("alpha").visibility = "full_isolated"
            return "Only visible before revocation"
        self.generator.side_effect = revoke
        self.assertEqual(self.compiler.run()["skipped"], 2)
        self.assertEqual(self.compiler.visible(), {})
