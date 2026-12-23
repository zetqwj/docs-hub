"""Owner Web UI HTML templates for /dash/wiki."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .styles import WIKI_CSS
from .script import WIKI_JS
from .markdown import esc, render_markdown_article

CATEGORY_LABELS = {"articles": "문서", "concepts": "개념", "projects": "프로젝트", "ideas": "아이디어"}


def _render_sidebar(index_data: dict[str, Any]) -> str:
    recent = (index_data.get("recent_changes") or [])[:12]
    recent_li = "".join(
        f"<li><a href='/dash/wiki/{quote(str(r.get('category') or ''), safe='')}/{quote(str(r.get('slug') or ''), safe='')}'>"
        f"[{esc(CATEGORY_LABELS[r['category']])}] {esc(r.get('title') or r.get('slug'))}</a>"
        f"<time class='muted mono'>{esc(str(r.get('updated_at') or '')[5:16].replace('T', ' '))}</time></li>"
        for r in recent
    ) or "<li class='muted'>최근 변경 없음</li>"
    cats = index_data.get("categories") or {}
    cat_li = "".join(
        f"<li><a href='/dash/wiki/category/{quote(cat, safe='')}'>{esc(CATEGORY_LABELS[cat])}</a>"
        f"<span class='muted mono'>{len(cats.get(cat) or [])}</span></li>"
        for cat in CATEGORY_LABELS if cats.get(cat)
    )
    return (
        "<aside class='zw-side'>"
        f"<section class='zw-side-card'><h3>최근 변경</h3><ul class='zw-side-list'>{recent_li}</ul></section>"
        f"<section class='zw-side-card'><h3>분류 바로가기</h3><ul class='zw-side-list'>{cat_li}</ul></section>"
        "</aside>"
    )


def _render_layout(*, title: str, main_html: str, index_data: dict[str, Any], extra_footer: str = "") -> str:
    return (
        "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<link rel='icon' href='data:,'><title>{esc(title)} — docs-wiki</title><style>{WIKI_CSS}</style></head><body>"
        "<header class='zw-header'><div class='zw-header-in'>"
        "<div class='zw-brand-group'>"
        "<a class='zw-brand' href='/dash/wiki'>docs-wiki</a>"
        "</div>"
        "<div class='zw-tools'>"
        "<form class='zw-search-wrap' action='/dash/wiki'>"
        "<input id='zw-search' name='q' aria-label='문서 검색' class='zw-search' type='search' placeholder='문서 검색...' autocomplete='off'/>"
        "<div id='zw-search-pop' class='zw-search-pop'></div>"
        "</form>"
        "<button id='zw-theme-toggle' class='zw-btn' type='button'>라이트/다크</button>"
        "<a class='zw-btn' href='/dash'>/dash</a>"
        "</div></div></header>"
        f"<div class='zw-shell'><main class='zw-main'>{main_html}</main>{_render_sidebar(index_data)}</div>"
        "<footer class='zw-credit'>docs-hub by <strong>@zetqwj</strong></footer>"
        "<div id='zw-fn-popup' class='fn-popup' role='tooltip'></div>"
        f"{extra_footer}<script type='text/javascript'>{WIKI_JS}</script></body></html>"
    )


def _row(page: dict[str, Any], *, compact: bool = False) -> str:
    cat, slug = page["category"], page["slug"]
    stamp = str(page.get("updated_at") or "")
    label = "" if compact else f"<span class='zw-kind'>{esc(CATEGORY_LABELS[cat])}</span>"
    date = "" if compact else f"<time class='muted' datetime='{esc(stamp)}'>{esc(stamp[:10])}</time>"
    return (
        f"<li><a class='zw-row' href='/dash/wiki/{quote(cat, safe='')}/{quote(slug, safe='')}'>"
        f"{label}<strong>{esc(page.get('title') or slug)}</strong>{date}</a></li>"
    )


def _rows(pages: list[dict[str, Any]], *, compact: bool = False) -> str:
    return "".join(_row(p, compact=compact) for p in pages) or "<li class='muted'>아직 문서가 없습니다.</li>"


def render_wiki_home_html(
    *, index_data: dict[str, Any], category_filter: str | None = None,
    tag: str | None = None, query: str = "",
) -> str:
    """Render distinct pages in descending modification order, with an optional exact tag match."""
    pages = sorted(
        index_data["pages"].values(),
        key=lambda p: p["order"], reverse=True,
    )
    if category_filter or tag is not None or query:
        if query:
            pages = [p for p in pages if matches(p, query)]
            heading = "검색 결과 · " + query
        elif tag is not None:
            pages = [p for p in pages if tag in (p.get("tags") or [])]
            heading = "#" + tag
        else:
            pages = [p for p in pages if p["category"] == category_filter]
            heading = CATEGORY_LABELS[str(category_filter)]
        main_html = (
            f"<div class='zw-title-row'><h1>{esc(heading)} ({len(pages)})</h1></div>"
            f"<ul class='zw-rows'>{_rows(pages)}</ul>"
        )
    else:
        groups = "".join(
            f"<section><div class='zw-section-head'><h2>{label} ({len(items)})</h2></div>"
            f"<ul class='zw-rows'>{_rows(items, compact=True)}</ul></section>"
            for cat, label in CATEGORY_LABELS.items() if (items := [p for p in pages if p["category"] == cat])
        )
        more = (
            "<button id='zw-more' type='button' class='zw-btn' aria-controls='zw-recent' "
            "aria-expanded='false'>더보기</button>" if len(pages) > 2 else ""
        )
        heading = "docs-wiki"
        main_html = (
            "<section><div class='zw-section-head'>"
            f"<h1>최근 수정 ({len(pages)})</h1>{more}</div>"
            f"<ul id='zw-recent' class='zw-rows'>{_rows(pages)}</ul></section>"
            f"{groups}"
        )
    return _render_layout(title=heading, main_html=main_html, index_data=index_data)


def render_wiki_page_html(*, page_data: dict[str, Any], index_data: dict[str, Any]) -> str:
    """Render GET /dash/wiki/<category>/<slug> 4-tab article page."""
    cat = str(page_data["category"])
    slug = str(page_data["slug"])
    title = str(page_data["title"])
    pages_map = index_data.get("pages") or {}
    existing_keys = set(pages_map.keys())
    slug_to_keys: dict[str, list[str]] = {}
    for k, info in pages_map.items():
        slug_to_keys.setdefault(str(info.get("slug") or ""), []).append(k)

    body = page_data["body"].strip()
    first, _, rest = body.partition("\n")
    if first.strip() == "# " + title and rest.strip():
        body = rest
    rendered = render_markdown_article(
        body,
        existing_keys=existing_keys,
        slug_to_keys=slug_to_keys,
    )
    meta = page_data
    tags = [str(t).strip() for t in (meta.get("tags") or []) if str(t).strip()]
    cat_badges = (
        f"<a class='zw-badge' href='/dash/wiki/category/{quote(cat, safe='')}'>{esc(CATEGORY_LABELS.get(cat, cat))}</a>"
        + "".join(f"<a class='zw-badge' href='/dash/wiki/tag/{quote(t, safe='')}'>#{esc(t)}</a>" for t in tags)
    )
    backlinks = [pages_map[k] for k in page_data["backlinks"]]
    bl_html = "".join(
        f"<a class='zw-badge wiki-link-blue' href='/dash/wiki/{quote(str(b['category']), safe='')}/{quote(str(b['slug']), safe='')}'>"
        f"{esc(b['title'])}</a>"
        for b in backlinks
    ) or "<span class='muted'>역링크 없음</span>"

    related = "".join(
        f"<a class='zw-badge wiki-link-blue' href='/dash/wiki/{quote(k)}'>{esc(pages_map[k]['title'])}</a>"
        for k in page_data["links"]
    )
    related = f"<div class='zw-backlinks'><strong>관련 문서</strong> {related}</div>" if related else ""
    sources = "".join(
        f"<details><summary>{esc(s['rel_path'])}</summary>"
        f"<a class='wiki-uri-link' href='/dash/wiki/{quote(cat)}/{quote(slug)}/source/{i}'>원문 보기 ↗</a>"
        f"<pre class='zw-pre'>{esc(s['content'])}</pre></details>"
        for i, s in enumerate(page_data["sources"], 1)
    )
    main_html = (
        f"<div class='zw-title-row'><h1>{esc(title)}</h1>"
        f"<span class='muted mono'>{esc(cat)}/{esc(slug)} · 최근 수정 {esc(str(meta.get('updated_at') or '')[:19].replace('T', ' '))} UTC</span></div>"
        "<nav class='zw-tabs' aria-label='문서 메뉴'>"
        "<button class='zw-tab active' type='button' data-tab='body'>본문</button>"
        f"<button class='zw-tab' type='button' data-tab='discuss'>토론 (<span id='zw-thread-count'>{int(page_data.get('discussion_count') or 0)}</span>)</button>"
        f"<button class='zw-tab' type='button' data-tab='history'>역사 ({int(page_data.get('history_count') or 0)})</button>"
        "<button class='zw-tab' type='button' data-tab='access'>열람 이력</button>"
        "</nav>"
        "<div role='status' class='zw-error' id='zw-notice'></div>"
        "<section class='zw-panel active' data-panel='body'>"
        f"{rendered['toc_html']}{rendered['body_html']}"
        f"<section class='zw-source-list'><h3>출처 · {len(page_data['sources'])}</h3>{sources}</section>"
        f"<div class='zw-cat-bar'>{cat_badges}</div>"
        f"{related}<div class='zw-backlinks'><strong>역링크 (Backlinks):</strong> {bl_html}</div>"
        "</section>"
        "<section class='zw-panel' data-panel='discuss'>"
        "<div id='zw-discuss-list'><p class='muted'>불러오는 중...</p></div>"
        "<form id='zw-new-thread-form' class='zw-form'>"
        "<h4>새 토론 열기</h4>"
        "<input id='zw-thread-title' class='zw-input' type='text' placeholder='토론 제목'/>"
        "<textarea id='zw-thread-body' class='zw-textarea' rows='3' placeholder='의견을 입력하세요...'></textarea>"
        "<div><button class='zw-btn zw-btn-brand' type='submit'>토론 등록</button></div>"
        "</form></section>"
        "<section class='zw-panel' data-panel='history'>"
        "<table class='zw-table'><thead><tr><th>버전</th><th>시각 (UTC)</th><th>방식</th><th>변경 요약</th></tr></thead>"
        "<tbody id='zw-history-tbody'></tbody></table>"
        "<div id='zw-diff-view' class='zw-diff'>버전 번호를 누르면 직전 편찬본과의 차이를 볼 수 있습니다.</div>"
        "</section>"
        "<section class='zw-panel' data-panel='access'>"
        "<p class='muted'>열람 통계를 켜면 최근 30일의 날짜별 조회 수를 표시합니다.</p>"
        "<table class='zw-table'><thead><tr><th>날짜 (UTC)</th><th>조회 수</th></tr></thead>"
        "<tbody id='zw-access-tbody'></tbody></table>"
        "</section>"
    )
    cfg = f"<div hidden id='zw-page-config' data-category='{esc(cat)}' data-slug='{esc(slug)}' data-revision='{page_data['digest']}'></div>"
    return _render_layout(title=title, main_html=main_html, index_data=index_data, extra_footer=cfg)


def matches(page, query):
    return query.casefold() in (page["title"] + " " + page["body"] + " " + " ".join(page["tags"])).casefold()


def index(pages):
    recent = sorted(pages.values(), key=lambda p: p["order"], reverse=True)
    categories = {c: [p for p in recent if p["category"] == c] for c in CATEGORY_LABELS}
    return dict(pages=pages, categories=categories, recent_changes=recent)


def render(compiler, query):
    """Compatibility entry point for a single-page preview."""
    from urllib.parse import parse_qs
    params = parse_qs(query)
    q = params.get("q", [""])[0]
    pages = compiler.visible()
    key = params.get("page", [next((k for k, p in pages.items() if matches(p, q)), "")])[0]
    if key not in pages:
        return render_wiki_home_html(index_data=index(pages), query=q)
    return render_wiki_page_html(page_data=pages[key], index_data=index(pages))


def source_page(page, source, data):
    key = quote(page["category"] + "/" + page["slug"])
    path = source["rel_path"]
    body = source["content"]
    title = path.rsplit("/", 1)[-1]
    slugs = {}
    for k, p in data["pages"].items():
        slugs.setdefault(p["slug"], []).append(k)
    article = render_markdown_article(body, existing_keys=set(data["pages"]), slug_to_keys=slugs)
    main = (
        "<header class='zw-source'>"
        f"<div class='zw-source-bar'><a href='/dash/wiki/{key}'>← 위키로 돌아가기</a>"
        f"<span class='zw-badge mono'>{esc(path)}</span></div>"
        f"<h1>{esc(title)}</h1>"
        f"<small class='muted mono'>SHA-256 · {esc(source['sha256'])}</small>"
        "</header>" + article["toc_html"] + article["body_html"]
    )
    return _render_layout(title=title, main_html=main, index_data=data)
