"""Runtime entrypoint launching Agent API (:8780) and Owner UI (:8781)."""

from __future__ import annotations

import logging
import os
import secrets
import signal
import threading
from pathlib import Path

from docs_gateway.adapters.indexer import SQLiteIndexer
from docs_gateway.adapters.semantic_qdrant import build_semantic_client_from_env
from docs_gateway.adapters.siyuan_sync import HttpSiYuanClient, SiYuanSyncAdapter
from docs_gateway.core.auth import TokenRegistry
from docs_gateway.core.private_store import PrivateAuthStore
from docs_gateway.core.registry import ProjectRegistry
from docs_gateway.core.storage import StorageCore
from docs_gateway.guards.chain import GuardChain, load_policy_config
from docs_gateway.guards.private_auth import HmacSignatureVerifier, TailscalePasskeyVerifier
from docs_gateway.server.approval_ui import create_owner_ui_server
from docs_gateway.server.http_app import create_agent_api_server
from docs_gateway.service import DocsGatewayService

LOGGER = logging.getLogger("docs_gateway.server.main")


def read_secret_env(value_var: str, file_var: str) -> str:
    """Read secret from trimmed *_FILE path if configured, else from value env var."""
    file_path = os.environ.get(file_var, "").strip()
    if file_path:
        return Path(file_path).read_text(encoding="utf-8").strip()
    return os.environ.get(value_var, "").strip()


