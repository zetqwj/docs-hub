"""Inline CSS and vanilla JS assets for Owner /dash Dashboard (100% offline, zero CDN)."""

from __future__ import annotations

DASHBOARD_CSS = """
:root { --bg:#f8fafc; --card:#fff; --ink:#0f172a; --muted:#475569; --line:#e2e8f0; --accent:#2563eb; --ok:#15803d; --warn:#b45309; --err:#b91c1c; }
* { box-sizing:border-box; }
body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--ink); line-height:1.5; }
a { color:var(--accent); text-decoration:none; } a:hover { text-decoration:underline; }
.wrap { max-width:1200px; margin:0 auto; padding:16px; }
.topbar { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 18px; margin-bottom:16px; }
.topbar h1 { margin:0; font-size:1.25rem; }
.health-pills,.meta-row,.filter-bar,.legend { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
.health-pills,.meta-row { font-size:.8rem; color:var(--muted); }
.pill { display:inline-flex; align-items:center; gap:5px; padding:3px 9px; border-radius:999px; font-size:.78rem; font-weight:600; background:#e2e8f0; color:#1e293b; }
.pill-ok { background:#dcfce7; color:var(--ok); } .pill-warn { background:#fef3c7; color:var(--warn); } .pill-err { background:#fee2e2; color:var(--err); }
.pill-shared { background:#dbeafe; color:#1d4ed8; } .pill-isolated { background:#fef3c7; color:#92400e; } .pill-full_isolated { background:#fce7f3; color:#9d174d; } .pill-bot { background:#ede9fe; color:#5b21b6; } .pill-lead { background:#e0f2fe; color:#0369a1; } .pill-dispatch { background:#fef3c7; color:#b45309; border:1px solid #f59e0b; }
.collab-row { font-size:.8rem; color:var(--muted); background:#f1f5f9; border-radius:6px; padding:4px 8px; }
.grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(290px,1fr)); gap:14px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; display:flex; flex-direction:column; gap:8px; }
.card-head { display:flex; justify-content:space-between; align-items:flex-start; gap:8px; }
.card-title { margin:0; font-size:1.05rem; font-weight:700; word-break:break-word; }
.metrics { display:grid; grid-template-columns:repeat(2,1fr); gap:6px; font-size:.82rem; background:#f8fafc; border-radius:8px; padding:8px; }
.summary-text { font-size:.86rem; color:var(--muted); margin:0; }
.tabs { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:14px; border-bottom:1px solid var(--line); padding-bottom:10px; }
.tab-btn { border:1px solid var(--line); background:var(--card); color:var(--ink); padding:8px 14px; border-radius:8px; font-size:.9rem; font-weight:600; cursor:pointer; }
.tab-btn.active { background:var(--accent); color:#fff; border-color:var(--accent); }
.tab-panel { display:none; } .tab-panel.active { display:block; }
.filter-bar { margin-bottom:12px; }
.filter-btn { border:1px solid var(--line); background:var(--card); padding:5px 10px; border-radius:999px; font-size:.8rem; cursor:pointer; }
.filter-btn.active { background:#1e293b; color:#fff; border-color:#1e293b; }
.split { display:grid; grid-template-columns:2fr 1fr; gap:14px; }
@media (max-width:820px) { .split { grid-template-columns:1fr; } }
.graph-wrap { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:10px; min-height:460px; overflow:auto; }
.graph-svg { width:100%; height:460px; display:block; background:#fcfdff; border-radius:8px; }
.g-node { cursor:pointer; } .g-node.selected circle { stroke:#0f172a; stroke-width:3; }
.legend { margin:8px 0 12px; font-size:.78rem; }
.legend-item { display:inline-flex; align-items:center; gap:5px; }
.swatch { width:12px; height:12px; border-radius:50%; display:inline-block; }
.swatch-dashed { border:2px dashed #64748b; }
.asset-thumb { width:100%; max-height:180px; object-fit:contain; background:#f1f5f9; border-radius:8px; border:1px solid var(--line); }
.asset-frame { width:100%; height:340px; border:1px solid var(--line); border-radius:8px; margin-top:8px; background:#fff; }
.btn-sm { display:inline-block; border:1px solid var(--line); background:#f8fafc; color:var(--ink); padding:4px 10px; border-radius:6px; font-size:.8rem; cursor:pointer; }
.btn-sm:hover { background:#e2e8f0; text-decoration:none; }
.list-clean { list-style:none; padding:0; margin:0; display:flex; flex-direction:column; gap:6px; }
.sgmo-box { font-size:.82rem; background:#f8fafc; border-radius:8px; padding:8px; display:flex; flex-direction:column; gap:4px; }
.mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:.78rem; word-break:break-all; }
.muted { color:var(--muted); font-size:.85rem; }
"""

