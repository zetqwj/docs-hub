"""Offline interactive client JS for docs-wiki 4-tab UI (passes node --check)."""

from __future__ import annotations

WIKI_JS = r"""
(function () {
  let expired = false;
  function invalidate() {
    expired = true;
    document.title = "docs-wiki";
    const link = document.createElement("a");
    link.href = "/dash/wiki";
    link.textContent = "문서나 접근 권한이 변경되었습니다. 목록에서 다시 열어 주세요.";
    document.body.replaceChildren(link);
  }
  window.addEventListener("pageshow", ev => { if (ev.persisted) location.reload(); });
  const root = document.documentElement;
  let savedTheme;
  try { savedTheme = localStorage.getItem("docs-wiki-theme"); } catch {}
  if (savedTheme === "dark" || savedTheme === "light") { root.setAttribute("data-theme", savedTheme); }
  const themeBtn = document.getElementById("zw-theme-toggle");
  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      root.setAttribute("data-theme", next);
      try { localStorage.setItem("docs-wiki-theme", next); } catch {}
    });
  }

  const more = document.getElementById("zw-more");
  if (more) {
    more.addEventListener("click", () => {
      const expanded = document.getElementById("zw-recent").classList.toggle("expanded");
      more.setAttribute("aria-expanded", String(expanded));
      more.textContent = expanded ? "접기" : "더보기";
    });
  }

  const searchInput = document.getElementById("zw-search");
  const searchPop = document.getElementById("zw-search-pop");
  if (searchInput && searchPop) {
    let timer = null;
    searchInput.addEventListener("input", () => {
      clearTimeout(timer);
      const q = searchInput.value.trim();
      if (!q) { searchPop.classList.remove("open"); searchPop.replaceChildren(); return; }
      timer = setTimeout(async () => {
        try {
          const res = await fetch("/dash/wiki/api/search?q=" + encodeURIComponent(q), { credentials: "same-origin" });
          if ([401,403,404].includes(res.status)) return invalidate();
          const payload = await res.json();
          const rows = (payload && payload.ok && payload.data && payload.data.results) || [];
          if (searchInput.value.trim() !== q) return;
          searchPop.replaceChildren();
          if (rows.length === 0) {
            const empty = document.createElement("div");
            empty.className = "zw-search-item muted";
            empty.textContent = "검색 결과가 없습니다.";
            searchPop.appendChild(empty);
          } else {
            rows.forEach((r) => {
              const a = document.createElement("a");
              a.className = "zw-search-item";
              a.href = "/dash/wiki/" + encodeURIComponent(r.category) + "/" + encodeURIComponent(r.slug);
              const strong = document.createElement("strong");
              strong.textContent = String(r.title || r.slug);
              const sub = document.createElement("div");
              sub.className = "muted mono";
              sub.textContent = r.category + "/" + r.slug;
              a.appendChild(strong); a.appendChild(sub);
              searchPop.appendChild(a);
            });
          }
          searchPop.classList.add("open");
        } catch (_e) { searchPop.classList.remove("open"); }
      }, 180);
    });
    document.addEventListener("click", (ev) => {
      if (!searchPop.contains(ev.target) && ev.target !== searchInput) { searchPop.classList.remove("open"); }
    });
  }

  const fnPopup = document.getElementById("zw-fn-popup");
  if (fnPopup) {
    function showFn(btn) {
      const note = btn.dataset.fnText || "";
      fnPopup.replaceChildren(document.createTextNode("[" + (btn.dataset.fnId || "") + "] "));
      fnPopup.appendChild(document.createTextNode(note));
      fnPopup.classList.add("open");
      const rect = btn.getBoundingClientRect();
      const x = Math.min(window.innerWidth - fnPopup.offsetWidth - 12, rect.left);
      const below = rect.bottom + 8;
      const y = below + fnPopup.offsetHeight + 12 <= window.innerHeight ? below : rect.top - fnPopup.offsetHeight - 8;
      fnPopup.style.left = Math.max(12, x) + "px";
      fnPopup.style.top = Math.max(12, y) + "px";
    }
    fnPopup.addEventListener("click", (e) => e.stopPropagation());
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { fnPopup.classList.remove("open"); }
    });
    document.querySelectorAll(".fn-btn").forEach((btn) => {
      btn.addEventListener("click", (e) => { e.stopPropagation(); showFn(btn); });
      btn.addEventListener("mouseenter", () => showFn(btn));
    });
    document.addEventListener("click", () => fnPopup.classList.remove("open"));
  }

  document.querySelectorAll(".zw-toc a").forEach(link => link.addEventListener("click", () => {
    const section = document.querySelector(link.hash);
    if (section) section.open = true;
  }));
  searchInput?.addEventListener("keydown", ev => {
    if (ev.key === "Escape") searchPop.classList.remove("open");
  });

  const cfgEl = document.getElementById("zw-page-config");
  if (!cfgEl) { return; }
  const cfg = cfgEl.dataset;
  const apiBase = "/dash/wiki/api/pages/" + encodeURIComponent(cfg.category) + "/" + encodeURIComponent(cfg.slug);
  const notice = document.getElementById("zw-notice");
  async function request(path, data) {
    notice.textContent = "";
    const opts = {credentials: "same-origin", headers: {"X-Wiki-Revision": cfg.revision}};
    if (data) {
      opts.method = "POST";
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(data);
    }
    try {
      const res = await fetch(apiBase + path, opts);
      if ([401,403,404,409].includes(res.status)) {
        invalidate();
        return null;
      }
      if (res.status === 400) {
        notice.textContent = "입력 길이와 민감한 내용이 포함되어 있는지 확인하세요.";
        return null;
      }
      if (!res.ok) throw Error();
      const result = await res.json();
      return expired ? null : result.data;
    } catch {
      notice.textContent = "요청을 완료할 수 없습니다. 새로고침 후 다시 시도하세요.";
      return null;
    }
  }

  function renderDiscussions(threads) {
    const host = document.getElementById("zw-discuss-list");
    if (!host) { return; }
    document.getElementById("zw-thread-count").textContent = threads.length;
    host.replaceChildren();
    if (!threads || threads.length === 0) {
      const p = document.createElement("p"); p.className = "muted";
      p.textContent = "열린 토론이 없습니다. 새 토론을 시작해 보세요.";
      host.appendChild(p); return;
    }
    threads.forEach((th) => {
      const box = document.createElement("div"); box.className = "zw-thread";
      const head = document.createElement("div");
      const badge = document.createElement("span");
      badge.className = "zw-status " + (th.status === "resolved" ? "zw-closed" : "zw-open");
      badge.textContent = th.status === "resolved" ? "합의완료" : "열림";
      const title = document.createElement("strong");
      title.textContent = " [" + th.thread_id + "] " + th.title + " ";
      head.appendChild(badge); head.appendChild(title); box.appendChild(head);
      (th.messages || []).forEach((m) => {
        const md = document.createElement("div"); md.className = "zw-msg";
        const meta = document.createElement("div"); meta.className = "muted mono";
        meta.textContent = String(m.created_at || "").replace("T", " ").slice(0, 19) + " UTC";
        const body = document.createElement("div"); body.textContent = m.body;
        md.appendChild(meta); md.appendChild(body); box.appendChild(md);
      });
      if (th.status === "resolved") { host.appendChild(box); return; }
      const form = document.createElement("form"); form.className = "zw-form";
      const ta = document.createElement("textarea"); ta.className = "zw-textarea"; ta.rows = 2; ta.placeholder = "답글 작성...";
      const row = document.createElement("div"); row.style.display = "flex"; row.style.gap = "8px"; row.style.alignItems = "center";
      const chkLbl = document.createElement("label");
      const chk = document.createElement("input"); chk.type = "checkbox";
      chkLbl.appendChild(chk); chkLbl.appendChild(document.createTextNode(" 합의완료로 닫기"));
      const btn = document.createElement("button"); btn.type = "submit"; btn.className = "zw-btn zw-btn-brand"; btn.textContent = "답글 등록";
      row.appendChild(chkLbl); row.appendChild(btn); form.appendChild(ta); form.appendChild(row);
      form.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        if (!ta.value.trim()) { return; }
        btn.disabled = true;
        const ok = await request("/discussions/" + th.thread_id + "/reply",
          {body: ta.value.trim(), resolve: chk.checked});
        btn.disabled = false;
        if (ok) loadDiscussions();
      });
      box.appendChild(form); host.appendChild(box);
    });
  }

  async function loadDiscussions() {
    const data = await request("/discussions");
    if (data) renderDiscussions(data.threads);
  }

  async function loadHistory() {
    const tbody = document.getElementById("zw-history-tbody");
    const diffBox = document.getElementById("zw-diff-view");
    if (!tbody) { return; }
    tbody.replaceChildren();
    diffBox.textContent = "버전 번호를 누르면 직전 편찬본과의 차이를 볼 수 있습니다.";
    const data = await request("/history");
    if (!data) return;
    const versions = data.versions;
    tbody.replaceChildren();
    if (versions.length === 0) {
      const tr = document.createElement("tr"); const td = document.createElement("td");
      td.colSpan = 4; td.className = "muted"; td.textContent = "편찬 이력이 없습니다.";
      tr.appendChild(td); tbody.appendChild(tr); return;
    }
    versions.forEach((c) => {
      const tr = document.createElement("tr");
      const vals = ["#" + c.id, String(c.date || "").replace("T", " ").slice(0, 19), c.mode, c.subject];
      vals.forEach((v, idx) => {
        const td = document.createElement("td");
        if (idx === 0) {
          const btn = document.createElement("button"); btn.type = "button"; btn.className = "zw-btn mono";
          btn.textContent = v;
          btn.addEventListener("click", async () => {
            if (!diffBox) { return; }
            diffBox.textContent = "불러오는 중...";
            const d = await request("/history/" + c.id);
            diffBox.textContent = d?.diff || "차이를 불러오지 못했습니다.";
          });
          td.appendChild(btn);
        } else { td.textContent = v; }
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
  }

  async function loadAccess() {
    const tbody = document.getElementById("zw-access-tbody");
    if (!tbody) { return; }
    tbody.replaceChildren();
    const data = await request("/access");
    if (!data) return;
    const entries = data.entries;
    tbody.replaceChildren();
    if (entries.length === 0) {
      const tr = document.createElement("tr"); const td = document.createElement("td");
      td.colSpan = 2; td.className = "muted";
      td.textContent = data.enabled ? "열람 이력이 없습니다." : "현재 열람 통계가 꺼져 있습니다.";
      tr.appendChild(td); tbody.appendChild(tr); return;
    }
    entries.forEach((e) => {
      const tr = document.createElement("tr");
      [e.day, e.views].forEach((v) => {
        const td = document.createElement("td"); td.textContent = String(v || ""); tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
  }

  const newForm = document.getElementById("zw-new-thread-form");
  if (newForm) {
    newForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const titleEl = document.getElementById("zw-thread-title");
      const bodyEl = document.getElementById("zw-thread-body");
      if (!titleEl || !bodyEl || !titleEl.value.trim() || !bodyEl.value.trim()) { return; }
      const btn = newForm.querySelector("button");
      btn.disabled = true;
      const ok = await request("/discussions", {title: titleEl.value.trim(), body: bodyEl.value.trim()});
      btn.disabled = false;
      if (!ok) return;
      titleEl.value = ""; bodyEl.value = "";
      loadDiscussions();
    });
  }

  document.querySelectorAll(".zw-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      notice.textContent = "";
      const tab = btn.dataset.tab;
      document.querySelectorAll(".zw-tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
      document.querySelectorAll(".zw-panel").forEach((p) => p.classList.toggle("active", p.dataset.panel === tab));
      if (tab === "discuss") { loadDiscussions(); }
      if (tab === "history") { loadHistory(); }
      if (tab === "access") { loadAccess(); }
    });
  });
})();
"""
