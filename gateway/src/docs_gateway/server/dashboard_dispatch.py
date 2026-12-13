"""Owner /dash Dispatch Mailbox data builders and XSS-hardened HTML renderer."""

from __future__ import annotations

import html
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from docs_gateway.core.dispatch_store import iter_all_dispatches
from docs_gateway.core.registry import ProjectRecord

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def count_unread_dispatches_by_project(service: DocsGatewayService) -> dict[str, int]:
    """Return {target_project: unread_count} in a single scan for /dash fleet overview."""
    counts: dict[str, int] = {}
    for _, item in iter_all_dispatches(service.storage, service.registry):
        if item["status"] == "unread":
            tgt = item["target_project"]
            counts[tgt] = counts.get(tgt, 0) + 1
    return counts


def _describe_ref(service: DocsGatewayService, uri: str) -> dict[str, str]:
    if uri.startswith("wiki-asset://"):
        parts = uri[len("wiki-asset://"):].split("/", 1)
        if len(parts) == 2 and parts[0] and parts[1]:
            proj, fname = parts
            return {
                "uri": uri,
                "kind": "asset",
                "href": f"/dash/api/projects/{quote(proj, safe='')}/assets/{quote(fname, safe='')}",
            }
    if uri.startswith("wiki://"):
        rel = uri[len("wiki://"):].split("#", 1)[0].strip("/")
        rec = service.registry.resolve_project_for_path(rel)
        href = f"/dash/{quote(rec.project, safe='')}" if rec is not None else "/dash"
        return {"uri": uri, "kind": "wiki", "href": href}
    return {"uri": uri, "kind": "other", "href": ""}


def _enrich_message(service: DocsGatewayService, item: dict[str, Any]) -> dict[str, Any]:
    ref_links = [_describe_ref(service, uri) for uri in item.get("refs", [])]
    ack_ref_link = _describe_ref(service, item["ack_ref"]) if item.get("ack_ref") else None
    return {**item, "ref_links": ref_links, "ack_ref_link": ack_ref_link}


def build_project_dispatch_payload(service: DocsGatewayService, rec: ProjectRecord) -> dict[str, Any]:
    """Build owner-only dispatch summary payload for GET /dash/api/projects/<project>/dispatch."""
    inbox: list[dict[str, Any]] = []
    outbox: list[dict[str, Any]] = []
    for _, item in iter_all_dispatches(service.storage, service.registry):
        if item["target_project"] == rec.project:
            inbox.append(_enrich_message(service, item))
        if item["sender_project"] == rec.project:
            outbox.append(_enrich_message(service, item))
    unread = [m for m in inbox if m["status"] == "unread"]
    checked = [m for m in inbox if m["status"] == "checked"]
    return {
        "project": rec.project,
        "unread_count": len(unread),
        "checked_count": len(checked),
        "inbox": [*unread, *checked[:25]],
        "outbox": outbox[:25],
    }


def _render_ref_chips(links: list[dict[str, str]]) -> str:
    chips: list[str] = []
    for lk in links:
        uri = lk.get("uri", "")
        href = lk.get("href", "")
        if href:
            target_attr = " target='_blank' rel='noopener noreferrer'" if lk.get("kind") == "asset" else ""
            chips.append(f"<a class='btn-sm mono' href='{_esc(href)}'{target_attr}>{_esc(uri)}</a>")
        else:
            chips.append(f"<span class='pill mono'>{_esc(uri)}</span>")
    return f"<div class='meta-row'>{''.join(chips)}</div>" if chips else ""


def _render_dispatch_card(msg: dict[str, Any], direction: str) -> str:
    status = str(msg.get("status") or "unread")
    st_pill = "<span class='pill pill-dispatch'>unread</span>" if status == "unread" else "<span class='pill pill-ok'>checked</span>"
    kind_pill = f"<span class='pill'>{_esc(msg.get('kind', 'handoff'))}</span>"
    route_lbl = f"{msg.get('sender_project', '')} ──▶ {msg.get('target_project', '')}"
    ack_html = ""
    if status == "checked":
        note = str(msg.get("ack_note") or "")
        ack_ref = msg.get("ack_ref_link")
        ref_part = f" · <a class='mono' href='{_esc(ack_ref['href'])}'>{_esc(ack_ref['uri'])}</a>" if isinstance(ack_ref, dict) and ack_ref.get("href") else ""
        ack_html = (
            f"<div class='sgmo-box'><div><strong>Checked by:</strong> {_esc(msg.get('checked_by') or '-')} "
            f"({_esc(msg.get('checked_at') or '-')})</div>"
            f"{f'<div><strong>Note:</strong> {_esc(note)}</div>' if note else ''}"
            f"{f'<div><strong>Ack Ref:</strong>{ref_part}</div>' if ref_part else ''}</div>"
        )
    return (
        "<article class='card'>"
        f"<div class='card-head'><h3 class='card-title'>{_esc(msg.get('title'))}</h3>{st_pill}</div>"
        f"<div class='meta-row'><span class='pill'>{_esc(direction)}</span>{kind_pill}"
        f"<span class='mono muted'>{_esc(route_lbl)}</span>"
        f"<span class='mono muted'>{_esc(msg.get('created_at', ''))}</span></div>"
        f"<div class='mono muted'>id: {_esc(msg.get('msg_id', ''))}</div>"
        f"<p class='summary-text'>{_esc(str(msg.get('body') or '')[:320])}</p>"
        f"{_render_ref_chips(msg.get('ref_links') or [])}"
        f"{ack_html}"
        "</article>"
    )


def render_dispatch_tab_html(dispatch_data: dict[str, Any]) -> str:
    """Render XSS-hardened Dispatch Mailbox tab for GET /dash/<project>."""
    inbox = dispatch_data.get("inbox") or []
    outbox = dispatch_data.get("outbox") or []
    inbox_cards = "".join(_render_dispatch_card(m, "inbox") for m in inbox)
    outbox_cards = "".join(_render_dispatch_card(m, "outbox") for m in outbox)
    if not inbox_cards:
        inbox_cards = "<div class='card'><p class='muted'>수신함(Inbox) 메시지가 없습니다.</p></div>"
    if not outbox_cards:
        outbox_cards = "<div class='card'><p class='muted'>발신함(Outbox) 메시지가 없습니다.</p></div>"
    return (
        f"<div class='meta-row' style='margin-bottom:10px'>"
        f"<span class='pill pill-dispatch'>Unread: {_esc(dispatch_data.get('unread_count', 0))}</span>"
        f"<span class='pill pill-ok'>Checked: {_esc(dispatch_data.get('checked_count', 0))}</span>"
        f"<span class='pill'>Outbox: {_esc(len(outbox))}</span></div>"
        f"<h3>수신함 (Inbox)</h3><div class='grid'>{inbox_cards}</div>"
        f"<h3 style='margin-top:16px'>발신함 (Outbox)</h3><div class='grid'>{outbox_cards}</div>"
    )
