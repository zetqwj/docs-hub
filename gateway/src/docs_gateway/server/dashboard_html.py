"""Server-rendered XSS-hardened HTML views for Owner /dash Dashboard."""

from __future__ import annotations

import html
import json
from typing import Any
from urllib.parse import quote

from docs_gateway.core.graph_colors import GRAPH_LEGEND
from docs_gateway.core.version import HUB_VERSION
from docs_gateway.server.dashboard_dispatch import render_dispatch_tab_html
from docs_gateway.server.dashboard_script import DASHBOARD_CSS, DASHBOARD_DETAIL_JS


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def safe_json_for_script(payload: Any) -> str:
    """Serialize JSON safe to embed inside a <script type='application/json'> block."""
    raw = json.dumps(payload, ensure_ascii=False)
    return raw.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _visibility_pill(visibility: str) -> str:
    vis = visibility.strip().lower() or "shared"
    css = f"pill-{vis}" if vis in ("shared", "isolated", "full_isolated") else "pill-shared"
    return f"<span class='pill {css}'>{_esc(vis)}</span>"


def _lint_pill(lint: dict[str, Any]) -> str:
    issues = int(lint.get("issue_count") or 0)
    warnings = int(lint.get("warning_count") or 0)
    css = "pill-ok" if issues == 0 and warnings == 0 else ("pill-err" if issues > 0 else "pill-warn")
    return f"<span class='pill {css}'>lint {issues}/{warnings}</span>"


def _render_overview_card(card: dict[str, Any]) -> str:
    proj = str(card["project"])
    href = f"/dash/{quote(proj, safe='')}"
    tier_label = str(card.get("tier") or "project")
    group = str(card.get("project_group") or card.get("owner_scope") or "")
    tier_pill = f"<span class='pill pill-bot'>{_esc(tier_label)}</span>" if tier_label == "bot" else f"<span class='pill'>{_esc(tier_label)}</span>"
    group_pill = f"<span class='pill'>{_esc(group)}</span>" if group else ""
    lead_bot = str(card.get("lead_bot") or "").strip()
    lead_pill = f"<span class='pill pill-lead'>lead: {_esc(lead_bot)}</span>" if lead_bot else ""
    host_id = str(card.get("host_id") or "").strip()
    host_pill = f"<span class='pill'>{_esc(host_id)}</span>" if host_id else ""
    unread_dispatch = int(card.get("unread_dispatch_count") or 0)
    dispatch_pill = f"<span class='pill pill-dispatch'>우체통 {unread_dispatch} unread</span>" if unread_dispatch > 0 else ""
    deps = [str(d).strip() for d in (card.get("depends_on") or []) if str(d).strip()]
    collab_html = (
        f"<div class='collab-row'><strong>upstream:</strong> {', '.join(_esc(d) for d in deps)} ──▶ {_esc(proj)}</div>"
        if deps else ""
    )
    summary = str(card.get("summary") or "")
    summary_html = f"<p class='summary-text'>{_esc(summary)}</p>" if summary else ""
    return (
        "<article class='card'>"
        f"<div class='card-head'><h2 class='card-title'><a href='{_esc(href)}'>{_esc(proj)}</a></h2>"
        f"{_lint_pill(card.get('lint') or {})}</div>"
        f"<div class='meta-row'>{tier_pill}{group_pill}{_visibility_pill(str(card.get('visibility') or 'shared'))}{lead_pill}{host_pill}{dispatch_pill}</div>"
        f"{collab_html}{summary_html}"
        "<div class='metrics'>"
        f"<div><strong>knowledge</strong>: {_esc(card.get('knowledge_count', 0))}</div>"
        f"<div><strong>_assets</strong>: {_esc(card.get('asset_count', 0))}</div>"
        "</div>"
        f"<div><a class='btn-sm' href='{_esc(href)}'>상세 보기 →</a></div>"
        "</article>"
    )


