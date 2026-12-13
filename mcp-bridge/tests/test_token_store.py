"""Tests for pluggable token stores, Bot/Infra vs Project precedence, and redaction."""

from __future__ import annotations

import subprocess
import unittest

from docs_hub_mcp.token_store import (
    REDACTED_MARKER,
    EnvTokenStore,
    InMemoryTokenStore,
    MacOSKeychainStore,
    TokenNotFoundError,
    TokenStoreError,
    redact_obj,
    redact_secrets,
    resolve_token_store,
)


class TokenStoreTests(unittest.TestCase):
    def test_env_token_store_isolation_and_repr(self) -> None:
        secret = "bot-runtime-tok-778899"
        store = EnvTokenStore(env={"DOCS_HUB_TOKEN": f"  {secret}  "})
        self.assertEqual(store.get_token("any-project"), secret)
        self.assertEqual(store.get_token(None), secret)
        self.assertEqual(store.source_name("any-project"), "env:DOCS_HUB_TOKEN")
        self.assertNotIn(secret, repr(store))

    def test_env_token_store_missing_raises(self) -> None:
        store = EnvTokenStore(env={})
        with self.assertRaises(TokenNotFoundError):
            store.get_token("hub-ops")

    def test_precedence_env_overrides_keychain_completely(self) -> None:
        env_store = resolve_token_store({"DOCS_HUB_TOKEN": "infra-tok-abc123"})
        self.assertIsInstance(env_store, EnvTokenStore)

        keychain_store = resolve_token_store({})
        self.assertIsInstance(keychain_store, MacOSKeychainStore)

    def test_macos_keychain_store_command_and_no_shell(self) -> None:
        captured: dict[str, object] = {}
        secret = "keychain-proj-tok-445566"

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{secret}\n", stderr="")

        store = MacOSKeychainStore(timeout_seconds=3.5, runner=fake_runner)
        self.assertEqual(store.get_token("hub-ops"), secret)
        self.assertEqual(
            captured["cmd"],
            ["/usr/bin/security", "find-generic-password", "-s", "docs-hub-token:hub-ops", "-w"],
        )
        kwargs = captured["kwargs"]
        assert isinstance(kwargs, dict)
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["timeout"], 3.5)
        self.assertEqual(
            store.source_name("hub-ops"),
            "macos-keychain:docs-hub-token:hub-ops",
        )
        self.assertNotIn(secret, repr(store))

    def test_macos_keychain_error_paths_and_slug_validation(self) -> None:
        def not_found_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 44, stdout="", stderr="not found")

        store_44 = MacOSKeychainStore(runner=not_found_runner)
        with self.assertRaises(TokenNotFoundError):
            store_44.get_token("demo-space")

        def timeout_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd, 5.0)

        store_to = MacOSKeychainStore(runner=timeout_runner)
        with self.assertRaises(TokenStoreError) as ctx:
            store_to.get_token("demo-space")
        self.assertIn("timed out", str(ctx.exception))

        with self.assertRaises(TokenStoreError):
            store_44.get_token(None)
        with self.assertRaises(TokenStoreError):
            store_44.get_token("bad;rm -rf /")

    def test_in_memory_token_store_never_leaks_in_repr(self) -> None:
        secret = "mem-tok-xyz123"
        store = InMemoryTokenStore({"hub-ops": secret})
        self.assertEqual(store.get_token("hub-ops"), secret)
        self.assertNotIn(secret, repr(store))
        with self.assertRaises(TokenNotFoundError):
            store.get_token("missing-project")

    def test_redact_secrets_and_nested_objects(self) -> None:
        tok = "custom-project-secret-998877"
        raw = (
            f"Authorization: Bearer {tok}\n"
            f'body={{"token": "inline-val", "api_key": "k-123"}} '
            f"prefix=nas_tok-ABCDEF123456 raw={tok}"
        )
        cleaned = redact_secrets(raw, known_tokens=[tok])
        self.assertNotIn(tok, cleaned)
        self.assertNotIn("inline-val", cleaned)
        self.assertNotIn("k-123", cleaned)
        self.assertNotIn("nas_tok-ABCDEF123456", cleaned)
        self.assertIn(REDACTED_MARKER, cleaned)

        nested = {
            "ok": True,
            "authorization": f"Bearer {tok}",
            "nested": [{"msg": f"echoed {tok}", "password": "pw-value"}],
        }
        redacted = redact_obj(nested, known_tokens=[tok])
        self.assertEqual(redacted["authorization"], REDACTED_MARKER)
        self.assertEqual(redacted["nested"][0]["password"], REDACTED_MARKER)
        self.assertNotIn(tok, redacted["nested"][0]["msg"])


if __name__ == "__main__":
    unittest.main()
