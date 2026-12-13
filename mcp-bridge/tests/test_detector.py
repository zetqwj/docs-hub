"""Tests for `.docs-hub.json` upward auto-detection and strict security validation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from docs_hub_mcp.detector import (
    POINTER_FILENAME,
    SUPPORTED_SCHEMA,
    PointerSecurityError,
    PointerValidationError,
    WorkspacePointer,
    detect_workspace_pointer,
    load_workspace_pointer,
    parse_workspace_pointer,
)


def _valid_pointer_payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema": SUPPORTED_SCHEMA,
        "tier": "project",
        "owner_scope": "personal",
        "project": "demo-space",
        "project_group": "demo-space",
        "parent_project": None,
        "root_path": "/projects/demo-space",
        "mode": "wiki_remote",
        "depends_on": ["infra", "nas"],
    }
    base.update(overrides)
    return base


class DetectorTests(unittest.TestCase):
    def test_upward_discovery_from_nested_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / "Dev" / "demo-space"
            nested = project_dir / "repo" / "sample" / "src"
            nested.mkdir(parents=True)
            (project_dir / POINTER_FILENAME).write_text(
                json.dumps(_valid_pointer_payload()), encoding="utf-8"
            )

            pointer = detect_workspace_pointer(nested, home_dir=root)
            self.assertIsInstance(pointer, WorkspacePointer)
            assert pointer is not None
            self.assertEqual(pointer.project, "demo-space")
            self.assertEqual(pointer.tier, "project")
            self.assertEqual(pointer.owner_scope, "personal")
            self.assertEqual(pointer.root_path, "/projects/demo-space")
            self.assertEqual(pointer.mode, "wiki_remote")
            self.assertEqual(pointer.depends_on, ("infra", "nas"))
            self.assertEqual(pointer.workspace_root, project_dir.resolve())

    def test_uses_docs_hub_workspace_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            sub = ws / "a" / "b"
            sub.mkdir(parents=True)
            (ws / POINTER_FILENAME).write_text(
                json.dumps(_valid_pointer_payload(project="project-alpha-sub")),
                encoding="utf-8",
            )
            pointer = detect_workspace_pointer(
                env={"DOCS_HUB_WORKSPACE": str(sub)},
                home_dir=root,
            )
            assert pointer is not None
            self.assertEqual(pointer.project, "project-alpha-sub")

    def test_stops_at_home_dir_and_does_not_escape_above_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp)
            fake_home = outer / "Users" / "tester"
            nested = fake_home / "Documents" / "Dev" / "untracked"
            nested.mkdir(parents=True)
            # Place a pointer ABOVE home_dir; detector must NOT walk past home_dir.
            (outer / POINTER_FILENAME).write_text(
                json.dumps(_valid_pointer_payload(project="should-not-match")),
                encoding="utf-8",
            )
            pointer = detect_workspace_pointer(nested, home_dir=fake_home)
            self.assertIsNone(pointer)

    def test_accepts_pointer_schema_version_key_and_source_mode(self) -> None:
        raw = {
            "schema_version": SUPPORTED_SCHEMA,
            "tier": "project",
            "owner_scope": "personal",
            "project": "project-alpha-sub",
            "project_group": "project-alpha",
            "parent_project": "project-alpha",
            "root_path": "/projects/project-alpha-sub",
            "source_mode": "sync_readonly",
        }
        pointer = parse_workspace_pointer(raw)
        self.assertEqual(pointer.project, "project-alpha-sub")
        self.assertEqual(pointer.parent_project, "project-alpha")
        self.assertEqual(pointer.mode, "sync_readonly")

    def test_rejects_wrong_or_conflicting_schema(self) -> None:
        with self.assertRaises(PointerValidationError):
            parse_workspace_pointer(_valid_pointer_payload(schema="invalid-schema"))
        with self.assertRaises(PointerValidationError):
            parse_workspace_pointer(
                _valid_pointer_payload(
                    schema=SUPPORTED_SCHEMA,
                    schema_version="inconsistent-schema",
                )
            )

    def test_rejects_secret_fields_and_never_leaks_secret_value(self) -> None:
        sentinel = "super-sensitive-sentinel-value-98765"
        for key in ("token", "api_key", "password", "secret", "auth-token", "API_KEY"):
            payload = _valid_pointer_payload(**{key: sentinel})
            with self.assertRaises(PointerSecurityError) as ctx:
                parse_workspace_pointer(payload)
            msg = str(ctx.exception)
            self.assertIn(key, msg)
            self.assertNotIn(sentinel, msg)

        nested_payload = _valid_pointer_payload(meta={"nested_secret": sentinel})
        with self.assertRaises(PointerSecurityError) as ctx:
            parse_workspace_pointer(nested_payload)
        self.assertIn("meta.nested_secret", str(ctx.exception))
        self.assertNotIn(sentinel, str(ctx.exception))

    def test_rejects_invalid_slug_tier_and_root_path(self) -> None:
        with self.assertRaises(PointerValidationError):
            parse_workspace_pointer(_valid_pointer_payload(project="../escape"))
        with self.assertRaises(PointerValidationError):
            parse_workspace_pointer(_valid_pointer_payload(tier="superadmin"))
        with self.assertRaises(PointerValidationError):
            parse_workspace_pointer(_valid_pointer_payload(root_path="relative/path"))
        with self.assertRaises(PointerValidationError):
            parse_workspace_pointer(_valid_pointer_payload(visibility="top_secret"))

    def test_accepts_three_tier_visibility_and_bot_pointer_target_resolution(self) -> None:
        from docs_hub_mcp.tools import prepare_gateway_arguments

        for vis in ("shared", "isolated", "full_isolated"):
            ptr = parse_workspace_pointer(_valid_pointer_payload(visibility=vis))
            self.assertEqual(ptr.visibility, vis)

        bot_ptr = parse_workspace_pointer(
            _valid_pointer_payload(
                tier="bot",
                owner_scope="system",
                project="curator-bot",
                root_path="/_bots/curator",
            )
        )
        args = prepare_gateway_arguments("docs_read", {"path": "guides/intro.md"}, bot_ptr)
        self.assertEqual(args["target"], "_bots/curator")
        explicit = prepare_gateway_arguments("docs_read", {"target": "infra", "path": "guides/intro.md"}, bot_ptr)
        self.assertEqual(explicit["target"], "infra")



if __name__ == "__main__":
    unittest.main()
