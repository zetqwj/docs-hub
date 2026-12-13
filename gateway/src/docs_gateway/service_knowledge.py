"""Gateway tool handlers for knowledge_map and knowhow_search."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from docs_gateway.core.auth import Principal
from docs_gateway.core.knowledge import (
    GLOBAL_KNOWLEDGE_ROOT,
    extract_h2_sections,
    is_knowledge_map_path,
    render_knowledge_map,
)
from docs_gateway.guards.base import GuardRequest

if TYPE_CHECKING:
    from docs_gateway.service import DocsGatewayService, ServiceResponse

_CONFIDENCE_BOOST = {"canonical": 3, "verified": 2, "draft": 1}


def _as_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(v).strip() for v in val if str(v).strip()]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return []


def _resolve_knowledge_root_for_target(
    svc: DocsGatewayService, principal: Principal, raw_target: str
) -> tuple[str, str] | None:
    target = raw_target.strip().strip("/")
    if not target:
        if principal.tier in ("bot", "infra", "owner") or not principal.project:
            return "_shared", GLOBAL_KNOWLEDGE_ROOT
        target = principal.project
    if target in ("_shared", GLOBAL_KNOWLEDGE_ROOT):
        return "_shared", GLOBAL_KNOWLEDGE_ROOT
    rec = svc.registry.get(target) or svc.registry.resolve_project_for_path(target)
    if rec is None:
        return None
    return rec.project, f"{rec.normalized_root()}/knowledge"


def handle_knowledge_map(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    raw_target = str(payload.get("target") or payload.get("project") or "")
    resolved = _resolve_knowledge_root_for_target(svc, principal, raw_target)
    if resolved is None:
        return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown target: {raw_target}")
    eff_target, scope_root = resolved
    map_rel = f"{scope_root}/KNOWLEDGE_MAP.md"

    decision = svc.guard_chain.evaluate(
        GuardRequest(
            action="knowledge_map",
            principal=principal,
            target=eff_target,
            rel_path=map_rel,
            payload=payload,
        ),
        svc.make_ctx(),
    )
    if not decision.allow:
        return ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )

    exists = svc.storage.exists(map_rel)
    if exists:
        doc = svc.storage.read_document(map_rel)
    else:
        doc = render_knowledge_map(svc.storage, svc.registry, scope_root, clock=svc.clock, write=False)
    return ServiceResponse(
        200,
        True,
        {
            "target": eff_target,
            "scope_root": scope_root,
            "rel_path": doc.rel_path,
            "exists": exists,
            "meta": doc.meta,
            "body": doc.body,
            "raw": doc.raw,
            "sha256": doc.sha256,
        },
    )


def _score_node(
    query_tokens: list[str], title: str, tags: list[str], summary: str, sections: dict[str, str], body: str, confidence: str
) -> int:
    if not query_tokens:
        return _CONFIDENCE_BOOST.get(confidence, 0)
    title_l = title.lower()
    tags_l = " ".join(tags).lower()
    summary_l = summary.lower()
    sgmo_l = "\n".join(
        val for heading, val in sections.items()
        if any(heading.startswith(k) for k in ("situation", "goal", "method", "outcome"))
    ).lower()
    body_l = body.lower()
    score = 0
    for tok in query_tokens:
        matched = False
        if tok in title_l:
            score += 5
            matched = True
        if tok in tags_l:
            score += 4
            matched = True
        if tok in summary_l or tok in sgmo_l:
            score += 3
            matched = True
        if tok in body_l:
            score += 1
            matched = True
        if not matched:
            return -1
    return score + _CONFIDENCE_BOOST.get(confidence, 0)


def _match_knowledge_doc(
    svc: DocsGatewayService,
    rel: str,
    *,
    vis: Any,
    include_legacy: bool,
    want_type: str,
    want_conf: str,
    want_tag: str,
    query_tokens: list[str],
) -> dict[str, Any] | None:
    if is_knowledge_map_path(rel):
        return None
    doc = svc.storage.read_document(rel)
    meta = doc.meta
    is_leg = "/legacy/" in f"/{rel}" or str(meta.get("lifecycle", "")).strip().lower() == "legacy"
    if is_leg and not include_legacy:
        return None
    if not vis(rel, meta):
        return None
    doc_type = str(meta.get("doc_type") or "").strip().lower()
    confidence = str(meta.get("confidence") or "").strip().lower()
    tags = _as_str_list(meta.get("tags")) or _as_str_list(meta.get("pattern_tags"))
    if want_type and doc_type != want_type:
        return None
    if want_conf and confidence != want_conf:
        return None
    if want_tag and want_tag not in {t.lower() for t in tags}:
        return None
    title = next((ln.lstrip("# ").strip() for ln in doc.body.splitlines() if ln.startswith("#")), rel)
    summary = str(meta.get("summary") or "").strip()
    score = _score_node(query_tokens, title, tags, summary, extract_h2_sections(doc.body), doc.body, confidence)
    if score < 0:
        return None
    return {
        "rel_path": rel,
        "canonical_ref": f"wiki://{rel[:-3]}",
        "project": str(meta.get("project") or "_shared"),
        "doc_type": doc_type,
        "confidence": confidence,
        "tags": tags,
        "title": title,
        "summary": summary,
        "sources": _as_str_list(meta.get("sources")),
        "updated": str(meta.get("updated") or ""),
        "score": score,
    }


def handle_knowhow_search(
    svc: DocsGatewayService, principal: Principal, payload: dict[str, Any]
) -> ServiceResponse:
    from docs_gateway.service import ServiceResponse

    target = str(payload.get("target") or payload.get("project") or "").strip()
    ctx = svc.make_ctx()
    decision = svc.guard_chain.evaluate(
        GuardRequest(action="knowhow_search", principal=principal, target=target, payload=payload),
        ctx,
    )
    if not decision.allow:
        return ServiceResponse(
            decision.status_code, False, error_code=decision.code, message=decision.message, extra=decision.extra
        )

    include_legacy = (
        bool(ctx.extra["include_legacy"])
        if ctx.extra.get("legacy_filter_enforced")
        else bool(payload.get("include_legacy", False))
    )
    include_archive = (
        bool(ctx.extra["include_archive"])
        if ctx.extra.get("legacy_filter_enforced")
        else bool(payload.get("include_archive", False))
    )
    scope_roots: list[str] = []
    if target:
        resolved = _resolve_knowledge_root_for_target(svc, principal, target)
        if resolved is None:
            return ServiceResponse(404, False, error_code="NOT_FOUND", message=f"Unknown target: {target}")
        rec = svc.registry.get(resolved[0])
        if rec is None or include_archive or (rec.lifecycle != "retired" and not rec.normalized_root().startswith("_archive")):
            scope_roots.append(resolved[1])
    else:
        scope_roots.append(GLOBAL_KNOWLEDGE_ROOT)
        for rec in svc.registry.all_projects():
            if not include_archive and (rec.lifecycle == "retired" or rec.normalized_root().startswith("_archive")):
                continue
            scope_roots.append(f"{rec.normalized_root()}/knowledge")

    want_type = str(payload.get("doc_type") or "").strip().lower()
    want_conf = str(payload.get("confidence") or "").strip().lower()
    want_tag = str(payload.get("tag") or "").strip().lower()
    query_tokens = [tok.lower() for tok in str(payload.get("query") or "").split() if tok.strip()]
    limit = max(1, min(int(payload.get("limit", 20)), 100))

    vis = svc.visibility_filter(principal)
    hits: list[dict[str, Any]] = []
    for root in scope_roots:
        for rel in svc.storage.list_files(root, suffix=".md"):
            hit = _match_knowledge_doc(
                svc, rel, vis=vis, include_legacy=include_legacy,
                want_type=want_type, want_conf=want_conf, want_tag=want_tag, query_tokens=query_tokens,
            )
            if hit is not None:
                hits.append(hit)

    hits.sort(key=lambda item: (-int(item["score"]), str(item["rel_path"])))
    trimmed = hits[:limit]
    return ServiceResponse(200, True, {"count": len(trimmed), "results": trimmed})
