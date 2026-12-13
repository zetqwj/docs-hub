"""SiYuanClient protocol and stdlib HTTP implementation (SiYuan v3.8.12 API)."""

from __future__ import annotations

import json
import re
import threading
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

BOX_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
KST = ZoneInfo("Asia/Seoul")


@dataclass(frozen=True)
class SiYuanDocSummary:
    doc_id: str
    hpath: str
    updated: str = ""


class SiYuanClient(Protocol):
    def put_doc(
        self,
        notebook: str,
        doc_path: str,
        markdown: str,
        *,
        readonly: bool,
        rel_path: str = "",
    ) -> str:
        ...

    def get_doc(self, notebook: str, doc_path: str) -> tuple[str, str] | None:
        ...

    def set_readonly(self, doc_id: str, readonly: bool, *, rel_path: str = "") -> None:
        ...

    def list_private_docs(self, notebook: str = "_private") -> list[SiYuanDocSummary]:
        ...

    def export_md(self, doc_id: str) -> str:
        ...

    def upload_asset(self, filename: str, data: bytes, content_type: str) -> str:
        ...


def normalize_hpath(doc_path: str) -> str:
    """Normalize a logical path to SiYuan hpath (leading '/', no '.md' suffix)."""
    cleaned = doc_path.strip().replace("\\", "/")
    parts = [p for p in cleaned.split("/") if p]
    if not parts:
        return "/"
    if parts[-1].lower().endswith(".md") and len(parts[-1]) > 3:
        parts[-1] = parts[-1][:-3]
    return "/" + "/".join(parts)


def clean_exported_markdown(content: str) -> str:
    """Strip SiYuan-generated YFM header and protyle zero-width artifacts."""
    text = content.replace("\r\n", "\n").replace("\ufeff", "").replace("\u200b", "")
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            header = text[4:end]
            has_siyuan_keys = ("lastmod:" in header and "title:" in header)
            has_wiki_keys = "schema_version:" in header
            if has_siyuan_keys and not has_wiki_keys:
                text = text[end + 5 :].lstrip("\n")
    return text


def parse_siyuan_timestamp(raw: str, fallback: datetime) -> datetime:
    """Parse SiYuan compact date or ISO-8601 timestamp into KST datetime."""
    cleaned = raw.strip()
    if len(cleaned) == 14 and cleaned.isdigit():
        try:
            return datetime.strptime(cleaned, "%Y%m%d%H%M%S").replace(tzinfo=KST)
        except ValueError:
            return fallback
    if cleaned:
        try:
            parsed = datetime.fromisoformat(cleaned)
            return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed.astimezone(KST)
        except ValueError:
            return fallback
    return fallback


