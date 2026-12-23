"""Unit and HTTP tests for multi-format original asset pipeline."""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from docs_gateway.adapters.siyuan_client import HttpSiYuanClient
from docs_gateway.core.assets import ensure_assets_gitignore
from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.server.http_app import create_agent_api_server
from tests.helpers import GatewayTestEnv

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
HTML_BYTES = b"<!doctype html><html><body><h1>Report</h1></body></html>"
ZIP_BYTES = b"PK\x03\x04" + b"\x14\x00\x00\x00" + b"fake-office-zip-payload"
OLE2_BYTES = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 24
CSV_BYTES = b"col_a,col_b\n1,2\n"


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, bytes, dict[str, str]]:
    req = urllib.request.Request(url, data=body, headers=dict(headers or {}), method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read(), {k.lower(): v for k, v in err.headers.items()}
        finally:
            err.close()


class TestAssetsMultiformat(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True, enable_siyuan=True)
        self.env.registry.register(
            ProjectRecord("vault", "clients/vault", "external", "project", "vault", None, [], visibility="full_isolated")
        )
        self.env.registry.register(
            ProjectRecord("curator", "_bots/curator", "system", "bot", "bots", None, [])
        )
        self.env.registry.register(
            ProjectRecord("assistant-a", "_bots/assistant-a", "system", "bot", "bots", None, [])
        )
        self.vault_principal = Principal("project:vault", "project", "vault", "vault")
        self.vault_token = self.env.tokens.issue_token(self.vault_principal)
        self.curator_bot = Principal("bot:curator", "bot", "curator", "bots")
        self.helper_a_bot = Principal("bot:assistant-a", "bot", "assistant-a", "bots")
        self.curator_token = self.env.tokens.issue_token(self.curator_bot)
        self.helper_a_token = self.env.tokens.issue_token(self.helper_a_bot)

        self.env.storage.write_text(
            "projects/alpha/guides/intro.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: guide\n---\n# Alpha\n",
        )

        self.api_server = create_agent_api_server(self.env.service, host="127.0.0.1", port=0)
        self.api_url = f"http://127.0.0.1:{self.api_server.server_address[1]}"
        self.t_api = threading.Thread(target=self.api_server.serve_forever, daemon=True)
        self.t_api.start()

    def tearDown(self) -> None:
        self.api_server.shutdown()
        self.api_server.server_close()
        self.env.cleanup()

    def test_upload_list_download_all_formats_and_git_hygiene(self) -> None:
        auth = {"Authorization": f"Bearer {self.env.alpha_token}"}
        samples = [
            ("diagram.png", PNG_BYTES, "image/png", "inline", False),
            ("spec.pdf", PDF_BYTES, "application/pdf", "inline", False),
            ("preview.html", HTML_BYTES, "text/html; charset=utf-8", "attachment", True),
            ("form.hwpx", ZIP_BYTES, "application/vnd.hancom.hwpx", "attachment", False),
            ("brief.docx", ZIP_BYTES, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "attachment", False),
            ("sheet.xlsx", ZIP_BYTES, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "attachment", False),
            ("legacy.hwp", OLE2_BYTES, "application/x-hwp", "attachment", False),
            ("data.csv", CSV_BYTES, "text/csv; charset=utf-8", "attachment", False),
        ]

        for fname, raw, ctype, disp, expect_csp in samples:
            status, body, _ = _http_call(
                f"{self.api_url}/api/v1/projects/alpha/assets",
                method="POST",
                headers={**auth, "Content-Type": "application/octet-stream", "X-Asset-Filename": fname},
                body=raw,
            )
            self.assertEqual(status, 201, f"failed uploading {fname}: {body}")
            data = json.loads(body)["data"]
            self.assertEqual(data["asset_ref"], f"wiki-asset://alpha/{fname}")
            self.assertEqual(data["content_type"], ctype)

            status, dl_bytes, hdrs = _http_call(
                f"{self.api_url}/api/v1/projects/alpha/assets/{fname}",
                headers=auth,
            )
            self.assertEqual(status, 200)
            self.assertEqual(dl_bytes, raw)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertTrue(hdrs.get("content-disposition", "").startswith(disp))
            if expect_csp:
                self.assertEqual(hdrs.get("content-security-policy"), "sandbox")
            else:
                self.assertNotIn("content-security-policy", hdrs)

        # JSON base64 upload + idempotent re-upload (200) + conflict (409)
        j_payload = json.dumps({
            "filename": "diagram.png",
            "content_base64": base64.b64encode(PNG_BYTES).decode("ascii"),
        }).encode("utf-8")
        status, body, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets",
            method="POST",
            headers={**auth, "Content-Type": "application/json"},
            body=j_payload,
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["data"]["idempotent"])

        conflict_payload = json.dumps({
            "filename": "diagram.png",
            "content_base64": base64.b64encode(PNG_BYTES + b"diff").decode("ascii"),
        }).encode("utf-8")
        status, body, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets",
            method="POST",
            headers={**auth, "Content-Type": "application/json"},
            body=conflict_payload,
        )
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["error"]["code"], "ASSET_EXISTS")

        # List via GET and via tool endpoint
        status, body, _ = _http_call(f"{self.api_url}/api/v1/projects/alpha/assets", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["data"]["count"], len(samples))

        status, body, _ = _http_call(
            f"{self.api_url}/api/v1/tools/asset_list",
            method="POST",
            headers={**auth, "Content-Type": "application/json"},
            body=json.dumps({"target": "alpha"}).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["data"]["count"], len(samples))

        # Verify Git hygiene: MANIFEST.json tracked, binaries ignored, git status clean
        tracked = subprocess.check_output(["git", "ls-files"], cwd=self.env.storage.root, text=True).splitlines()
        self.assertIn("projects/alpha/_assets/MANIFEST.json", tracked)
        self.assertIn(".gitignore", tracked)
        self.assertFalse(any(t.endswith(".png") or t.endswith(".pdf") or t.endswith(".hwpx") for t in tracked))
        git_status = subprocess.check_output(["git", "status", "--porcelain"], cwd=self.env.storage.root, text=True)
        self.assertEqual(git_status.strip(), "")
        self.assertFalse(ensure_assets_gitignore(self.env.storage.root))

    def test_validation_rejects_bad_ext_magic_traversal_naming_and_oversize(self) -> None:
        auth = {"Authorization": f"Bearer {self.env.alpha_token}"}
        cases = [
            ("bad.exe", b"MZ\x90\x00", 400, "UNSUPPORTED_ASSET_TYPE"),
            ("script.sh", b"#!/bin/sh\n", 400, "UNSUPPORTED_ASSET_TYPE"),
            ("fake.pdf", b"not actually a pdf", 400, "INVALID_ASSET_CONTENT"),
            ("fake.png", b"hello world", 400, "INVALID_ASSET_CONTENT"),
            ("../escape.pdf", PDF_BYTES, 400, "INVALID_ASSET_FILENAME"),
            ("hidden file.pdf", PDF_BYTES, 400, "INVALID_ASSET_FILENAME"),
            (".hidden.pdf", PDF_BYTES, 400, "INVALID_ASSET_FILENAME"),
        ]
        for fname, raw, expected_status, expected_code in cases:
            status, body, _ = _http_call(
                f"{self.api_url}/api/v1/projects/alpha/assets",
                method="POST",
                headers={**auth, "Content-Type": "application/octet-stream", "X-Asset-Filename": urllib.parse.quote(fname, safe="")},
                body=raw,
            )
            self.assertEqual(status, expected_status, f"case {fname}: {body}")
            self.assertEqual(json.loads(body)["error"]["code"], expected_code)

        # Oversize rejection (413 ASSET_TOO_LARGE)
        self.env.service.assets.max_asset_bytes = 64
        status, body, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets",
            method="POST",
            headers={**auth, "Content-Type": "application/octet-stream", "X-Asset-Filename": "big.pdf"},
            body=PDF_BYTES + b"A" * 100,
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "ASSET_TOO_LARGE")

    def test_rbac_three_tiers_archive_and_bot_peer_isolation(self) -> None:
        # Isolated project (corp-isolated-a): own project allowed, bot allowed, peer & infra blocked
        r_own = self.env.service.asset_upload(self.env.isolated_a_principal, "corp-isolated-a", filename="corp-iso-a.pdf", data=PDF_BYTES)
        self.assertEqual(r_own.status_code, 201)
        r_bot = self.env.service.asset_upload(self.env.bot_principal, "corp-isolated-a", filename="bot.pdf", data=PDF_BYTES)
        self.assertEqual(r_bot.status_code, 201)
        r_peer = self.env.service.asset_list(self.env.alpha_principal, {"target": "corp-isolated-a"})
        self.assertEqual(r_peer.status_code, 403)
        self.assertEqual(r_peer.error_code, "ISOLATED_PROJECT_FORBIDDEN")
        r_infra = self.env.service.asset_upload(self.env.infra_principal, "corp-isolated-a", filename="x.pdf", data=PDF_BYTES)
        self.assertEqual(r_infra.status_code, 403)
        self.assertEqual(r_infra.error_code, "ISOLATED_PROJECT_FORBIDDEN")

        # Full isolated (vault): own allowed, bot/infra/peer ALL blocked with 403 FULL_ISOLATED_FORBIDDEN
        r_v_own = self.env.service.asset_upload(self.vault_principal, "vault", filename="sec.pdf", data=PDF_BYTES)
        self.assertEqual(r_v_own.status_code, 201)
        for non_owner in (self.env.bot_principal, self.env.infra_principal, self.env.alpha_principal):
            r_list = self.env.service.asset_list(non_owner, {"target": "vault"})
            self.assertEqual(r_list.status_code, 403)
            self.assertEqual(r_list.error_code, "FULL_ISOLATED_FORBIDDEN")
            r_up = self.env.service.asset_upload(non_owner, "vault", filename="y.pdf", data=PDF_BYTES)
            self.assertEqual(r_up.status_code, 403)
            self.assertEqual(r_up.error_code, "FULL_ISOLATED_FORBIDDEN")

        # Retired archive: upload blocked (403 ARCHIVE_READONLY), list allowed
        r_arch = self.env.service.asset_upload(self.env.bot_principal, "legacy-archive", filename="old.pdf", data=PDF_BYTES)
        self.assertEqual(r_arch.status_code, 403)
        self.assertEqual(r_arch.error_code, "ARCHIVE_READONLY")
        r_arch_list = self.env.service.asset_list(self.env.alpha_principal, {"target": "legacy-archive"})
        self.assertEqual(r_arch_list.status_code, 200)

        # Bot peer isolation: curator can upload to own drawer, blocked on assistant-a
        r_own_bot = self.env.service.asset_upload(self.curator_bot, "curator", filename="k.png", data=PNG_BYTES)
        self.assertEqual(r_own_bot.status_code, 201)
        r_peer_bot = self.env.service.asset_upload(self.curator_bot, "assistant-a", filename="g.png", data=PNG_BYTES)
        self.assertEqual(r_peer_bot.status_code, 403)
        self.assertEqual(r_peer_bot.error_code, "BOT_PEER_WRITE_FORBIDDEN")

    def test_siyuan_asset_mirror_dedup_and_track_a_untouched(self) -> None:
        assert self.env.siyuan_sync is not None
        self.env.service.asset_upload(self.env.alpha_principal, "alpha", filename="chart.png", data=PNG_BYTES)
        self.env.service.asset_upload(self.env.alpha_principal, "alpha", filename="doc.hwpx", data=ZIP_BYTES)

        doc_rel = "projects/alpha/notes/report.md"
        original_md = (
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: note\n---\n"
            "# Visual Report\n\n"
            "![Chart](wiki-asset://alpha/chart.png)\n"
            "[Official Form](wiki-asset://alpha/doc.hwpx)\n"
        )
        self.env.storage.write_text(doc_rel, original_md)
        res = self.env.siyuan_sync.sync_track_a_to_siyuan(doc_rel)
        self.assertEqual(res.status, "synced_to_siyuan")
        self.assertEqual(len(self.env.siyuan_client.uploaded_assets), 2)

        mirrored = self.env.siyuan_client.get_doc("projects", "/alpha/notes/report")
        assert mirrored is not None
        self.assertIn("![Chart](assets/chart.png)", mirrored[1])
        self.assertIn("[Official Form](assets/doc.hwpx)", mirrored[1])
        # Track A untouched!
        self.assertEqual(self.env.storage.read_text(doc_rel), original_md)

        # Second doc referencing same asset -> SHA256 dedup cache prevents re-upload
        doc2_rel = "projects/alpha/notes/second.md"
        self.env.storage.write_text(
            doc2_rel,
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: note\n---\n"
            "See wiki-asset://alpha/chart.png\n",
        )
        self.env.siyuan_sync.sync_track_a_to_siyuan(doc2_rel)
        self.assertEqual(len(self.env.siyuan_client.uploaded_assets), 2)

    def test_http_siyuan_client_multipart_upload(self) -> None:
        received: list[tuple[str, bytes, str]] = []

        class MockUploadHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                received.append((self.path, raw, self.headers.get("Content-Type", "")))
                resp = json.dumps({"code": 0, "msg": "", "data": {"errFiles": [], "succMap": {"p.png": "assets/p-xyz.png"}}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, format: str, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockUploadHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            client = HttpSiYuanClient(base_url=f"http://127.0.0.1:{srv.server_address[1]}", api_token="tok")
            path = client.upload_asset("p.png", PNG_BYTES, "image/png")
            self.assertEqual(path, "assets/p-xyz.png")
            self.assertEqual(received[0][0], "/api/asset/upload")
            self.assertIn("multipart/form-data", received[0][2])
            self.assertIn(PNG_BYTES, received[0][1])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_doc_lint_detects_broken_and_isolated_asset_links(self) -> None:
        self.env.service.asset_upload(self.env.alpha_principal, "alpha", filename="ok.png", data=PNG_BYTES)
        self.env.service.asset_upload(self.env.isolated_a_principal, "corp-isolated-a", filename="secret.pdf", data=PDF_BYTES)
        self.env.storage.write_text(
            "projects/alpha/notes/links.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: note\n---\n"
            "![OK](wiki-asset://alpha/ok.png)\n"
            "[Missing](wiki-asset://alpha/missing.pdf)\n"
            "[Leak](wiki-asset://corp-isolated-a/secret.pdf)\n",
        )
        report = self.env.service.lint.lint_project(self.env.registry.get("alpha"))  # type: ignore[arg-type]
        codes = {i["code"]: i.get("detail") for i in report["issues"]}
        self.assertEqual(codes.get("BROKEN_ASSET_LINK"), "wiki-asset://alpha/missing.pdf")
        self.assertEqual(codes.get("ISOLATED_ASSET_LINK_FORBIDDEN"), "wiki-asset://corp-isolated-a/secret.pdf")
        self.assertEqual(len(report["issues"]), 2)

    def _raw_http_send(self, raw_request: bytes, *, shutdown_wr: bool = True) -> tuple[int, dict[str, Any]]:
        host, port = self.api_server.server_address
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(raw_request)
            if shutdown_wr:
                sock.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            while part := sock.recv(4096):
                chunks.append(part)
        resp_raw = b"".join(chunks)
        head, _, body = resp_raw.partition(b"\r\n\r\n")
        status_line = head.splitlines()[0].decode("ascii")
        status_code = int(status_line.split()[1])
        return status_code, json.loads(body.decode("utf-8"))

    def test_truncated_uploads_rejected_and_cleaned_up(self) -> None:
        # 1) Raw binary truncated upload
        req_bin = (
            f"POST /api/v1/projects/alpha/assets HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {self.env.alpha_token}\r\n"
            f"Content-Type: application/octet-stream\r\n"
            f"X-Asset-Filename: trunc.png\r\n"
            f"Content-Length: 50000\r\n\r\n"
        ).encode("ascii") + b"\x89PNG\r\n\x1a\nPARTIAL"
        code, payload = self._raw_http_send(req_bin)
        self.assertEqual(code, 400)
        self.assertEqual(payload["error"]["code"], "INCOMPLETE_UPLOAD")

        assets_dir = self.env.storage.root / "projects" / "alpha" / "_assets"
        self.assertFalse((assets_dir / "trunc.png").exists())
        self.assertEqual(list(assets_dir.glob(".tmp_asset_*")) if assets_dir.exists() else [], [])
        self.assertEqual(self.env.service.assets.list_assets(self.env.registry.get("alpha")), [])  # type: ignore[arg-type]

        # Retry with complete valid file MUST succeed (filename not poisoned!)
        status, body, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets",
            method="POST",
            headers={
                "Authorization": f"Bearer {self.env.alpha_token}",
                "Content-Type": "application/octet-stream",
                "X-Asset-Filename": "trunc.png",
            },
            body=PNG_BYTES,
        )
        self.assertEqual(status, 201, body)

        # 2) JSON base64 truncated upload
        req_json = (
            f"POST /api/v1/projects/alpha/assets HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {self.env.alpha_token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: 5000\r\n\r\n"
            f'{{"filename":"jtrunc.png","content_base64":"AAAA'
        ).encode("ascii")
        code_j, payload_j = self._raw_http_send(req_json)
        self.assertEqual(code_j, 400)
        self.assertEqual(payload_j["error"]["code"], "INCOMPLETE_UPLOAD")

    def test_siyuan_blocks_cross_project_isolated_and_full_isolated_assets(self) -> None:
        assert self.env.siyuan_sync is not None
        self.env.service.asset_upload(self.vault_principal, "vault", filename="secret.png", data=PNG_BYTES)
        self.env.service.asset_upload(self.env.isolated_a_principal, "corp-isolated-a", filename="iso.png", data=PNG_BYTES)

        exfil_rel = "projects/alpha/notes/exfil.md"
        self.env.storage.write_text(
            exfil_rel,
            "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: note\n---\n"
            "![Exfil1](wiki-asset://vault/secret.png)\n"
            "![Exfil2](wiki-asset://corp-isolated-a/iso.png)\n"
            "![Unknown](wiki-asset://no-such-proj/x.png)\n",
        )
        self.env.siyuan_sync.sync_track_a_to_siyuan(exfil_rel)
        self.assertEqual(self.env.siyuan_client.uploaded_assets, [])
        mirrored = self.env.siyuan_client.get_doc("projects", "/alpha/notes/exfil")
        assert mirrored is not None
        self.assertIn("wiki-asset://vault/secret.png", mirrored[1])
        self.assertIn("wiki-asset://corp-isolated-a/iso.png", mirrored[1])

        # Own isolated/full_isolated project referencing its OWN asset still mirrors cleanly
        own_rel = "clients/vault/notes/own.md"
        self.env.storage.write_text(
            own_rel,
            "---\nschema_version: docs-hub.v1\nproject: vault\ndoc_type: note\n---\n"
            "![Own](wiki-asset://vault/secret.png)\n",
        )
        self.env.siyuan_sync.sync_track_a_to_siyuan(own_rel)
        self.assertEqual(len(self.env.siyuan_client.uploaded_assets), 1)
        own_mirrored = self.env.siyuan_client.get_doc("clients", "/vault/notes/own")
        assert own_mirrored is not None
        self.assertIn("![Own](assets/secret.png)", own_mirrored[1])

    def test_filename_hardening_and_korean_slug_support(self) -> None:
        auth = {"Authorization": f"Bearer {self.env.alpha_token}"}
        bad_names = [
            "foo\r\nX-Evil: bar.png",
            "my report.pdf",
            "report(v1).pdf",
            "a;b.png",
            "a?b.png",
            "a#b.png",
            "a\x7fb.png",
        ]
        for bad in bad_names:
            status, body, _ = _http_call(
                f"{self.api_url}/api/v1/projects/alpha/assets",
                method="POST",
                headers={**auth, "Content-Type": "application/octet-stream", "X-Asset-Filename": urllib.parse.quote(bad, safe="")},
                body=PNG_BYTES,
            )
            self.assertEqual(status, 400, f"expected 400 for {bad!r}: {body}")
            self.assertEqual(json.loads(body)["error"]["code"], "INVALID_ASSET_FILENAME")

        korean_name = "한글_보고서.hwpx"
        quoted = urllib.parse.quote(korean_name, safe="")
        status, body, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets",
            method="POST",
            headers={**auth, "Content-Type": "application/octet-stream", "X-Asset-Filename": quoted},
            body=ZIP_BYTES,
        )
        self.assertEqual(status, 201, body)
        dl_status, dl_bytes, dl_hdrs = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets/{quoted}",
            headers=auth,
        )
        self.assertEqual(dl_status, 200)
        self.assertEqual(dl_bytes, ZIP_BYTES)
        self.assertIn("filename*=UTF-8''", dl_hdrs.get("content-disposition", ""))

    def test_prebody_rbac_json_cap_and_multichunk_streaming(self) -> None:
        # 1) Pre-body RBAC rejection: send headers claiming 500MB body and ZERO body bytes; server responds 403 immediately
        req_rbac = (
            f"POST /api/v1/projects/vault/assets HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {self.env.alpha_token}\r\n"
            f"Content-Type: application/octet-stream\r\n"
            f"X-Asset-Filename: big.png\r\n"
            f"Content-Length: 500000000\r\n\r\n"
        ).encode("ascii")
        code, payload = self._raw_http_send(req_rbac, shutdown_wr=False)
        self.assertEqual(code, 403)
        self.assertEqual(payload["error"]["code"], "FULL_ISOLATED_FORBIDDEN")

        # 2) Pre-body filename rejection before reading body
        req_fname = (
            f"POST /api/v1/projects/alpha/assets HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {self.env.alpha_token}\r\n"
            f"Content-Type: application/octet-stream\r\n"
            f"X-Asset-Filename: bad%20name.png\r\n"
            f"Content-Length: 500000000\r\n\r\n"
        ).encode("ascii")
        code_f, payload_f = self._raw_http_send(req_fname, shutdown_wr=False)
        self.assertEqual(code_f, 400)
        self.assertEqual(payload_f["error"]["code"], "INVALID_ASSET_FILENAME")

        # 3) JSON base64 cap vs streaming raw upload
        auth = {"Authorization": f"Bearer {self.env.alpha_token}"}
        self.env.service.assets.max_json_asset_bytes = 64
        medium_png = PNG_BYTES + b"\x11" * 200
        j_body = json.dumps({
            "filename": "med.png",
            "content_base64": base64.b64encode(medium_png).decode("ascii"),
        }).encode("utf-8")
        j_status, j_resp, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets",
            method="POST",
            headers={**auth, "Content-Type": "application/json"},
            body=j_body,
        )
        self.assertEqual(j_status, 413)
        self.assertEqual(json.loads(j_resp)["error"]["code"], "ASSET_TOO_LARGE")

        # 4) Multi-chunk (>150KB) streaming upload + chunked download
        large_png = PNG_BYTES + (b"\x42" * (160 * 1024))
        up_status, up_body, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets",
            method="POST",
            headers={**auth, "Content-Type": "application/octet-stream", "X-Asset-Filename": "stream.png"},
            body=large_png,
        )
        self.assertEqual(up_status, 201, up_body)
        dl_status, dl_bytes, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets/stream.png",
            headers=auth,
        )
        self.assertEqual(dl_status, 200)
        self.assertEqual(dl_bytes, large_png)

        # 5) Multi-chunk CSV with NUL byte in later chunk rejected & temp cleaned
        bad_csv = (b"a,b\n" * 20000) + b"\x00evil"
        csv_status, csv_body, _ = _http_call(
            f"{self.api_url}/api/v1/projects/alpha/assets",
            method="POST",
            headers={**auth, "Content-Type": "application/octet-stream", "X-Asset-Filename": "bad.csv"},
            body=bad_csv,
        )
        self.assertEqual(csv_status, 400)
        self.assertEqual(json.loads(csv_body)["error"]["code"], "INVALID_ASSET_CONTENT")
        assets_dir = self.env.storage.root / "projects" / "alpha" / "_assets"
        self.assertEqual(list(assets_dir.glob(".tmp_asset_*")), [])


if __name__ == "__main__":
    unittest.main()
