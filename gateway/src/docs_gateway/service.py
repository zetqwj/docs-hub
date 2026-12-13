"""DocsGatewayService: orchestrates storage, guards, indexer, lint, and sync."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from docs_gateway.adapters.indexer import SQLiteIndexer
from docs_gateway.adapters.semantic_qdrant import SemanticQdrantClient
from docs_gateway.adapters.semantic_queue import SemanticIndexQueue, disabled_semantic_queue_stats
from docs_gateway.adapters.siyuan_queue import SiYuanMirrorQueue, disabled_queue_stats
from docs_gateway.adapters.siyuan_sync import SiYuanSyncAdapter
from docs_gateway.core.assets import AssetStore
from docs_gateway.core.auth import Principal, TokenRegistry
from docs_gateway.core.inbox import InboxStore
from docs_gateway.core.private_store import PrivateAuthStore
from docs_gateway.core.provisioning import provision_project, retire_project
from docs_gateway.core.registry import ProjectRegistry, RegistryError, TOP_AREAS
from docs_gateway.core.lint import DocumentLint
from docs_gateway.core.storage import PathContainmentError, StorageCore
from docs_gateway.guards.base import GuardContext, GuardRequest
from docs_gateway.guards.chain import GuardChain
from docs_gateway.guards.private_auth import OwnerVerifier, parse_duration_seconds
from docs_gateway.service_assets import handle_asset_download, handle_asset_list, handle_asset_upload, handle_asset_upload_json
from docs_gateway.service_dispatch import handle_dispatch_ack, handle_dispatch_list, handle_dispatch_send
from docs_gateway.service_inbox import handle_inbox_list
from docs_gateway.service_knowledge import handle_knowledge_map, handle_knowhow_search
from docs_gateway.service_patch import handle_docs_patch
from docs_gateway.service_reads import handle_docs_graph, handle_docs_read, handle_docs_search, handle_docs_tree
from docs_gateway.service_semantic import handle_semantic_search
from docs_gateway.service_writes import (
    handle_docs_create, handle_docs_update, handle_mirror_push, handle_docs_append,
)

KST = ZoneInfo("Asia/Seoul")
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ServiceResponse:
    status_code: int
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    message: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        if self.ok:
            return {"ok": True, "data": self.data}
        payload: dict[str, Any] = {
            "ok": False,
            "error": {"code": self.error_code, "message": self.message},
        }
        if self.extra:
            payload["error"]["extra"] = self.extra
        return payload


class DocsGatewayService:
    """Central application facade invoked by HTTP API and Owner Approval UI."""

    def __init__(
        self,
        *,
        storage: StorageCore,
        registry: ProjectRegistry,
        tokens: TokenRegistry,
        guard_chain: GuardChain,
        indexer: SQLiteIndexer,
        state_store: PrivateAuthStore,
        owner_verifier: OwnerVerifier,
        siyuan_sync: SiYuanSyncAdapter | None = None,
        siyuan_queue: SiYuanMirrorQueue | None = None,
        semantic_client: SemanticQdrantClient | None = None,
        semantic_queue: SemanticIndexQueue | None = None,
        clock: Callable[[], datetime] | None = None,
        approval_base_url: str = "http://127.0.0.1:8781",
        max_asset_bytes: int | None = None,
        inbox_root: str | Path | None = None,
    ) -> None:
        self.storage, self.registry, self.tokens = storage, registry, tokens
        self.guard_chain, self.indexer, self.state_store = guard_chain, indexer, state_store
        self.owner_verifier, self.siyuan_sync = owner_verifier, siyuan_sync
        self.siyuan_queue = siyuan_queue or (SiYuanMirrorQueue(siyuan_sync) if siyuan_sync is not None else None)
        self.semantic_client = semantic_client
        self.semantic_queue = semantic_queue or (
            SemanticIndexQueue(storage, registry, semantic_client) if semantic_client is not None else None
        )
        self.clock = clock or (lambda: datetime.now(KST))
        self.approval_base_url = approval_base_url.rstrip("/")
        self.assets = AssetStore(storage, registry, clock=self.clock, max_asset_bytes=max_asset_bytes)
        self.inbox = InboxStore(inbox_root)
        self.lint = DocumentLint(storage, registry, clock=self.clock)

    def make_ctx(self) -> GuardContext:
        return GuardContext(
            storage=self.storage,
            registry=self.registry,
            state_store=self.state_store,
            policy=self.guard_chain.policy,
            clock=self.clock,
            approval_base_url=self.approval_base_url,
        )

    def resolve_doc_path(self, target: str | None, path: str | None) -> str:
        raw_path = (path or "").strip("/")
        if raw_path and raw_path.split("/", 1)[0] in TOP_AREAS:
            return self.storage.normalize_rel_path(raw_path)
        if not target:
            return self.storage.normalize_rel_path(raw_path)
        root = self.registry.resolve_target_root(target)
        joined = f"{root}/{raw_path}" if raw_path else root
        return self.storage.normalize_rel_path(joined)

    def visibility_filter(self, principal: Principal) -> Callable[[str, dict[str, Any]], bool]:
        rbac_guard = self.guard_chain.get_guard("guard_rbac")
        private_guard = self.guard_chain.get_guard("guard_private_auth")
        has_private_grant = (
            principal.tier == "owner"
            or self.state_store.get_active_grant(principal.principal_id) is not None
        )

        def _allow(rel_path: str, meta: dict[str, Any]) -> bool:
            if rbac_guard is not None and hasattr(rbac_guard, "is_doc_visible"):
                if not rbac_guard.is_doc_visible(principal, rel_path, meta, self.registry):
                    return False
            if private_guard is not None:
                if self.registry.resolve_area(rel_path) == "_private":
                    if str(meta.get("ai_policy", "")).strip().lower() == "never-ai" and principal.tier != "owner":
                        return False
                    if not has_private_grant:
                        return False
            return True

        return _allow

    def sync_after_write(self, rel_path: str, *, refresh_indexes: bool = False) -> str:
        self.indexer.index_document(rel_path)
        if self.semantic_queue is not None:
            self.semantic_queue.enqueue(rel_path)
        if self.siyuan_queue is not None:
            return "queued" if self.siyuan_queue.enqueue(rel_path, refresh_indexes=refresh_indexes) else "disabled"
        if self.siyuan_sync is not None:
            try:
                res = self.siyuan_sync.sync_track_a_to_siyuan(rel_path, refresh_indexes=refresh_indexes)
                return "synced" if res.status in ("synced_to_siyuan", "unchanged_loop_prevented") else "failed"
            except Exception as exc:
                LOGGER.warning("SiYuan track A->B sync failed for %s: %s", rel_path, exc)
                return "failed"
        return "disabled"

    def siyuan_queue_stats(self) -> dict[str, Any]:
        return self.siyuan_queue.stats() if self.siyuan_queue is not None else disabled_queue_stats()

    def semantic_queue_stats(self) -> dict[str, Any]:
        if self.semantic_queue is not None:
            return self.semantic_queue.stats()
        col = self.semantic_client.collection if self.semantic_client is not None else ""
        return disabled_semantic_queue_stats(collection=col)

    def flush_siyuan_queue(self, timeout: float = 10.0) -> bool:
        return self.siyuan_queue.flush(timeout=timeout) if self.siyuan_queue is not None else True

    def flush_semantic_queue(self, timeout: float = 10.0) -> bool:
        return self.semantic_queue.flush(timeout=timeout) if self.semantic_queue is not None else True

    def shutdown(self, timeout: float = 5.0) -> None:
        if self.siyuan_queue is not None:
            self.siyuan_queue.stop(timeout=timeout)
        if self.semantic_queue is not None:
            self.semantic_queue.stop(timeout=timeout)

    def dispatch_tool(
        self, tool: str, principal: Principal, payload: dict[str, Any]
    ) -> ServiceResponse:
        handlers = {
            "docs_search": self.docs_search, "docs_graph": self.docs_graph,
            "docs_tree": self.docs_tree, "docs_read": self.docs_read,
            "docs_create": self.docs_create, "docs_update": self.docs_update,
            "docs_patch": self.docs_patch, "docs_append": self.docs_append,
            "mirror_push": self.mirror_push,
            "sync_readonly_push": self.mirror_push, "wiki_request_access": self.wiki_request_access,
            "doc_lint_run": self.doc_lint_run, "asset_list": self.asset_list,
            "knowledge_map": self.knowledge_map, "knowhow_search": self.knowhow_search,
            "inbox_list": self.inbox_list, "semantic_search": self.semantic_search,
            "dispatch_send": self.dispatch_send, "dispatch_list": self.dispatch_list, "dispatch_ack": self.dispatch_ack,
        }
        handler = handlers.get(tool)
        if handler is None:
            return ServiceResponse(404, False, error_code="UNKNOWN_TOOL", message=f"Unknown tool: {tool}")
        try:
            return handler(principal, payload)
        except (PathContainmentError, RegistryError) as exc:
            return ServiceResponse(400, False, error_code="INVALID_PATH", message=str(exc))
        except PermissionError as exc:
            return ServiceResponse(403, False, error_code="READONLY_FILE_FORBIDDEN", message=str(exc))
        except KeyError as exc:
            return ServiceResponse(404, False, error_code="NOT_FOUND", message=str(exc))

    def docs_search(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_docs_search(self, principal, payload)
    def docs_graph(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_docs_graph(self, principal, payload)
    def docs_tree(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_docs_tree(self, principal, payload)
    def docs_read(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_docs_read(self, principal, payload)
    def docs_create(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_docs_create(self, principal, payload)
    def docs_update(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_docs_update(self, principal, payload)
    def docs_patch(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_docs_patch(self, principal, payload)
    def inbox_list(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_inbox_list(self, principal, payload)
    def docs_append(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_docs_append(self, principal, payload)
    def mirror_push(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_mirror_push(self, principal, payload)
    def asset_upload(self, principal: Principal, project: str, *, filename: str, data: bytes) -> ServiceResponse: return handle_asset_upload(self, principal, project, filename=filename, data=data)
    def asset_upload_json(self, principal: Principal, project: str, payload: dict[str, Any]) -> ServiceResponse: return handle_asset_upload_json(self, principal, project, payload)
    def asset_list(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_asset_list(self, principal, payload)
    def asset_download(self, principal: Principal, project: str, filename: str) -> tuple[ServiceResponse, bytes | None, dict[str, str]]: return handle_asset_download(self, principal, project, filename)
    def knowledge_map(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_knowledge_map(self, principal, payload)
    def knowhow_search(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_knowhow_search(self, principal, payload)
    def dispatch_send(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_dispatch_send(self, principal, payload)
    def dispatch_list(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_dispatch_list(self, principal, payload)
    def dispatch_ack(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_dispatch_ack(self, principal, payload)
    def semantic_search(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse: return handle_semantic_search(self, principal, payload)

    def wiki_request_access(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse:
        decision = self.guard_chain.evaluate(
            GuardRequest(action="wiki_request_access", principal=principal, target="_private", rel_path="_private", payload=payload),
            self.make_ctx(),
        )
        if not decision.allow:
            return ServiceResponse(decision.status_code, False, error_code=decision.code, message=decision.message)
        req = self.state_store.create_request(
            principal_id=principal.principal_id, reason=str(payload.get("reason") or "Requested private notes access"),
            target_path=str(payload.get("path") or "_private"), requested_duration=str(payload.get("requested_duration") or ""),
        )
        return ServiceResponse(200, True, {
            "request_id": req.request_id, "approval_url": f"{self.approval_base_url}/approve/{req.request_id}",
            "requested_duration": req.requested_duration, "expires_at": req.expires_at,
        })

    def doc_lint_run(self, principal: Principal, payload: dict[str, Any]) -> ServiceResponse:
        target = str(payload.get("target") or "")
        decision = self.guard_chain.evaluate(
            GuardRequest(action="doc_lint_run", principal=principal, target=target, payload=payload),
            self.make_ctx(),
        )
        if not decision.allow:
            return ServiceResponse(decision.status_code, False, error_code=decision.code, message=decision.message)
        return ServiceResponse(200, True, self.lint.run_doc_lint(target or None, visibility_filter=self.visibility_filter(principal)))

    def project_summary(self, principal: Principal, project: str) -> ServiceResponse:
        rec = self.registry.get(project)
        if rec is None:
            return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown project: {project}")
        decision = self.guard_chain.evaluate(
            GuardRequest(action="project_summary", principal=principal, target=project, rel_path=rec.normalized_root()),
            self.make_ctx(),
        )
        if not decision.allow:
            return ServiceResponse(decision.status_code, False, error_code=decision.code, message=decision.message)
        return ServiceResponse(200, True, self.lint.build_project_summary(project, self.visibility_filter(principal)))

    def owner_approve_request(
        self, request_id: str, *, owner_identity: str, preset: str | None = None,
        custom_hours: int | float | None = None, custom_days: int | float | None = None,
    ) -> dict[str, Any]:
        seconds = parse_duration_seconds(preset, custom_hours=custom_hours, custom_days=custom_days)
        grant = self.state_store.approve_request(request_id, seconds, owner_identity)
        return {"grant_id": grant.grant_id, "principal_id": grant.principal_id, "expires_at": grant.expires_at, "duration_seconds": grant.duration_seconds}

    def owner_provision_project(self, spec: dict[str, Any]) -> dict[str, Any]:
        return provision_project(storage=self.storage, registry=self.registry, indexer=self.indexer, tokens=self.tokens, spec=spec, clock=self.clock)

    def owner_retire_project(self, project: str) -> dict[str, Any]:
        return retire_project(
            storage=self.storage, registry=self.registry, indexer=self.indexer, tokens=self.tokens,
            project=project, clock=self.clock, semantic_queue=self.semantic_queue, semantic_client=self.semantic_client,
        )
