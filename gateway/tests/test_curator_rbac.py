"""Tests for Docs Hub version banner, bot:curator curator RBAC, and KnowledgeGuard corp gate."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.core.version import HUB_VERSION
from docs_gateway.server.approval_ui import create_owner_ui_server
from docs_gateway.server.http_app import create_agent_api_server
from tests.helpers import GatewayTestEnv


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read().decode("utf-8")
        finally:
            err.close()


def _knowhow(
    *,
    project: str = "alpha",
    sources: str = "[wiki://projects/alpha/guides/intro]",
    title: str = "Generic Pattern",
    tags: str = "[pattern]",
    summary: str = "Reusable workflow pattern",
    extra_body: str = "",
) -> str:
    return (
        f"---\nschema_version: docs-hub.v1\nproject: {project}\ndoc_type: knowhow\n"
        f"confidence: verified\ntags: {tags}\nsummary: {summary}\nsources: {sources}\n"
        f"updated: 2026-12-11\n---\n# {title}\n\n"
        "## Situation (상황)\nRecurring situation.\n\n"
        "## Goal (목표)\nRepeatable outcome.\n\n"
        "## Method (해결 방법)\nClean deterministic steps.\n\n"
        "## Outcome (결과)\nVerified green.\n\n"
        "## Sources (근거)\n- guide\n"
        f"{extra_body}"
    )


class TestReleaseAndCuratorRBAC(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=False)
        # Ensure corp-isolated-a has explicit corp="acmecorp" matching production registry
        self.env.registry.register(
            ProjectRecord(
                "corp-isolated-a", "clients/corp-isolated-a", "external", "project",
                "acmecorp", None, ["nas"], visibility="isolated", corp="acmecorp",
            ),
            persist=False,
        )
        self.env.registry.register(
            ProjectRecord(
                "vault-x", "clients/vault-x", "external", "project",
                "secret-grp", None, [], visibility="full_isolated", corp="secretcorp",
            ),
            persist=False,
        )
        self.curator = Principal("bot:curator", "bot")
        self.assistant_a = Principal("bot:assistant-a", "bot")
        self.vault_p = Principal("project:vault-x", "project", "vault-x", "secret-grp")
        self.curator_token = self.env.tokens.issue_token(self.curator)

        for proj, root in (
            ("hub-ops", "_ops/hub-ops"),
            ("alpha", "projects/alpha"),
            ("corp-isolated-a", "clients/corp-isolated-a"),
            ("vault-x", "clients/vault-x"),
            ("legacy-archive", "_archive/legacy-archive"),
        ):
            self.env.storage.write_text(
                f"{root}/guides/intro.md",
                f"---\nschema_version: docs-hub.v1\nproject: {proj}\ndoc_type: guide\n---\n# {proj}\n",
            )
            self.env.storage.write_text(
                f"{root}/legacy/other.md",
                f"---\nschema_version: docs-hub.v1\nproject: {proj}\ndoc_type: note\nlifecycle: legacy\n---\n# Old\n",
            )

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_version_banner_across_healthz_workspace_info_and_dash(self) -> None:
        api = create_agent_api_server(self.env.service, host="127.0.0.1", port=0)
        ui = create_owner_ui_server(self.env.service, host="127.0.0.1", port=0)
        api_url = f"http://127.0.0.1:{api.server_address[1]}"
        ui_url = f"http://127.0.0.1:{ui.server_address[1]}"
        t1 = threading.Thread(target=api.serve_forever, daemon=True)
        t2 = threading.Thread(target=ui.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            code, raw = _http_get(f"{api_url}/healthz")
            self.assertEqual(code, 200)
            hz = json.loads(raw)
            self.assertEqual(hz["hub_version"], HUB_VERSION)

            code_unauth, _ = _http_get(f"{api_url}/api/v1/workspace_info")
            self.assertEqual(code_unauth, 401)

            code_wi, raw_wi = _http_get(
                f"{api_url}/api/v1/workspace_info",
                headers={"Authorization": f"Bearer {self.curator_token}"},
            )
            self.assertEqual(code_wi, 200)
            wi = json.loads(raw_wi)["data"]
            self.assertEqual(wi["hub_version"], "0.2.0")
            self.assertEqual(wi["principal_id"], "bot:curator")

            owner_hdr = {"Tailscale-User-Login": "owner@tailnet.local"}
            code_d, html_d = _http_get(f"{ui_url}/dash", headers=owner_hdr)
            self.assertEqual(code_d, 200)
            self.assertIn(f"Docs Hub {HUB_VERSION}", html_d)

            code_p, html_p = _http_get(f"{ui_url}/dash/alpha", headers=owner_hdr)
            self.assertEqual(code_p, 200)
            self.assertIn(f"Docs Hub {HUB_VERSION}", html_p)
        finally:
            api.shutdown()
            api.server_close()
            ui.shutdown()
            ui.server_close()

    def test_curator_bot_curator_pinpoint_rbac_matrix(self) -> None:
        svc = self.env.service
        # 1) Shared project (projects + _ops) and Isolated project (corp-isolated-a): knowledge/ & legacy/knowledge/
        for proj, root in (
            ("alpha", "projects/alpha"),
            ("hub-ops", "_ops/hub-ops"),
            ("corp-isolated-a", "clients/corp-isolated-a"),
        ):
            src = f"[wiki://{root}/guides/intro]"
            c = svc.docs_create(
                self.curator,
                {"target": proj, "path": "knowledge/knowhow/curator-node.md", "markdown": _knowhow(project=proj, sources=src)},
            )
            self.assertEqual(c.status_code, 201, (proj, c.to_dict()))
            u = svc.docs_update(
                self.curator,
                {"target": proj, "path": "knowledge/knowhow/curator-node.md", "markdown": _knowhow(project=proj, sources=src, extra_body="\nUpdated.\n")},
            )
            self.assertEqual(u.status_code, 200, (proj, u.to_dict()))
            p = svc.docs_patch(
                self.curator,
                {
                    "target": proj, "path": "knowledge/knowhow/curator-node.md",
                    "expected_sha256": u.data["sha256"], "old_text": "Updated.", "new_text": "Patched.",
                },
            )
            self.assertEqual(p.status_code, 200, (proj, p.to_dict()))

            # legacy/knowledge/ create + update + patch allowed for bot:curator
            lc = svc.docs_create(
                self.curator,
                {"target": proj, "path": "legacy/knowledge/retired-node.md", "markdown": f"---\nschema_version: docs-hub.v1\nproject: {proj}\nlifecycle: legacy\n---\n# Retired\n"},
            )
            self.assertEqual(lc.status_code, 201, (proj, lc.to_dict()))
            lu = svc.docs_update(
                self.curator,
                {"target": proj, "path": "legacy/knowledge/retired-node.md", "markdown": f"---\nschema_version: docs-hub.v1\nproject: {proj}\nlifecycle: legacy\n---\n# Retired v2\n"},
            )
            self.assertEqual(lu.status_code, 200, (proj, lu.to_dict()))

            # KNOWLEDGE_MAP.md still blocked with 403 GENERATED_DOC_READONLY
            km = svc.docs_update(self.curator, {"target": proj, "path": "knowledge/KNOWLEDGE_MAP.md", "markdown": "# tamper\n"})
            self.assertEqual(km.status_code, 403)
            self.assertEqual(km.error_code, "GENERATED_DOC_READONLY")

            # Non-knowledge paths (guides/, legacy/other.md) STILL blocked with 403 DOWNSTREAM_MODIFY_FORBIDDEN
            g = svc.docs_update(self.curator, {"target": proj, "path": "guides/intro.md", "markdown": "# tamper\n"})
            self.assertEqual(g.status_code, 403)
            self.assertEqual(g.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

            other_leg = svc.docs_update(self.curator, {"target": proj, "path": "legacy/other.md", "markdown": "# tamper\n"})
            self.assertEqual(other_leg.status_code, 403)
            self.assertEqual(other_leg.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

            # Peer bot (bot:assistant-a) STILL blocked even on knowledge/ and legacy/knowledge/
            gb1 = svc.docs_update(self.assistant_a, {"target": proj, "path": "knowledge/knowhow/curator-node.md", "markdown": _knowhow(project=proj, sources=src)})
            self.assertEqual(gb1.status_code, 403)
            self.assertEqual(gb1.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")
            gb2 = svc.docs_update(self.assistant_a, {"target": proj, "path": "legacy/knowledge/retired-node.md", "markdown": "# helper_a\n"})
            self.assertEqual(gb2.status_code, 403)
            self.assertEqual(gb2.error_code, "DOWNSTREAM_MODIFY_FORBIDDEN")

        # 2) full_isolated (vault-x) remains 403 FULL_ISOLATED_FORBIDDEN for bot:curator on read & write
        svc.docs_create(
            self.vault_p,
            {"target": "vault-x", "path": "knowledge/knowhow/secret.md", "markdown": _knowhow(project="vault-x", sources="[wiki://clients/vault-x/guides/intro]")},
        )
        for bad in (
            svc.docs_read(self.curator, {"target": "vault-x", "path": "knowledge/knowhow/secret.md"}),
            svc.docs_create(self.curator, {"target": "vault-x", "path": "knowledge/knowhow/x.md", "markdown": _knowhow(project="vault-x", sources="[wiki://clients/vault-x/guides/intro]")}),
            svc.docs_update(self.curator, {"target": "vault-x", "path": "knowledge/knowhow/secret.md", "markdown": _knowhow(project="vault-x", sources="[wiki://clients/vault-x/guides/intro]")}),
        ):
            self.assertEqual(bad.status_code, 403)
            self.assertEqual(bad.error_code, "FULL_ISOLATED_FORBIDDEN")

        # 3) Retired archive remains 403 ARCHIVE_READONLY
        arch = svc.docs_create(
            self.curator,
            {"target": "legacy-archive", "path": "knowledge/knowhow/x.md", "markdown": _knowhow(project="legacy-archive", sources="[wiki://_archive/legacy-archive/guides/intro]")},
        )
        self.assertEqual(arch.status_code, 403)
        self.assertEqual(arch.error_code, "ARCHIVE_READONLY")

        # 4) _shared/knowledge/ create/update/patch works cleanly for bot:curator
        gc = svc.docs_create(
            self.curator,
            {"target": "_shared", "path": "knowledge/knowhow/universal-retry.md", "markdown": _knowhow(project="_shared")},
        )
        self.assertEqual(gc.status_code, 201, gc.to_dict())
        gp = svc.docs_patch(
            self.curator,
            {
                "target": "_shared", "path": "knowledge/knowhow/universal-retry.md",
                "expected_sha256": gc.data["sha256"], "old_text": "Verified green.", "new_text": "Verified twice.",
            },
        )
        self.assertEqual(gp.status_code, 200, gp.to_dict())

    def test_knowledge_guard_dynamic_corp_and_slug_deidentification_gate(self) -> None:
        svc = self.env.service
        # 1) Mentions of isolated corp / slug in body, tags, summary, title (including Korean particle) -> 403 + zero disk write
        leak_cases: list[tuple[str, dict[str, Any]]] = [
            ("corp-in-body", {"extra_body": "\nBuilt for AcmeCorp team.\n"}),
            ("corp-korean-particle", {"extra_body": "\nacmecorp의 문서 처리 패턴.\n"}),
            ("corp-in-tags", {"tags": "[ops, acmecorp]"}),
            ("slug-in-title", {"title": "Lesson from CORP-ISOLATED-A rollout"}),
            ("full-iso-corp-in-summary", {"summary": "Pattern discovered at SecretCorp"}),
        ]
        for name, kwargs in leak_cases:
            rel = f"knowledge/knowhow/{name}.md"
            res = svc.docs_create(
                self.curator,
                {"target": "_shared", "path": rel, "markdown": _knowhow(project="_shared", **kwargs)},
            )
            self.assertEqual(res.status_code, 403, (name, res.to_dict()))
            self.assertEqual(res.error_code, "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN", name)
            self.assertFalse(self.env.storage.exists(f"_shared/{rel}"), f"Disk write occurred for {name}!")

        # 2) Clean de-identified Tier-2 node succeeds; subsequent docs_patch injecting corp -> 403 & zero disk mutation
        clean = svc.docs_create(
            self.curator,
            {"target": "_shared", "path": "knowledge/knowhow/clean-pattern.md", "markdown": _knowhow(project="_shared")},
        )
        self.assertEqual(clean.status_code, 201, clean.to_dict())
        bad_patch = svc.docs_patch(
            self.curator,
            {
                "target": "_shared", "path": "knowledge/knowhow/clean-pattern.md",
                "expected_sha256": clean.data["sha256"],
                "old_text": "Verified green.", "new_text": "Verified green at acmecorp.",
            },
        )
        self.assertEqual(bad_patch.status_code, 403)
        self.assertEqual(bad_patch.error_code, "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN")
        self.assertEqual(self.env.storage.read_document("_shared/knowledge/knowhow/clean-pattern.md").sha256, clean.data["sha256"])

        # 3) Tier-1 isolated project's own knowledge/ CAN mention its own corp & slug
        tier1 = svc.docs_create(
            self.curator,
            {
                "target": "corp-isolated-a",
                "path": "knowledge/knowhow/isolated-a-internal.md",
                "markdown": _knowhow(
                    project="corp-isolated-a",
                    sources="[wiki://clients/corp-isolated-a/guides/intro]",
                    tags="[acmecorp, corp-isolated-a]",
                    extra_body="\nInternal acmecorp note for corp-isolated-a.\n",
                ),
            },
        )
        self.assertEqual(tier1.status_code, 201, tier1.to_dict())

    def test_curator_bot_principals_env_override(self) -> None:
        import os
        from unittest.mock import patch

        svc = self.env.service
        custom_bot = Principal("bot:custom-curator", "bot")
        src = "[wiki://projects/alpha/guides/intro]"
        svc.docs_create(
            self.curator,
            {"target": "alpha", "path": "knowledge/knowhow/env-test.md", "markdown": _knowhow(project="alpha", sources=src)},
        )
        # Default env: custom_bot is denied update on downstream knowledge/
        denied = svc.docs_update(
            custom_bot,
            {"target": "alpha", "path": "knowledge/knowhow/env-test.md", "markdown": _knowhow(project="alpha", sources=src, extra_body="\nTry.\n")},
        )
        self.assertEqual(denied.status_code, 403)
        # Override via CURATOR_BOT_PRINCIPALS env var
        with patch.dict(os.environ, {"CURATOR_BOT_PRINCIPALS": "bot:curator, bot:custom-curator"}):
            allowed = svc.docs_update(
                custom_bot,
                {"target": "alpha", "path": "knowledge/knowhow/env-test.md", "markdown": _knowhow(project="alpha", sources=src, extra_body="\nAllowed.\n")},
            )
            self.assertEqual(allowed.status_code, 200, allowed.to_dict())


if __name__ == "__main__":
    unittest.main()
