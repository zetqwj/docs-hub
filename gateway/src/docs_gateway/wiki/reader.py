"""No script, remote content, embedded HTML or external links in the reading view."""
from html import escape
from urllib.parse import parse_qs, quote

from .links import WIKILINK_RE, resolve_wikilink_target

_STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f6f6ef;color:#1e3433;font:16px/1.65 system-ui}
main,header{max-width:1140px;margin:auto;padding:22px 5vw}header{display:flex;gap:20px;align-items:center}
header strong{font-size:23px;letter-spacing:-.8px}header a{margin-left:auto}
a{color:#09655c;text-underline-offset:4px}main{display:grid;grid-template-columns:26% 1fr;gap:4vw}
article{min-width:0;background:#fff;border:1px solid #deded2;padding:clamp(20px,4vw,54px);border-radius:16px}
small{color:#647673;font-weight:600;text-transform:uppercase;letter-spacing:.08em}
nav a{display:block;padding:10px 8px;text-decoration:none;border-bottom:1px solid #deded2}
nav a[aria-current=true]{background:#e0ede5;font-weight:700}
h1,h2,h3{font-family:Georgia,serif;line-height:1.25}h1{font-size:2.3rem;margin:10px 0 24px}
input{border:1px solid #a5b2aa;border-radius:7px;padding:10px;width:100%;font:inherit;margin:4px 0 20px}
article,nav,pre{overflow-wrap:anywhere}pre,.prose{white-space:pre-wrap}pre{font-size:.86em}
summary{cursor:pointer;color:#075f56}footer{margin-top:36px;border-top:1px solid #deded2}
footer a{display:inline-block;background:#edf4ee;padding:3px 10px;margin:3px;border-radius:6px}
@media(max-width:680px){main{display:block}nav{margin-bottom:18px;max-height:32vh;overflow:auto}h1{font-size:1.8rem}}
"""


def link(key, label, current=False):
    return f'<a aria-current="{str(current).lower()}" href="/dash/wiki?page={quote(key)}">{escape(label)}</a>'


def prose(body, pages):
    by_slug = {}
    for key in pages:
        by_slug.setdefault(key.split("/")[1], []).append(key)
    parts, start = [], 0
    for match in WIKILINK_RE.finditer(body):
        key, label, exists = resolve_wikilink_target(match[1], set(pages), by_slug)
        parts.append(escape(body[start:match.start()]))
        parts.append(link(key, label) if exists else escape(label))
        start = match.end()
    return "".join(parts) + escape(body[start:])


def render(compiler, query):
    params = parse_qs(query)
    q = params.get("q", [""])[0][:120]
    pages = compiler.visible()
    keys = [k for k, p in pages.items() if q.casefold() in (p["title"]+" "+p["body"]).casefold()]
    selected = params.get("page", [keys[0] if keys else ""])[0]
    nav = "".join(link(k, pages[k]["title"], selected == k) for k in keys)
    page = pages.get(selected)
    article = "<h1>No matching pages</h1>"
    if page:
        refs = "".join(f'<details><summary>{escape(s["rel_path"])}</summary>'
                       f'<small>SHA-256 · {s["sha256"]}</small><pre>{escape(s["content"])}</pre></details>'
                       for s in page["sources"])
        relations = ""
        for field, title in (("links", "Related"), ("backlinks", "Linked from")):
            if page[field]:
                relations += f"<h3>{title}</h3>" + "".join(link(k, pages[k]["title"]) for k in page[field])
        kind = "Concept" if selected.startswith("concepts/") else "Article"
        mode = "AI summary" if compiler.config.get("model") else "Excerpts"
        article = (f'<small>{kind} · {mode}</small><h1>{escape(page["title"])}</h1>'
                   f'<div class="prose">{prose(page["body"], pages)}</div>'
                   f'<footer>{relations}<h3>Sources · {len(page["sources"])}</h3>{refs}</footer>')
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><title>docs-wiki</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><style>{_STYLE}</style>'
            '<header><strong>docs-wiki</strong><a href="/dash">Docs Hub ↗</a></header>'
            f'<main><nav><form action="/dash/wiki"><input aria-label="Search" type="search" name="q" '
            f'placeholder="Search library" value="{escape(q)}"></form><small>Library · {len(keys)}</small>'
            f'{nav}</nav><article>{article}</article></main></html>')
