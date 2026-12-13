"""Tests for policy-free StorageCore, frontmatter parser, and ProjectRegistry DAG."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from docs_gateway.core.frontmatter import parse_frontmatter, serialize_frontmatter
from docs_gateway.core.registry import CycleError, ProjectRecord, ProjectRegistry
from docs_gateway.core.storage import PathContainmentError, StorageCore


class TestStorageAndFrontmatter(unittest.TestCase):
    def test_frontmatter_roundtrip_types(self) -> None:
        meta = {
            "schema_version": "docs-hub.v1",
            "project": "project-alpha-sub",
            "depends_on": ["infra", "nas", "storage"],
            "parent_project": None,
            "active_flag": True,
            "count": 42,
            "canonical_ref": "wiki://projects/project-alpha-sub/guides/intro",
        }
        body = "# Title\n\nBody text with [[wiki://_ops/hub-ops/guides/intro]].\n"
        raw = serialize_frontmatter(meta, body)
        parsed_meta, parsed_body = parse_frontmatter(raw)
        self.assertEqual(parsed_meta, meta)
        self.assertEqual(parsed_body, body)

    def test_path_containment_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docs"
            outside = Path(tmp) / "outside.md"
            outside.write_text("secret", encoding="utf-8")
            storage = StorageCore(root, git_enabled=False)

            for bad in ("../outside.md", "/etc/passwd", "a/../../b.md", "a\\b.md", ".git/config", "a\x00b.md"):
                with self.assertRaises(PathContainmentError):
                    storage.resolve_safe_path(bad)

            link_file = root / "projects" / "link.md"
            link_file.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(outside, link_file)
            with self.assertRaises(PathContainmentError):
                storage.read_text("projects/link.md")

            outside_dir = Path(tmp) / "outside_dir"
            outside_dir.mkdir()
            os.symlink(outside_dir, root / "projects" / "linked_dir")
            with self.assertRaises(PathContainmentError):
                storage.write_text("projects/linked_dir/escape.md", "nope")

    def test_git_auto_commit_and_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageCore(Path(tmp) / "docs", git_enabled=True)
            doc = storage.create_text("projects/demo/note.md", "# Hello\n")
            self.assertEqual(doc.rel_path, "projects/demo/note.md")
            with self.assertRaises(FileExistsError):
                storage.create_text("projects/demo/note.md", "# Dup\n")
            log = subprocess.check_output(
                ["git", "log", "--oneline"], cwd=storage.root, text=True
            )
            self.assertIn("create projects/demo/note.md", log)


class TestProjectRegistryDAG(unittest.TestCase):
    def test_multilevel_chain_and_cycle_detection(self) -> None:
        reg = ProjectRegistry(
            [
                ProjectRecord("a", "projects/a"),
                ProjectRecord("b", "projects/b", parent_project="a"),
                ProjectRecord("c", "projects/c", parent_project="b"),
                ProjectRecord("d", "projects/d", parent_project="c"),
            ]
        )
        self.assertTrue(reg.is_descendant("a", "d"))
        self.assertTrue(reg.is_descendant("b", "d"))
        self.assertFalse(reg.is_descendant("d", "a"))
        self.assertEqual(reg.ancestors("d"), ["c", "b", "a"])
        self.assertEqual([r.project for r in reg.descendants("a")], ["b", "c", "d"])

        # Direct self-cycle rejected
        with self.assertRaises(CycleError):
            reg.register(ProjectRecord("x", "projects/x", parent_project="x"))

        # Multi-hop cycle d -> a -> b -> c -> d rejected and rolled back
        with self.assertRaises(CycleError):
            reg.register(ProjectRecord("a", "projects/a", parent_project="d"))
        self.assertIsNone(reg.get("a").parent_project)


if __name__ == "__main__":
    unittest.main()
