"""Tests for Docs Hub 0.2.0 Adaptive Retrieval (chunker, Qdrant/TEI, queue, RBAC, reindex)."""

from __future__ import annotations

import json
import math
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from docs_gateway.adapters.semantic_chunker import chunk_document, deterministic_point_id, should_exclude_document
from docs_gateway.adapters.semantic_config import finalize_search_hits
from docs_gateway.adapters.semantic_qdrant import (
    SemanticConfig,
    SemanticQdrantClient,
    SemanticUnavailableError,
    build_semantic_client_from_env,
)
from docs_gateway.adapters.semantic_queue import SemanticIndexQueue
from docs_gateway.adapters.semantic_reindex import reindex_track_a
from docs_gateway.core.auth import Principal
from docs_gateway.core.registry import ProjectRecord
from docs_gateway.core.version import HUB_VERSION
from docs_gateway.server.http_app import create_agent_api_server
from docs_gateway.service import DocsGatewayService
from tests.helpers import GatewayTestEnv

_VEC_DIM = 16


def _deterministic_embed(text: str) -> list[float]:
    vec = [0.0] * _VEC_DIM
    lower = text.lower()
    tokens = [tok for tok in lower.replace("\n", " ").split() if tok]
    if not tokens:
        vec[0] = 1.0
        return vec
    for tok in tokens:
        h = sum((i + 1) * ord(ch) for i, ch in enumerate(tok))
        vec[h % _VEC_DIM] += 1.0
        if len(tok) >= 3:
            vec[(h * 7 + len(tok)) % _VEC_DIM] += 0.5
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _matches_filter(payload: dict[str, Any], flt: dict[str, Any] | None) -> bool:
    if not flt:
        return True
    for cond in flt.get("must") or []:
        key = cond["key"]
        match = cond.get("match") or {}
        val = payload.get(key)
        if "value" in match and val != match["value"]:
            return False
        if "any" in match and val not in match["any"]:
            return False
    return True