class HttpSiYuanClient:
    """Stdlib urllib.request client for local SiYuan v3.8.12 instance."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:6806",
        api_token: str = "",
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.timeout = timeout
        self._lock = threading.RLock()
        self._notebook_cache: dict[str, str] = {}

    def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_token:
            headers["Authorization"] = f"Token {self.api_token}"
        req = urllib.request.Request(
            f"{self.base_url}{endpoint}",
            data=body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
        if parsed.get("code", 0) != 0:
            raise RuntimeError(f"SiYuan API error on {endpoint}: {parsed.get('msg')}")
        return parsed

    def _refresh_notebooks(self) -> dict[str, str]:
        res = self._post("/api/notebook/lsNotebooks", {})
        data = res.get("data") or {}
        notebooks = data.get("notebooks") if isinstance(data, dict) else []
        mapping: dict[str, str] = {}
        for nb in notebooks or []:
            name = str(nb.get("name") or "").strip()
            nb_id = str(nb.get("id") or "").strip()
            if name and nb_id:
                mapping[name] = nb_id
        with self._lock:
            self._notebook_cache.update(mapping)
            return dict(self._notebook_cache)

    def resolve_notebook_id(self, notebook: str, *, create_if_missing: bool = True) -> str | None:
        """Resolve logical notebook name to SiYuan box_id, auto-creating if missing."""
        key = notebook.strip()
        if not key:
            raise ValueError("Notebook name must not be empty")
        with self._lock:
            if key in self._notebook_cache:
                return self._notebook_cache[key]
            if key in self._notebook_cache.values():
                return key
        mapping = self._refresh_notebooks()
        if key in mapping:
            return mapping[key]
        if key in mapping.values():
            return key
        if not create_if_missing:
            return None
        res = self._post("/api/notebook/createNotebook", {"name": key})
        data = res.get("data") or {}
        nb_obj = data.get("notebook") if isinstance(data, dict) else None
        nb_id = str((nb_obj or {}).get("id") or (data.get("id") if isinstance(data, dict) else "") or "").strip()
        if not nb_id:
            nb_id = self._refresh_notebooks().get(key, "")
        if not nb_id:
            raise RuntimeError(f"Failed to resolve created SiYuan notebook ID for {key!r}")
        with self._lock:
            self._notebook_cache[key] = nb_id
        return nb_id

    def put_doc(
        self,
        notebook: str,
        doc_path: str,
        markdown: str,
        *,
        readonly: bool,
        rel_path: str = "",
    ) -> str:
        box_id = self.resolve_notebook_id(notebook, create_if_missing=True)
        assert box_id is not None
        hpath = normalize_hpath(doc_path)
        ids_res = self._post("/api/filetree/getIDsByHPath", {"notebook": box_id, "path": hpath})
        ids = ids_res.get("data") or []
        if ids:
            doc_id = str(ids[0])
            self._post(
                "/api/block/updateBlock",
                {"dataType": "markdown", "data": markdown, "id": doc_id},
            )
        else:
            res = self._post(
                "/api/filetree/createDocWithMd",
                {"notebook": box_id, "path": hpath, "markdown": markdown},
            )
            doc_id = str(res.get("data") or "")
        if doc_id:
            tracka_path = rel_path or f"{notebook}{hpath}.md"
            self.set_readonly(doc_id, readonly, rel_path=tracka_path)
        return doc_id

    def export_md(self, doc_id: str) -> str:
        res = self._post(
            "/api/export/exportMdContent",
            {"id": doc_id, "yfm": False, "addTitle": False},
        )
        content = str((res.get("data") or {}).get("content", ""))
        return clean_exported_markdown(content)

    def get_doc(self, notebook: str, doc_path: str) -> tuple[str, str] | None:
        box_id = self.resolve_notebook_id(notebook, create_if_missing=False)
        if not box_id:
            return None
        hpath = normalize_hpath(doc_path)
        res = self._post("/api/filetree/getIDsByHPath", {"notebook": box_id, "path": hpath})
        ids = res.get("data") or []
        if not ids:
            return None
        doc_id = str(ids[0])
        return doc_id, self.export_md(doc_id)

    def list_docs(self, notebook: str) -> list[SiYuanDocSummary]:
        box_id = self.resolve_notebook_id(notebook, create_if_missing=False)
        if not box_id:
            return []
        if not BOX_ID_RE.match(box_id):
            raise ValueError(f"Unsafe SiYuan notebook ID: {box_id!r}")
        stmt = (
            f"SELECT id, hpath, updated FROM blocks "
            f"WHERE type='d' AND box='{box_id}' ORDER BY hpath LIMIT 50000"
        )
        res = self._post("/api/query/sql", {"stmt": stmt})
        rows = res.get("data") or []
        docs: list[SiYuanDocSummary] = []
        for row in rows:
            doc_id = str(row.get("id") or "").strip()
            hpath = str(row.get("hpath") or "").strip()
            updated = str(row.get("updated") or "").strip()
            if doc_id and hpath:
                docs.append(SiYuanDocSummary(doc_id=doc_id, hpath=hpath, updated=updated))
        return docs

    def list_private_docs(self, notebook: str = "_private") -> list[SiYuanDocSummary]:
        return self.list_docs(notebook)

    def update_doc_body(
        self, doc_id: str, markdown: str, *, readonly: bool = True, rel_path: str = ""
    ) -> None:
        self._post(
            "/api/block/updateBlock",
            {"dataType": "markdown", "data": markdown, "id": doc_id},
        )
        self.set_readonly(doc_id, readonly, rel_path=rel_path)

    def sync_folder_indexes(
        self,
        notebook: str,
        *,
        existing_leaf_hpaths: set[str] | None = None,
        readonly: bool = True,
    ) -> int:
        from docs_gateway.adapters.siyuan_indexes import sync_notebook_folder_indexes

        return sync_notebook_folder_indexes(
            self,
            notebook,
            existing_leaf_hpaths=existing_leaf_hpaths,
            readonly=readonly,
        )

    def set_readonly(self, doc_id: str, readonly: bool, *, rel_path: str = "") -> None:
        attrs = {"custom-ro": "true" if readonly else "false"}
        if rel_path:
            attrs["custom-tracka-path"] = rel_path
        self._post("/api/attr/setBlockAttrs", {"id": doc_id, "attrs": attrs})

    def upload_asset(self, filename: str, data: bytes, content_type: str) -> str:
        from docs_gateway.adapters.siyuan_assets import upload_asset_http

        return upload_asset_http(self.base_url, self.api_token, self.timeout, filename, data, content_type)
