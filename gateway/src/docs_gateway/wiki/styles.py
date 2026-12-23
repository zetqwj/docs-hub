"""Offline docs-wiki styles (light/dark theme + mobile responsive) for docs-wiki UI."""

from __future__ import annotations

WIKI_CSS = r"""
:root {
  --bg: #f6f7f9; --surface: #ffffff; --surface-2: #f0f3f7; --text: #1c2430; --muted: #5a6577;
  --line: #d9e0ea; --brand: #008275; --brand-dark: #00665c; --link-blue: #0275d8; --link-red: #d93025;
  --ok-bg: #e6f6ec; --ok-fg: #137333;
  --warn-bg: #fef3c7; --warn-fg: #92400e; --err-bg: #fde8e8; --err-fg: #9b1c1c;
}
[data-theme="dark"] {
  --bg: #14181f; --surface: #1c222d; --surface-2: #242c3a; --text: #e6edf3; --muted: #9aa7b8;
  --line: #313b4d; --brand: #17a398; --brand-dark: #12857c; --link-blue: #58a6ff; --link-red: #ff6b6b;
  --ok-bg: #133524; --ok-fg: #9ae7b7;
  --warn-bg: #3f2b0d; --warn-fg: #fcd34d; --err-bg: #45161b; --err-fg: #fca5a5;
}
* { box-sizing: border-box; }
body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", sans-serif; background: var(--bg); color: var(--text); line-height: 1.65; }
a { color: var(--link-blue); text-decoration: none; }
a:hover { text-decoration: underline; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, monospace; font-size: 0.85em; }
.muted { color: var(--muted); }
.zw-credit { text-align:center; padding:0 14px 20px; color:var(--muted); font-size:.78rem; }
.zw-credit strong { font-weight:600; }
.zw-header { background: var(--brand); color: #fff; padding: 10px 16px; position: sticky; top: 0; z-index: 40; box-shadow: 0 1px 4px rgba(0,0,0,.15); }
.zw-header-in { max-width: 1392px; margin: 0 auto; display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; }
.zw-brand-group { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.zw-brand { font-size: 1.25rem; font-weight: 800; color: #fff; letter-spacing: -.02em; }
.zw-brand:hover { text-decoration: none; opacity: .92; }
.zw-tools { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.zw-search-wrap { position: relative; }
.zw-search { padding: 6px 10px; border-radius: 6px; border: 1px solid rgba(255,255,255,.35); background: rgba(255,255,255,.15); color: #fff; width: 220px; font-size: .9rem; }
.zw-search::placeholder { color: rgba(255,255,255,.8); }
.zw-search-pop { position: absolute; right: 0; top: 36px; width: 320px; max-height: 320px; overflow-y: auto; background: var(--surface); color: var(--text); border: 1px solid var(--line); border-radius: 8px; box-shadow: 0 8px 24px rgba(0,0,0,.22); display: none; z-index: 60; }
.zw-search-pop.open { display: block; }
.zw-search-item { display: block; padding: 8px 12px; border-bottom: 1px solid var(--line); color: var(--text); }
.zw-search-item:hover { background: var(--surface-2); text-decoration: none; }
.zw-btn { background: var(--surface-2); color: var(--text); border: 1px solid var(--line); padding: 5px 11px; border-radius: 6px; cursor: pointer; font-size: .85rem; }
.zw-btn-brand { background: var(--brand); color: #fff; border-color: var(--brand-dark); }
.zw-header .zw-btn { background: rgba(255,255,255,.16); color: #fff; border-color: rgba(255,255,255,.35); }
.zw-shell { max-width: 1392px; margin: 16px auto; padding: 0 14px; display: grid; grid-template-columns: minmax(0, 1fr) clamp(358px, 31vw, 448px); gap: 16px; align-items: start; }
.zw-main, .zw-side { overflow-wrap: anywhere; }
.zw-main { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 20px; min-width: 0; }
.zw-side { display: flex; flex-direction: column; gap: 12px; }
.zw-side-card { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 14px; }
.zw-side-card h3 { margin: 0 0 10px; font-size: .95rem; border-bottom: 2px solid var(--brand); padding-bottom: 5px; }
.zw-side-list { list-style: none; padding: 0; margin: 0; font-size: .86rem; }
.zw-side-list li { padding: 5px 0; border-bottom: 1px solid var(--line); display: flex; justify-content: space-between; gap: 6px; }
.zw-side-list li:last-child { border-bottom: 0; }
.zw-title-row { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 10px; border-bottom: 1px solid var(--line); padding-bottom: 10px; margin-bottom: 12px; }
.zw-title-row h1 { margin: 0; font-size: 1.65rem; }
.zw-tabs { display: flex; gap: 4px; border-bottom: 2px solid var(--line); margin-bottom: 16px; flex-wrap: wrap; }
.zw-tab { background: var(--surface-2); color: var(--text); border: 1px solid var(--line); border-bottom: 0; border-radius: 6px 6px 0 0; padding: 7px 14px; cursor: pointer; font-weight: 600; font-size: .9rem; }
.zw-tab.active { background: var(--brand); color: #fff; border-color: var(--brand); }
.zw-panel { display: none; }
.zw-panel.active { display: block; }
.zw-status { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: .78rem; font-weight: 700; }
.zw-closed { background: var(--ok-bg); color: var(--ok-fg); }
.zw-open { background: var(--warn-bg); color: var(--warn-fg); }
.zw-toc { background: var(--surface-2); border: 1px solid var(--line); border-radius: 6px; padding: 10px 14px; margin: 0 0 16px; max-width: 440px; }
.zw-toc summary { cursor: pointer; font-weight: 700; }
.zw-toc ol { list-style: none; padding-left: 4px; margin: 8px 0 0; font-size: .9rem; }
.zw-toc .toc-lvl-3 { padding-left: 16px; }
.zw-sec { margin: 14px 0; }
.zw-sec summary { cursor: pointer; font-weight: 700; padding: 4px 0; border-bottom: 1px solid var(--line); }
.sec-h2 { font-size: 1.22rem; }
.sec-h3 { font-size: 1.05rem; }
.sec-num, .toc-num { color: var(--brand); margin-right: 4px; }
.sec-body { padding: 8px 2px 2px; }
.wiki-link-blue { color: var(--link-blue); }
.wiki-link-red { color: var(--link-red); text-decoration: underline dotted; }
.fn-btn { background: none; border: 0; color: var(--link-blue); cursor: pointer; font-size: .78em; padding: 0 2px; font-weight: 700; }
.fn-popup { position: fixed; max-width: 420px; background: var(--surface); color: var(--text); border: 1px solid var(--brand); border-radius: 8px; padding: 10px 12px; box-shadow: 0 8px 24px rgba(0,0,0,.25); font-size: .86rem; z-index: 80; display: none; }
.fn-popup.open { display: block; width: min(420px, calc(100vw - 24px)); max-height: 65vh; overflow: auto; overflow-wrap: anywhere; }
.wiki-uri-link { color: var(--link-blue); overflow-wrap: anywhere; text-decoration: underline; text-underline-offset: .18em; }
.wiki-uri-link:hover, .wiki-uri-link:focus-visible { background: var(--surface-2); text-decoration-thickness: 2px; }
.zw-source { border-bottom: 1px solid var(--line); padding-bottom: 1rem; margin-bottom: 1.5rem; overflow-wrap: anywhere; }
.zw-source h1 { font-size: 1.55rem; line-height: 1.35; margin: 1rem 0 .5rem; }
.zw-source-bar { display: flex; flex-wrap: wrap; gap: .7rem; align-items: center; justify-content: space-between; }
.zw-source-bar .zw-badge { max-width: 100%; white-space: normal; background: var(--surface-2); color: var(--text); }
.zw-pre { background: var(--surface-2); padding: 10px 12px; border-radius: 6px; overflow-x: auto; border: 1px solid var(--line); }
.zw-code { background: var(--surface-2); padding: 1px 5px; border-radius: 4px; font-family: ui-monospace, monospace; font-size: .88em; }
.zw-quote { border-left: 4px solid var(--brand); margin: 10px 0; padding: 6px 12px; background: var(--surface-2); }
.zw-tbl-wrap { overflow-x: auto; }
.zw-tbl-wrap :is(th, td) { min-width: 7em; }
.zw-table { width: 100%; border-collapse: collapse; font-size: .86rem; margin: 10px 0; }
.zw-table th, .zw-table td { border: 1px solid var(--line); padding: 6px 8px; text-align: left; }
.zw-table th { background: var(--surface-2); }
.zw-cat-bar, .zw-backlinks { margin-top: 18px; padding: 10px 12px; border: 1px solid var(--line); border-radius: 6px; background: var(--surface-2); font-size: .88rem; }
.zw-badge { display: inline-block; padding: 2px 8px; border-radius: 999px; background: var(--surface); border: 1px solid var(--line); margin: 2px 4px 2px 0; font-size: .8rem; }
.zw-thread { border: 1px solid var(--line); border-radius: 8px; padding: 12px; margin-bottom: 12px; background: var(--surface-2); }
.zw-msg { background: var(--surface); border: 1px solid var(--line); border-radius: 6px; padding: 8px 10px; margin-top: 8px; }
.zw-form { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
.zw-input, .zw-textarea { width: 100%; padding: 8px; border: 1px solid var(--line); border-radius: 6px; background: var(--surface); color: var(--text); font: inherit; }
.zw-diff { white-space: pre-wrap; font-family: ui-monospace, monospace; font-size: .82rem; background: var(--surface-2); padding: 10px; border-radius: 6px; border: 1px solid var(--line); overflow-x: auto; margin-top: 10px; }

.zw-section-head { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; }
.zw-section-head { padding-bottom:8px; border-bottom:2px solid var(--brand); }
.zw-section-head :is(h1, h2) { font-size:1.15rem; margin:0; letter-spacing:-.02em; }
.zw-main section + section { margin-top:22px; }
.zw-rows { list-style:none; padding:0; margin:0; }
.zw-rows li { border-bottom:1px solid var(--line); }
.zw-row { display:flex; gap:12px; align-items:baseline; padding:8px 4px; color:var(--text); }
.zw-row:hover, .zw-row:focus-visible { background:var(--surface-2); color:var(--link-blue); }
.zw-kind { min-width:6em; color:var(--brand-dark); font-size:.85rem; }
[data-theme="dark"] .zw-kind { color:var(--brand); }
.zw-row time { margin-left:auto; font-size:.8rem; font-variant-numeric:tabular-nums; }
.zw-side-list time, .zw-row time { white-space: nowrap; flex:none; }
.zw-side-list li { align-items:baseline; }
.zw-side-list a { min-width:0; }
#zw-recent:not(.expanded) li:nth-child(n+3) { display:none; }
.zw-panel { overflow-x:auto; }
@media (max-width: 940px) {
  .zw-shell { grid-template-columns: minmax(0, 1fr); }
  .zw-search { width: 150px; }
  .zw-search-pop { left:0; width:min(320px, calc(100vw - 40px)); }
}
@media (max-width: 520px) {
  .zw-shell { padding:0 8px; margin:10px auto; }
  .zw-main { padding:14px; }
  .zw-row { gap:8px; padding:9px 0; font-size:.93rem; }
  .zw-kind { min-width:5.6em; font-size:.78rem; }
  .zw-tab { padding:8px 7px; font-size:.82rem; }
  .zw-side-list { font-size:.82rem; }
  .zw-header { padding:9px 12px; }
  .zw-tools { width:100%; }
  .zw-search-wrap { flex:1; min-width:80px; }
  .zw-search { width:100%; }
}

.wiki-link-blue, .zw-main p { word-break:keep-all; overflow-wrap:anywhere; }
.zw-sec, .zw-footnotes { scroll-margin-top: 112px; }
.zw-source-list summary { cursor:pointer; color:var(--link-blue); }
.zw-source-list pre, .zw-msg { white-space:pre-wrap; overflow-wrap:anywhere; }
.zw-source-list { margin-top:1.5rem; }
.zw-rows, .zw-side, .zw-header-in > *, .zw-thread, .zw-tools { min-width:0; }
.zw-search-pop { max-height:min(60vh,420px); overflow:auto; }
.zw-side-list li { gap:8px; }
.zw-side-list li a, .zw-row strong, .zw-title-row h1 { word-break:keep-all; overflow-wrap:anywhere; }
.zw-btn, .zw-tab, .zw-search, .zw-input, .zw-textarea { font-family:inherit; }
.zw-form .zw-btn { align-self:flex-start; }
.zw-tabs .zw-tab { white-space:nowrap; }
.zw-error { color:var(--err-fg); }
@media (max-width: 520px) {
 .zw-search-pop { position:fixed; top:96px; left:12px; width:calc(100vw - 24px); }
 .zw-section-head h1 { font-size:1.1rem; }
 .zw-title-row h1 { font-size:1.4rem; }
 .zw-title-row .mono { font-size:.75rem; }
 .zw-row { flex-wrap:wrap; }
 .zw-row strong { flex:1; }
 .zw-tabs { gap:2px; }
 .zw-tabs .zw-tab { font-size:.8rem; padding:7px 5px; }
}
"""