def render_fleet_overview_html(overview: dict[str, Any]) -> str:
    """Render GET /dash fleet overview HTML."""
    health = overview.get("health") or {}
    q = health.get("siyuan_queue") or {}
    q_css = "pill-err" if int(q.get("failed") or 0) > 0 else "pill-ok"
    cards_html = "".join(_render_overview_card(c) for c in overview.get("projects", []))
    if not cards_html:
        cards_html = "<div class='card'><p class='muted'>표시할 활성 프로젝트가 없습니다.</p></div>"
    hub_ver = str(health.get("hub_version") or HUB_VERSION)
    return (
        "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Docs Hub {_esc(hub_ver)} — Fleet Overview</title><style>{DASHBOARD_CSS}</style></head><body>"
        "<div class='wrap'>"
        "<header class='topbar'>"
        f"<div><h1>Docs Hub {_esc(hub_ver)} · Fleet Dashboard</h1>"
        "<div class='muted'>Project overview</div></div>"
        "<div class='health-pills'>"
        f"<span class='pill pill-ok'>Docs Hub {_esc(hub_ver)}</span>"
        f"<span class='pill'>schema: {_esc(health.get('schema_version', 'docs-hub.v1'))}</span>"
        f"<span class='pill {q_css}'>SiYuan queue: depth={_esc(q.get('queue_depth', 0))} "
        f"processed={_esc(q.get('processed', 0))} failed={_esc(q.get('failed', 0))}</span>"
        f"<span class='pill'>active: {_esc(len(overview.get('projects', [])))}</span>"
        "<a class='btn-sm' href='/dash/wiki'>docs-wiki</a> <a class='btn-sm' href='/dash/audit'>Audit</a> <a class='btn-sm' href='/approve'>승인 콘솔 (/approve)</a>"
        "</div></header>"
        f"<section class='grid'>{cards_html}</section>"
        "</div></body></html>"
    )


def _render_overview_tab(detail: dict[str, Any]) -> str:
    overview = detail.get("overview") or {}
    path = _esc(overview.get("rel_path") or "")
    text = _esc(overview.get("body") or "No overview yet.")
    lint = detail.get("lint") or {}
    lint_rows = [
        f"<li><span class='pill pill-err'>{_esc(i.get('code'))}</span> <span class='mono'>{_esc(i.get('path'))}</span> {_esc(i.get('detail', ''))}</li>"
        for i in lint.get("issues", [])
    ] + [
        f"<li><span class='pill pill-warn'>{_esc(w.get('code'))}</span> <span class='mono'>{_esc(w.get('path'))}</span> {_esc(w.get('detail', ''))}</li>"
        for w in lint.get("warnings", [])
    ]
    lint_html = "".join(lint_rows) or "<li class='muted'>doc_lint 정상 (0 이슈 / 0 경고)</li>"
    return (
        "<div class='grid'>"
        f"<article class='card'><h3 class='card-title'>{path}</h3><pre style='white-space:pre-wrap;overflow-wrap:anywhere'>{text}</pre></article>"
        f"<article class='card'><h3 class='card-title'>doc_lint 상태 {_lint_pill(lint)}</h3><ul class='list-clean'>{lint_html}</ul></article>"
        "</div>"
    )


