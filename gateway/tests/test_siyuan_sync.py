"""Tests for SiYuan 2-track sync: one-way readonly, debounce, loop prevention, and conflicts."""

from __future__ import annotations

import subprocess
import unittest
from datetime import timedelta

from tests.helpers import GatewayTestEnv


class TestSiYuanSyncAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True, enable_siyuan=True)
        assert self.env.siyuan_sync is not None
        self.sync = self.env.siyuan_sync

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_one_way_non_private_sets_readonly_and_prevents_loop(self) -> None:
        rel = "projects/alpha/guides/intro.md"
        self.env.storage.write_text(rel, "# Alpha v1\n")

        first = self.sync.sync_track_a_to_siyuan(rel)
        self.assertEqual(first.status, "synced_to_siyuan")
        self.assertEqual(len(self.env.siyuan_client.puts), 1)
        self.assertTrue(self.env.siyuan_client.puts[0]["readonly"])

        # Re-syncing unchanged content is skipped via last_synced_hash
        second = self.sync.sync_track_a_to_siyuan(rel)
        self.assertEqual(second.status, "unchanged_loop_prevented")
        self.assertEqual(len(self.env.siyuan_client.puts), 1)

        # Reject two-way pull for non-private areas
        with self.assertRaises(ValueError):
            self.sync.sync_private_from_siyuan(rel, "# Remote edit\n", self.env.clock() - timedelta(seconds=10))

    def test_private_two_way_debounce_loop_prevention_and_conflict_split(self) -> None:
        rel = "_private/ideas.md"
        self.env.storage.write_text(rel, "# Idea v1\n")

        # Initial push Track A -> SiYuan (readonly=False for private notes)
        push = self.sync.sync_track_a_to_siyuan(rel)
        self.assertEqual(push.status, "synced_to_siyuan")
        self.assertFalse(self.env.siyuan_client.puts[-1]["readonly"])

        # Echo from SiYuan with same content -> loop prevented
        echo = self.sync.sync_private_from_siyuan(
            rel, "# Idea v1\n", self.env.clock() - timedelta(seconds=10)
        )
        self.assertEqual(echo.status, "unchanged_loop_prevented")

        # Edit within debounce window (< 5s) -> deferred
        debounced = self.sync.sync_private_from_siyuan(
            rel, "# Idea v2 from phone\n", self.env.clock() - timedelta(seconds=2)
        )
        self.assertEqual(debounced.status, "debounced")

        # After debounce window -> cleanly pulled to Track A
        pulled = self.sync.sync_private_from_siyuan(
            rel, "# Idea v2 from phone\n", self.env.clock() - timedelta(seconds=6)
        )
        self.assertEqual(pulled.status, "pulled_from_siyuan")
        self.assertEqual(self.env.storage.read_text(rel), "# Idea v2 from phone\n")

        # Now simulate concurrent conflict: both Track A and SiYuan edited since last_synced_hash
        self.env.storage.write_text(rel, "# Idea v3 local Track A\n")
        conflict = self.sync.sync_private_from_siyuan(
            rel,
            "# Idea v3 remote SiYuan\n",
            self.env.clock() - timedelta(seconds=6),
            local_modified_at=self.env.clock() - timedelta(seconds=12),
        )
        self.assertEqual(conflict.status, "conflict_preserved")
        assert conflict.conflict_path is not None
        self.assertIn("_conflict_261209_1400.md", conflict.conflict_path)

        # Winner (newer remote) kept in original path; loser (local) preserved with zero loss!
        self.assertEqual(self.env.storage.read_text(rel), "# Idea v3 remote SiYuan\n")
        self.assertEqual(self.env.storage.read_text(conflict.conflict_path), "# Idea v3 local Track A\n")

        # Git commits recorded for conflict preservation
        log = subprocess.check_output(["git", "log", "--oneline"], cwd=self.env.storage.root, text=True)
        self.assertIn("preserve conflict", log)


if __name__ == "__main__":
    unittest.main()
