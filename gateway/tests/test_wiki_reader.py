import json
import sqlite3
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from unittest.mock import Mock

from docs_gateway.server.approval_ui import create_owner_ui_server
from docs_gateway.wiki.compiler import LibrarianCompiler
from docs_gateway.wiki.model import generate
from tests.helpers import GatewayTestEnv


class ReaderTest(unittest.TestCase):
    key = "articles/night"
    page = "/" + key
    api = "/api/pages/" + key
    path = "projects/alpha/night.md"

    def setUp(self):
        self.env = GatewayTestEnv()
        self.addCleanup(self.env.cleanup)
        svc = self.env.service
        svc.activity.usage = False
        self.env.storage.write_text(self.path, "# Night\n## Sky\nStars[^1]\n\n[^1]: Bright.\n\n"
                                    "| Size | Name |\n| --- | --- |\n| Big | Sun |\n<script>bad</script>")
        self.env.storage.write_text("projects/alpha/stars.md", "Many stars.")
        self.config = {"pages": {
            self.key: {"title": "Night", "project": "alpha", "sources": ["night.md"], "tags": ["sky"]},
            "concepts/stars": {"title": "Stars", "project": "alpha", "sources": ["stars.md"]}}}
        self.wiki = svc.wiki = LibrarianCompiler(svc, self.config)
        self.wiki.run()
        self.refresh()
        self.server = create_owner_ui_server(svc, host="127.0.0.1", port=0)
        worker = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def refresh(self):
        self.revision = self.wiki.visible()[self.key]["digest"]

    def read(self, route="", code=200, data=None, owner=True, **headers):
        if owner:
            headers["Tailscale-User-Login"] = "owner@tailnet.local"
        headers.setdefault("X-Wiki-Revision", self.revision)
        headers.setdefault("Content-Type", "application/json")
        body = None if data is None else json.dumps(data)
        with closing(HTTPConnection(*self.server.server_address, timeout=4)) as conn:
            conn.request("GET" if body is None else "POST", "/dash/wiki" + route, body, headers)
            response = conn.getresponse()
            text = response.read().decode()
            self.assertEqual(response.status, code, route)
            if not owner:
                return
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            if code == 200 and route.startswith("/api/"):
                return json.loads(text)["data"]
            if code == 200:
                self.assertIn("script-src 'sha256-", response.getheader("Content-Security-Policy"))
            return text

    def test_browse(self):
        for route in ("", self.page, "/api/search?q=night", self.api + "/history", self.page + "/source/1"):
            self.read(route, 403, owner=False)
        self.read(self.api + "/discussions", 403, data={}, owner=False)
        for route in ("", "/category/articles", "/tag/sky", "?q=bright", "?page=articles/night"):
            self.assertIn("Night", self.read(route))
        self.assertIn("검색 결과 · bright (1)", self.read("?q=bright"))
        page = self.read(self.page)
        for part in ("zw-toc", "zw-table", "fn-btn", "href='/dash/wiki/concepts/stars'",
                     "&lt;script&gt;bad", "zw-theme-toggle", "zw-history-tbody", "원문 보기"):
            self.assertIn(part, page)
        for view in (page, self.read(), self.read(self.page + "/source/1")):
            self.assertEqual(view.count("<footer class='zw-credit'>docs-hub by "), 1)
        self.assertEqual(page.count("<script"), 1)
        self.assertIn("Bright.", self.read(self.page + "/source/1"))
        self.read(self.page + "/source/0", 404)
        self.assertEqual(self.read("/api/search?q=sky")["results"][0]["slug"], "night")
        self.env.service.wiki = None
        self.read("", 404)

    def test_discuss_and_revoke(self):
        route = self.api + "/discussions"
        data = dict(title="Test", body="See test@example.org")
        self.read(route, 403, data, **{"Sec-Fetch-Site": "cross-site"})
        self.read(route, 400, data, **{"Content-Type": "text/plain"})
        self.read(route, 400, dict(title="x", body=""))
        tid = self.read(route, data=data)["thread_id"]
        reply = f"{route}/{tid}/reply"
        self.read(reply, data={"body": "Agreed", "resolve": True})
        self.read(reply, 409, data=data)
        thread = self.read(route)["threads"][0]
        self.assertEqual(thread["status"], "resolved")
        self.assertEqual(len(thread["messages"]), 2)
        self.assertNotIn("@", str(thread))
        self.env.registry.get("alpha").visibility = "isolated"
        for path in (self.page, self.page + "/source/1", route, self.api + "/history", self.api + "/access"):
            self.read(path, 404)
        self.read(route, 404, data)
        self.assertEqual(self.read("/api/search?q=sky")["results"], [])
        self.wiki.run()
        self.env.registry.get("alpha").visibility = "shared"
        self.wiki.run()
        self.assertFalse(self.read(route)["threads"])

    def test_retry_history_and_scope(self):
        route = self.api + "/history"
        talk = self.api + "/discussions"
        self.read(talk, data=dict(title="Test", body="Please keep"))
        self.env.storage.write_text(self.path, "New sky")
        self.wiki.generate = Mock(side_effect=TimeoutError)
        self.assertEqual(self.wiki.run()["skipped"], 1)
        self.read(route, 404)
        self.wiki.generate = generate
        self.wiki.run()
        self.read(route, 409)
        self.refresh()
        self.assertIn("Please keep", str(self.read(talk)))
        rows = self.read(route)["versions"]
        self.assertEqual(len(rows), 2)
        diff = self.read(route + "/" + str(rows[0]["id"]))["diff"]
        self.assertIn("+New sky", diff)
        self.assertIn("-## Sky", diff)
        self.config["pages"][self.key]["sources"] = ["stars.md"]
        self.wiki.run()
        self.refresh()
        self.assertEqual(len(self.read(route)["versions"]), 1)
        self.assertFalse(self.read(talk)["threads"])

    def test_counts(self):
        self.read(self.page)
        self.assertEqual(self.read(self.api + "/access"), {"enabled": False, "entries": []})
        self.env.service.activity.usage = True
        self.read(self.page)
        entry, = self.read(self.api + "/access")["entries"]
        self.assertEqual(set(entry), {"day", "views"})
        self.assertEqual(entry["views"], 1)

    def test_interrupted_header_hides_page_but_keeps_history(self):
        talk = self.api + "/discussions"
        self.read(talk, data=dict(title="Check", body="Still needed"))
        self.env.storage.write_text(self.path, "---\nproject: alpha\n")
        self.wiki.generate = Mock(return_value="Unexpected")
        self.assertEqual(self.wiki.run()["skipped"], 1)
        self.wiki.generate.assert_not_called()
        self.read(talk, 404)
        self.env.storage.write_text(self.path, "---\nproject: alpha\n---\nSky")
        self.wiki.generate = generate
        self.wiki.run()
        self.refresh()
        self.assertIn("Still needed", str(self.read(talk)))
        self.assertEqual(len(self.read(self.api + "/history")["versions"]), 2)

    def test_restricted_header(self):
        self.wiki.generate = Mock(return_value="Should never run")
        for prefix, flag in [("", "ai_policy: never-ai # exclude"), ("\ufeff", "ai_policy: never-ai"),
                             ("", "owner_scope: private # restricted"), ("", "never_ai: true # exclude")]:
            self.env.storage.write_text(self.path, prefix + "---\n" + flag + "\n---\nText")
            self.assertEqual(self.wiki.run()["skipped"], 1)
            self.read(self.page, 404)
        self.wiki.generate.assert_not_called()

    def test_upgrade_and_limit(self):
        with closing(sqlite3.connect(self.wiki.path)) as db, db:
            db.execute("DROP TABLE revisions")
        self.wiki = self.env.service.wiki = LibrarianCompiler(self.env.service, self.config)
        self.assertEqual(self.wiki.run()["unchanged"], 2)
        self.assertEqual(len(self.read(self.api + "/history")["versions"]), 1)
        for idx in range(21):
            self.env.storage.write_text(self.path, f"Number {idx}")
            self.wiki.run()
        self.refresh()
        self.assertEqual(len(self.read(self.api + "/history")["versions"]), 20)