def _render_akashic_tab(detail: dict[str, Any]) -> str:
    nodes = detail.get("knowledge_nodes") or []
    cards: list[str] = []
    for node in nodes:
        dt = str(node.get("doc_type") or "")
        cf = str(node.get("confidence") or "")
        tags_html = "".join(f"<span class='pill'>#{_esc(t)}</span>" for t in node.get("tags", []))
        sgmo = node.get("sgmo") or {}
        sgmo_lines = "".join(
            f"<div><strong>{_esc(k.title())}:</strong> {_esc(v)}</div>"
            for k, v in sgmo.items()
            if v
        )
        sgmo_html = f"<div class='sgmo-box'>{sgmo_lines}</div>" if sgmo_lines else ""
        srcs = "".join(f"<div class='mono muted'>• {_esc(s)}</div>" for s in node.get("sources", []))
        cards.append(
            f"<article class='card knowledge-card' data-doc-type='{_esc(dt)}' data-confidence='{_esc(cf)}'>"
            f"<div class='card-head'><h3 class='card-title'>{_esc(node.get('title'))}</h3>"
            f"<span class='pill'>{_esc(dt)}</span></div>"
            f"<div class='meta-row'><span class='pill'>{_esc(cf)}</span>{tags_html}</div>"
            f"<p class='summary-text'>{_esc(node.get('summary') or '')}</p>"
            f"{sgmo_html}{srcs}"
            "</article>"
        )
    cards_html = "".join(cards) or "<div class='card'><p class='muted'>등록된 knowledge 노드가 없습니다.</p></div>"
    return (
        "<div class='filter-bar'>"
        "<strong>유형:</strong>"
        "<button class='filter-btn active' data-filter-type='all'>all</button>"
        "<button class='filter-btn' data-filter-type='knowhow'>knowhow</button>"
        "<button class='filter-btn' data-filter-type='concept'>concept</button>"
        "<button class='filter-btn' data-filter-type='entity'>entity</button>"
        "<strong>신뢰도:</strong>"
        "<button class='filter-btn active' data-filter-conf='all'>all</button>"
        "<button class='filter-btn' data-filter-conf='canonical'>canonical</button>"
        "<button class='filter-btn' data-filter-conf='verified'>verified</button>"
        "<button class='filter-btn' data-filter-conf='draft'>draft</button>"
        f"<span class='muted'>표시: <strong id='knowledge-visible-count'>{len(nodes)}</strong> / {len(nodes)}</span>"
        "</div>"
        f"<div class='grid'>{cards_html}</div>"
    )


def _render_assets_tab(detail: dict[str, Any]) -> str:
    assets = detail.get("assets") or []
    cards: list[str] = []
    for idx, item in enumerate(assets):
        fname = str(item.get("filename") or "")
        url = str(item.get("url") or "")
        kind = str(item.get("kind") or "download")
        size_kb = round(int(item.get("size_bytes") or 0) / 1024, 1)
        preview = ""
        actions = f"<a class='btn-sm' href='{_esc(url)}' download='{_esc(fname)}'>다운로드</a>"
        if kind == "image":
            preview = f"<a href='{_esc(url)}' target='_blank' rel='noopener noreferrer'><img class='asset-thumb' src='{_esc(url)}' alt='{_esc(fname)}' loading='lazy'/></a>"
        elif kind == "pdf":
            pid = f"pdf-box-{idx}"
            actions = f"<button class='btn-sm' data-pdf-url='{_esc(url)}' data-pdf-target='{pid}'>PDF 미리보기</button> {actions}"
            preview = f"<div id='{pid}'></div>"
        elif kind == "html":
            hid = f"html-box-{idx}"
            actions = f"<button class='btn-sm' data-html-url='{_esc(url)}' data-html-target='{hid}'>안전 미리보기 (Sandbox)</button> {actions}"
            preview = f"<div id='{hid}'></div>"
        cards.append(
            "<article class='card'>"
            f"<div class='card-head'><h3 class='card-title mono'>{_esc(fname)}</h3><span class='pill'>{_esc(item.get('ext', ''))}</span></div>"
            f"<div class='meta-row'><span>{_esc(item.get('content_type', ''))}</span><span>{_esc(size_kb)} KB</span></div>"
            f"{preview}"
            f"<div class='meta-row'>{actions}</div>"
            "</article>"
        )
    body = "".join(cards) or "<div class='card'><p class='muted'>첨부 원본(_assets/) 파일이 없습니다.</p></div>"
    return f"<div class='grid'>{body}</div>"


