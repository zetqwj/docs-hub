"""Unit tests for HttpSiYuanClient (SiYuan v3.8.12 parity) and background private-notes poller."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest import mock
from zoneinfo import ZoneInfo

from docs_gateway.adapters.siyuan_client import HttpSiYuanClient, clean_exported_markdown, normalize_hpath
from docs_gateway.adapters.siyuan_sync import SiYuanSyncAdapter
from docs_gateway.server.main import read_poll_interval_seconds, start_siyuan_private_poller
from tests.helpers import GatewayTestEnv

KST = ZoneInfo("Asia/Seoul")


class MockSiYuanState:
    """In-memory SiYuan v3.8.12 backend state for local HTTP server tests."""

    def __init__(self, expected_token: str = "test-siyuan-token") -> None:
        self.expected_token = expected_token
        self.notebooks: dict[str, str] = {"_private": "box-private", "_ops": "box-infra"}
        self.docs: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_sql_count = 0
        self.counter = 0

    def add_doc(self, box_id: str, hpath: str, markdown: str, updated: str = "20261209135950") -> str:
        self.counter += 1
        doc_id = f"20261209140000-doc{self.counter:03d}"
        self.docs[doc_id] = {
            "id": doc_id, "box": box_id, "hpath": hpath,
            "markdown": markdown, "updated": updated, "attrs": {},
        }
        return doc_id

    def handle(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((path, payload))
        if path == "/api/notebook/lsNotebooks":
            nbs = [{"id": nb_id, "name": name} for name, nb_id in self.notebooks.items()]
            return {"code": 0, "msg": "", "data": {"notebooks": nbs}}
        if path == "/api/notebook/createNotebook":
            name = str(payload["name"])
            self.counter += 1
            nb_id = f"box-new-{self.counter}"
            self.notebooks[name] = nb_id
            return {"code": 0, "msg": "", "data": {"notebook": {"id": nb_id, "name": name}}}
        if path == "/api/filetree/getIDsByHPath":
            ids = [
                d["id"] for d in self.docs.values()
                if d["box"] == payload["notebook"] and d["hpath"] == payload["path"]
            ]
            return {"code": 0, "msg": "", "data": ids}
        if path == "/api/filetree/createDocWithMd":
            doc_id = self.add_doc(payload["notebook"], payload["path"], payload["markdown"])
            return {"code": 0, "msg": "", "data": doc_id}
        if path == "/api/block/updateBlock":
            doc = self.docs[payload["id"]]
            doc["markdown"] = payload["data"]
            doc["updated"] = "20261209140001"
            return {"code": 0, "msg": "", "data": [{"doOperations": []}]}
        if path == "/api/attr/setBlockAttrs":
            self.docs[payload["id"]]["attrs"].update(payload["attrs"])
            return {"code": 0, "msg": "", "data": None}
        if path == "/api/query/sql":
            if self.fail_sql_count > 0:
                self.fail_sql_count -= 1
                return {"code": -1, "msg": "transient sql error", "data": None}
            m = re.search(r"box='([^']+)'", payload["stmt"])
            box = m.group(1) if m else ""
            rows = [
                {"id": d["id"], "hpath": d["hpath"], "updated": d["updated"]}
                for d in sorted(self.docs.values(), key=lambda x: x["hpath"])
                if d["box"] == box
            ]
            return {"code": 0, "msg": "", "data": rows}
        if path == "/api/export/exportMdContent":
            doc = self.docs[payload["id"]]
            md = doc["markdown"]
            if payload.get("yfm", True):
                md = f"---\ntitle: t\ndate: 2026-12-09\nlastmod: 2026-12-09\n---\n\n{md}"
            return {"code": 0, "msg": "", "data": {"hPath": doc["hpath"], "content": md}}
        return {"code": -1, "msg": f"unknown endpoint {path}", "data": None}


def start_mock_siyuan_server(state: MockSiYuanState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            auth = self.headers.get("Authorization", "")
            if auth != f"Token {state.expected_token}":
                self.send_response(401)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            result = state.handle(self.path, json.loads(raw))
            body = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class TestHttpSiYuanAndPoller(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True, enable_siyuan=False)
        self.mock_state = MockSiYuanState()
        self.server, self.base_url = start_mock_siyuan_server(self.mock_state)
        self.client = HttpSiYuanClient(base_url=self.base_url, api_token="test-siyuan-token")
        self.adapter = SiYuanSyncAdapter(
            self.env.state_dir / "http_siyuan.db",
            self.env.storage,
            self.client,
            debounce_seconds=5.0,
            clock=self.env.clock,
        )
        self.env.service.siyuan_sync = self.adapter

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.env.cleanup()

    def test_notebook_resolution_auto_create_update_vs_create_and_attrs(self) -> None:
        self.assertEqual(normalize_hpath("/hub-ops/guides/intro.md"), "/hub-ops/guides/intro")
        self.assertEqual(
            clean_exported_markdown("---\ntitle: Note\nlastmod: 2026-12-09\n---\n\n# Hello\u200b `x`\n"),
            "# Hello `x`\n",
        )

        # Auto-create missing notebook projects + create new doc with custom-ro=true
        rel_proj = "projects/alpha/guides/intro.md"
        self.env.storage.write_text(rel_proj, "# Alpha v1\n")
        res1 = self.adapter.sync_track_a_to_siyuan(rel_proj)
        self.assertEqual(res1.status, "synced_to_siyuan")
        self.assertIn("projects", self.mock_state.notebooks)
        assert res1.doc_id is not None
        doc_rec = self.mock_state.docs[res1.doc_id]
        self.assertEqual(doc_rec["hpath"], "/alpha/guides/intro")
        self.assertEqual(doc_rec["attrs"]["custom-ro"], "true")
        self.assertEqual(doc_rec["attrs"]["custom-tracka-path"], rel_proj)

        # Updating same Track A doc calls updateBlock in-place (not creating duplicate doc)
        self.env.storage.write_text(rel_proj, "# Alpha v2\n")
        res2 = self.adapter.sync_track_a_to_siyuan(rel_proj)
        self.assertEqual(res2.status, "synced_to_siyuan")
        self.assertEqual(res2.doc_id, res1.doc_id)
        self.assertEqual(self.mock_state.docs[res1.doc_id]["markdown"], "# Alpha v2\n")
        update_calls = [c for c in self.mock_state.calls if c[0] == "/api/block/updateBlock"]
        self.assertEqual(len(update_calls), 1)

        # Private note sets custom-ro=false
        rel_priv = "_private/journal.md"
        self.env.storage.write_text(rel_priv, "# Journal v1\n")
        res3 = self.adapter.sync_track_a_to_siyuan(rel_priv)
        assert res3.doc_id is not None
        self.assertEqual(self.mock_state.docs[res3.doc_id]["attrs"]["custom-ro"], "false")
        self.assertEqual(self.mock_state.docs[res3.doc_id]["attrs"]["custom-tracka-path"], rel_priv)

    def test_pull_private_sync_loop_prevention_folder_skip_and_conflict(self) -> None:
        # 1) Track A -> SiYuan push for private note with simulated SiYuan ZWSP quirk
        rel = "_private/memo.md"
        self.env.storage.write_text(rel, "# Memo (`v1`)\n")
        push = self.adapter.sync_track_a_to_siyuan(rel)
        assert push.doc_id is not None
        self.mock_state.docs[push.doc_id]["markdown"] = "# Memo (\u200b`v1`)\n"
        self.mock_state.docs[push.doc_id]["updated"] = "20261209135950"

        # Empty intermediate folder doc + child doc created in SiYuan
        self.mock_state.add_doc("box-private", "/ideas", "\u200d\n", updated="20261209135940")
        child_id = self.mock_state.add_doc("box-private", "/ideas/new_note", "# Phone idea\n", updated="20261209135940")

        indexed: list[str] = []
        results = self.adapter.pull_private_from_siyuan(on_pulled=indexed.append)
        by_path = {r.rel_path: r for r in results}

        # Memo was unchanged after ZWSP cleanup -> loop prevented
        self.assertEqual(by_path[rel].status, "unchanged_loop_prevented")
        # Empty folder /ideas skipped; child doc pulled + Git committed + indexed
        self.assertNotIn("_private/ideas.md", by_path)
        self.assertEqual(by_path["_private/ideas/new_note.md"].status, "pulled_from_siyuan")
        self.assertEqual(self.env.storage.read_text("_private/ideas/new_note.md"), "# Phone idea\n")
        self.assertIn("_private/ideas/new_note.md", indexed)

        # Second poll with unchanged updated stamp -> instant loop prevention
        results2 = self.adapter.pull_private_from_siyuan()
        self.assertTrue(all(r.status == "unchanged_loop_prevented" for r in results2))

        # 2) Concurrent edit on BOTH Track A and SiYuan -> zero-loss conflict split
        self.env.storage.write_text("_private/ideas/new_note.md", "# Local Track A edit\n")
        self.mock_state.docs[child_id]["markdown"] = "# Remote SiYuan edit\n"
        self.mock_state.docs[child_id]["updated"] = "20261209135954"
        os.utime(
            self.env.storage.root / "_private/ideas/new_note.md",
            (datetime(2026, 12, 9, 13, 59, 45, tzinfo=KST).timestamp(),) * 2,
        )
        res_conflict = self.adapter.pull_private_from_siyuan()
        conflict_item = next(r for r in res_conflict if r.rel_path == "_private/ideas/new_note.md")
        self.assertEqual(conflict_item.status, "conflict_preserved")
        assert conflict_item.conflict_path is not None
        self.assertIn("_conflict_261209_1400.md", conflict_item.conflict_path)
        self.assertEqual(self.env.storage.read_text("_private/ideas/new_note.md"), "# Remote SiYuan edit\n")
        self.assertEqual(self.env.storage.read_text(conflict_item.conflict_path), "# Local Track A edit\n")
        git_log = subprocess.check_output(["git", "log", "--oneline"], cwd=self.env.storage.root, text=True)
        self.assertIn("preserve conflict", git_log)

    def test_poller_thread_config_error_resilience_and_live_pull(self) -> None:
        with mock.patch.dict(os.environ, {"SIYUAN_PRIVATE_POLL_SECONDS": "0"}):
            self.assertEqual(read_poll_interval_seconds(), 0.0)
        stop = threading.Event()
        self.assertIsNone(start_siyuan_private_poller(self.env.service, stop, 0.0))

        # First SQL poll fails transiently; second poll succeeds and pulls private note
        self.mock_state.fail_sql_count = 1
        self.mock_state.add_doc("box-private", "/polled_note", "# Pulled by daemon\n", updated="20261209135940")
        thread = start_siyuan_private_poller(self.env.service, stop, 0.05)
        assert thread is not None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.env.storage.exists("_private/polled_note.md"):
                break
            time.sleep(0.05)
        stop.set()
        thread.join(timeout=2.0)

        self.assertTrue(self.env.storage.exists("_private/polled_note.md"))
        self.assertEqual(self.env.storage.read_text("_private/polled_note.md"), "# Pulled by daemon\n")

    def test_legacy_row_latches_without_overwriting_track_a(self) -> None:
        rel = "_private/README.md"
        original = "---\nschema_version: docs-hub.v1\n---\n# Private\n"
        self.env.storage.write_text(rel, original)
        doc_id = self.mock_state.add_doc(
            "box-private", "/README", "---\n\nschema_version: docs-hub.v1  \n\n---\n\n# Private\n",
            updated="20261209135959",
        )
        # Simulate DB row with empty last_remote_hash pushed at 14:00:00
        self.adapter._save_state(rel, "_private", doc_id, self.env.storage.read_document(rel).sha256, "track_a_to_siyuan")
        results = self.adapter.pull_private_from_siyuan()
        self.assertEqual(results[0].status, "unchanged_loop_prevented")
        self.assertEqual(self.env.storage.read_text(rel), original)

    def test_sync_folder_indexes_populates_clickable_refs_and_preserves_track_a(self) -> None:
        # Mirror two docs into projects and add empty intermediate folder docs like real SiYuan
        rel1 = "projects/demo-space/guides/intro.md"
        rel2 = "projects/demo-space/articles/2611/tutorial.md"
        self.env.storage.write_text(rel1, "# Guide\n")
        self.env.storage.write_text(rel2, "# Article\n")
        before_files = set(self.env.storage.list_files("projects"))

        box_id = self.client.resolve_notebook_id("projects", create_if_missing=True)
        assert box_id is not None
        f_root = self.mock_state.add_doc(box_id, "/demo-space", "")
        f_guide = self.mock_state.add_doc(box_id, "/demo-space/guides", "")
        f_articles = self.mock_state.add_doc(box_id, "/demo-space/articles", "")
        f_articles_2611 = self.mock_state.add_doc(box_id, "/demo-space/articles/2611", "")
        r1 = self.adapter.sync_track_a_to_siyuan(rel1)
        r2 = self.adapter.sync_track_a_to_siyuan(rel2)

        updated_count = self.adapter.sync_folder_indexes("projects")
        self.assertEqual(updated_count, 4)
        # Zero files added to Track A
        self.assertEqual(set(self.env.storage.list_files("projects")), before_files)

        root_md = self.mock_state.docs[f_root]["markdown"]
        self.assertIn(f'- 📁 (({f_guide} "guides"))', root_md)
        self.assertIn(f'- 📁 (({f_articles} "articles"))', root_md)
        self.assertEqual(self.mock_state.docs[f_root]["attrs"]["custom-ro"], "true")

        guide_md = self.mock_state.docs[f_guide]["markdown"]
        self.assertIn(f'- 📄 (({r1.doc_id} "intro"))', guide_md)
        wl_md = self.mock_state.docs[f_articles]["markdown"]
        self.assertIn(f'- 📁 (({f_articles_2611} "2611"))', wl_md)
        articles_2611_md = self.mock_state.docs[f_articles_2611]["markdown"]
        self.assertIn(f'- 📄 (({r2.doc_id} "tutorial"))', articles_2611_md)
        # Real leaf doc was not overwritten
        self.assertEqual(self.mock_state.docs[r1.doc_id]["markdown"], "# Guide\n")


if __name__ == "__main__":
    unittest.main()
