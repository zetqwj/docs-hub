"""Private recovery copies and optional aggregate telemetry outside the docs tree."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import time

from docs_gateway.core.knowledge import resolve_knowledge_scope_root
from docs_gateway.guards.rbac_policy import is_own_project, is_dispatch_path

_ACTIONS = {"docs_read", "docs_tree", "docs_search", "semantic_search", "docs_graph",
            "docs_create", "docs_update", "docs_patch", "docs_append", "draft_save",
            "draft_list", "draft_discard", "knowledge_feedback", "dispatch_list",
            "dispatch_send", "dispatch_ack", "wiki_request_access", "knowledge_map",
            "knowhow_search", "asset_list", "inbox_list", "doc_lint_run"}


class Activity:
    def __init__(self, service):
        self.service = service
        self.path = service.state_store.db_path.with_name("activity.sqlite")
        self.usage = os.getenv("DOCS_HUB_USAGE", "").lower() in ("true", "1")
        self.days = int(os.getenv("DOCS_HUB_AUDIT_DAYS", "0"))
        fields = os.getenv("DOCS_HUB_AUDIT_FIELDS", "action,status").split(",")
        self.fields = {key.strip() for key in fields}
        if not 0 <= self.days <= 365 or self.fields - {"action", "status", "tier"}:
            raise ValueError("Invalid audit retention or field list")
        self.handlers = {"knowledge_feedback": self.feedback, "draft_save": self.save,
                         "draft_list": self.list_drafts, "draft_discard": self.discard}
        if self.path.exists():
            with self.connection() as db:
                self.prune(db)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE IF NOT EXISTS counts(path PRIMARY KEY, views DEFAULT 0,"
                       " last_view, hit DEFAULT 0, miss DEFAULT 0)")
            db.execute("CREATE TABLE IF NOT EXISTS drafts(id PRIMARY KEY, owner, path, base, markdown, created)")
            db.execute("CREATE TABLE IF NOT EXISTS events(ts INTEGER, details TEXT)")
            yield db

    def prune(self, db):
        db.execute("DELETE FROM events WHERE ts <= ?", (int(time.time()) - self.days * 86400,))

    def audit(self, route, status, tier):
        if not self.days:
            return
        action = route.split("?")[0].rsplit("/", 1)[-1]
        record = dict(action=action if action in _ACTIONS else "other", status=status, tier=tier)
        try:
            with self.connection() as db:
                self.prune(db)
                db.execute("INSERT INTO events VALUES (?,?)",
                           (int(time.time()), json.dumps({k: record[k] for k in self.fields})))
        except sqlite3.Error:
            logging.warning("Audit unavailable")

    def events(self):
        if not self.days:
            return []
        with self.connection() as db:
            self.prune(db)
            return [dict(time=row[0], **{k: v for k, v in json.loads(row[1]).items() if k in self.fields})
                    for row in db.execute("SELECT * FROM events ORDER BY rowid DESC LIMIT 100")]

    def note_view(self, principal, doc, data):
        if (not self.usage or principal.token_role in ("mirror", "sync")
                or doc.rel_path.startswith(("_private/", "_shared/_vault/"))
                or is_dispatch_path(doc.rel_path)):
            return
        try:
            with self.connection() as db:
                db.execute("INSERT INTO counts(path, views, last_view) VALUES (?,1,?) ON CONFLICT(path) "
                           "DO UPDATE SET views=views+1,last_view=excluded.last_view", (doc.rel_path, int(time.time())))
                data["usage"] = dict(db.execute("SELECT views,last_view,hit,miss FROM counts WHERE path=?",
                                                (doc.rel_path,)).fetchone())
        except sqlite3.Error:
            logging.warning("Counters unavailable")

    def feedback(self, principal, payload):
        from docs_gateway.service import ServiceResponse
        kind = payload.get("result")
        if kind not in ("hit", "miss") or set(payload) - {"target", "project", "path", "result"}:
            return ServiceResponse(400, False, error_code="INVALID_FEEDBACK")
        if principal.token_role in ("mirror", "sync"):
            return ServiceResponse(403, False, error_code="FORBIDDEN")
        path = self.service.resolve_doc_path(payload.get("target"), payload.get("path"))
        if not resolve_knowledge_scope_root(path, self.service.registry):
            return ServiceResponse(400, False, error_code="KNOWLEDGE_REQUIRED")
        read = self.service.docs_read(principal, {"path": path, "outline_only": True}, count_view=False)
        if not read.ok:
            return read
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO counts(path) VALUES (?)", (path,))
            db.execute("UPDATE counts SET hit=hit+?,miss=miss+? WHERE path=?", (kind=="hit", kind=="miss", path))
            return ServiceResponse(200, True, dict(db.execute("SELECT hit,miss FROM counts WHERE path=?", (path,)).fetchone()))

    @staticmethod
    def owner(principal):
        return hashlib.sha256(repr(principal).encode()).hexdigest()

    def eligible(self, principal, path):
        svc = self.service
        rec = svc.registry.resolve_project_for_path(path)
        return (rec and rec.lifecycle == "active" and principal.token_role not in ("mirror", "sync")
                and (is_own_project(principal, rec) or principal.tier == "owner")
                and not is_dispatch_path(path) and not path.startswith(("_private/", "_shared/", "_bots/_shared/"))
                and svc.docs_read(principal, {"path": path, "outline_only": True}, count_view=False).ok)

    def save(self, principal, payload):
        from docs_gateway.service import ServiceResponse
        path = self.service.resolve_doc_path(payload.get("target"), payload.get("path"))
        if not self.eligible(principal, path):
            return ServiceResponse(403, False, error_code="DRAFT_FORBIDDEN")
        markdown, base = payload.get("markdown"), payload.get("base_sha256")
        if (not isinstance(markdown, str) or not 0 < len(markdown.encode()) <= 524288
                or not isinstance(base, str) or not re.fullmatch("[a-f0-9]{64}", base)):
            return ServiceResponse(400, False, error_code="INVALID_DRAFT")
        key, owner = secrets.token_hex(16), self.owner(principal)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM drafts WHERE owner=?", (owner,)).fetchone()[0] >= 50:
                return ServiceResponse(409, False, error_code="DRAFT_LIMIT")
            db.execute("INSERT INTO drafts VALUES (?,?,?,?,?,?)", (key, owner, path, base, markdown, int(time.time())))
        return ServiceResponse(200, True, {"id": key, "path": path})

    def list_drafts(self, principal, payload):
        from docs_gateway.service import ServiceResponse
        key = str(payload.get("id") or "")
        with self.connection() as db:
            rows = db.execute("SELECT id,path,base AS base_sha256,created" + (",markdown" if key else "") +
                              " FROM drafts WHERE owner=? AND (?='' OR id=?) ORDER BY created DESC",
                              (self.owner(principal), key, key)).fetchall()
        return ServiceResponse(200, True, {"drafts": [dict(r) for r in rows if self.eligible(principal, r["path"])]})

    def discard(self, principal, payload):
        from docs_gateway.service import ServiceResponse
        with self.connection() as db:
            count = db.execute("DELETE FROM drafts WHERE owner=? AND id=?",
                               (self.owner(principal), str(payload.get("id") or ""))).rowcount
        return ServiceResponse(200, True, {"removed": count})
