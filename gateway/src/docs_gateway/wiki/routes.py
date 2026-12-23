"""Owner UI routes for docs-wiki. The owner verifier runs before this module."""
import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, unquote, urlparse

from . import records, reader
from .script import WIKI_JS


def _hash(text):
    return base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


_HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; connect-src 'self'; img-src data:; "
        f"script-src 'sha256-{_hash(WIKI_JS)}'; style-src 'unsafe-inline'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}
_BASE = "/dash/wiki"


def _respond(handler, data, code=200):
    if isinstance(data, str):
        return handler._send_html(code, data, extra_headers=_HEADERS)
    handler._send_json(code, {"ok": code == 200, "data": data}, extra_headers=_HEADERS)


def _post_data(handler):
    headers = handler.headers
    length = headers.get("Content-Length", "")
    if (headers.get_content_type() != "application/json" or "Transfer-Encoding" in headers
            or len(headers.get_all("Content-Length", [])) != 1 or not length.isdecimal()
            or not 0 < int(length) <= 65536):
        raise ValueError("Invalid body")
    payload = json.loads(handler.rfile.read(int(length)).decode())
    if not isinstance(payload, dict):
        raise ValueError("Invalid body")
    return payload


def _api(handler, compiler, parts, pages):
    key = "/".join(parts[:2])
    page = pages[key]
    action = "/".join(parts[2:])
    write = handler.command == "POST"
    if handler.headers.get("X-Wiki-Revision") != page["digest"]:
        return _respond(handler, {}, 409)
    payload = _post_data(handler) if write else None
    with records.current(compiler, key, page, write=write) as db:
        if write and (match := re.fullmatch(r"discussions(?:/([0-9]{1,16})/reply)?", action)):
            data = records.post(db, key, match[1], payload, compiler.clean)
        elif write:
            raise KeyError(action)
        elif action == "discussions":
            data = records.discussions(db, key, compiler.clean)
        elif action == "access":
            data = records.access(db, key, compiler.svc.activity.usage)
        elif match := re.fullmatch(r"history(?:/([0-9]{1,16}))?", action):
            data = records.history(db, key, match[1], compiler.clean)
        else:
            raise KeyError(action)
    _respond(handler, data)


def _read(handler, wiki, parts, params, pages):
    index = reader.index(pages)
    query = params.get("q", [""])[0].strip()[:120]
    if not parts and "page" in params:
        parts = params["page"][0].split("/")
    if not parts:
        return _respond(handler, reader.render_wiki_home_html(index_data=index, query=query))
    if parts == ["api", "search"]:
        found = [dict(category=p["category"], slug=p["slug"], title=p["title"])
                 for p in index["recent_changes"] if reader.matches(p, query)]
        return _respond(handler, {"results": found[:30]})
    if len(parts) == 2 and parts[0] == "category" and parts[1] in reader.CATEGORY_LABELS:
        return _respond(handler, reader.render_wiki_home_html(index_data=index, category_filter=parts[1]))
    if len(parts) == 2 and parts[0] == "tag":
        return _respond(handler, reader.render_wiki_home_html(index_data=index, tag=parts[1]))
    key = "/".join(parts[:2])
    page = pages[key]
    if len(parts) == 4 and parts[2] == "source" and re.fullmatch("[1-9][0-9]?", parts[3]):
        source = page["sources"][int(parts[3]) - 1]
        return _respond(handler, reader.source_page(page, source, index))
    if len(parts) != 2:
        raise KeyError(key)
    if wiki.svc.activity.usage:
        with records.current(wiki, key, page, write=True) as db:
            records.access(db, key, True, count=True)
    _respond(handler, reader.render_wiki_page_html(page_data=page, index_data=index))


def dispatch(handler):
    parsed = urlparse(handler.path)
    parts = [unquote(p) for p in parsed.path[len(_BASE):].strip("/").split("/") if p]
    wiki = getattr(handler.service, "wiki", None)
    if not wiki:
        return _respond(handler, "<a href='/dash'>Docs Hub</a><p>docs-wiki is disabled. Set DOCS_WIKI_CONFIG to enable.</p>", 404)
    try:
        if any("/" in part or part in (".", "..") for part in parts):
            raise KeyError("Invalid path")
        if handler.command == "POST" and handler.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            return _respond(handler, {}, 403)
        pages = wiki.visible()
        if parts[:2] == ["api", "pages"]:
            return _api(handler, wiki, parts[2:], pages)
        if handler.command == "POST":
            return _respond(handler, {}, 405)
        _read(handler, wiki, parts, parse_qs(parsed.query), pages)
    except (KeyError, PermissionError, IndexError):
        if parts[:1] == ["api"]:
            return _respond(handler, {}, 404)
        _respond(handler, "<p>현재 열 수 없는 문서입니다.</p><a href='/dash/wiki'>docs-wiki</a>", 404)
    except (ValueError, RecursionError):
        _respond(handler, {}, 400)
    except FileExistsError:
        _respond(handler, {}, 409)
