"""Tests for Docs Hub 0.2.0 Branch 2: Cross-Bot & Cross-Project Dispatch Mailbox."""

from __future__ import annotations

import json
import stat
import threading
import unittest
import urllib.error
import urllib.request

from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.server.approval_ui import create_owner_ui_server
from docs_gateway.server.http_app import create_agent_api_server
from tests.helpers import GatewayTestEnv

OWNER_HDR = {"Tailscale-User-Login": "owner@tailnet.local"}


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, object] | None = None,
) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read().decode("utf-8")
        finally:
            err.close()


def _md(project: str, doc_type: str, title: str, body: str, *, visibility: str = "shared") -> str:
    return (
        "---\n"
        "schema_version: docs-hub.v1\n"
        f"project: {project}\n"
        f"doc_type: {doc_type}\n"
        f"visibility: {visibility}\n"
        "lifecycle: active\n"
        "---\n\n"
        f"# {title}\n\n"
        f"{body}\n"
    )


class DispatchMailboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(enable_siyuan=True)
        self.helper_a_bot = Principal("bot:assistant-a", "bot")
        self.helper_b_bot = Principal("bot:assistant-b", "bot")
        self.helper_a_token = self.env.tokens.issue_token(self.helper_a_bot)

        self.env.registry.register(
            ProjectRecord("assistant-a", "_bots/assistant-a", "system", "bot", "bots", None, [], visibility="shared", schema_version="docs-hub.v1")
        )
        self.env.registry.register(
            ProjectRecord("bot-lab", "projects/bot-lab", "personal", "project", "bot-lab", None, [], visibility="isolated", schema_version="docs-hub.v1", lead_bot="bot:assistant-a", host_id="runtime-node-a")
        )
        self.env.registry.register(
            ProjectRecord("iso-up", "clients/iso-up", "external", "project", "corp-a", None, [], visibility="isolated", schema_version="docs-hub.v1")
        )
        self.env.registry.register(
            ProjectRecord("iso-down", "clients/iso-down", "external", "project", "corp-b", None, ["iso-up"], visibility="isolated", schema_version="docs-hub.v1", allow_read_from=("iso-up",))
        )
        self.env.registry.register(
            ProjectRecord("iso-third", "clients/iso-third", "external", "project", "corp-c", None, [], visibility="isolated", schema_version="docs-hub.v1")
        )
        self.env.registry.register(
            ProjectRecord("vault-fi", "clients/vault-fi", "external", "project", "vault", None, [], visibility="full_isolated", schema_version="docs-hub.v1")
        )

        self.iso_up = Principal("project:iso-up", "project", "iso-up", "corp-a")
        self.iso_down = Principal("project:iso-down", "project", "iso-down", "corp-b")
        self.iso_third = Principal("project:iso-third", "project", "iso-third", "corp-c")
        self.vault_fi = Principal("project:vault-fi", "project", "vault-fi", "vault")
        self.iso_up_tok = self.env.tokens.issue_token(self.iso_up)
        self.iso_down_tok = self.env.tokens.issue_token(self.iso_down)

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_bot_to_shared_send_list_ack_preserves_body_and_0640(self) -> None:
        svc = self.env.service
        svc.docs_create(
            self.env.alpha_principal,
            {"target": "alpha", "path": "notes/result.md", "markdown": _md("alpha", "workspace", "Result", "Done")},
        )
        r_send = svc.dispatch_send(
            self.helper_a_bot,
            {
                "target_project": "alpha",
                "title": "Kick off <script>review</script>",
                "body": "Please verify module X.\nLine 2 verbatim.",
                "kind": "handoff",
                "refs": ["wiki://projects/alpha/notes/result"],
            },
        )
        self.assertEqual(r_send.status_code, 201, r_send.to_dict())
        msg_id = r_send.data["msg_id"]
        rel_path = r_send.data["rel_path"]
        self.assertTrue(rel_path.startswith("_bots/assistant-a/_dispatch/2612/"))
        self.assertEqual(r_send.data["status"], "unread")
        # Zero pollution of target alpha folder
        self.assertEqual(self.env.storage.list_files("projects/alpha/_dispatch"), [])
        # Atomic 0640 mode verified
        _, full_path = self.env.storage.resolve_safe_path(rel_path)
        self.assertEqual(stat.S_IMODE(full_path.stat().st_mode), 0o640)

        original_body = self.env.storage.read_document(rel_path).body

        # Alpha sees it in inbox (unread)
        r_inbox = svc.dispatch_list(self.env.alpha_principal, {"box": "inbox", "status": "unread"})
        self.assertEqual(r_inbox.status_code, 200)
        self.assertEqual(r_inbox.data["count"], 1)
        self.assertEqual(r_inbox.data["messages"][0]["msg_id"], msg_id)

        # Sender & unrelated peer CANNOT ack
        self.assertEqual(svc.dispatch_ack(self.helper_a_bot, {"msg_id": msg_id}).error_code, "DISPATCH_ACK_FORBIDDEN")
        self.assertEqual(svc.dispatch_ack(self.env.peer_principal, {"msg_id": msg_id}).error_code, "DISPATCH_ACK_FORBIDDEN")

        # Alpha acks with note and ref
        r_ack = svc.dispatch_ack(
            self.env.alpha_principal,
            {"msg_id": msg_id, "note": "Completed review", "ref": "wiki://projects/alpha/notes/result"},
        )
        self.assertEqual(r_ack.status_code, 200, r_ack.to_dict())
        self.assertEqual(r_ack.data["status"], "checked")
        self.assertEqual(r_ack.data["checked_by"], "project:alpha")
        self.assertEqual(r_ack.data["ack_note"], "Completed review")
        self.assertFalse(r_ack.data["already_checked"])
        # Body preserved 100% verbatim
        self.assertEqual(self.env.storage.read_document(rel_path).body, original_body)

        # Idempotent re-ack
        r_ack2 = svc.dispatch_ack(self.env.alpha_principal, {"msg_id": msg_id})
        self.assertEqual(r_ack2.status_code, 200)
        self.assertTrue(r_ack2.data["already_checked"])

        # Unread count now 0, checked count 1
        self.assertEqual(svc.dispatch_list(self.env.alpha_principal, {"box": "inbox", "status": "unread"}).data["count"], 0)
        self.assertEqual(svc.dispatch_list(self.env.alpha_principal, {"box": "inbox", "status": "checked"}).data["count"], 1)

    def test_isolated_collab_pair_attachments_reply_and_zero_eavesdropping(self) -> None:
        svc = self.env.service
        for rel, md in (
            ("guides/intro.md", _md("iso-up", "guide", "Up", "Init", visibility="isolated")),
            ("README.md", _md("iso-up", "overview", "Head", "Active", visibility="isolated")),
            ("notes/brief.md", _md("iso-up", "workspace", "Brief", "Upstream brief", visibility="isolated")),
        ):
            self.assertEqual(svc.docs_create(self.iso_up, {"target": "iso-up", "path": rel, "markdown": md}).status_code, 201)
        self.assertEqual(svc.asset_upload(self.iso_up, "iso-up", filename="pack.pdf", data=b"%PDF-1.4\npack").status_code, 201)

        # iso-up -> iso-down with wiki:// + wiki-asset://
        r_send = svc.dispatch_send(
            self.iso_up,
            {
                "target_project": "iso-down",
                "title": "Upstream deliverables ready",
                "body": "SecretDispatchTokenXYZ77 attached.",
                "kind": "handoff",
                "refs": [
                    "wiki://clients/iso-up/notes/brief",
                    "wiki-asset://iso-up/pack.pdf",
                ],
            },
        )
        self.assertEqual(r_send.status_code, 201, r_send.to_dict())
        msg_id = r_send.data["msg_id"]

        # iso-down lists, acks, and replies back to iso-up
        r_down_in = svc.dispatch_list(self.iso_down, {"box": "inbox", "status": "unread"})
        self.assertEqual(r_down_in.data["count"], 1)
        self.assertEqual(svc.dispatch_ack(self.iso_down, {"msg_id": msg_id, "note": "Received"}).status_code, 200)

        r_reply = svc.dispatch_send(
            self.iso_down,
            {
                "target_project": "iso-up",
                "title": "Re: Upstream deliverables ready",
                "body": "Confirmed and starting downstream phase.",
                "kind": "reply",
                "reply_to": msg_id,
                "refs": ["wiki-asset://iso-up/pack.pdf"],
            },
        )
        self.assertEqual(r_reply.status_code, 201, r_reply.to_dict())
        self.assertEqual(r_reply.data["reply_to"], msg_id)
        self.assertEqual(svc.dispatch_list(self.iso_up, {"box": "inbox", "status": "unread"}).data["count"], 1)

        # Unrelated project C (iso-third & peer): 0 visibility & 403 on send/list/ack/search
        self.assertEqual(svc.dispatch_list(self.iso_third, {"box": "all", "status": "all"}).data["count"], 0)
        self.assertEqual(svc.dispatch_list(self.env.peer_principal, {"box": "all", "status": "all"}).data["count"], 0)
        self.assertEqual(svc.dispatch_list(self.iso_third, {"target": "iso-up"}).error_code, "DISPATCH_ACCESS_FORBIDDEN")
        self.assertEqual(svc.docs_search(self.iso_third, {"query": "SecretDispatchTokenXYZ77", "scope": "all"}).data["count"], 0)
        self.assertEqual(svc.docs_search(self.env.peer_principal, {"query": "SecretDispatchTokenXYZ77", "scope": "all"}).data["count"], 0)

        r_c_send = svc.dispatch_send(self.iso_third, {"target_project": "iso-up", "title": "Probe", "body": "Hi"})
        self.assertEqual(r_c_send.status_code, 403)
        self.assertEqual(r_c_send.error_code, "ISOLATED_PROJECT_FORBIDDEN")

        # doc_lint_run on iso-up (which has _dispatch/ with wiki:// and wiki-asset://) passes 0/0!
        lint_res = svc.doc_lint_run(self.iso_up, {"target": "iso-up"})
        self.assertEqual(lint_res.status_code, 200)
        self.assertTrue(lint_res.data["ok"], lint_res.data)

    def test_security_boundaries_full_isolated_refs_lead_bot_and_hygiene(self) -> None:
        svc = self.env.service
        # full_isolated target -> 403 FULL_ISOLATED_FORBIDDEN
        r_fi_t = svc.dispatch_send(self.helper_a_bot, {"target_project": "vault-fi", "title": "T", "body": "B"})
        self.assertEqual(r_fi_t.status_code, 403)
        self.assertEqual(r_fi_t.error_code, "FULL_ISOLATED_FORBIDDEN")

        # full_isolated sender -> 403 FULL_ISOLATED_FORBIDDEN
        r_fi_s = svc.dispatch_send(self.vault_fi, {"target_project": "alpha", "title": "T", "body": "B"})
        self.assertEqual(r_fi_s.status_code, 403)
        self.assertEqual(r_fi_s.error_code, "FULL_ISOLATED_FORBIDDEN")

        # retired target -> 403 ARCHIVE_READONLY
        r_ret = svc.dispatch_send(self.helper_a_bot, {"target_project": "legacy-archive", "title": "T", "body": "B"})
        self.assertEqual(r_ret.status_code, 403)
        self.assertEqual(r_ret.error_code, "ARCHIVE_READONLY")

        # refs validation: local://, missing wiki://, unauthorized isolated URI
        self.assertEqual(
            svc.dispatch_send(self.env.alpha_principal, {"target_project": "peer", "title": "T", "body": "B", "refs": ["local://workstation-a/a"]}).error_code,
            "INVALID_DISPATCH_REF",
        )
        self.assertEqual(
            svc.dispatch_send(self.env.alpha_principal, {"target_project": "peer", "title": "T", "body": "B", "refs": ["wiki://projects/alpha/notes/missing"]}).error_code,
            "INVALID_DISPATCH_REF",
        )
        svc.docs_create(self.iso_up, {"target": "iso-up", "path": "notes/priv.md", "markdown": _md("iso-up", "workspace", "P", "X", visibility="isolated")})
        r_unauth_ref = svc.dispatch_send(
            self.env.alpha_principal,
            {"target_project": "peer", "title": "T", "body": "B", "refs": ["wiki://clients/iso-up/notes/priv"]},
        )
        self.assertEqual(r_unauth_ref.status_code, 403)
        self.assertEqual(r_unauth_ref.error_code, "ISOLATED_PROJECT_FORBIDDEN")

        # Hygiene rejects raw non-loopback IPv4 (built dynamically so test source has zero IPv4 literals)
        sample_ip = ".".join(("192", "168", "1", "50"))
        r_hyg = svc.dispatch_send(self.helper_a_bot, {"target_project": "alpha", "title": "Host", "body": f"Connect to {sample_ip} now"})
        self.assertEqual(r_hyg.status_code, 400)
        self.assertEqual(r_hyg.error_code, "HYGIENE_VIOLATION")

        # lead_bot can list & ack messages addressed to its lead project bot-lab; peer bot cannot
        r_to_lab = svc.dispatch_send(self.helper_b_bot, {"target_project": "bot-lab", "title": "Lab Task", "body": "Run job"})
        self.assertEqual(r_to_lab.status_code, 201, r_to_lab.to_dict())
        lab_msg = r_to_lab.data["msg_id"]
        self.assertEqual(svc.dispatch_list(self.helper_a_bot, {"box": "inbox", "target": "bot-lab"}).data["count"], 1)
        self.assertEqual(svc.dispatch_list(self.helper_b_bot, {"box": "inbox", "target": "bot-lab"}).error_code, "DISPATCH_ACCESS_FORBIDDEN")
        self.assertEqual(svc.dispatch_ack(self.helper_b_bot, {"msg_id": lab_msg}).error_code, "DISPATCH_ACK_FORBIDDEN")
        self.assertEqual(svc.dispatch_ack(self.helper_a_bot, {"msg_id": lab_msg, "note": "Lead bot ack"}).status_code, 200)

    def test_http_endpoints_and_dashboard_dispatch_integration(self) -> None:
        api_srv = create_agent_api_server(self.env.service, host="127.0.0.1", port=0)
        ui_srv = create_owner_ui_server(self.env.service, host="127.0.0.1", port=0)
        api_url = f"http://127.0.0.1:{api_srv.server_address[1]}"
        ui_url = f"http://127.0.0.1:{ui_srv.server_address[1]}"
        t1 = threading.Thread(target=api_srv.serve_forever, daemon=True)
        t2 = threading.Thread(target=ui_srv.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            helper_a_hdr = {"Authorization": f"Bearer {self.helper_a_token}"}
            alpha_hdr = {"Authorization": f"Bearer {self.env.alpha_token}"}

            c_send, b_send = _http_call(
                f"{api_url}/api/v1/dispatch/send",
                method="POST",
                headers=helper_a_hdr,
                payload={"target_project": "alpha", "title": "HTTP <b>Dispatch</b>", "body": "Check via HTTP"},
            )
            self.assertEqual(c_send, 201, b_send)
            msg_id = json.loads(b_send)["data"]["msg_id"]

            c_list, b_list = _http_call(f"{api_url}/api/v1/dispatch/list?box=inbox&status=unread", headers=alpha_hdr)
            self.assertEqual(c_list, 200, b_list)
            self.assertEqual(json.loads(b_list)["data"]["count"], 1)

            # /dash overview & /dash/api/projects/alpha/dispatch (owner-auth 200 / unauth 403)
            c_unauth, _ = _http_call(f"{ui_url}/dash/api/projects/alpha/dispatch")
            self.assertEqual(c_unauth, 403)

            c_ov, b_ov = _http_call(f"{ui_url}/dash/api/overview", headers=OWNER_HDR)
            self.assertEqual(c_ov, 200)
            by_proj = {p["project"]: p for p in json.loads(b_ov)["data"]["projects"]}
            self.assertEqual(by_proj["alpha"]["unread_dispatch_count"], 1)

            c_ov_html, b_ov_html = _http_call(f"{ui_url}/dash", headers=OWNER_HDR)
            self.assertEqual(c_ov_html, 200)
            self.assertIn("우체통 1 unread", b_ov_html)

            c_dp, b_dp = _http_call(f"{ui_url}/dash/api/projects/alpha/dispatch", headers=OWNER_HDR)
            self.assertEqual(c_dp, 200)
            self.assertEqual(json.loads(b_dp)["data"]["unread_count"], 1)

            c_p_html, b_p_html = _http_call(f"{ui_url}/dash/alpha", headers=OWNER_HDR)
            self.assertEqual(c_p_html, 200)
            self.assertIn("HTTP &lt;b&gt;Dispatch&lt;/b&gt;", b_p_html)
            self.assertNotIn("HTTP <b>Dispatch</b>", b_p_html)

            # Ack via HTTP
            c_ack, b_ack = _http_call(
                f"{api_url}/api/v1/dispatch/ack",
                method="POST",
                headers=alpha_hdr,
                payload={"msg_id": msg_id, "note": "Acked over HTTP"},
            )
            self.assertEqual(c_ack, 200, b_ack)
            self.assertEqual(json.loads(b_ack)["data"]["status"], "checked")

            # GET /api/v1/dispatch/list returns clean JSON 500 on unexpected exception
            orig_list = self.env.service.dispatch_list
            try:
                def _boom(_p: Principal, _q: dict[str, object]) -> object:
                    raise RuntimeError("simulated list failure")

                self.env.service.dispatch_list = _boom  # type: ignore[method-assign]
                c_err, b_err = _http_call(f"{api_url}/api/v1/dispatch/list", headers=alpha_hdr)
                self.assertEqual(c_err, 500)
                parsed_err = json.loads(b_err)
                self.assertFalse(parsed_err["ok"])
                self.assertEqual(parsed_err["error"]["code"], "INTERNAL_ERROR")
            finally:
                self.env.service.dispatch_list = orig_list  # type: ignore[method-assign]
        finally:
            api_srv.shutdown()
            api_srv.server_close()
            ui_srv.shutdown()
            ui_srv.server_close()

    def test_docs_read_enforces_dispatch_participant_isolation(self) -> None:
        svc = self.env.service
        self.env.registry.register(
            ProjectRecord(
                "alpha-collab", "teams/alpha-collab", "business", "project", "ac-grp",
                None, [], visibility="shared", schema_version="docs-hub.v1", allow_read_from=("iso-up",),
            )
        )
        ac_principal = Principal("project:alpha-collab", "project", "alpha-collab", "ac-grp")

        r1 = svc.dispatch_send(
            self.helper_a_bot,
            {"target_project": "iso-up", "title": "Bot Secret", "body": "CONFIDENTIAL_ISO_PAYLOAD_123"},
        )
        self.assertEqual(r1.status_code, 201, r1.to_dict())
        bot_rel = r1.data["rel_path"]

        r2 = svc.dispatch_send(
            ac_principal,
            {"target_project": "iso-up", "title": "Collab Secret", "body": "SECRET_COLLAB_TO_ISO_999"},
        )
        self.assertEqual(r2.status_code, 201, r2.to_dict())
        collab_rel = r2.data["rel_path"]

        # Non-participants get 403 DISPATCH_ACCESS_FORBIDDEN on existing & non-existent paths
        for caller, rel in (
            (self.helper_b_bot, bot_rel),
            (self.helper_b_bot, "_bots/assistant-a/_dispatch/2612/nonexistent.md"),
            (self.env.peer_principal, collab_rel),
            (self.iso_third, collab_rel),
            (self.env.infra_principal, collab_rel),
            (self.env.peer_principal, "teams/alpha-collab/_dispatch/2612/nonexistent.md"),
        ):
            resp = svc.docs_read(caller, {"path": rel})
            self.assertEqual(resp.status_code, 403, f"caller={caller.principal_id} rel={rel} got {resp.to_dict()}")
            self.assertEqual(resp.error_code, "DISPATCH_ACCESS_FORBIDDEN")

        # Participants (sender and target) succeed with 200
        self.assertEqual(svc.docs_read(self.helper_a_bot, {"path": bot_rel}).status_code, 200)
        self.assertEqual(svc.docs_read(self.iso_up, {"path": bot_rel}).status_code, 200)
        self.assertEqual(svc.docs_read(ac_principal, {"path": collab_rel}).status_code, 200)
        self.assertEqual(svc.docs_read(self.iso_up, {"path": collab_rel}).status_code, 200)

    def test_direct_writes_blocked_and_tampered_disk_dispatch_ignored(self) -> None:
        svc = self.env.service
        forged_md = (
            "---\nschema_version: docs-hub.v1\nproject: assistant-a\ndoc_type: dispatch\n"
            "msg_id: 261213-120000-assistant-a-deadbe\nsender_principal: bot:assistant-a\n"
            "sender_project: assistant-a\ntarget_project: vault-fi\nstatus: unread\n---\n\n# Forged\n"
        )
        # Direct docs_create under _dispatch/ blocked for project and lead_bot
        r_create = svc.docs_create(
            self.env.alpha_principal,
            {"target": "alpha", "path": "_dispatch/2612/261213-120000-assistant-a-deadbe.md", "markdown": forged_md},
        )
        self.assertEqual(r_create.status_code, 403)
        self.assertEqual(r_create.error_code, "DISPATCH_DIRECT_WRITE_FORBIDDEN")

        r_lead_create = svc.docs_create(
            self.helper_a_bot,
            {"target": "bot-lab", "path": "_dispatch/2612/261213-120000-assistant-a-deadbe.md", "markdown": forged_md},
        )
        self.assertEqual(r_lead_create.status_code, 403)
        self.assertEqual(r_lead_create.error_code, "DISPATCH_DIRECT_WRITE_FORBIDDEN")

        # Direct docs_update & docs_patch on an existing dispatch blocked (prevents ack spoofing)
        r_legit = svc.dispatch_send(self.env.alpha_principal, {"target_project": "peer", "title": "Real", "body": "Legit"})
        self.assertEqual(r_legit.status_code, 201)
        rel_sub = r_legit.data["rel_path"].split("projects/alpha/", 1)[1]
        r_upd = svc.docs_update(
            self.env.alpha_principal,
            {"target": "alpha", "path": rel_sub, "markdown": forged_md},
        )
        self.assertEqual(r_upd.status_code, 403)
        self.assertEqual(r_upd.error_code, "DISPATCH_DIRECT_WRITE_FORBIDDEN")

        r_patch = svc.docs_patch(
            self.env.alpha_principal,
            {"target": "alpha", "path": rel_sub, "expected_sha256": r_legit.data["sha256"], "old_text": "status: unread", "new_text": "status: checked"},
        )
        self.assertEqual(r_patch.status_code, 403)
        self.assertEqual(r_patch.error_code, "DISPATCH_DIRECT_WRITE_FORBIDDEN")

        # Tampered on-disk file whose directory owner (alpha) != sender_project (assistant-a) is ignored by parser
        self.env.storage.write_text("projects/alpha/_dispatch/2612/261213-120000-assistant-a-deadbe.md", forged_md)
        self.assertEqual(svc.dispatch_list(self.vault_fi, {"box": "inbox", "status": "unread"}).data["count"], 0)

    def test_refs_target_readability_and_no_dispatch_refs(self) -> None:
        svc = self.env.service
        svc.docs_create(self.iso_up, {"target": "iso-up", "path": "notes/priv.md", "markdown": _md("iso-up", "workspace", "P", "X", visibility="isolated")})
        svc.asset_upload(self.iso_up, "iso-up", filename="secret.pdf", data=b"%PDF-1.4\nsec")

        # Bot sending isolated refs to unauthorized shared project peer -> 403 ISOLATED_PROJECT_FORBIDDEN
        for bad_ref in ("wiki://clients/iso-up/notes/priv", "wiki-asset://iso-up/secret.pdf"):
            r_leak = svc.dispatch_send(self.helper_a_bot, {"target_project": "peer", "title": "Leak", "body": "No", "refs": [bad_ref]})
            self.assertEqual(r_leak.status_code, 403, f"ref={bad_ref} got {r_leak.to_dict()}")
            self.assertEqual(r_leak.error_code, "ISOLATED_PROJECT_FORBIDDEN")

        # Bot sending isolated ref to authorized allow_read_from target iso-down -> 201 OK
        r_ok = svc.dispatch_send(
            self.helper_a_bot,
            {"target_project": "iso-down", "title": "Allowed", "body": "Yes", "refs": ["wiki-asset://iso-up/secret.pdf"]},
        )
        self.assertEqual(r_ok.status_code, 201, r_ok.to_dict())

        # Dispatch-to-dispatch wiki://.../_dispatch/... ref rejected (must use reply_to)
        r_dref = svc.dispatch_send(
            self.helper_a_bot,
            {"target_project": "iso-down", "title": "DRef", "body": "No", "refs": [r_ok.data["canonical_ref"]]},
        )
        self.assertEqual(r_dref.status_code, 400)
        self.assertEqual(r_dref.error_code, "INVALID_DISPATCH_REF")

    def test_and_lead_bot_outbox_global_infra_ack_and_lint_body_skip(self) -> None:
        svc = self.env.service
        # 1) lead_bot outbox visibility (bot-lab -> alpha)
        bot_lab_p = Principal("project:bot-lab", "project", "bot-lab", "bot-lab")
        r_out = svc.dispatch_send(
            bot_lab_p,
            {"target_project": "alpha", "title": "Outbox Msg", "body": "See informal wiki://not/a/real/doc mention."},
        )
        self.assertEqual(r_out.status_code, 201, r_out.to_dict())
        out_id, out_rel = r_out.data["msg_id"], r_out.data["rel_path"]

        self.assertEqual(svc.dispatch_list(self.helper_a_bot, {"target": "bot-lab", "box": "outbox"}).data["count"], 1)
        self.assertIn(out_rel, svc.docs_tree(self.helper_a_bot, {"target": "bot-lab"}).data["files"])
        self.assertEqual(svc.docs_read(self.helper_a_bot, {"path": out_rel}).status_code, 200)
        r_rep = svc.dispatch_send(
            self.helper_a_bot, {"target_project": "alpha", "title": "Follow-up", "body": "Clarifying", "kind": "reply", "reply_to": out_id}
        )
        self.assertEqual(r_rep.status_code, 201, r_rep.to_dict())

        # informal wiki:// link inside _dispatch body does NOT fail doc_lint_run
        for rel, md in (
            ("guides/intro.md", _md("bot-lab", "guide", "Lab", "Base", visibility="isolated")),
            ("README.md", _md("bot-lab", "overview", "Head", "Active", visibility="isolated")),
        ):
            svc.docs_create(self.helper_a_bot, {"target": "bot-lab", "path": rel, "markdown": md})
        lint_lab = svc.doc_lint_run(self.helper_a_bot, {"target": "bot-lab"})
        self.assertTrue(lint_lab.data["ok"], lint_lab.data)

        # 2) Global infra (project=None) receives, reads, and acks dispatch addressed to 'infra'
        self.env.registry.register(
            ProjectRecord("infra", "_ops/infra", "system", "infra", "infra", visibility="shared", schema_version="docs-hub.v1")
        )
        r_to_infra = svc.dispatch_send(self.helper_a_bot, {"target_project": "infra", "title": "Infra Check", "body": "Restart check"})
        self.assertEqual(r_to_infra.status_code, 201, r_to_infra.to_dict())
        infra_msg = r_to_infra.data["msg_id"]
        self.assertEqual(svc.dispatch_list(self.env.infra_principal, {"box": "inbox", "status": "unread"}).data["count"], 1)
        self.assertEqual(svc.docs_read(self.env.infra_principal, {"path": r_to_infra.data["rel_path"]}).status_code, 200)
        r_infra_ack = svc.dispatch_ack(self.env.infra_principal, {"msg_id": infra_msg, "note": "Infra checked"})
        self.assertEqual(r_infra_ack.status_code, 200, r_infra_ack.to_dict())
        self.assertEqual(r_infra_ack.data["status"], "checked")


if __name__ == "__main__":
    unittest.main()
