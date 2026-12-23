"""Tests for _private lock, variable TTL grants, revoke, audit, and verifier."""

from __future__ import annotations

import unittest

from docs_gateway.guards.private_auth import CryptographyWebAuthnVerifier, parse_duration_seconds
from tests.helpers import GatewayTestEnv


class TestPrivateAuthInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv()
        self.env.storage.write_text(
            "_private/journal.md",
            "---\nschema_version: docs-hub.v1\ndoc_type: private\n---\n# Personal Journal\n",
        )
        self.env.storage.write_text(
            "_private/top_secret.md",
            "---\nschema_version: docs-hub.v1\ndoc_type: private\nai_policy: never-ai\n---\n# Never AI Secret\n",
        )
        self.env.indexer.rebuild_index()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_locked_by_default_and_agent_self_approval_rejected(self) -> None:
        svc = self.env.service
        res = svc.docs_read(self.env.bot_principal, {"target": "_private", "path": "journal.md"})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.error_code, "PRIVATE_NOTES_LOCKED")
        req_id = res.extra["request_id"]
        self.assertIn(f"/approve/{req_id}", res.extra["approval_url"])

        # Agent Bearer token strictly rejected by OwnerVerifier
        req = self.env.state_store.get_request(req_id)
        assert req is not None
        assertion = self.env.sig_verifier.sign(req.challenge)
        ver = self.env.owner_verifier.verify_owner(
            {"Authorization": f"Bearer {self.env.bot_token}", "Tailscale-User-Login": "owner@tailnet.local"},
            req.challenge,
            assertion,
            expected_purpose=f"approve:{req_id}",
        )
        self.assertFalse(ver.ok)
        self.assertEqual(ver.code, "AGENT_SELF_APPROVAL_FORBIDDEN")

    def test_variable_duration_per_bot_isolation_expiry_revoke_and_audit(self) -> None:
        self.assertEqual(parse_duration_seconds("1h"), 3600)
        self.assertEqual(parse_duration_seconds("24h"), 86400)
        self.assertEqual(parse_duration_seconds("3d"), 3 * 86400)
        self.assertEqual(parse_duration_seconds("7d"), 7 * 86400)
        self.assertEqual(parse_duration_seconds(custom_hours=6), 6 * 3600)
        self.assertEqual(parse_duration_seconds(custom_days=2), 2 * 86400)

        svc = self.env.service
        req_resp = svc.wiki_request_access(self.env.bot_principal, {"reason": "Check owner note"})
        self.assertEqual(req_resp.status_code, 200)
        req_id = req_resp.data["request_id"]
        req = self.env.state_store.get_request(req_id)
        assert req is not None

        # Owner verifies with single-use challenge + HMAC assertion
        assertion = self.env.sig_verifier.sign(req.challenge)
        ver = self.env.owner_verifier.verify_owner(
            {"Tailscale-User-Login": "owner@tailnet.local"},
            req.challenge,
            assertion,
            expected_purpose=f"approve:{req_id}",
        )
        self.assertTrue(ver.ok)

        # Replay of same challenge must fail!
        replay = self.env.owner_verifier.verify_owner(
            {"Tailscale-User-Login": "owner@tailnet.local"},
            req.challenge,
            assertion,
            expected_purpose=f"approve:{req_id}",
        )
        self.assertFalse(replay.ok)
        self.assertEqual(replay.code, "CHALLENGE_INVALID_OR_REPLAYED")

        # Approve for 1h for bot:curator
        grant = svc.owner_approve_request(req_id, owner_identity=ver.owner_identity, preset="1h")
        grant_id = grant["grant_id"]

        # bot:curator can read journal.md, still cannot write, still blocked on never-ai!
        ok_read = svc.docs_read(self.env.bot_principal, {"target": "_private", "path": "journal.md"})
        self.assertEqual(ok_read.status_code, 200)
        self.assertIn("Personal Journal", ok_read.data["body"])

        write_try = svc.dispatch_tool(
            "docs_update",
            self.env.bot_principal,
            {"target": "_private", "path": "journal.md", "markdown": "# Mutated\n"},
        )
        self.assertEqual(write_try.status_code, 403)
        self.assertEqual(write_try.error_code, "PRIVATE_NOTES_READONLY")

        never_ai = svc.docs_read(self.env.bot_principal, {"target": "_private", "path": "top_secret.md"})
        self.assertEqual(never_ai.status_code, 403)
        self.assertEqual(never_ai.error_code, "NEVER_AI_FORBIDDEN")

        # Per-bot isolation: bot:helper_a is still locked!
        other_bot = svc.docs_read(self.env.bot2_principal, {"target": "_private", "path": "journal.md"})
        self.assertEqual(other_bot.status_code, 403)
        self.assertEqual(other_bot.error_code, "PRIVATE_NOTES_LOCKED")

        # Instant revoke immediately re-locks bot:curator
        self.assertTrue(self.env.state_store.revoke_grant(grant_id, owner_identity="owner@tailnet.local"))
        after_revoke = svc.docs_read(self.env.bot_principal, {"target": "_private", "path": "journal.md"})
        self.assertEqual(after_revoke.status_code, 403)
        self.assertEqual(after_revoke.error_code, "PRIVATE_NOTES_LOCKED")

        # Expiry test: approve new 1h grant, advance clock 61 minutes -> locked
        req2 = svc.wiki_request_access(self.env.bot_principal, {"reason": "Expiry test"})
        svc.owner_approve_request(req2.data["request_id"], owner_identity="owner@tailnet.local", preset="1h")
        self.assertEqual(
            svc.docs_read(self.env.bot_principal, {"target": "_private", "path": "journal.md"}).status_code,
            200,
        )
        self.env.clock.advance(minutes=61)
        expired = svc.docs_read(self.env.bot_principal, {"target": "_private", "path": "journal.md"})
        self.assertEqual(expired.status_code, 403)

        # Full audit log recorded
        events = [row["event"] for row in self.env.state_store.list_audit_log(limit=50)]
        self.assertIn("grant_approved", events)
        self.assertIn("private_access_allowed", events)
        self.assertIn("grant_revoked", events)

    def test_optional_webauthn_hook_clean_abstraction(self) -> None:
        hook = CryptographyWebAuthnVerifier(b"not-a-pem")
        try:
            res = hook.verify("challenge", "00")
            self.assertFalse(res)
        except (RuntimeError, ValueError):
            pass


if __name__ == "__main__":
    unittest.main()