def _render_graph_tab() -> str:
    legend_chips = "".join(
        "<span class='legend-item'>"
        f"<span class='swatch {'swatch-dashed' if item['dashed'] else ''}' style='background:{_esc(item['color'])}'></span>"
        f"{_esc(item['label'])}</span>"
        for item in GRAPH_LEGEND
    )
    return (
        "<div class='filter-bar'>"
        "<label><input type='checkbox' id='toggle-legacy'/> legacy 포함</label>"
        "<label><input type='checkbox' id='toggle-assets' checked/> assets 포함</label>"
        "<span id='graph-stats' class='muted'>그래프 탭을 열면 불러옵니다...</span>"
        "</div>"
        f"<div class='legend'>{legend_chips}</div>"
        "<div class='split'>"
        "<div class='graph-wrap'><svg id='graph-svg' class='graph-svg' role='img' aria-label='Knowledge Graph'></svg></div>"
        "<aside class='card' id='graph-detail'><h3 class='card-title'>노드 상세</h3>"
        "<p class='muted'>그래프에서 노드를 클릭하면 제목·유형·신뢰도·태그·요약과 SiYuan 링크가 표시됩니다.</p></aside>"
        "</div>"
    )


def render_project_detail_html(detail: dict[str, Any]) -> str:
    """Render GET /dash/<project> 4-tab interactive project dashboard HTML."""
    proj = str(detail["project"])
    hub_ver = str(detail.get("hub_version") or HUB_VERSION)
    cfg_json = safe_json_for_script({"project": proj})
    lead_bot = str(detail.get("lead_bot") or "").strip()
    lead_pill = f"<span class='pill pill-lead'>lead: {_esc(lead_bot)}</span>" if lead_bot else ""
    host_id = str(detail.get("host_id") or "").strip()
    host_pill = f"<span class='pill'>{_esc(host_id)}</span>" if host_id else ""
    return (
        "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(proj)} — Docs Hub {_esc(hub_ver)}</title><style>{DASHBOARD_CSS}</style></head><body>"
        "<div class='wrap'>"
        "<header class='topbar'>"
        f"<div><div class='muted'><a href='/dash'>← Fleet Overview</a> · Docs Hub {_esc(hub_ver)}</div>"
        f"<h1>{_esc(proj)}</h1></div>"
        "<div class='health-pills'>"
        f"<span class='pill pill-ok'>Docs Hub {_esc(hub_ver)}</span>"
        f"<span class='pill'>{_esc(detail.get('tier', 'project'))}</span>"
        f"{_visibility_pill(str(detail.get('visibility') or 'shared'))}"
        f"{lead_pill}{host_pill}"
        f"{_lint_pill(detail.get('lint') or {})}"
        "</div></header>"
        "<nav class='tabs' role='tablist'>"
        "<button class='tab-btn active' data-tab='overview'>개요 · Overview</button>"
        "<button class='tab-btn' data-tab='akashic'>지식 · Akashic</button>"
        "<button class='tab-btn' data-tab='assets'>첨부 원본 · Assets</button>"
        "<button class='tab-btn' data-tab='graph'>지식 그래프 · Graph</button>"
        f"<button class='tab-btn' data-tab='dispatch'>우체통 · Dispatch ({_esc((detail.get('dispatch') or {}).get('unread_count', 0))})</button>"
        "</nav>"
        f"<section id='panel-overview' class='tab-panel active'>{_render_overview_tab(detail)}</section>"
        f"<section id='panel-akashic' class='tab-panel'>{_render_akashic_tab(detail)}</section>"
        f"<section id='panel-assets' class='tab-panel'>{_render_assets_tab(detail)}</section>"
        f"<section id='panel-graph' class='tab-panel'>{_render_graph_tab()}</section>"
        f"<section id='panel-dispatch' class='tab-panel'>{render_dispatch_tab_html(detail.get('dispatch') or {})}</section>"
        "</div>"
        f"<script id='dash-config' type='application/json'>{cfg_json}</script>"
        f"<script>{DASHBOARD_DETAIL_JS}</script>"
        "</body></html>"
    )
