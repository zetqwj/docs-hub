"""Comprehensive tests for `docs_patch` and read-only `inbox_list`/`inbox_download`."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

from docs_gateway.core.auth import Principal
from docs_gateway.core.inbox import InboxStore
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.server.http_app import create_agent_api_server
from docs_gateway.server.main import build_service_from_env
from tests.helpers import GatewayTestEnv


def _http_call(
    base_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, bytes, dict[str, str]]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(f"{base_url}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        body = exc.read()
        hdrs = {k.lower(): v for k, v in exc.headers.items()}
        exc.close()
        return exc.code, body, hdrs


class TestDocsPatch(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(enable_siyuan=True)
        self.vault_rec = ProjectRecord(
            "vault", "projects/vault", "personal", "project", "vault-grp", None, [], visibility="full_isolated"
        )
        self.env.registry.register(self.vault_rec)
        self.vault_principal = Principal("project:vault", "project", "vault", "vault-grp")
        self.vault_token = self.env.tokens.issue_token(self.vault_principal)
        self.owner_principal = Principal("owner:local", "owner")

        self.doc_path = "notes/notes.md"
        self.initial_md = (
            "---\nschema_version: docs-hub.v1\nproject: alpha\n---\n\n"
            "# Alpha Notes\n\nSection A: initial value.\nSection B: keep me.\n한글 섹션: 초기 내용입니다.\n"
        )
        res = self.env.service.docs_create(
            self.env.alpha_principal, {"target": "alpha", "path": self.doc_path, "markdown": self.initial_md}
        )
        self.assertEqual(res.status_code, 201)
        self.initial_sha = res.data["sha256"]

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_single_edit_multi_edit_and_korean_patch_with_siyuan_mirror(self) -> None:
        svc = self.env.service
        # 1) Single edit
        r1 = svc.docs_patch(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": self.doc_path,
                "expected_sha256": self.initial_sha,
                "old_text": "Section A: initial value.",
                "new_text": "Section A: updated value.",
            },
        )
        self.assertEqual(r1.status_code, 200, r1.to_dict())
        self.assertEqual(r1.data["edits_applied"], 1)
        self.assertIn(r1.data["siyuan_sync"], ("queued", "synced"))
        sha1 = r1.data["sha256"]
        self.assertNotEqual(sha1, self.initial_sha)

        # 2) Multi-edit + Korean text
        r2 = svc.docs_patch(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": self.doc_path,
                "expected_sha256": sha1,
                "edits": [
                    {"old_text": "Section B: keep me.", "new_text": "Section B: patched cleanly."},
                    {"old_text": "한글 섹션: 초기 내용입니다.", "new_text": "한글 섹션: 부분 패치 완료!"},
                ],
            },
        )
        self.assertEqual(r2.status_code, 200, r2.to_dict())
        self.assertEqual(r2.data["edits_applied"], 2)
        self.assertTrue(svc.flush_siyuan_queue(timeout=5.0))

        read_res = svc.docs_read(self.env.alpha_principal, {"target": "alpha", "path": self.doc_path})
        self.assertEqual(read_res.status_code, 200)
        self.assertIn("Section A: updated value.", read_res.data["raw"])
        self.assertIn("Section B: patched cleanly.", read_res.data["raw"])
        self.assertIn("한글 섹션: 부분 패치 완료!", read_res.data["raw"])
        self.assertEqual(read_res.data["sha256"], r2.data["sha256"])

        # Verify SiYuan mirror received the patched content
        self.assertTrue(any(p["rel_path"].endswith("notes.md") for p in self.env.siyuan_client.puts))
        mirrored = [d["markdown"] for d in self.env.siyuan_client.docs.values() if d["rel_path"].endswith("notes.md")]
        self.assertTrue(any("한글 섹션: 부분 패치 완료!" in m for m in mirrored))

    def test_validation_errors_sha_mismatch_not_found_ambiguous_and_atomic_rollback(self) -> None:
        svc = self.env.service
        # Missing expected_sha256 -> 400 EXPECTED_SHA256_REQUIRED
        r_no_sha = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": self.doc_path, "old_text": "Section A", "new_text": "X"},
        )
        self.assertEqual(r_no_sha.status_code, 400)
        self.assertEqual(r_no_sha.error_code, "EXPECTED_SHA256_REQUIRED")

        # Invalid patch shapes -> 400 INVALID_PATCH
        bad_payloads = [
            {"target": "alpha", "path": self.doc_path, "expected_sha256": self.initial_sha},
            {
                "target": "alpha", "path": self.doc_path, "expected_sha256": self.initial_sha,
                "old_text": "Section A", "new_text": "X",
                "edits": [{"old_text": "Section B", "new_text": "Y"}],
            },
            {"target": "alpha", "path": self.doc_path, "expected_sha256": self.initial_sha, "old_text": "", "new_text": "X"},
            {"target": "alpha", "path": self.doc_path, "expected_sha256": self.initial_sha, "edits": []},
            {
                "target": "alpha", "path": self.doc_path, "expected_sha256": self.initial_sha,
                "edits": [{"old_text": "", "new_text": "X"}],
            },
        ]
        for bp in bad_payloads:
            res = svc.docs_patch(self.env.alpha_principal, bp)
            self.assertEqual(res.status_code, 400, bp)
            self.assertEqual(res.error_code, "INVALID_PATCH", bp)

        # Missing doc -> 404 NOT_FOUND
        r_404 = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": "notes/missing.md", "expected_sha256": "abc", "old_text": "a", "new_text": "b"},
        )
        self.assertEqual(r_404.status_code, 404)
        self.assertEqual(r_404.error_code, "NOT_FOUND")

        # Stale SHA256 -> 409 SHA256_MISMATCH
        r_stale = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": self.doc_path, "expected_sha256": "deadbeef", "old_text": "Section A", "new_text": "X"},
        )
        self.assertEqual(r_stale.status_code, 409)
        self.assertEqual(r_stale.error_code, "SHA256_MISMATCH")
        self.assertEqual(r_stale.extra.get("actual_sha256"), self.initial_sha)

        # Target not found -> 409 PATCH_TARGET_NOT_FOUND
        r_nf = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": self.doc_path, "expected_sha256": self.initial_sha, "old_text": "NO_SUCH_TEXT", "new_text": "X"},
        )
        self.assertEqual(r_nf.status_code, 409)
        self.assertEqual(r_nf.error_code, "PATCH_TARGET_NOT_FOUND")

        # Ambiguous target ("Section " appears twice) -> 409 PATCH_TARGET_AMBIGUOUS
        r_amb = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": self.doc_path, "expected_sha256": self.initial_sha, "old_text": "Section ", "new_text": "Part "},
        )
        self.assertEqual(r_amb.status_code, 409)
        self.assertEqual(r_amb.error_code, "PATCH_TARGET_AMBIGUOUS")

        # Atomic rollback when 2nd edit fails (edit #1 valid, edit #2 missing)
        r_rb = svc.docs_patch(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": self.doc_path,
                "expected_sha256": self.initial_sha,
                "edits": [
                    {"old_text": "Section A: initial value.", "new_text": "SHOULD NOT PERSIST"},
                    {"old_text": "NONEXISTENT_SECOND_EDIT", "new_text": "NOPE"},
                ],
            },
        )
        self.assertEqual(r_rb.status_code, 409)
        self.assertEqual(r_rb.error_code, "PATCH_TARGET_NOT_FOUND")
        unchanged = self.env.storage.read_document(f"projects/alpha/{self.doc_path}")
        self.assertEqual(unchanged.sha256, self.initial_sha)
        self.assertNotIn("SHOULD NOT PERSIST", unchanged.raw)

    def test_guards_generated_readonly_never_ai_and_knowledge_leak(self) -> None:
        svc = self.env.service

        k_md = (
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: knowhow\n"
            "confidence: verified\ntags: [ops]\nsummary: Alpha knowhow\n"
            "sources: [wiki://projects/alpha/guides/intro]\nupdated: 2026-12-11\n---\n\n"
            "# Alpha Knowhow\n\n## Situation\nS\n\n## Goal\nG\n\n## Method\nM\n\n## Outcome\nO\n\n"
            "## Sources\n- wiki://projects/alpha/guides/intro\n"
        )
        r_k = svc.docs_create(
            self.env.alpha_principal, {"target": "alpha", "path": "knowledge/knowhow/alpha-tip.md", "markdown": k_md}
        )
        self.assertEqual(r_k.status_code, 201, r_k.to_dict())
        kmap_doc = self.env.storage.read_document("projects/alpha/knowledge/KNOWLEDGE_MAP.md")
        r_kmap = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": "knowledge/KNOWLEDGE_MAP.md", "expected_sha256": kmap_doc.sha256, "old_text": "Alpha", "new_text": "X"},
        )
        self.assertEqual(r_kmap.status_code, 403)
        self.assertEqual(r_kmap.error_code, "GENERATED_DOC_READONLY")

        # Valid patch on knowledge/ succeeds & regenerates KNOWLEDGE_MAP.md
        r_kpatch = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": "knowledge/knowhow/alpha-tip.md", "expected_sha256": r_k.data["sha256"], "old_text": "Alpha knowhow", "new_text": "Alpha updated knowhow"},
        )
        self.assertEqual(r_kpatch.status_code, 200, r_kpatch.to_dict())
        self.assertEqual(r_kpatch.data.get("knowledge_map_path"), "projects/alpha/knowledge/KNOWLEDGE_MAP.md")
        self.assertIn("Alpha updated knowhow", self.env.storage.read_text("projects/alpha/knowledge/KNOWLEDGE_MAP.md"))

        # Patch breaking knowledge S->G->M->O schema is rejected by post-patch guard
        r_kbad = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": "knowledge/knowhow/alpha-tip.md", "expected_sha256": r_kpatch.data["sha256"], "old_text": "## Outcome\nO\n", "new_text": ""},
        )
        self.assertEqual(r_kbad.status_code, 400)
        self.assertEqual(r_kbad.error_code, "INVALID_KNOWLEDGE_NODE")

        # 2) READONLY_MIRROR_FORBIDDEN
        mirror_doc = self.env.storage.write_text(
            "projects/alpha/guides/reference.md",
            "---\nsource_mode: sync_readonly\n---\n# Mirror\nHello\n",
        )
        r_mirror = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": "guides/reference.md", "expected_sha256": mirror_doc.sha256, "old_text": "Hello", "new_text": "Hacked"},
        )
        self.assertEqual(r_mirror.status_code, 403)
        self.assertEqual(r_mirror.error_code, "READONLY_MIRROR_FORBIDDEN")


        # 4) NEVER_AI_FORBIDDEN: pre-existing AND injected via patch
        nai_doc = self.env.storage.write_text(
            "projects/alpha/notes/secret.md",
            "---\nai_policy: never-ai\n---\nSecret\n",
        )
        r_nai_pre = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": "notes/secret.md", "expected_sha256": nai_doc.sha256, "old_text": "Secret", "new_text": "Open"},
        )
        self.assertEqual(r_nai_pre.status_code, 403)
        self.assertEqual(r_nai_pre.error_code, "NEVER_AI_FORBIDDEN")

        r_nai_inj = svc.docs_patch(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": self.doc_path,
                "expected_sha256": self.initial_sha,
                "old_text": "project: alpha",
                "new_text": "project: alpha\nai_policy: never-ai",
            },
        )
        self.assertEqual(r_nai_inj.status_code, 403)
        self.assertEqual(r_nai_inj.error_code, "NEVER_AI_FORBIDDEN")
        self.assertEqual(self.env.storage.read_document(f"projects/alpha/{self.doc_path}").sha256, self.initial_sha)

        # 5) ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN injected via patch into _shared/knowledge/
        gk_md = (
            "---\nschema_version: docs-hub.v1\nproject: _shared\ndoc_type: concept\nconfidence: verified\n"
            "summary: Global rule\ntags: [global]\nsources: [wiki://_shared/SYSTEM_MAP]\nupdated: 2026-12-11\n---\n\n"
            "# Global Rule\n\nClean content.\n"
        )
        r_gk = svc.docs_create(
            self.env.bot_principal, {"target": "_shared", "path": "knowledge/concepts/global-rule.md", "markdown": gk_md}
        )
        self.assertEqual(r_gk.status_code, 201, r_gk.to_dict())
        r_leak = svc.docs_patch(
            self.env.bot_principal,
            {
                "target": "_shared",
                "path": "knowledge/concepts/global-rule.md",
                "expected_sha256": r_gk.data["sha256"],
                "old_text": "Clean content.",
                "new_text": "See wiki://clients/corp-isolated-a/guides/intro for details.",
            },
        )
        self.assertEqual(r_leak.status_code, 403)
        self.assertEqual(r_leak.error_code, "ISOLATED_KNOWLEDGE_LEAK_FORBIDDEN")
        self.assertEqual(
            self.env.storage.read_document("_shared/knowledge/concepts/global-rule.md").sha256,
            r_gk.data["sha256"],
        )

        # 6) ARCHIVE_READONLY & BOT_PEER_WRITE_FORBIDDEN
        arch_doc = self.env.storage.write_text("_archive/legacy-archive/guides/intro.md", "# Old\nText\n")
        r_arch = svc.docs_patch(
            self.env.bot_principal,
            {"target": "legacy-archive", "path": "guides/intro.md", "expected_sha256": arch_doc.sha256, "old_text": "Text", "new_text": "New"},
        )
        self.assertEqual(r_arch.status_code, 403)
        self.assertEqual(r_arch.error_code, "ARCHIVE_READONLY")

        bot2_doc = self.env.storage.write_text("_bots/helper_a/notes/memo.md", "# Helper A\nNote\n")
        r_botpeer = svc.docs_patch(
            self.env.bot_principal,
            {"target": "_bots/helper_a", "path": "notes/memo.md", "expected_sha256": bot2_doc.sha256, "old_text": "Note", "new_text": "Edited"},
        )
        self.assertEqual(r_botpeer.status_code, 403)
        self.assertEqual(r_botpeer.error_code, "BOT_PEER_WRITE_FORBIDDEN")


class TestInboxReadOnlyAndHttpStreaming(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv()
        self.inbox_root = self.env.root / "inbox_root"
        self.inbox_root.mkdir(parents=True, exist_ok=True)
        self.env.service.inbox = InboxStore(self.inbox_root)

        # Configure inbox_nas_path for shared(alpha), isolated(corp-isolated-a), full_isolated(vault); leave peer unconfigured
        alpha = self.env.registry.get("alpha")
        assert alpha is not None
        alpha.inbox_nas_path = "/data/inbox/alpha"
        self.env.registry.register(alpha)

        corp_iso_a = self.env.registry.get("corp-isolated-a")
        assert corp_iso_a is not None
        corp_iso_a.inbox_nas_path = "/srv/docs-inbox/acmecorp/corp-isolated-a"
        self.env.registry.register(corp_iso_a)

        self.vault_rec = ProjectRecord(
            "vault", "projects/vault", "personal", "project", "vault-grp", None, [],
            visibility="full_isolated", inbox_nas_path="/data/inbox/vault",
        )
        self.env.registry.register(self.vault_rec)
        self.vault_principal = Principal("project:vault", "project", "vault", "vault-grp")
        self.vault_token = self.env.tokens.issue_token(self.vault_principal)
        self.owner_principal = Principal("owner:local", "owner")
        self.owner_token = self.env.tokens.issue_token(self.owner_principal)

        # Populate alpha inbox with Korean nested files, large >200KB binary, HTML, junk, and escaping symlink
        self.alpha_dir = self.inbox_root / "alpha"
        (self.alpha_dir / "한글폴더").mkdir(parents=True, exist_ok=True)
        (self.alpha_dir / "sub").mkdir(parents=True, exist_ok=True)
        (self.alpha_dir / "#recycle").mkdir(parents=True, exist_ok=True)
        (self.alpha_dir / ".DS_Store").write_bytes(b"junk")
        (self.alpha_dir / "._hidden").write_bytes(b"junk")
        (self.alpha_dir / "#recycle" / "deleted.txt").write_text("deleted", encoding="utf-8")

        self.korean_bytes = b"%PDF-1.7\n" + ("한글 원본 보고서 내용\n".encode("utf-8") * 50)
        (self.alpha_dir / "한글폴더" / "최종보고서.pdf").write_bytes(self.korean_bytes)
        self.large_bytes = os.urandom(210 * 1024)  # > 3x 64 KB chunks
        (self.alpha_dir / "sub" / "large_chunked.bin").write_bytes(self.large_bytes)
        (self.alpha_dir / "sub" / "preview.html").write_text("<html><body><script>alert(1)</script></body></html>", encoding="utf-8")

        # Outside secret + escaping symlink inside alpha inbox
        self.outside_secret = self.env.root / "outside_secret.txt"
        self.outside_secret.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
        os.symlink(self.outside_secret, self.alpha_dir / "escape_link.txt")

        # Populate corp-isolated-a (isolated) and vault (full_isolated) inboxes
        corp_iso_a_dir = self.inbox_root / "acmecorp" / "corp-isolated-a"
        corp_iso_a_dir.mkdir(parents=True, exist_ok=True)
        (corp_iso_a_dir / "contract.pdf").write_bytes(b"%PDF-1.4\ncorp-iso-a-only")

        vault_dir = self.inbox_root / "vault"
        vault_dir.mkdir(parents=True, exist_ok=True)
        (vault_dir / "vault_secret.txt").write_text("full-isolated-only", encoding="utf-8")

        self.server = create_agent_api_server(self.env.service, host="127.0.0.1", port=0)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.env.cleanup()

    def test_inbox_list_korean_prefix_limit_and_not_configured(self) -> None:
        # Also verify POST /api/v1/tools/docs_patch over HTTP API
        c_cr, b_cr, _ = _http_call(
            self.base_url, "POST", "/api/v1/tools/docs_create", token=self.env.alpha_token,
            payload={"target": "alpha", "path": "notes/http_patch.md", "markdown": "# HTTP\nVal: old\n"},
        )
        self.assertEqual(c_cr, 201)
        sha_cr = json.loads(b_cr.decode("utf-8"))["data"]["sha256"]
        c_pt, b_pt, _ = _http_call(
            self.base_url, "POST", "/api/v1/tools/docs_patch", token=self.env.alpha_token,
            payload={"target": "alpha", "path": "notes/http_patch.md", "expected_sha256": sha_cr, "old_text": "Val: old", "new_text": "Val: patched"},
        )
        self.assertEqual(c_pt, 200)
        self.assertEqual(json.loads(b_pt.decode("utf-8"))["data"]["edits_applied"], 1)

        # Full list skips .DS_Store, ._hidden, #recycle, and escaping symlink
        code, body, _ = _http_call(
            self.base_url, "POST", "/api/v1/tools/inbox_list", token=self.env.alpha_token, payload={"target": "alpha"}
        )
        self.assertEqual(code, 200)
        data = json.loads(body.decode("utf-8"))["data"]
        paths = [e["rel_path"] for e in data["entries"]]
        self.assertEqual(paths, ["sub/large_chunked.bin", "sub/preview.html", "한글폴더/최종보고서.pdf"])
        self.assertEqual(data["total_count"], 3)
        self.assertFalse(data["truncated"])
        self.assertEqual(data["entries"][2]["inbox_ref"], "nas-inbox://alpha/한글폴더/최종보고서.pdf")

        # Prefix filter + limit truncation
        code_p, body_p, _ = _http_call(
            self.base_url, "POST", "/api/v1/tools/inbox_list", token=self.env.alpha_token,
            payload={"target": "alpha", "prefix": "sub", "limit": 1},
        )
        self.assertEqual(code_p, 200)
        dp = json.loads(body_p.decode("utf-8"))["data"]
        self.assertEqual(dp["total_count"], 2)
        self.assertTrue(dp["truncated"])
        self.assertEqual(len(dp["entries"]), 1)

        # Unconfigured project -> 404 INBOX_NOT_CONFIGURED
        code_nc, body_nc, _ = _http_call(
            self.base_url, "POST", "/api/v1/tools/inbox_list", token=self.env.peer_token, payload={"target": "peer"}
        )
        self.assertEqual(code_nc, 404)
        self.assertEqual(json.loads(body_nc.decode("utf-8"))["error"]["code"], "INBOX_NOT_CONFIGURED")

        # Prefix traversal blocked
        code_tr, body_tr, _ = _http_call(
            self.base_url, "POST", "/api/v1/tools/inbox_list", token=self.env.alpha_token,
            payload={"target": "alpha", "prefix": "../vault"},
        )
        self.assertEqual(code_tr, 400)
        self.assertEqual(json.loads(body_tr.decode("utf-8"))["error"]["code"], "INVALID_PATH")

    def test_inbox_http_streaming_korean_html_sandbox_and_traversal_defense(self) -> None:
        # 1) 64 KB chunked streaming on >200 KB binary + exact SHA256
        code, raw, hdrs = _http_call(
            self.base_url, "GET", "/api/v1/projects/alpha/inbox/sub/large_chunked.bin", token=self.env.alpha_token
        )
        self.assertEqual(code, 200)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), hashlib.sha256(self.large_bytes).hexdigest())
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertIn('attachment; filename="large_chunked.bin"', hdrs.get("content-disposition", ""))

        # 2) Korean nested path + RFC 5987 Content-Disposition
        k_url = "/api/v1/projects/alpha/inbox/" + "/".join(
            urllib.parse.quote(seg, safe="") for seg in ("한글폴더", "최종보고서.pdf")
        )
        code_k, raw_k, hdrs_k = _http_call(self.base_url, "GET", k_url, token=self.env.alpha_token)
        self.assertEqual(code_k, 200)
        self.assertEqual(raw_k, self.korean_bytes)
        self.assertEqual(hdrs_k.get("content-type"), "application/pdf")
        self.assertIn("filename*=UTF-8''", hdrs_k.get("content-disposition", ""))
        self.assertEqual(hdrs_k.get("x-content-type-options"), "nosniff")

        # 3) HTML file -> Content-Security-Policy: sandbox + nosniff + attachment
        code_h, _, hdrs_h = _http_call(
            self.base_url, "GET", "/api/v1/projects/alpha/inbox/sub/preview.html", token=self.env.alpha_token
        )
        self.assertEqual(code_h, 200)
        self.assertEqual(hdrs_h.get("content-security-policy"), "sandbox")
        self.assertEqual(hdrs_h.get("x-content-type-options"), "nosniff")
        self.assertTrue(hdrs_h.get("content-disposition", "").startswith("attachment;"))

        # 4) Traversal (%2e%2e, .., symlink escape) -> 400 INVALID_PATH
        for bad_path in (
            "/api/v1/projects/alpha/inbox/%2e%2e/vault/vault_secret.txt",
            "/api/v1/projects/alpha/inbox/sub/%2e%2e/%2e%2e/outside_secret.txt",
            "/api/v1/projects/alpha/inbox/escape_link.txt",
        ):
            c_bad, b_bad, _ = _http_call(self.base_url, "GET", bad_path, token=self.env.alpha_token)
            self.assertEqual(c_bad, 400, f"expected 400 for {bad_path}, got {c_bad}: {b_bad!r}")
            self.assertEqual(json.loads(b_bad.decode("utf-8"))["error"]["code"], "INVALID_PATH")

    def test_inbox_3tier_rbac_shared_isolated_full_isolated(self) -> None:
        # shared (alpha): peer project can read
        c_sh, _, _ = _http_call(self.base_url, "GET", "/api/v1/projects/alpha/inbox/sub/preview.html", token=self.env.peer_token)
        self.assertEqual(c_sh, 200)

        # isolated (corp-isolated-a): own + bot + owner OK; peer project & peer infra -> 403 ISOLATED_PROJECT_FORBIDDEN
        for tok in (self.env.isolated_a_token, self.env.bot_token, self.owner_token):
            c_ok, _, _ = _http_call(self.base_url, "GET", "/api/v1/projects/corp-isolated-a/inbox/contract.pdf", token=tok)
            self.assertEqual(c_ok, 200)
        for denied_tok in (self.env.peer_token, self.env.infra_token):
            c_d1, b_d1, _ = _http_call(
                self.base_url, "POST", "/api/v1/tools/inbox_list", token=denied_tok, payload={"target": "corp-isolated-a"}
            )
            self.assertEqual(c_d1, 403)
            self.assertEqual(json.loads(b_d1.decode("utf-8"))["error"]["code"], "ISOLATED_PROJECT_FORBIDDEN")
            c_d2, b_d2, _ = _http_call(self.base_url, "GET", "/api/v1/projects/corp-isolated-a/inbox/contract.pdf", token=denied_tok)
            self.assertEqual(c_d2, 403)
            self.assertEqual(json.loads(b_d2.decode("utf-8"))["error"]["code"], "ISOLATED_PROJECT_FORBIDDEN")

        # full_isolated (vault): own + owner OK; peer project, peer infra, AND bot -> 403 FULL_ISOLATED_FORBIDDEN
        for tok in (self.vault_token, self.owner_token):
            c_ok, _, _ = _http_call(self.base_url, "GET", "/api/v1/projects/vault/inbox/vault_secret.txt", token=tok)
            self.assertEqual(c_ok, 200)
        for denied_tok in (self.env.peer_token, self.env.infra_token, self.env.bot_token):
            c_f1, b_f1, _ = _http_call(
                self.base_url, "POST", "/api/v1/tools/inbox_list", token=denied_tok, payload={"target": "vault"}
            )
            self.assertEqual(c_f1, 403)
            self.assertEqual(json.loads(b_f1.decode("utf-8"))["error"]["code"], "FULL_ISOLATED_FORBIDDEN")
            c_f2, b_f2, _ = _http_call(self.base_url, "GET", "/api/v1/projects/vault/inbox/vault_secret.txt", token=denied_tok)
            self.assertEqual(c_f2, 403)
            self.assertEqual(json.loads(b_f2.decode("utf-8"))["error"]["code"], "FULL_ISOLATED_FORBIDDEN")

    def test_build_service_from_env_reads_inbox_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            env_vars = {
                "DOCS_ROOT": str(tpath / "docs"),
                "STATE_DIR": str(tpath / "state"),
                "INBOX_ROOT": str(tpath / "inbox"),
                "GIT_AUTO_COMMIT": "false",
                "SIYUAN_ENABLED": "false",
            }
            with mock.patch.dict(os.environ, env_vars, clear=False):
                svc = build_service_from_env()
                try:
                    self.assertEqual(svc.inbox.inbox_root, tpath / "inbox")
                finally:
                    svc.shutdown(timeout=1.0)


if __name__ == "__main__":
    unittest.main()
