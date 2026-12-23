"""Incremental docs-wiki compiler. Re-check the current policy before every read."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
from urllib.parse import unquote

from docs_gateway.adapters.semantic_chunker import should_exclude_document
from docs_gateway.core.auth import Principal
from docs_gateway.core.dispatch_policy import _find_sensitive_values
from docs_gateway.guards.knowledge_lint import find_isolated_text_mentions
from docs_gateway.guards.rbac_policy import is_dispatch_path
from . import model, records
from .links import compute_digest, connect

_LOG = logging.getLogger(__name__)
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.\w+")
_PATH = re.compile(r"(?i)(?:/(?:users|home)/|[a-z]:\\users\\)[^\s/\\]+")
_PRIVATE = re.compile(r"(?i)(?:_private|_vault|_dispatch|_bots|wiki(?:-asset)?://)")


def validate(config):
    model.validate(config)
    pages = config.get("pages")
    if not isinstance(pages, dict) or not 1 <= len(pages) <= 200:
        raise ValueError("Configure 1 to 200 pages")
    if not isinstance(config.get("instructions", ""), str):
        raise ValueError("Invalid instructions")
    seconds = config.get("interval_seconds", 0)
    if type(seconds) is not int or (seconds != 0 and not 60 <= seconds <= 31536000):
        raise ValueError("Use 0 for startup only or an interval of at least 60 seconds")
    for key, spec in pages.items():
        if not re.fullmatch(r"(articles|concepts|projects|ideas)/[\w-]{1,80}", key) or key.lower() != key:
            raise ValueError("Invalid page key")
        if (not isinstance(spec, dict) or not isinstance(spec.get("title"), str)
                or not 1 <= len(spec["title"].strip()) <= 120 or not isinstance(spec.get("project"), str)):
            raise ValueError("Specify a title and project per page")
        paths = spec.get("sources")
        if not isinstance(paths, list) or not 1 <= len(paths) <= 12:
            raise ValueError("List 1 to 12 explicit sources per page")
        tags = spec.get("tags", [])
        if (not isinstance(tags, list) or len(tags) > 20 or any(
                not isinstance(t, str) or not 1 <= len(t.strip()) <= 48 or "/" in t or t.strip() in {".", ".."} for t in tags)):
            raise ValueError("Invalid tags")
        for path in paths:
            if (not isinstance(path, str) or not path.endswith(".md") or "\\" in path
                    or ":" in path or any(p.startswith(".") or not p for p in path.split("/"))):
                raise ValueError("Expected relative source files")


class SourceRevoked(PermissionError):
    """Only a definitive policy denial should erase owner annotations."""


def check_header(raw):
    """Reject ambiguous policy fields before sending excerpts to a model."""
    lines = raw.lstrip("\ufeff \t\r\n").splitlines()
    if not lines or lines[0].strip() != "---":
        return
    if not raw.startswith(("---\n", "---\r\n")):
        raise ValueError("Unsupported header")
    seen = set()
    for line in lines[1:]:
        if line.strip() == "---":
            return
        if line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        name = key.strip(" \t\"'").lower()
        if re.search(r"(?i)\bnever-ai\b", line):
            raise ValueError("Restricted header")
        if not sep or name not in {"ai_policy", "privacy", "owner_scope", "visibility", "lifecycle", "never_ai", "project"}:
            continue
        if (key != name or name in seen or not re.fullmatch(r"""[\w.-]+|"[\w.-]+"|'[\w.-]+'""", value.strip())
                or name == "never_ai" and value.strip().strip("'\"").lower() != "false"):
            raise ValueError("Ambiguous policy field")
        seen.add(name)
    raise ValueError("Incomplete header")


class LibrarianCompiler:
    def __init__(self, service, config, generate=model.generate):
        validate(config)
        self.svc, self.config, self.generate = service, config, generate
        self.path = service.state_store.db_path.with_name("docs-wiki.sqlite")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS pages(key PRIMARY KEY, digest, body)")
            records.setup(db)

    def clean(self, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 100000:
            raise ValueError("Invalid text")
        normalized = unquote(text)
        if (_PRIVATE.search(normalized) or _find_sensitive_values(normalized)
                or find_isolated_text_mentions({}, normalized, self.svc.registry)):
            raise ValueError("Restricted text")
        return _EMAIL.sub("[email]", _PATH.sub("[user]", text))

    def _collect_sources(self, spec):
        registry = self.svc.registry
        rec = registry.get(spec["project"])
        if (not rec or rec.lifecycle != "active" or rec.visibility != "shared" or rec.tier != "project"
                or rec.normalized_root().split("/")[0] not in {"projects", "teams", "clients"}):
            raise SourceRevoked("Unavailable project")
        who = Principal("docs-wiki", "project", rec.project)
        sources = []
        for name in spec["sources"]:
            path = rec.normalized_root() + "/" + name
            if (registry.resolve_project_for_path(path) != rec or is_dispatch_path(path)
                    or "legacy" in path.casefold().split("/") or self.clean(path) != path):
                raise SourceRevoked("Unavailable path")
            result = self.svc.docs_read(who, {"path": path, "include_raw": True}, count_view=False)
            if not result.ok:
                if result.status_code in (401, 403):
                    raise SourceRevoked("Source denied")
                raise OSError("Source unavailable")
            meta = result.data.get("meta", {})
            if (should_exclude_document(path, meta, rec)[0] or meta.get("project", rec.project) != rec.project or result.data["rel_path"] != path
                    or str(meta.get("lifecycle", "active")).lower() != "active"
                    or str(meta.get("visibility", "shared")).lower() != "shared"):
                raise SourceRevoked("Unavailable source")
            # Unreadable headers block publication but do not prove revocation.
            check_header(result.data["raw"])
            sources.append(dict(rel_path=path, sha256=result.data["sha256"], content=self.clean(result.data["body"])))
        return sources

    def inputs(self, key):
        spec = self.config["pages"][key]
        if self.clean(spec["title"]) != spec["title"] or self.clean(key) != key:
            raise ValueError("Invalid title or key")
        if any(self.clean(t) != t for t in spec.get("tags", [])):
            raise ValueError("Invalid tag")
        sources = self._collect_sources(spec)
        settings = [self.config.get(k) for k in ("model", "endpoint", "instructions")]
        fingerprint = json.dumps([settings, spec, compute_digest(sources)], sort_keys=True)
        return sources, hashlib.sha256(fingerprint.encode()).hexdigest()

    def compile_one(self, db, key, spec):
        sources, digest = self.inputs(key)
        row = db.execute("SELECT digest,body FROM pages WHERE key=?", (key,)).fetchone()
        unchanged = bool(row and row[0] == digest and self.clean(row[1]) == row[1])
        body = row[1] if unchanged else self.clean(self.generate(self.config, spec, sources))
        if self.inputs(key)[1] != digest:
            raise ValueError("Sources changed during compilation")
        mode = "AI 요약" if self.config.get("model") else "원문 발췌"
        records.remember(db, key, spec, sources, digest, body, mode)
        return "unchanged" if unchanged else "updated"

    def run(self, stop=None):
        report = {"unchanged": 0, "updated": 0, "skipped": 0}
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                for (key,) in db.execute("SELECT key FROM pages").fetchall():
                    if key not in self.config["pages"]:
                        db.execute("DELETE FROM pages WHERE key=?", (key,))
            for key, spec in self.config["pages"].items():
                if stop and stop.is_set():
                    break
                try:
                    report[self.compile_one(db, key, spec)] += 1
                except SourceRevoked:
                    report["skipped"] += 1
                    with db:
                        db.execute("DELETE FROM pages WHERE key=?", (key,))
                except Exception:
                    # Never purge comments on a timeout, interrupted read or invalid model output.
                    report["skipped"] += 1
                    _LOG.warning("docs-wiki skipped an unavailable source or invalid completion")
        return report

    def visible(self):
        pages = {}
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN")
            for key, digest, body in db.execute("SELECT * FROM pages ORDER BY key"):
                if key not in self.config["pages"]:
                    continue
                try:
                    sources, live = self.inputs(key)
                    if live == digest and self.clean(body) == body:
                        spec = self.config["pages"][key]
                        cat, slug = key.split("/")
                        pages[key] = dict(title=spec["title"], body=body, sources=sources, digest=digest,
                                          category=cat, slug=slug, tags=[t.strip() for t in spec.get("tags", [])])
                except (ValueError, PermissionError, OSError, KeyError):
                    continue
            records.annotate(db, pages)
        return connect(pages)


def start(service, stop):
    filename = os.getenv("DOCS_WIKI_CONFIG")
    if not filename:
        return
    config = json.loads(Path(filename).read_text(encoding="utf-8"))
    service.wiki = compiler = LibrarianCompiler(service, config)

    def loop():
        while not stop.is_set():
            _LOG.info("docs-wiki %s", compiler.run(stop))
            interval = config.get("interval_seconds", 0)
            if not interval or stop.wait(interval):
                break

    threading.Thread(target=loop, name="docs-wiki", daemon=True).start()