DASHBOARD_DETAIL_JS = r"""
(function () {
  const cfgEl = document.getElementById("dash-config");
  if (!cfgEl) { return; }
  const project = (JSON.parse(cfgEl.textContent || "{}")).project || "";
  let graphLoaded = false, activeType = "all", activeConf = "all";

  function switchTab(name) {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === "panel-" + name));
    if (name === "graph" && !graphLoaded) { graphLoaded = true; loadGraph(); }
  }
  document.querySelectorAll(".tab-btn").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));

  function applyKnowledgeFilters() {
    let shown = 0;
    document.querySelectorAll(".knowledge-card").forEach((card) => {
      const ok = (activeType === "all" || card.dataset.docType === activeType) &&
                 (activeConf === "all" || card.dataset.confidence === activeConf);
      card.style.display = ok ? "" : "none";
      if (ok) { shown += 1; }
    });
    const counter = document.getElementById("knowledge-visible-count");
    if (counter) { counter.textContent = String(shown); }
  }
  document.querySelectorAll("[data-filter-type]").forEach((btn) => btn.addEventListener("click", () => {
    activeType = btn.dataset.filterType || "all";
    document.querySelectorAll("[data-filter-type]").forEach((b) => b.classList.toggle("active", b === btn));
    applyKnowledgeFilters();
  }));
  document.querySelectorAll("[data-filter-conf]").forEach((btn) => btn.addEventListener("click", () => {
    activeConf = btn.dataset.filterConf || "all";
    document.querySelectorAll("[data-filter-conf]").forEach((b) => b.classList.toggle("active", b === btn));
    applyKnowledgeFilters();
  }));

  document.querySelectorAll("[data-pdf-url]").forEach((btn) => btn.addEventListener("click", () => {
    const box = document.getElementById(btn.dataset.pdfTarget || "");
    if (!box) { return; }
    if (box.childElementCount > 0) { box.replaceChildren(); btn.textContent = "PDF 미리보기"; return; }
    const obj = document.createElement("object");
    obj.className = "asset-frame"; obj.type = "application/pdf"; obj.data = btn.dataset.pdfUrl || "";
    box.appendChild(obj); btn.textContent = "미리보기 닫기";
  }));

  document.querySelectorAll("[data-html-url]").forEach((btn) => btn.addEventListener("click", async () => {
    const box = document.getElementById(btn.dataset.htmlTarget || "");
    if (!box) { return; }
    if (box.childElementCount > 0) { box.replaceChildren(); btn.textContent = "안전 미리보기 (Sandbox)"; return; }
    try {
      const res = await fetch(btn.dataset.htmlUrl || "", { credentials: "same-origin" });
      if (!res.ok) { throw new Error("HTTP " + res.status); }
      const iframe = document.createElement("iframe");
      iframe.className = "asset-frame"; iframe.setAttribute("sandbox", ""); iframe.srcdoc = await res.text();
      box.appendChild(iframe); btn.textContent = "미리보기 닫기";
    } catch (_err) {
      const p = document.createElement("p"); p.className = "muted"; p.textContent = "HTML 미리보기를 불러오지 못했습니다.";
      box.appendChild(p);
    }
  }));

  function layoutNodes(nodes, width, height) {
    const pos = {}, n = nodes.length, cx = width / 2, cy = height / 2, r = Math.max(85, Math.min(width, height) * 0.36);
    nodes.forEach((node, idx) => {
      const a = (2 * Math.PI * idx) / (n || 1) - Math.PI / 2;
      const ring = (node.doc_type === "guide") ? 0.45 : (node.doc_type === "asset" ? 1.0 : 0.78);
      pos[node.id] = { x: cx + Math.cos(a) * r * ring, y: cy + Math.sin(a) * r * ring };
    });
    return pos;
  }

  function addLink(parent, href, label) {
    const a = document.createElement("a");
    a.className = "btn-sm"; a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer"; a.textContent = label;
    parent.appendChild(a);
  }

  function renderNodeDetail(node) {
    const panel = document.getElementById("graph-detail");
    if (!panel) { return; }
    panel.replaceChildren();
    const h = document.createElement("h3"); h.className = "card-title"; h.textContent = node.label || node.id;
    panel.appendChild(h);
    const badges = document.createElement("div"); badges.className = "meta-row";
    [node.doc_type, node.lifecycle, node.confidence].filter(Boolean).forEach((v) => {
      const s = document.createElement("span"); s.className = "pill"; s.textContent = v; badges.appendChild(s);
    });
    panel.appendChild(badges);
    const p = document.createElement("p"); p.className = "summary-text"; p.textContent = node.summary || "(요약 없음)";
    panel.appendChild(p);
    if (Array.isArray(node.tags) && node.tags.length > 0) {
      const tg = document.createElement("div"); tg.className = "meta-row";
      node.tags.forEach((t) => { const c = document.createElement("span"); c.className = "pill"; c.textContent = "#" + t; tg.appendChild(c); });
      panel.appendChild(tg);
    }
    const refEl = document.createElement("div"); refEl.className = "mono muted"; refEl.textContent = node.canonical_ref || node.id;
    panel.appendChild(refEl);
    if (node.siyuan_doc_id) { addLink(panel, "/?id=" + encodeURIComponent(node.siyuan_doc_id), "SiYuan에서 열기"); }
    if (node.asset_url) { addLink(panel, node.asset_url, "원본 파일 열기"); }
  }

  function renderGraphSvg(data) {
    const svg = document.getElementById("graph-svg"), stats = document.getElementById("graph-stats");
    if (!svg) { return; }
    svg.replaceChildren();
    const nodes = data.nodes || [], edges = data.edges || [], width = 760, height = 460, ns = "http://www.w3.org/2000/svg";
    if (stats) { stats.textContent = "Nodes: " + nodes.length + " · Edges: " + edges.length; }
    svg.setAttribute("viewBox", "0 0 " + width + " " + height);
    const pos = layoutNodes(nodes, width, height);
    edges.forEach((e) => {
      const a = pos[e.source], b = pos[e.target];
      if (!a || !b) { return; }
      const line = document.createElementNS(ns, "line");
      line.setAttribute("x1", String(a.x)); line.setAttribute("y1", String(a.y));
      line.setAttribute("x2", String(b.x)); line.setAttribute("y2", String(b.y));
      line.setAttribute("stroke", e.kind === "asset" ? "#db2777" : "#94a3b8"); line.setAttribute("stroke-width", "1.5");
      if (e.kind === "asset") { line.setAttribute("stroke-dasharray", "4 3"); }
      svg.appendChild(line);
    });
    nodes.forEach((node) => {
      const pt = pos[node.id], g = document.createElementNS(ns, "g");
      g.setAttribute("class", "g-node"); g.setAttribute("transform", "translate(" + pt.x + "," + pt.y + ")");
      const circle = document.createElementNS(ns, "circle");
      circle.setAttribute("r", node.doc_type === "asset" ? "11" : "14");
      circle.setAttribute("fill", node.color || "#0284C7");
      circle.setAttribute("stroke", node.dashed ? "#475569" : "#ffffff"); circle.setAttribute("stroke-width", "2");
      if (node.dashed) { circle.setAttribute("stroke-dasharray", "4 3"); }
      g.appendChild(circle);
      const label = document.createElementNS(ns, "text");
      label.setAttribute("y", "26"); label.setAttribute("text-anchor", "middle"); label.setAttribute("font-size", "10"); label.setAttribute("fill", "#1e293b");
      const raw = String(node.label || node.id);
      label.textContent = raw.length > 22 ? raw.slice(0, 21) + "…" : raw;
      g.appendChild(label);
      g.addEventListener("click", () => {
        svg.querySelectorAll(".g-node.selected").forEach((el) => el.classList.remove("selected"));
        g.classList.add("selected"); renderNodeDetail(node);
      });
      svg.appendChild(g);
    });
  }

  async function loadGraph() {
    const leg = document.getElementById("toggle-legacy"), ast = document.getElementById("toggle-assets");
    const qs = new URLSearchParams({
      include_legacy: leg && leg.checked ? "1" : "0",
      include_assets: !ast || ast.checked ? "1" : "0"
    });
    try {
      const res = await fetch("/dash/api/projects/" + encodeURIComponent(project) + "/graph?" + qs.toString(), { credentials: "same-origin" });
      const payload = await res.json();
      if (payload && payload.ok && payload.data) { renderGraphSvg(payload.data); }
    } catch (_err) {
      const stats = document.getElementById("graph-stats");
      if (stats) { stats.textContent = "그래프를 불러오지 못했습니다."; }
    }
  }
  ["toggle-legacy", "toggle-assets"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) { el.addEventListener("change", () => loadGraph()); }
  });
})();
"""