class _MockSemanticBackend:
    """In-memory mock server emulating Qdrant + TEI /embed + TEI /rerank."""

    def __init__(self) -> None:
        self.collections: dict[str, dict[str, Any]] = {}
        self.indexes: dict[str, dict[str, str]] = {}
        self.points: dict[str, dict[str, dict[str, Any]]] = {}
        self.search_filters: list[dict[str, Any]] = []
        self.call_log: list[tuple[str, str]] = []
        self.rerank_fail = False
        self.rerank_raw_override: Any = None
        self.embed_fail = False
        self.embed_raw_override: Any = None
        self.rerank_boost_term: str = ""
        self._lock = threading.Lock()
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _send(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0"))
                return json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}

            def do_GET(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                with backend._lock:
                    backend.call_log.append(("GET", path))
                    if path.startswith("/collections/"):
                        col = urllib.parse.unquote(path.split("/", 2)[2])
                        if col in backend.collections:
                            self._send(200, {"status": "ok", "result": backend.collections[col]})
                            return
                        self._send(404, {"status": {"error": "Not found"}})
                        return
                self._send(404, {"error": "unknown"})

            def do_PUT(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                body = self._read_json()
                with backend._lock:
                    backend.call_log.append(("PUT", path))
                    parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")]
                    if len(parts) == 2 and parts[0] == "collections":
                        col = parts[1]
                        backend.collections[col] = body
                        backend.points.setdefault(col, {})
                        backend.indexes.setdefault(col, {})
                        self._send(200, {"status": "ok", "result": True})
                        return
                    if len(parts) == 3 and parts[0] == "collections" and parts[2] == "index":
                        col = parts[1]
                        backend.indexes.setdefault(col, {})[body["field_name"]] = body["field_schema"]
                        self._send(200, {"status": "ok", "result": True})
                        return
                    if len(parts) == 3 and parts[0] == "collections" and parts[2] == "points":
                        col = parts[1]
                        store = backend.points.setdefault(col, {})
                        for pt in body.get("points") or []:
                            store[str(pt["id"])] = {"id": str(pt["id"]), "vector": pt["vector"], "payload": pt["payload"]}
                        self._send(200, {"status": "ok", "result": {"status": "completed"}})
                        return
                self._send(404, {"error": "unknown"})

            def do_POST(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                body = self._read_json()
                with backend._lock:
                    backend.call_log.append(("POST", path))
                    if path == "/embed":
                        if backend.embed_fail:
                            self._send(500, {"error": "INTERNAL_TEI_SECRET_PAYLOAD"})
                            return
                        if backend.embed_raw_override is not None:
                            self._send(200, backend.embed_raw_override)
                            return
                        inputs = body.get("inputs") or []
                        self._send(200, [_deterministic_embed(str(t)) for t in inputs])
                        return
                    if path == "/rerank":
                        if backend.rerank_fail:
                            self._send(500, {"error": "reranker overloaded"})
                            return
                        if backend.rerank_raw_override is not None:
                            self._send(200, backend.rerank_raw_override)
                            return
                        query = str(body.get("query") or "").lower()
                        q_words = set(query.split())
                        scored = []
                        for idx, txt in enumerate(body.get("texts") or []):
                            low = str(txt).lower()
                            overlap = sum(1 for w in q_words if w in low)
                            boost = 5.0 if (backend.rerank_boost_term and backend.rerank_boost_term.lower() in low) else 0.0
                            scored.append({"index": idx, "score": 0.1 * overlap + boost})
                        self._send(200, scored)
                        return
                    parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")]
                    if len(parts) == 4 and parts[0] == "collections" and parts[2] == "points":
                        col, action = parts[1], parts[3]
                        store = backend.points.get(col, {})
                        if action == "delete":
                            flt = body.get("filter")
                            to_del = [pid for pid, pt in store.items() if _matches_filter(pt["payload"], flt)]
                            for pid in to_del:
                                store.pop(pid, None)
                            self._send(200, {"status": "ok", "result": {"deleted": len(to_del)}})
                            return
                        if action == "scroll":
                            if col not in backend.collections:
                                self._send(404, {"status": {"error": "missing"}})
                                return
                            pts = [{"id": pt["id"], "payload": pt["payload"]} for pt in store.values()]
                            self._send(200, {"status": "ok", "result": {"points": pts, "next_page_offset": None}})
                            return
                        if action == "search":
                            flt = body.get("filter") or {}
                            backend.search_filters.append(flt)
                            qvec = body.get("vector") or []
                            limit = int(body.get("limit") or 10)
                            hits = []
                            for pt in store.values():
                                if not _matches_filter(pt["payload"], flt):
                                    continue
                                hits.append({"id": pt["id"], "score": _cosine(qvec, pt["vector"]), "payload": pt["payload"]})
                            hits.sort(key=lambda h: h["score"], reverse=True)
                            self._send(200, {"status": "ok", "result": hits[:limit]})
                            return
                self._send(404, {"error": "unknown"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _http_get_json(url: str, token: str | None = None) -> tuple[int, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        finally:
            err.close()


class TestAdaptiveRetrieval(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = _MockSemanticBackend()
        self.env = GatewayTestEnv(git_enabled=False)
        self.env.registry.register(
            ProjectRecord(
                "corp-isolated-b", "clients/corp-isolated-b", "external", "project",
                "acmecorp", None, [], visibility="isolated", corp="acmecorp", schema_version="docs-hub.v1",
            ),
            persist=False,
        )
        self.env.registry.register(
            ProjectRecord(
                "collab-down", "projects/collab-down", "personal", "project",
                "collab-grp", None, ["corp-isolated-a"], visibility="shared",
                allow_read_from=("corp-isolated-a",), schema_version="docs-hub.v1",
            ),
            persist=False,
        )
        self.env.registry.register(
            ProjectRecord(
                "vault-x", "clients/vault-x", "external", "project",
                "vault-grp", None, [], visibility="full_isolated", corp="secretcorp", schema_version="docs-hub.v1",
            ),
            persist=False,
        )
        self.env.registry.register(
            ProjectRecord(
                "curator", "_bots/curator", "system", "bot",
                "curator", None, [], visibility="shared", schema_version="docs-hub.v1",
            ),
            persist=False,
        )

        self.sem_cfg = SemanticConfig(
            enabled=True,
            qdrant_url=self.backend.base_url,
            collection="docs_hub_wiki_v1",
            embed_url=self.backend.base_url,
            rerank_url=self.backend.base_url,
            vector_size=_VEC_DIM,
            timeout_seconds=5.0,
        )
        self.sem_client = SemanticQdrantClient(self.sem_cfg)
        self.sem_queue = SemanticIndexQueue(
            self.env.storage, self.env.registry, self.sem_client, max_attempts=2, base_backoff_seconds=0.05,
        )
        self.svc = DocsGatewayService(
            storage=self.env.storage,
            registry=self.env.registry,
            tokens=self.env.tokens,
            guard_chain=self.env.guard_chain,
            indexer=self.env.indexer,
            state_store=self.env.state_store,
            owner_verifier=self.env.owner_verifier,
            semantic_client=self.sem_client,
            semantic_queue=self.sem_queue,
            clock=self.env.clock,
        )

        self.curator = Principal("bot:curator", "bot")
        self.isolated_b = Principal("project:corp-isolated-b", "project", "corp-isolated-b", "acmecorp")
        self.collab = Principal("project:collab-down", "project", "collab-down", "collab-grp")
        self.vault = Principal("project:vault-x", "project", "vault-x", "vault-grp")
        self.owner = Principal("owner:main", "owner")

        self.curator_tok = self.env.tokens.issue_token(self.curator)
        self.isolated_b_tok = self.env.tokens.issue_token(self.isolated_b)
        self.collab_tok = self.env.tokens.issue_token(self.collab)
        self.vault_tok = self.env.tokens.issue_token(self.vault)

    def tearDown(self) -> None:
        self.svc.shutdown(timeout=2.0)
        self.env.cleanup()
        self.backend.close()

    def test_chunker_heading_aware_deterministic_ids_and_hard_exclusions(self) -> None:
        rec = self.env.registry.get("alpha")
        long_para = ("Adaptive retrieval architecture details with vector chunking. " * 35).strip()
        body = (
            "# Master Guide\n\n"
            "## Architecture\nIntro text.\n```python\n## Not a heading\n```\n\n"
            f"### Deep Dive\n{long_para}\n"
        )
        chunks = chunk_document(
            rel_path="projects/alpha/guides/guide.md",
            meta={"doc_type": "guide", "updated": "2026-12-13"},
            body=body,
            content_sha256="sha-abc",
            project_record=rec,
        )
        self.assertGreaterEqual(len(chunks), 3)
        self.assertEqual(chunks[0].point_id, deterministic_point_id("projects/alpha/guides/guide.md", 0))
        self.assertEqual(chunks[1].point_id, deterministic_point_id("projects/alpha/guides/guide.md", 1))
        self.assertEqual(chunks[0].payload["heading"], "Master Guide > Architecture")
        self.assertEqual(chunks[1].payload["heading"], "Master Guide > Architecture > Deep Dive")
        for idx, ch in enumerate(chunks):
            p = ch.payload
            self.assertEqual(p["project"], "alpha")
            self.assertEqual(p["rel_path"], "projects/alpha/guides/guide.md")
            self.assertEqual(p["canonical_ref"], "wiki://projects/alpha/guides/guide")
            self.assertEqual(p["doc_type"], "guide")
            self.assertEqual(p["visibility"], "shared")
            self.assertEqual(p["lifecycle"], "active")
            self.assertIs(p["never_ai"], False)
            self.assertEqual(p["chunk_index"], idx)
            self.assertEqual(p["content_sha256"], "sha-abc")
            self.assertLessEqual(len(p["snippet"]), 400)
            self.assertEqual(p["updated"], "2026-12-13")

        # Hard exclusions
        excluded_cases = [
            ("_private/diary.md", {}, None),
            ("projects/alpha/notes/p.md", {"owner_scope": "private"}, rec),
            ("projects/alpha/notes/n1.md", {"never_ai": True}, rec),
            ("projects/alpha/notes/n2.md", {"ai_policy": "never-ai"}, rec),
            ("projects/alpha/notes/n3.md", {"privacy": "never-ai"}, rec),
            ("projects/alpha/notes/n4.md", {"tags": ["ops", "never-ai"]}, rec),
            ("projects/alpha/_dispatch/2612/261213-150000-alpha-a1b2c3.md", {}, rec),
            ("projects/alpha/knowledge/KNOWLEDGE_MAP.md", {}, rec),
            ("projects/alpha/knowledge/KNOWLEDGE_MAP.md", {}, rec),
            ("projects/alpha/_assets/img.png", {}, rec),
        ]
        for path, meta, proj_rec in excluded_cases:
            excl, _ = should_exclude_document(path, meta, proj_rec)
            self.assertTrue(excl, f"Expected exclusion for {path} ({meta})")
            self.assertEqual(
                chunk_document(rel_path=path, meta=meta, body="# Secret\nContent\n", content_sha256="x", project_record=proj_rec),
                [],
            )

    def test_semantic_queue_async_indexing_on_writes_and_healthz_telemetry(self) -> None:
        r_create = self.svc.docs_create(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "notes/vector_notes.md",
                "markdown": (
                    "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\nupdated: 2026-12-13\n---\n"
                    "# Vector Notes\n\n## First\n" + ("Long section one. " * 90) + "\n\n## Second\nShort tail.\n"
                ),
            },
        )
        self.assertEqual(r_create.status_code, 201, r_create.to_dict())
        self.assertTrue(self.svc.flush_semantic_queue(timeout=5.0))
        pts = self.backend.points["docs_hub_wiki_v1"]
        alpha_pts_before = [p for p in pts.values() if p["payload"]["rel_path"].endswith("vector_notes.md")]
        self.assertGreaterEqual(len(alpha_pts_before), 2)

        # Shorten via docs_update -> stale trailing chunks MUST be deleted
        r_upd = self.svc.docs_update(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "notes/vector_notes.md",
                "markdown": (
                    "---\nschema_version: docs-hub.v1\nproject: alpha\ndoc_type: workspace\nupdated: 2026-12-13\n---\n"
                    "# Vector Notes\n\n## Only\nConcise replacement.\n"
                ),
            },
        )
        self.assertEqual(r_upd.status_code, 200, r_upd.to_dict())
        # Patch -> re-indexes
        r_patch = self.svc.docs_patch(
            self.env.alpha_principal,
            {
                "target": "alpha",
                "path": "notes/vector_notes.md",
                "expected_sha256": r_upd.data["sha256"],
                "old_text": "Concise replacement.",
                "new_text": "Patched vector memo.",
            },
        )
        self.assertEqual(r_patch.status_code, 200, r_patch.to_dict())
        # Dispatch message -> NEVER indexed in Qdrant
        r_disp = self.svc.dispatch_send(
            self.env.alpha_principal,
            {"target_project": "peer", "title": "Private handoff", "body": "Do not embed dispatch body."},
        )
        self.assertEqual(r_disp.status_code, 201, r_disp.to_dict())
        self.assertTrue(self.svc.flush_semantic_queue(timeout=5.0))

        alpha_pts_after = [p for p in pts.values() if p["payload"]["rel_path"].endswith("vector_notes.md")]
        self.assertEqual(len(alpha_pts_after), 1)
        self.assertIn("Patched vector memo", alpha_pts_after[0]["payload"]["snippet"])
        self.assertFalse(any("_dispatch" in p["payload"]["rel_path"] for p in pts.values()))

        # Marking existing doc never_ai purges its vectors cleanly
        self.env.storage.write_text(
            "projects/alpha/notes/vector_notes.md",
            "---\nschema_version: docs-hub.v1\nproject: alpha\nnever_ai: true\n---\n# Now Private\n",
        )
        self.sem_queue.enqueue("projects/alpha/notes/vector_notes.md")
        self.assertTrue(self.svc.flush_semantic_queue(timeout=5.0))
        self.assertFalse(any(p["payload"]["rel_path"].endswith("vector_notes.md") for p in pts.values()))

        # /healthz telemetry + 0.2.0 version banner
        api = create_agent_api_server(self.svc, host="127.0.0.1", port=0)
        url = f"http://127.0.0.1:{api.server_address[1]}"
        t = threading.Thread(target=api.serve_forever, daemon=True)
        t.start()
        try:
            code, hz = _http_get_json(f"{url}/healthz")
            self.assertEqual(code, 200)
            self.assertEqual(hz["hub_version"], HUB_VERSION)
            self.assertEqual(hz["hub_version"], "0.2.0")
            sq = hz["semantic_queue"]
            self.assertTrue(sq["enabled"])
            self.assertEqual(sq["collection"], "docs_hub_wiki_v1")
            self.assertGreaterEqual(sq["processed_count"], 3)
            self.assertEqual(sq["failed_count"], 0)
        finally:
            api.shutdown()
            api.server_close()

    def test_semantic_search_rbac_isolation_legacy_rerank_and_fallback(self) -> None:
        docs = [
            ("_shared/help/guide.md", "global", "guide", "active", "Universal quantum pipeline handbook."),
            ("projects/alpha/knowledge/knowhow/k1.md", "alpha", "knowhow", "active", "Alpha quantum pipeline tuning guide."),
            ("projects/alpha/legacy/old.md", "alpha", "note", "legacy", "Legacy quantum pipeline archive."),
            ("projects/peer/guides/intro.md", "peer", "guide", "active", "Peer quantum pipeline overview."),
            ("clients/corp-isolated-a/guides/intro.md", "corp-isolated-a", "guide", "active", "IsolatedA isolated quantum pipeline spec."),
            ("clients/corp-isolated-b/guides/intro.md", "corp-isolated-b", "guide", "active", "IsolatedB isolated quantum pipeline floorplan."),
            ("clients/vault-x/guides/intro.md", "vault-x", "guide", "active", "Vault full isolated quantum pipeline secret."),
            ("_ops/hub-ops/guides/intro.md", "hub-ops", "guide", "active", "Infra quantum pipeline architecture."),
            ("_bots/curator/guides/intro.md", "curator", "guide", "active", "Bot Curator quantum pipeline notes."),
            ("_private/secret.md", "private", "note", "active", "Owner private quantum pipeline diary."),
            ("projects/alpha/notes/noai.md", "alpha", "workspace", "active", "Never-AI quantum pipeline secret."),
        ]
        for rel, proj, dtype, lc, body in docs:
            extra = "ai_policy: never-ai\n" if rel.endswith("noai.md") else ""
            raw = f"---\nschema_version: docs-hub.v1\nproject: {proj}\ndoc_type: {dtype}\nlifecycle: {lc}\n{extra}updated: 2026-12-13\n---\n# Title\n\n{body}\n"
            self.env.storage.write_text(rel, raw)
        reindex_track_a(self.env.storage, self.env.registry, self.sem_client, skip_unchanged=False)

        # Empty allowed_projects MUST return [] with zero HTTP calls
        before_calls = len(self.backend.call_log)
        empty_res = self.sem_client.search("quantum pipeline", [])
        self.assertEqual(empty_res["results"], [])
        self.assertEqual(len(self.backend.call_log), before_calls)

        api = create_agent_api_server(self.svc, host="127.0.0.1", port=0)
        url = f"http://127.0.0.1:{api.server_address[1]}"
        t = threading.Thread(target=api.serve_forever, daemon=True)
        t.start()
        try:
            q = urllib.parse.quote("quantum pipeline")

            # 1) shared caller (alpha): sees shared + _shared; NEVER isolated/full_isolated/infra/bot/legacy/never-ai
            c1, d1 = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&top_k=20", self.env.alpha_token)
            self.assertEqual(c1, 200, d1)
            projs1 = {r["project"] for r in d1["data"]["results"]}
            paths1 = {r["rel_path"] for r in d1["data"]["results"]}
            self.assertEqual(projs1, {"_shared", "alpha", "peer"})
            self.assertNotIn("projects/alpha/legacy/old.md", paths1)
            self.assertNotIn("projects/alpha/notes/noai.md", paths1)
            self.assertTrue(d1["data"]["reranked"])

            # 2) include_legacy=true surfaces legacy/
            c_leg, d_leg = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&include_legacy=true&top_k=20", self.env.alpha_token)
            self.assertEqual(c_leg, 200)
            self.assertIn("projects/alpha/legacy/old.md", {r["rel_path"] for r in d_leg["data"]["results"]})

            # 3) doc_type filter
            c_dt, d_dt = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&doc_type=knowhow", self.env.alpha_token)
            self.assertEqual(c_dt, 200)
            self.assertEqual([r["rel_path"] for r in d_dt["data"]["results"]], ["projects/alpha/knowledge/knowhow/k1.md"])

            # 4) allow_read_from pair (collab-down -> corp-isolated-a): sees corp-isolated-a, NEVER corp-isolated-b or vault-x
            c_col, d_col = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&top_k=20", self.collab_tok)
            self.assertEqual(c_col, 200)
            projs_col = {r["project"] for r in d_col["data"]["results"]}
            self.assertIn("corp-isolated-a", projs_col)
            self.assertNotIn("corp-isolated-b", projs_col)
            self.assertNotIn("vault-x", projs_col)

            # 5) isolated caller (corp-isolated-b): sees corp-isolated-b + shared + _shared; NEVER corp-isolated-a or vault-x
            c_mun, d_mun = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&top_k=20", self.isolated_b_tok)
            self.assertEqual(c_mun, 200)
            projs_mun = {r["project"] for r in d_mun["data"]["results"]}
            self.assertIn("corp-isolated-b", projs_mun)
            self.assertNotIn("corp-isolated-a", projs_mun)
            self.assertNotIn("vault-x", projs_mun)
            c_forb_iso, d_forb_iso = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&target=corp-isolated-a", self.isolated_b_tok)
            self.assertEqual(c_forb_iso, 403, d_forb_iso)

            # 6) full_isolated caller (vault-x): private vectors excluded, sees only _shared; explicit target=alpha -> 403
            c_v, d_v = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&top_k=20", self.vault_tok)
            self.assertEqual(c_v, 200)
            self.assertEqual({r["project"] for r in d_v["data"]["results"]}, {"_shared"})
            c_v_bad, _ = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&target=alpha", self.vault_tok)
            self.assertEqual(c_v_bad, 403)

            # 7) bot caller (bot:curator): sees shared + isolated + infra + bot + global; NEVER vault-x!
            c_bot, d_bot = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&top_k=20", self.curator_tok)
            self.assertEqual(c_bot, 200)
            projs_bot = {r["project"] for r in d_bot["data"]["results"]}
            self.assertTrue({"corp-isolated-a", "corp-isolated-b", "hub-ops", "curator", "alpha", "_shared"}.issubset(projs_bot))
            self.assertNotIn("vault-x", projs_bot)
            c_bot_v, _ = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&target=vault-x", self.curator_tok)
            self.assertEqual(c_bot_v, 403)

            # 8) mirror token & _private -> 403
            c_mir, _ = _http_get_json(f"{url}/api/v1/semantic_search?q={q}", self.env.mirror_token)
            self.assertEqual(c_mir, 403)
            c_priv, _ = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&target=_private", self.curator_tok)
            self.assertEqual(c_priv, 403)

            # 9) Reranker boost changes top result; reranker HTTP 500 falls back cleanly to cosine!
            self.backend.rerank_boost_term = "peer quantum"
            c_rr, d_rr = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&top_k=5", self.env.alpha_token)
            self.assertEqual(c_rr, 200)
            self.assertTrue(d_rr["data"]["reranked"])
            self.assertEqual(d_rr["data"]["results"][0]["project"], "peer")

            self.backend.rerank_fail = True
            c_fb, d_fb = _http_get_json(f"{url}/api/v1/semantic_search?q={q}&top_k=5", self.env.alpha_token)
            self.assertEqual(c_fb, 200)
            self.assertFalse(d_fb["data"]["reranked"])
            self.assertGreaterEqual(d_fb["data"]["count"], 1)
        finally:
            api.shutdown()
            api.server_close()

    def test_semantic_unavailable_503_while_healthz_stays_200_and_env_disabled_default(self) -> None:
        # Default env has SEMANTIC_ENABLED=false -> returns None cleanly
        self.assertIsNone(build_semantic_client_from_env({}))
        self.assertIsNone(build_semantic_client_from_env({"SEMANTIC_ENABLED": "true"}))

        # Disabled service (self.env.service has semantic_client=None)
        api = create_agent_api_server(self.env.service, host="127.0.0.1", port=0)
        url = f"http://127.0.0.1:{api.server_address[1]}"
        t = threading.Thread(target=api.serve_forever, daemon=True)
        t.start()
        try:
            code_hz, hz = _http_get_json(f"{url}/healthz")
            self.assertEqual(code_hz, 200)
            self.assertFalse(hz["semantic_queue"]["enabled"])

            code_503, body_503 = _http_get_json(f"{url}/api/v1/semantic_search?q=anything", self.env.alpha_token)
            self.assertEqual(code_503, 503)
            self.assertEqual(body_503["error"]["code"], "SEMANTIC_UNAVAILABLE")
            self.assertIn("docs_search", body_503["error"]["message"])

            # Forbidden target STILL returns 403 even when semantic backend is disabled!
            code_403, _ = _http_get_json(f"{url}/api/v1/semantic_search?q=anything&target=corp-isolated-a", self.env.alpha_token)
            self.assertEqual(code_403, 403)
        finally:
            api.shutdown()
            api.server_close()

        # Unreachable Qdrant backend -> 503 SEMANTIC_UNAVAILABLE while /healthz stays 200 OK
        self.backend.close()
        res_down = self.svc.semantic_search(self.env.alpha_principal, {"q": "offline test"})
        self.assertEqual(res_down.status_code, 503)
        self.assertEqual(res_down.error_code, "SEMANTIC_UNAVAILABLE")

    def test_reindex_track_a_idempotent_backfill(self) -> None:
        self.env.storage.write_text("projects/alpha/guides/intro.md", "---\nproject: alpha\ndoc_type: guide\n---\n# Alpha\nBody one.\n")
        self.env.storage.write_text("projects/alpha/knowledge/KNOWLEDGE_MAP.md", "---\nproject: alpha\n---\n# Status\n")
        self.env.storage.write_text("projects/alpha/_dispatch/2612/msg.md", "---\nproject: alpha\n---\n# Dispatch\n")
        self.env.storage.write_text("projects/peer/guides/intro.md", "---\nproject: peer\ndoc_type: guide\n---\n# Peer\nBody two.\n")
        self.env.storage.write_text("_private/journal.md", "---\nowner_scope: private\n---\n# Private\n")

        first = reindex_track_a(self.env.storage, self.env.registry, self.sem_client)
        self.assertEqual(first["indexed_docs"], 2)
        self.assertEqual(first["skipped_docs"], 3)
        self.assertEqual(first["unchanged_docs"], 0)
        self.assertEqual(first["failed_docs"], [])

        second = reindex_track_a(self.env.storage, self.env.registry, self.sem_client, skip_unchanged=True)
        self.assertEqual(second["indexed_docs"], 0)
        self.assertEqual(second["unchanged_docs"], 2)
        self.assertEqual(second["skipped_docs"], 3)

        single = reindex_track_a(self.env.storage, self.env.registry, self.sem_client, project="alpha", skip_unchanged=False)
        self.assertEqual(single["indexed_docs"], 1)
        self.assertEqual(single["project"], "alpha")

    def test_upsert_preserves_existing_vectors_on_embed_outage(self) -> None:
        self.env.storage.write_text(
            "projects/alpha/notes/keep.md",
            "---\nproject: alpha\ndoc_type: workspace\n---\n# Keep\nOriginal valid content.\n",
        )
        doc = self.env.storage.read_document("projects/alpha/notes/keep.md")
        rec = self.env.registry.get("alpha")
        self.assertEqual(self.sem_client.upsert_document(doc, rec), 1)
        pts = self.backend.points["docs_hub_wiki_v1"]
        before = [p for p in pts.values() if p["payload"]["rel_path"] == doc.rel_path]
        self.assertEqual(len(before), 1)

        # Transient TEI HTTP 500 during update MUST NOT delete existing valid vectors
        self.backend.embed_fail = True
        try:
            with self.assertRaises(SemanticUnavailableError):
                self.sem_client.upsert_document(doc, rec)
        finally:
            self.backend.embed_fail = False
        after = [p for p in pts.values() if p["payload"]["rel_path"] == doc.rel_path]
        self.assertEqual(len(after), 1)

    def test_retire_project_and_reindex_orphan_and_never_ai_cleanup(self) -> None:
        live_rel = "projects/alpha/notes/live.md"
        orphan_rel = "projects/alpha/notes/orphan.md"
        peer_rel = "projects/peer/notes/peer.md"
        self.env.storage.write_text(live_rel, "---\nproject: alpha\ndoc_type: workspace\n---\n# Live\nSolar flux reactor.\n")
        self.env.storage.write_text(orphan_rel, "---\nproject: alpha\ndoc_type: workspace\n---\n# Orphan\nVanishing note.\n")
        self.env.storage.write_text(peer_rel, "---\nproject: peer\ndoc_type: workspace\n---\n# Peer\nStay indexed.\n")
        reindex_track_a(self.env.storage, self.env.registry, self.sem_client, skip_unchanged=False)

        # Delete orphan on disk & mark live as never_ai, then run forced reindex(project='alpha', skip_unchanged=False)
        self.env.storage.delete_file(orphan_rel)
        self.env.storage.write_text(live_rel, "---\nproject: alpha\nnever_ai: true\n---\n# Live\nNow secret.\n")
        res = reindex_track_a(self.env.storage, self.env.registry, self.sem_client, project="alpha", skip_unchanged=False)
        self.assertEqual(res["deleted_orphans"], 1)
        indexed_paths = {p["payload"]["rel_path"] for p in self.backend.points["docs_hub_wiki_v1"].values()}
        self.assertNotIn(orphan_rel, indexed_paths)
        self.assertNotIn(live_rel, indexed_paths)
        self.assertIn(peer_rel, indexed_paths)

        # Restore live doc in alpha, index, then retire alpha -> old path purged & archive marked retired
        self.env.storage.write_text(live_rel, "---\nproject: alpha\ndoc_type: workspace\n---\n# Live\nSolar flux reactor.\n")
        self.sem_queue.enqueue(live_rel)
        self.assertTrue(self.svc.flush_semantic_queue(timeout=5.0))
        self.svc.owner_retire_project("alpha")
        self.assertTrue(self.svc.flush_semantic_queue(timeout=5.0))

        paths_after = {p["payload"]["rel_path"] for p in self.backend.points["docs_hub_wiki_v1"].values()}
        self.assertNotIn(live_rel, paths_after)
        self.assertIn("_archive/alpha/notes/live.md", paths_after)
        # Default semantic_search & include_legacy=True do NOT surface retired archive! 
        r_def = self.svc.semantic_search(self.env.peer_principal, {"q": "Solar flux reactor", "include_legacy": True})
        self.assertEqual(r_def.status_code, 200)
        self.assertNotIn("_archive/alpha/notes/live.md", {h["rel_path"] for h in r_def.data["results"]})
        # Explicit include_archive=True DOES surface retired archive! 
        r_arch = self.svc.semantic_search(self.env.peer_principal, {"q": "Solar flux reactor", "include_archive": True})
        self.assertEqual(r_arch.status_code, 200)
        self.assertIn("_archive/alpha/notes/live.md", {h["rel_path"] for h in r_arch.data["results"]})

    def test_unregistered_system_area_and_live_post_filter(self) -> None:
        # Unregistered _bots/owner doc claiming project: _shared MUST be excluded
        chunks = chunk_document(
            rel_path="_bots/owner/notes/note.md",
            meta={"project": "_shared", "doc_type": "workspace"},
            body="# Owner Bot Note\nSecret note.\n",
            content_sha256="abc",
            project_record=None,
        )
        self.assertEqual(chunks, [])

        # Defense-in-depth live post-filter blocks newly never_ai doc even before async queue drains
        rel = "projects/alpha/notes/race.md"
        self.env.storage.write_text(rel, "---\nproject: alpha\ndoc_type: workspace\n---\n# Race\nPhoton resonance signal.\n")
        self.sem_client.upsert_document(self.env.storage.read_document(rel), self.env.registry.get("alpha"))
        self.env.storage.write_text(rel, "---\nproject: alpha\nai_policy: never-ai\n---\n# Race\nPhoton resonance signal.\n")
        r_live = self.svc.semantic_search(self.env.alpha_principal, {"q": "Photon resonance signal"})
        self.assertEqual(r_live.status_code, 200)
        self.assertNotIn(rel, {h["rel_path"] for h in r_live.data["results"]})

    def test_p1_9b_p2_5b_validation_sanitization_private_shortcircuit_and_locks(self) -> None:
        # wrong vector dim & non-finite value rejected in embed_texts
        self.backend.embed_raw_override = [[0.1, 0.2, 0.3, 0.4]]
        try:
            with self.assertRaises(SemanticUnavailableError):
                self.sem_client.embed_texts(["wrong dim"])
        finally:
            self.backend.embed_raw_override = None

        self.backend.embed_raw_override = [["not-a-float"] * _VEC_DIM]
        try:
            with self.assertRaises(SemanticUnavailableError):
                self.sem_client.embed_texts(["bad type"])
        finally:
            self.backend.embed_raw_override = None

        # malformed rerank payload falls back cleanly to cosine (None) instead of ValueError
        self.backend.rerank_raw_override = [{"index": "not-an-int", "score": "bad"}]
        try:
            self.assertIsNone(self.sem_client.rerank_texts("q", ["a", "b"]))
        finally:
            self.backend.rerank_raw_override = None

        # partial rerank response falls back to cosine without mixing score scales
        raw_hits = [
            {"score": 0.9, "payload": {"project": "alpha", "rel_path": "projects/alpha/a.md", "never_ai": False, "heading": "A", "snippet": "aa"}},
            {"score": 0.8, "payload": {"project": "alpha", "rel_path": "projects/alpha/b.md", "never_ai": False, "heading": "B", "snippet": "bb"}},
        ]
        partial = finalize_search_hits(
            query="q", raw_hits=raw_hits, allowed_set={"alpha"}, top_k=5, rerank_fn=lambda _q, _t: [(1, 9.9)]
        )
        self.assertFalse(partial["reranked"])
        self.assertEqual(partial["results"][0]["rel_path"], "projects/alpha/a.md")

        # 503 error response MUST NOT leak internal QDRANT/EMBED URLs or raw upstream error bodies
        self.backend.embed_fail = True
        try:
            r_503 = self.svc.semantic_search(self.env.alpha_principal, {"q": "sanitize test"})
            self.assertEqual(r_503.status_code, 503)
            self.assertEqual(r_503.error_code, "SEMANTIC_UNAVAILABLE")
            self.assertNotIn("127.0.0.1", r_503.message)
            self.assertNotIn("INTERNAL_TEI_SECRET_PAYLOAD", r_503.message)
        finally:
            self.backend.embed_fail = False

        # _private short-circuits before guard_chain -> 403 PRIVATE_NOTES_FORBIDDEN & 0 pending Passkey requests
        before_pending = len(self.env.state_store.list_pending_requests())
        r_priv = self.svc.semantic_search(self.env.bot_principal, {"q": "diary", "target": "_private"})
        self.assertEqual(r_priv.status_code, 403)
        self.assertEqual(r_priv.error_code, "PRIVATE_NOTES_FORBIDDEN")
        self.assertEqual(len(self.env.state_store.list_pending_requests()), before_pending)

        # concurrent ensure_collection uses lock (PUT /collections called only once)
        fresh_client = SemanticQdrantClient(
            SemanticConfig(
                enabled=True,
                qdrant_url=self.backend.base_url,
                collection="concurrent_lock_col",
                embed_url=self.backend.base_url,
                vector_size=_VEC_DIM,
            )
        )
        threads = [threading.Thread(target=fresh_client.ensure_collection) for _ in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5.0)
        put_cols = [c for c in self.backend.call_log if c == ("PUT", "/collections/concurrent_lock_col")]
        self.assertEqual(len(put_cols), 1)

        # GET /api/v1/semantic_search catches unexpected exceptions cleanly with JSON 500
        api = create_agent_api_server(self.svc, host="127.0.0.1", port=0)
        url = f"http://127.0.0.1:{api.server_address[1]}"
        t = threading.Thread(target=api.serve_forever, daemon=True)
        t.start()
        orig_sem = self.svc.semantic_search
        try:
            def _boom(_p: Principal, _q: dict[str, Any]) -> Any:
                raise RuntimeError("simulated semantic crash")

            self.svc.semantic_search = _boom  # type: ignore[method-assign]
            c_err, d_err = _http_get_json(f"{url}/api/v1/semantic_search?q=boom", self.env.alpha_token)
            self.assertEqual(c_err, 500)
            self.assertEqual(d_err["error"]["code"], "INTERNAL_ERROR")
        finally:
            self.svc.semantic_search = orig_sem  # type: ignore[method-assign]
            api.shutdown()
            api.server_close()

    def test_12_tei_batch_slicing_embed_and_rerank(self) -> None:
        """embed_texts and rerank_texts slice >16 inputs to respect TEI max-client-batch-size."""
        before_calls = len(self.backend.call_log)
        vecs = self.sem_client.embed_texts([f"chunk-{i}" for i in range(35)])
        self.assertEqual(len(vecs), 35)
        embed_calls = [c for c in self.backend.call_log[before_calls:] if c == ("POST", "/embed")]
        self.assertEqual(len(embed_calls), 5)  # 8 + 8 + 8 + 8 + 3

        before_rr = len(self.backend.call_log)
        scored = self.sem_client.rerank_texts("query", [f"cand-{i}" for i in range(25)])
        self.assertIsNotNone(scored)
        assert scored is not None
        self.assertEqual(sorted(idx for idx, _ in scored), list(range(25)))
        rr_calls = [c for c in self.backend.call_log[before_rr:] if c == ("POST", "/rerank")]
        self.assertEqual(len(rr_calls), 2)  # 16 + 9


if __name__ == "__main__":
    unittest.main()