def read_poll_interval_seconds(default: float = 7.0) -> float:
    """Read SIYUAN_PRIVATE_POLL_SECONDS (0 or negative disables background polling)."""
    raw = os.environ.get("SIYUAN_PRIVATE_POLL_SECONDS", "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        LOGGER.warning("Invalid SIYUAN_PRIVATE_POLL_SECONDS=%r; falling back to %s", raw, default)
        return default
    return max(0.0, value)


def start_siyuan_private_poller(
    service: DocsGatewayService,
    stop_event: threading.Event,
    poll_seconds: float,
) -> threading.Thread | None:
    """Periodically pull _private edits from SiYuan into Track A."""
    if service.siyuan_sync is None or poll_seconds <= 0:
        return None
    siyuan_sync = service.siyuan_sync

    def _loop() -> None:
        while not stop_event.is_set():
            wait_sec = poll_seconds
            try:
                results = siyuan_sync.pull_private_from_siyuan(
                    on_pulled=service.indexer.index_document,
                )
                for res in results:
                    if res.status in ("pulled_from_siyuan", "conflict_preserved"):
                        LOGGER.info("SiYuan private pull %s -> %s", res.rel_path, res.status)
                if any(res.status == "debounced" for res in results):
                    wait_sec = min(poll_seconds, 2.0)
            except Exception as exc:
                LOGGER.warning("SiYuan private-notes poll error: %s", exc)
            if stop_event.wait(timeout=wait_sec):
                break

    thread = threading.Thread(target=_loop, name="siyuan-private-poller", daemon=True)
    thread.start()
    return thread


def build_service_from_env() -> DocsGatewayService:
    docs_root = Path(os.environ.get("DOCS_ROOT", "/data/docs"))
    state_dir = Path(os.environ.get("STATE_DIR", "/data/state"))
    state_dir.mkdir(parents=True, exist_ok=True)

    storage = StorageCore(
        docs_root,
        git_enabled=os.environ.get("GIT_AUTO_COMMIT", "true").lower() == "true",
    )
    registry = ProjectRegistry.load(os.environ.get("REGISTRY_PATH", state_dir / "projects.json"))
    tokens = TokenRegistry.load(os.environ.get("TOKENS_PATH", state_dir / "tokens.json"))
    state_store = PrivateAuthStore(state_dir / "private_auth.db")
    indexer = SQLiteIndexer(state_dir / "fts_index.db", storage, registry)
    indexer.rebuild_index()

    approval_base_url = os.environ.get(
        "APPROVAL_BASE_URL", "http://127.0.0.1:8781"
    ).rstrip("/")
    policy_path = os.environ.get("POLICY_PATH")
    policy_cfg = load_policy_config(policy_path if policy_path and Path(policy_path).exists() else None)
    guards_cfg = dict(policy_cfg.get("guards") or {})
    priv_cfg = dict(guards_cfg.get("guard_private_auth") or {"enabled": True})
    priv_cfg.setdefault("approval_base_url", approval_base_url)
    guards_cfg["guard_private_auth"] = priv_cfg
    policy_cfg = {**policy_cfg, "guards": guards_cfg}
    guard_chain = GuardChain.from_config(policy_cfg)

    owner_logins = [
        x.strip()
        for x in os.environ.get("OWNER_TAILSCALE_LOGINS", "owner@local").split(",")
        if x.strip()
    ]
    passkey_secret = read_secret_env("OWNER_CHALLENGE_SECRET", "OWNER_CHALLENGE_SECRET_FILE")
    if not passkey_secret:
        passkey_secret = secrets.token_hex(32)
    owner_verifier = TailscalePasskeyVerifier(
        state_store,
        allowed_owner_logins=owner_logins,
        signature_verifier=HmacSignatureVerifier(passkey_secret),
    )

    siyuan_sync = None
    if os.environ.get("SIYUAN_ENABLED", "false").lower() == "true":
        siyuan_token = read_secret_env("SIYUAN_TOKEN", "SIYUAN_TOKEN_FILE")
        debounce_raw = os.environ.get("SIYUAN_PRIVATE_DEBOUNCE_SECONDS", "5.0").strip()
        try:
            debounce_sec = max(0.0, float(debounce_raw))
        except ValueError:
            debounce_sec = 5.0
        client = HttpSiYuanClient(
            base_url=os.environ.get("SIYUAN_URL", "http://127.0.0.1:6806"),
            api_token=siyuan_token,
        )
        siyuan_sync = SiYuanSyncAdapter(
            state_dir / "siyuan_sync.db",
            storage,
            client,
            debounce_seconds=debounce_sec,
            registry=registry,
        )

    raw_inbox_root = os.environ.get("INBOX_ROOT", "").strip()
    inbox_root = Path(raw_inbox_root) if raw_inbox_root else None
    semantic_client = build_semantic_client_from_env()

    return DocsGatewayService(
        storage=storage, registry=registry, tokens=tokens, guard_chain=guard_chain,
        indexer=indexer, state_store=state_store, owner_verifier=owner_verifier,
        siyuan_sync=siyuan_sync, semantic_client=semantic_client,
        approval_base_url=approval_base_url, inbox_root=inbox_root,
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    service = build_service_from_env()
    api_host = os.environ.get("API_HOST", "127.0.0.1")
    api_port = int(os.environ.get("API_PORT", "8780"))
    ui_host = os.environ.get("OWNER_UI_HOST", "127.0.0.1")
    ui_port = int(os.environ.get("OWNER_UI_PORT", "8781"))

    api_server = create_agent_api_server(service, host=api_host, port=api_port)
    ui_server = create_owner_ui_server(service, host=ui_host, port=ui_port)

    stop_event = threading.Event()

    def _handle_stop(signum: int, frame: object) -> None:
        stop_event.set()
        api_server.shutdown()
        ui_server.shutdown()

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    if service.siyuan_queue is not None:
        service.siyuan_queue.start()
    if service.semantic_queue is not None:
        service.semantic_queue.start()
    from docs_gateway.wiki.compiler import start as start_wiki
    start_wiki(service, stop_event)
    start_siyuan_private_poller(service, stop_event, read_poll_interval_seconds())
    t_api = threading.Thread(target=api_server.serve_forever, daemon=True)
    t_ui = threading.Thread(target=ui_server.serve_forever, daemon=True)
    t_api.start()
    t_ui.start()
    try:
        stop_event.wait()
    finally:
        service.shutdown(timeout=5.0)


if __name__ == "__main__":
    main()
