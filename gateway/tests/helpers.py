"""Shared deterministic test harness for Docs Gateway unit tests."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from docs_gateway.adapters.indexer import SQLiteIndexer
from docs_gateway.adapters.siyuan_client import SiYuanDocSummary
from docs_gateway.adapters.siyuan_sync import SiYuanSyncAdapter
from docs_gateway.core.auth import Principal, TokenRegistry
from docs_gateway.core.private_store import PrivateAuthStore
from docs_gateway.core.registry import ProjectRecord, ProjectRegistry
from docs_gateway.core.storage import StorageCore
from docs_gateway.guards.chain import GuardChain
from docs_gateway.guards.private_auth import HmacSignatureVerifier, TailscalePasskeyVerifier
from docs_gateway.service import DocsGatewayService

KST = ZoneInfo("Asia/Seoul")


class FakeClock:
    def __init__(self, initial: datetime | None = None) -> None:
        self.current = initial or datetime(2026, 12, 9, 14, 0, 0, tzinfo=KST)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: Any) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


@dataclass
class FakeSiYuanClient:
    docs: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    puts: list[dict[str, Any]] = field(default_factory=list)
    uploaded_assets: list[dict[str, Any]] = field(default_factory=list)
    _counter: int = 0

    def put_doc(
        self,
        notebook: str,
        doc_path: str,
        markdown: str,
        *,
        readonly: bool,
        rel_path: str = "",
    ) -> str:
        existing = self.docs.get((notebook, doc_path))
        if existing:
            doc_id = existing["doc_id"]
        else:
            self._counter += 1
            doc_id = f"doc-{self._counter}"
        self.docs[(notebook, doc_path)] = {
            "doc_id": doc_id,
            "markdown": markdown,
            "readonly": readonly,
            "rel_path": rel_path,
            "updated": "",
        }
        self.puts.append(
            {
                "notebook": notebook,
                "doc_path": doc_path,
                "readonly": readonly,
                "doc_id": doc_id,
                "rel_path": rel_path,
            }
        )
        return doc_id

    def get_doc(self, notebook: str, doc_path: str) -> tuple[str, str] | None:
        entry = self.docs.get((notebook, doc_path))
        if not entry:
            return None
        return entry["doc_id"], entry["markdown"]

    def export_md(self, doc_id: str) -> str:
        for entry in self.docs.values():
            if entry["doc_id"] == doc_id:
                return str(entry["markdown"])
        return ""

    def list_private_docs(self, notebook: str = "_private") -> list[SiYuanDocSummary]:
        items: list[SiYuanDocSummary] = []
        for (nb, path), entry in sorted(self.docs.items()):
            if nb == notebook:
                items.append(SiYuanDocSummary(entry["doc_id"], path, str(entry.get("updated", ""))))
        return items

    def set_readonly(self, doc_id: str, readonly: bool, *, rel_path: str = "") -> None:
        for entry in self.docs.values():
            if entry["doc_id"] == doc_id:
                entry["readonly"] = readonly
                if rel_path:
                    entry["rel_path"] = rel_path

    def upload_asset(self, filename: str, data: bytes, content_type: str) -> str:
        asset_path = f"assets/{filename}"
        self.uploaded_assets.append(
            {"filename": filename, "size": len(data), "content_type": content_type, "path": asset_path}
        )
        return asset_path


class GatewayTestEnv:
    """Isolated temporary gateway environment with multi-level projects and tokens."""

    def __init__(
        self,
        *,
        git_enabled: bool = False,
        policy_config: dict[str, Any] | None = None,
        enable_siyuan: bool = False,
    ) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.docs_dir = self.root / "docs"
        self.state_dir = self.root / "state"
        self.clock = FakeClock()

        self.storage = StorageCore(self.docs_dir, git_enabled=git_enabled)
        self.registry = ProjectRegistry(
            [
                ProjectRecord("hub-ops", "_ops/hub-ops", "system", "infra", "docs-hub", None, ["nas"]),
                ProjectRecord("alpha", "projects/alpha", "personal", "project", "alpha-grp", None, ["infra", "nas"]),
                ProjectRecord("beta", "projects/beta", "personal", "project", "beta-grp", "alpha", ["alpha"]),
                ProjectRecord("gamma", "projects/gamma", "personal", "project", "gamma-grp", "beta", ["beta"]),
                ProjectRecord("delta", "projects/delta", "personal", "project", "delta-grp", "gamma", ["gamma"]),
                ProjectRecord("peer", "projects/peer", "personal", "project", "peer-grp", None, ["storage"]),
                ProjectRecord("corp-isolated-a", "clients/corp-isolated-a", "external", "project", "acmecorp", None, ["nas"], visibility="isolated"),
                ProjectRecord("legacy-archive", "_archive/legacy-archive", "business", "archive", "legacy-grp", None, ["nas"], lifecycle="retired"),
            ],
            path=self.state_dir / "projects.json",
        )
        self.tokens = TokenRegistry(path=self.state_dir / "tokens.json")
        self.state_store = PrivateAuthStore(self.state_dir / "private.db", clock=self.clock)
        self.indexer = SQLiteIndexer(self.state_dir / "fts.db", self.storage, self.registry)
        self.sig_verifier = HmacSignatureVerifier("unit-test-hmac-key")
        self.owner_verifier = TailscalePasskeyVerifier(
            self.state_store,
            allowed_owner_logins={"owner@tailnet.local"},
            signature_verifier=self.sig_verifier,
        )
        self.guard_chain = GuardChain.from_config(policy_config)
        self.siyuan_client = FakeSiYuanClient()
        self.siyuan_sync = (
            SiYuanSyncAdapter(
                self.state_dir / "siyuan.db",
                self.storage,
                self.siyuan_client,
                debounce_seconds=5.0,
                clock=self.clock,
                registry=self.registry,
            )
            if enable_siyuan
            else None
        )
        self.service = DocsGatewayService(
            storage=self.storage,
            registry=self.registry,
            tokens=self.tokens,
            guard_chain=self.guard_chain,
            indexer=self.indexer,
            state_store=self.state_store,
            owner_verifier=self.owner_verifier,
            siyuan_sync=self.siyuan_sync,
            clock=self.clock,
        )

        self.bot_principal = Principal("bot:curator", "bot")
        self.bot2_principal = Principal("bot:helper_a", "bot")
        self.infra_principal = Principal("infra:sys", "infra")
        self.alpha_principal = Principal("project:alpha", "project", "alpha", "alpha-grp")
        self.peer_principal = Principal("project:peer", "project", "peer", "peer-grp")
        self.isolated_a_principal = Principal("project:corp-isolated-a", "project", "corp-isolated-a", "acmecorp")
        self.mirror_principal = Principal("mirror:local", "mirror", token_role="mirror")

        self.bot_token = self.tokens.issue_token(self.bot_principal)
        self.bot2_token = self.tokens.issue_token(self.bot2_principal)
        self.infra_token = self.tokens.issue_token(self.infra_principal)
        self.alpha_token = self.tokens.issue_token(self.alpha_principal)
        self.peer_token = self.tokens.issue_token(self.peer_principal)
        self.isolated_a_token = self.tokens.issue_token(self.isolated_a_principal)
        self.mirror_token = self.tokens.issue_token(self.mirror_principal)

    def cleanup(self) -> None:
        self.service.shutdown(timeout=2.0)
        self._tmpdir.cleanup()
