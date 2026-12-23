"""SiYuan Track B 2-track sync adapter (one-way readonly + two-way private notes)."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from docs_gateway.adapters.siyuan_assets import init_asset_map_schema, rewrite_asset_links_for_siyuan
from docs_gateway.adapters.siyuan_client import (
    HttpSiYuanClient, SiYuanClient, SiYuanDocSummary, normalize_hpath, parse_siyuan_timestamp,
)
from docs_gateway.adapters.siyuan_indexes import sync_notebook_folder_indexes
from docs_gateway.adapters.siyuan_links import build_wiki_link_map, register_wiki_doc_in_map, resolve_wiki_links_for_siyuan
from docs_gateway.core.registry import ProjectRegistry
from docs_gateway.core.storage import PathContainmentError, StorageCore, sha256_text

__all__ = [
    "SiYuanClient", "HttpSiYuanClient", "SiYuanDocSummary", "SiYuanSyncAdapter",
    "SyncResult", "parse_siyuan_timestamp", "resolve_wiki_links_for_siyuan",
]

KST = ZoneInfo("Asia/Seoul")


def default_kst_clock() -> datetime:
    return datetime.now(KST)


@dataclass(frozen=True)
class SyncResult:
    rel_path: str
    status: str
    doc_id: str | None = None
    conflict_path: str | None = None
    synced_hash: str | None = None


class SiYuanSyncAdapter:
    """Manages one-way Track A->SiYuan mirroring and two-way _private sync."""

    def __init__(
        self, db_path: str | Path, storage: StorageCore, client: SiYuanClient,
        *, debounce_seconds: float = 5.0, clock: Callable[[], datetime] = default_kst_clock,
        registry: ProjectRegistry | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.storage, self.client, self.debounce_seconds, self.clock = storage, client, debounce_seconds, clock
        self.registry = registry
        self._sync_lock = threading.RLock()
        self._wiki_map_cache: dict[str, str] | None = None
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _now_kst(self) -> datetime:
        now = self.clock()
        return now.replace(tzinfo=KST) if now.tzinfo is None else now.astimezone(KST)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS siyuan_sync_state (rel_path TEXT PRIMARY KEY, notebook TEXT NOT NULL, "
                "doc_id TEXT NOT NULL, last_synced_hash TEXT NOT NULL, last_direction TEXT NOT NULL, "
                "last_synced_at TEXT NOT NULL, last_remote_hash TEXT NOT NULL DEFAULT '', last_remote_updated TEXT NOT NULL DEFAULT '')"
            )
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(siyuan_sync_state)")}
            for col in ("last_remote_hash", "last_remote_updated"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE siyuan_sync_state ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            init_asset_map_schema(conn)

    def _split_notebook_path(self, rel_path: str) -> tuple[str, str]:
        parts = rel_path.strip("/").split("/", 1)
        sub = parts[1] if len(parts) > 1 else parts[0]
        return parts[0], normalize_hpath(sub)

    def _get_state(self, rel_path: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM siyuan_sync_state WHERE rel_path = ?", (rel_path,)).fetchone()
        return dict(row) if row else None

    def has_synced_state(self, rel_path: str) -> bool:
        return self._get_state(rel_path) is not None

    def _save_state(
        self, rel_path: str, notebook: str, doc_id: str, synced_hash: str, direction: str,
        *, last_remote_hash: str = "", last_remote_updated: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO siyuan_sync_state VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rel_path, notebook, doc_id, synced_hash, direction, self._now_kst().isoformat(), last_remote_hash, last_remote_updated),
            )

    def _snapshot_remote_hash(self, doc_id: str, fallback_hash: str) -> str:
        if not doc_id or not hasattr(self.client, "export_md"):
            return fallback_hash
        try:
            exported = self.client.export_md(doc_id)
            if isinstance(exported, str):
                return sha256_text(exported)
        except Exception:
            pass
        return fallback_hash

    def refresh_wiki_link_map(self) -> dict[str, str]:
        """Rebuild the cached Track B `wiki:// -> doc_id` map across non-private notebooks."""
        with self._sync_lock:
            self._wiki_map_cache = build_wiki_link_map(self.client)
            return dict(self._wiki_map_cache)

    def _resolve_readonly_markdown(
        self, notebook: str, doc_path: str, raw_md: str, state: dict[str, Any] | None, *, rel_path: str = "",
    ) -> str:
        if notebook == "_private":
            return raw_md
        updated = raw_md
        if "wiki-asset://" in updated:
            src_rec = self.registry.resolve_project_for_path(rel_path) if (self.registry is not None and rel_path) else None
            updated = rewrite_asset_links_for_siyuan(
                updated, storage=self.storage, registry=self.registry, client=self.client,
                connect=self._connect, now_iso=self._now_kst().isoformat(), source_rec=src_rec,
            )
        if "wiki://" not in updated and "[^" not in updated:
            return updated
        wiki_map: dict[str, str] = {}
        self_id: str | None = None
        if "wiki://" in updated:
            if self._wiki_map_cache is None:
                self._wiki_map_cache = build_wiki_link_map(self.client)
            wiki_map = self._wiki_map_cache
            self_id = (state or {}).get("doc_id") or wiki_map.get(f"wiki://{notebook}{doc_path}")
        return resolve_wiki_links_for_siyuan(updated, wiki_map, self_doc_id=self_id)

    def sync_folder_indexes(self, notebook: str) -> int:
        """Populate clickable folder-index pages for `notebook` without modifying Track A."""
        if not hasattr(self.client, "list_docs") or not hasattr(self.client, "update_doc_body"):
            return 0
        with self._sync_lock:
            leaf_hpaths = {self._split_notebook_path(r)[1] for r in self.storage.list_files(notebook, suffix=".md")
                           if not r.startswith("_shared/_vault/")}
            count = sync_notebook_folder_indexes(self.client, notebook, existing_leaf_hpaths=leaf_hpaths, readonly=(notebook != "_private"))
            self._wiki_map_cache = None
            return count

    def sync_track_a_to_siyuan(
        self, rel_path: str, *, refresh_indexes: bool = False, force: bool = False
    ) -> SyncResult:
        """Immediate sync from Track A to SiYuan (readonly + graph refs for non-private areas)."""
        with self._sync_lock:
            doc = self.storage.read_document(rel_path)
            if doc.rel_path.startswith("_shared/_vault/"):
                return SyncResult(doc.rel_path, "disabled", "")
            notebook, doc_path = self._split_notebook_path(doc.rel_path)
            is_private = notebook == "_private"
            state = self._get_state(doc.rel_path)
            if not force and state and state["last_synced_hash"] == doc.sha256:
                return SyncResult(doc.rel_path, "unchanged_loop_prevented", state["doc_id"], synced_hash=doc.sha256)
            payload_md = doc.raw if is_private else self._resolve_readonly_markdown(notebook, doc_path, doc.raw, state, rel_path=doc.rel_path)
            doc_id = self.client.put_doc(notebook, doc_path, payload_md, readonly=not is_private, rel_path=doc.rel_path)
            if not is_private and self._wiki_map_cache is not None:
                register_wiki_doc_in_map(self._wiki_map_cache, notebook, doc_path, doc_id)
            remote_hash = self._snapshot_remote_hash(doc_id, doc.sha256) if is_private else ""
            self._save_state(doc.rel_path, notebook, doc_id, doc.sha256, "track_a_to_siyuan", last_remote_hash=remote_hash)
            if refresh_indexes and not is_private:
                self.sync_folder_indexes(notebook)
            return SyncResult(doc.rel_path, "synced_to_siyuan", doc_id, synced_hash=doc.sha256)

    def pull_private_from_siyuan(self, *, on_pulled: Callable[[str], None] | None = None) -> list[SyncResult]:
        """Poll SiYuan _private and pull modified documents into Track A."""
        with self._sync_lock:
            docs = self.client.list_private_docs("_private")
            all_hpaths = {normalize_hpath(d.hpath) for d in docs}
            results: list[SyncResult] = []
            for item in docs:
                res = self._pull_one_private_doc(item, all_hpaths, on_pulled)
                if res is not None:
                    results.append(res)
            return results

    def _pull_one_private_doc(
        self, item: SiYuanDocSummary, all_hpaths: set[str], on_pulled: Callable[[str], None] | None
    ) -> SyncResult | None:
        hpath = normalize_hpath(item.hpath)
        if hpath == "/":
            return None
        try:
            norm, full_path = self.storage.resolve_safe_path(f"_private{hpath}.md")
        except PathContainmentError:
            return None
        state = self._get_state(norm)
        if state and state["doc_id"] == item.doc_id and item.updated and state.get("last_remote_updated") == item.updated:
            return SyncResult(norm, "unchanged_loop_prevented", item.doc_id, synced_hash=state["last_synced_hash"])

        remote_md = self.client.export_md(item.doc_id)
        if any(p.startswith(hpath + "/") for p in all_hpaths) and not remote_md.strip("\u200d \t\r\n"):
            return None

        remote_hash = sha256_text(remote_md)
        remote_ts = parse_siyuan_timestamp(item.updated, fallback=self._now_kst())
        if self._is_unchanged_remote(state, norm, item, remote_hash, remote_ts):
            assert state is not None
            return SyncResult(norm, "unchanged_loop_prevented", item.doc_id, synced_hash=state["last_synced_hash"])

        local_ts = datetime.fromtimestamp(full_path.stat().st_mtime, tz=KST) if full_path.is_file() else None
        res = self.sync_private_from_siyuan(
            norm, remote_md, remote_ts, local_modified_at=local_ts, doc_id=item.doc_id, remote_updated=item.updated
        )
        if on_pulled is not None and res.status in ("pulled_from_siyuan", "conflict_preserved"):
            on_pulled(norm)
            if res.conflict_path:
                on_pulled(res.conflict_path)
        return res

    def _is_unchanged_remote(
        self, state: dict[str, Any] | None, norm: str, item: SiYuanDocSummary, remote_hash: str, remote_ts: datetime
    ) -> bool:
        if not state:
            return False
        if state.get("last_remote_hash") == remote_hash:
            if item.updated and state.get("last_remote_updated") != item.updated:
                self._save_state(norm, state["notebook"], item.doc_id, state["last_synced_hash"], state["last_direction"], last_remote_hash=remote_hash, last_remote_updated=item.updated)
            return True
        if not state.get("last_remote_hash") and state["last_direction"] == "track_a_to_siyuan" and state["doc_id"] == item.doc_id:
            if remote_ts <= parse_siyuan_timestamp(state["last_synced_at"], fallback=self._now_kst()):
                self._save_state(norm, state["notebook"], item.doc_id, state["last_synced_hash"], state["last_direction"], last_remote_hash=remote_hash, last_remote_updated=item.updated)
                return True
        return False

    def sync_private_from_siyuan(
        self, rel_path: str, remote_markdown: str, remote_modified_at: datetime,
        *, local_modified_at: datetime | None = None, doc_id: str | None = None, remote_updated: str = "",
    ) -> SyncResult:
        """Two-way sync from SiYuan to Track A for _private only."""
        with self._sync_lock, self.storage.write_lock:
            norm, _ = self.storage.resolve_safe_path(rel_path)
            notebook, doc_path = self._split_notebook_path(norm)
            if notebook != "_private":
                raise ValueError("Two-way sync from SiYuan is permitted ONLY for _private")
            now = self._now_kst()
            remote_ts = remote_modified_at.replace(tzinfo=KST) if remote_modified_at.tzinfo is None else remote_modified_at.astimezone(KST)
            if (now - remote_ts).total_seconds() < self.debounce_seconds:
                return SyncResult(rel_path=norm, status="debounced")

            remote_hash = sha256_text(remote_markdown)
            state = self._get_state(norm)
            last_hash = state["last_synced_hash"] if state else None
            eff_doc_id = doc_id or (state["doc_id"] if state else "")
            if last_hash == remote_hash or (state and state.get("last_remote_hash") == remote_hash):
                return SyncResult(norm, "unchanged_loop_prevented", eff_doc_id, synced_hash=remote_hash)

            if not self.storage.exists(norm):
                self.storage.write_text(norm, remote_markdown, commit_message=f"siyuan-sync: create {norm}")
                self._save_state(norm, notebook, eff_doc_id, remote_hash, "siyuan_to_track_a", last_remote_hash=remote_hash, last_remote_updated=remote_updated)
                return SyncResult(norm, "pulled_from_siyuan", eff_doc_id, synced_hash=remote_hash)

            local_doc = self.storage.read_document(norm)
            if local_doc.sha256 == remote_hash:
                self._save_state(norm, notebook, eff_doc_id, remote_hash, "already_in_sync", last_remote_hash=remote_hash, last_remote_updated=remote_updated)
                return SyncResult(norm, "already_in_sync", eff_doc_id, synced_hash=remote_hash)

            if local_doc.meta.get("write_mode") in ("read_only", "append_only"):
                return SyncResult(norm, "protected", eff_doc_id, synced_hash=local_doc.sha256)
            if last_hash is None or local_doc.sha256 == last_hash:
                self.storage.write_text(norm, remote_markdown, commit_message=f"siyuan-sync: pull {norm}")
                self._save_state(norm, notebook, eff_doc_id, remote_hash, "siyuan_to_track_a", last_remote_hash=remote_hash, last_remote_updated=remote_updated)
                return SyncResult(norm, "pulled_from_siyuan", eff_doc_id, synced_hash=remote_hash)

            return self._resolve_conflict(norm, notebook, doc_path, eff_doc_id, local_doc.raw, remote_markdown, remote_ts, local_modified_at)

    def _resolve_conflict(
        self, rel_path: str, notebook: str, doc_path: str, doc_id: str,
        local_raw: str, remote_raw: str, remote_ts: datetime, local_ts: datetime | None,
    ) -> SyncResult:
        stamp = self._now_kst().strftime("%y%m%d_%H%M")
        path_obj = Path(rel_path)
        conflict_path = f"{path_obj.parent.as_posix()}/{path_obj.stem}_conflict_{stamp}{path_obj.suffix}"
        local_wins = (
            (local_ts.replace(tzinfo=KST) if local_ts.tzinfo is None else local_ts.astimezone(KST)) > remote_ts
            if local_ts is not None else False
        )
        winner_raw, loser_raw = (local_raw, remote_raw) if local_wins else (remote_raw, local_raw)
        self.storage.write_text(conflict_path, loser_raw, commit_message=f"siyuan-sync: preserve conflict {conflict_path}")
        self.storage.write_text(rel_path, winner_raw, commit_message=f"siyuan-sync: conflict winner {rel_path}")
        winner_hash = sha256_text(winner_raw)
        pushed_id = self.client.put_doc(notebook, doc_path, winner_raw, readonly=False, rel_path=rel_path) or doc_id
        self._save_state(rel_path, notebook, pushed_id, winner_hash, "conflict_preserved", last_remote_hash=self._snapshot_remote_hash(pushed_id, winner_hash))
        return SyncResult(rel_path, "conflict_preserved", pushed_id, conflict_path=conflict_path, synced_hash=winner_hash)
