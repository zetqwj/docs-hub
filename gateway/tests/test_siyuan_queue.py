"""Unit tests for async SiYuanMirrorQueue, fail-visible retries, and /healthz telemetry."""

from __future__ import annotations

import json
import threading
import time
import unittest
import urllib.request
from typing import Any

from docs_gateway.adapters.siyuan_client import HttpSiYuanClient
from docs_gateway.adapters.siyuan_queue import SiYuanMirrorQueue
from docs_gateway.adapters.siyuan_sync import SiYuanSyncAdapter
from docs_gateway.server.http_app import create_agent_api_server
from tests.helpers import FakeSiYuanClient, GatewayTestEnv
from tests.test_siyuan_http_and_poller import MockSiYuanState, start_mock_siyuan_server


class SlowFlakySiYuanClient(FakeSiYuanClient):
    """Test double simulating slow SiYuan writes and controllable transient/permanent errors."""

    def __init__(self, *, delay_seconds: float = 0.0, fail_counts: dict[str, int] | None = None) -> None:
        super().__init__()
        self.delay_seconds = delay_seconds
        self.fail_counts: dict[str, int] = dict(fail_counts or {})
        self.attempts_by_path: dict[str, int] = {}
        self.gate = threading.Event()
        self.gate.set()
        self.entered_first = threading.Event()

    def put_doc(
        self, notebook: str, doc_path: str, markdown: str, *, readonly: bool, rel_path: str = ""
    ) -> str:
        self.entered_first.set()
        self.gate.wait(timeout=5.0)
        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)
        key = rel_path or f"{notebook}{doc_path}.md"
        self.attempts_by_path[key] = self.attempts_by_path.get(key, 0) + 1
        remaining = self.fail_counts.get(key, 0)
        if remaining > 0:
            self.fail_counts[key] = remaining - 1
            raise RuntimeError(f"Simulated SiYuan transient error on {key}")
        return super().put_doc(notebook, doc_path, markdown, readonly=readonly, rel_path=rel_path)


class TestSiYuanMirrorQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True, enable_siyuan=False)
        self.env.storage.write_text(
            "projects/alpha/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: guide\nlifecycle: active\n---\n# Alpha\n",
        )
        self.env.storage.write_text(
            "projects/alpha/README.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: overview\nlifecycle: active\n---\n# Head\n",
        )
        self.env.storage.write_text(
            "projects/alpha/pages/tasks.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: todo\nlifecycle: active\n---\n- [ ] Task\n",
        )
        self.env.indexer.rebuild_index()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_write_endpoints_return_fast_with_slow_siyuan_and_expose_healthz(self) -> None:
        slow_client = SlowFlakySiYuanClient(delay_seconds=0.35)
        adapter = SiYuanSyncAdapter(
            self.env.state_dir / "slow_siyuan.db",
            self.env.storage,
            slow_client,
            clock=self.env.clock,
        )
        queue = SiYuanMirrorQueue(adapter, max_attempts=3, base_backoff_seconds=0.02)
        self.env.service.siyuan_sync = adapter
        self.env.service.siyuan_queue = queue

        api = create_agent_api_server(self.env.service, host="127.0.0.1", port=0)
        api_url = f"http://127.0.0.1:{api.server_address[1]}"
        t = threading.Thread(target=api.serve_forever, daemon=True)
        t.start()
        try:
            t0 = time.monotonic()
            r1 = self.env.service.dispatch_tool(
                "docs_create",
                self.env.alpha_principal,
                {
                    "target": "alpha",
                    "path": "notes/fast_note.md",
                    "markdown": "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\n---\n# Fast\n",
                },
            )
            r2 = self.env.service.dispatch_tool(
                "docs_append", self.env.alpha_principal, {"target": "alpha", "path": "README.md", "markdown": "Notes"},
            )
            r3 = self.env.service.dispatch_tool(
                "docs_update", self.env.alpha_principal, {"target": "alpha", "path": "guides/intro.md", "markdown": "# Final"}
            )
            elapsed = time.monotonic() - t0
            self.assertEqual((r1.status_code, r2.status_code, r3.status_code), (201, 200, 200))
            self.assertEqual(r1.data["siyuan_sync"], "queued")
            self.assertEqual(r2.data["siyuan_sync"], "queued")
            self.assertEqual(r3.data["siyuan_sync"], "queued")
            # 3 writes with 0.35s SiYuan delay each would take >= 1.05s synchronously; async returns well under 0.3s
            self.assertLess(elapsed, 0.30)

            with urllib.request.urlopen(f"{api_url}/healthz", timeout=3) as resp:
                h_busy = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(h_busy["status"], "ok")
            self.assertGreater(h_busy["siyuan_queue"]["queue_depth"], 0)

            self.assertTrue(queue.flush(timeout=5.0))
            with urllib.request.urlopen(f"{api_url}/healthz", timeout=3) as resp:
                h_done = json.loads(resp.read().decode("utf-8"))
            q_stats = h_done["siyuan_queue"]
            self.assertEqual(q_stats["queue_depth"], 0)
            self.assertEqual(q_stats["processed_count"], 3)
            self.assertEqual(q_stats["failed_count"], 0)
            self.assertIsNone(q_stats["last_error"])
            self.assertEqual(len(slow_client.puts), 3)
            self.assertTrue(all(p["readonly"] is True for p in slow_client.puts))
        finally:
            queue.stop(timeout=2.0)
            api.shutdown()
            api.server_close()
            t.join(timeout=2.0)

    def test_duplicate_path_coalescing_mirrors_latest_state(self) -> None:
        client = SlowFlakySiYuanClient()
        client.gate.clear()  # Pause worker while we queue multiple updates
        adapter = SiYuanSyncAdapter(
            self.env.state_dir / "coalesce.db",
            self.env.storage,
            client,
            clock=self.env.clock,
        )
        queue = SiYuanMirrorQueue(adapter, max_attempts=3, base_backoff_seconds=0.01)
        try:
            blocker = "projects/alpha/notes/blocker.md"
            target = "projects/alpha/notes/coalesced.md"
            self.env.storage.write_text(blocker, "# Blocker\n")
            self.env.storage.write_text(target, "# Version 1\n")

            queue.enqueue(blocker)
            self.assertTrue(client.entered_first.wait(timeout=2.0))

            # Rapidly update target 4 times while blocker is in-flight
            for idx in range(1, 5):
                self.env.storage.write_text(target, f"# Version {idx}\n")
                queue.enqueue(target)

            self.assertEqual(queue.stats()["pending_count"], 1)
            client.gate.set()
            self.assertTrue(queue.flush(timeout=3.0))

            self.assertEqual(client.attempts_by_path[target], 1)
            mirrored = client.get_doc("projects", "/alpha/notes/coalesced")
            self.assertIsNotNone(mirrored)
            assert mirrored is not None
            self.assertEqual(mirrored[1], "# Version 4\n")
        finally:
            client.gate.set()
            queue.stop(timeout=2.0)

    def test_fail_visible_retry_transient_success_and_permanent_failure(self) -> None:
        transient_path = "projects/alpha/notes/transient.md"
        permanent_path = "projects/alpha/notes/permanent.md"
        self.env.storage.write_text(transient_path, "# Transient\n")
        self.env.storage.write_text(permanent_path, "# Permanent\n")

        client = SlowFlakySiYuanClient(fail_counts={transient_path: 1, permanent_path: 5})
        adapter = SiYuanSyncAdapter(
            self.env.state_dir / "flaky.db",
            self.env.storage,
            client,
            clock=self.env.clock,
        )
        queue = SiYuanMirrorQueue(adapter, max_attempts=3, base_backoff_seconds=0.02)
        try:
            queue.enqueue(transient_path)
            self.assertTrue(queue.flush(timeout=3.0))
            st1 = queue.stats()
            self.assertEqual(st1["processed_count"], 1)
            self.assertEqual(st1["failed_count"], 0)
            self.assertEqual(st1["retry_count"], 1)
            self.assertEqual(st1["retrying_paths"], [])
            self.assertIsNotNone(st1["last_error"])
            self.assertEqual(client.attempts_by_path[transient_path], 2)

            queue.enqueue(permanent_path)
            self.assertTrue(queue.flush(timeout=3.0))
            st2 = queue.stats()
            self.assertEqual(st2["processed_count"], 1)
            self.assertEqual(st2["failed_count"], 1)
            self.assertEqual(st2["retrying_paths"], [])
            self.assertEqual(client.attempts_by_path[permanent_path], 3)
            self.assertEqual(st2["last_error"]["rel_path"], permanent_path)
            self.assertEqual(st2["last_error"]["attempt"], 3)
        finally:
            queue.stop(timeout=2.0)

    def test_new_doc_via_queue_preserves_ro_wiki_links_footnotes_and_folder_index(self) -> None:
        mock_state = MockSiYuanState()
        server, base_url = start_mock_siyuan_server(mock_state)
        http_client = HttpSiYuanClient(base_url=base_url, api_token="test-siyuan-token")
        adapter = SiYuanSyncAdapter(
            self.env.state_dir / "http_q.db",
            self.env.storage,
            http_client,
            clock=self.env.clock,
        )
        queue = SiYuanMirrorQueue(adapter, max_attempts=2, base_backoff_seconds=0.01)
        self.env.service.siyuan_sync = adapter
        self.env.service.siyuan_queue = queue
        try:
            box_id = http_client.resolve_notebook_id("projects", create_if_missing=True)
            assert box_id is not None
            f_alpha = mock_state.add_doc(box_id, "/alpha", "")
            f_ws = mock_state.add_doc(box_id, "/alpha/notes", "")
            base_id = mock_state.add_doc(box_id, "/alpha/guides/intro", "# Base\n")

            res = self.env.service.dispatch_tool(
                "docs_create",
                self.env.alpha_principal,
                {
                    "target": "alpha",
                    "path": "notes/linked.md",
                    "markdown": (
                        "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\n---\n"
                        "# Linked\n\nSee wiki://projects/alpha/guides/intro and note[^1].\n"
                    ),
                },
            )
            self.assertEqual(res.status_code, 201)
            self.assertTrue(queue.flush(timeout=3.0))

            linked = next(d for d in mock_state.docs.values() if d["hpath"] == "/alpha/notes/linked")
            self.assertEqual(linked["attrs"]["custom-ro"], "true")
            self.assertIn(f"(({base_id} ", linked["markdown"])
            self.assertIn(r"\[fn:1]", linked["markdown"])
            self.assertNotIn("[^1]", linked["markdown"])
            # Folder index refreshed automatically for new doc
            self.assertIn(f'- 📄 (({linked["id"]} "linked"))', mock_state.docs[f_ws]["markdown"])
            self.assertIn(f'- 📁 (({f_ws} "notes"))', mock_state.docs[f_alpha]["markdown"])
        finally:
            queue.stop(timeout=2.0)
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
