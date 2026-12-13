"""Unit tests for the Docs Hub Tailscale Sidecar deploy bundle validator."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent.parent
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import validate_deploy_bundle as vdb


class DeployBundleValidationTests(unittest.TestCase):
    """Verify the deploy bundle passes and security violations are caught."""

    def _copy_bundle(self, tmp: str) -> Path:
        dest = Path(tmp) / "deploy"
        shutil.copytree(
            DEPLOY_DIR,
            dest,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        return dest

    def test_live_deploy_bundle_passes(self) -> None:
        errors = vdb.validate_all(DEPLOY_DIR)
        self.assertEqual(errors, [], f"Expected zero errors, got: {errors}")

    def test_serve_config_rejects_bad_json_and_funnel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self._copy_bundle(tmp)
            cfg_path = bundle / "tailscale/serve-config.json"
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            data["AllowFunnel"]["${TS_CERT_DOMAIN}:443"] = True
            cfg_path.write_text(json.dumps(data), encoding="utf-8")
            self.assertTrue(any("AllowFunnel" in e for e in vdb.validate_serve_config(bundle)))

            cfg_path.write_text("{ invalid json", encoding="utf-8")
            self.assertTrue(any("invalid JSON" in e for e in vdb.validate_serve_config(bundle)))

    def test_acl_rejects_wildcard_and_missing_agent_deny(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self._copy_bundle(tmp)
            acl_path = bundle / "tailscale/acl-docs-hub.hujson"
            original = acl_path.read_text(encoding="utf-8")

            acl_path.write_text(
                original.replace('"docs-hub:443"', '"docs-hub:*"', 1),
                encoding="utf-8",
            )
            self.assertTrue(any("wildcard" in e for e in vdb.validate_acl(bundle)))

            data = json.loads(vdb.strip_hujson(original))
            for entry in data["tests"]:
                if entry.get("src") == "workstation-a":
                    entry["deny"] = [d for d in entry.get("deny", []) if d != "docs-hub:6806"]
            acl_path.write_text(json.dumps(data), encoding="utf-8")
            self.assertTrue(any("deny test workstation-a -> docs-hub:6806" in e for e in vdb.validate_acl(bundle)))

    def test_acl_rejects_missing_outbound_deny(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self._copy_bundle(tmp)
            acl_path = bundle / "tailscale/acl-docs-hub.hujson"
            data = json.loads(vdb.strip_hujson(acl_path.read_text(encoding="utf-8")))
            data["tests"] = [t for t in data["tests"] if t.get("src") != "docs-hub"]
            acl_path.write_text(json.dumps(data), encoding="utf-8")
            self.assertTrue(any("outbound deny test" in e for e in vdb.validate_acl(bundle)))

    def test_compose_rejects_host_home_mount_and_boot_timeout_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self._copy_bundle(tmp)
            steady = bundle / "compose/docs-hub.steady.compose.yaml"
            first_login = bundle / "compose/docs-hub.first-login.compose.yaml"
            steady_text = steady.read_text(encoding="utf-8")

            steady.write_text(
                steady_text.replace("docs-gateway-state:/data/state", "/home/example/state:/data/state"),
                encoding="utf-8",
            )
            self.assertTrue(any("/home/" in e for e in vdb.validate_compose_file(steady, False)))

            steady.write_text(
                steady_text.replace('TS_AUTH_ONCE: "true"', 'TS_AUTH_ONCE: "true"\n      TS_BOOT_TIMEOUT: "10m"'),
                encoding="utf-8",
            )
            self.assertTrue(any("TS_BOOT_TIMEOUT" in e for e in vdb.validate_compose_file(steady, False)))

            first_text = first_login.read_text(encoding="utf-8")
            first_login.write_text(first_text.replace('TS_BOOT_TIMEOUT: "10m"', ""), encoding="utf-8")
            self.assertTrue(any("TS_BOOT_TIMEOUT" in e for e in vdb.validate_compose_file(first_login, True)))

    def test_compose_enforces_gateway_env_and_forbids_unsupported_siyuan_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self._copy_bundle(tmp)
            steady = bundle / "compose/docs-hub.steady.compose.yaml"
            text = steady.read_text(encoding="utf-8")

            steady.write_text(text.replace('SIYUAN_TOKEN_FILE: "/siyuan/secrets/auth_code"', ""), encoding="utf-8")
            errors = vdb.validate_compose_file(steady, False)
            self.assertTrue(any("SIYUAN_TOKEN_FILE" in e for e in errors), errors)

            bad_env = "SIYUAN_ACCESS_" + "AUTH_CODE_FILE"
            steady.write_text(text + f'\n      {bad_env}: "/siyuan/secrets/auth_code"\n', encoding="utf-8")
            errors = vdb.validate_compose_file(steady, False)
            self.assertTrue(any("unsupported env" in e for e in errors), errors)

            steady.write_text(text.replace("siyuan-docs-secrets:/siyuan/secrets:ro", "", 1), encoding="utf-8")
            errors = vdb.validate_compose_file(steady, False)
            self.assertTrue(any("both docs-gateway and siyuan-docs" in e for e in errors), errors)

    def test_runbook_requires_gateway_uid_chown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self._copy_bundle(tmp)
            rb = bundle / "RUNBOOK_DEPLOY.md"
            text = rb.read_text(encoding="utf-8")

            rb.write_text(text.replace("chown -R 1000:1000 /data/state", ""), encoding="utf-8")
            self.assertTrue(any("1000:1000" in e for e in vdb.validate_runbook(bundle)))

    def test_hygiene_rejects_non_loopback_ipv4_and_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self._copy_bundle(tmp)
            bad_ip = ".".join(["192", "168", "10", "190"])
            bad_token = "tskey-" + "auth-fake1234567890"
            probe = bundle / "pre-flight/probe.md"
            probe.write_text(f"host={bad_ip}\nkey={bad_token}\n", encoding="utf-8")

            errors = vdb.validate_hygiene(bundle)
            self.assertTrue(any(bad_ip in e for e in errors))
            self.assertTrue(any("Tailscale auth key" in e for e in errors))

    def test_hygiene_allows_loopback_and_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self._copy_bundle(tmp)
            probe = bundle / "pre-flight/ok.md"
            probe.write_text("local=127.0.0.1\nplaceholder=100.X.Y.Z\n", encoding="utf-8")
            self.assertEqual(vdb.validate_hygiene(bundle), [])


if __name__ == "__main__":
    unittest.main()
