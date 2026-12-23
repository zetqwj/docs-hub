"""Render a Markdown article with inline links, collapsible sections and notes."""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import quote

from .links import WIKILINK_RE, resolve_wikilink_target

_FN_DEF_RE = re.compile(r"^\[\^([A-Za-z0-9_-]{1,24})\]:\s*(.+)$")
_INLINE_RE = re.compile(
    r"`(?P<code>[^`\n]+)`"
    rf"|(?P<wiki>{WIKILINK_RE.pattern})"
    r"|\[\^(?P<fid>[A-Za-z0-9_-]{1,24})\]"
    r"|\[(?P<label>[^\[\]\n]+)\]\((?P<url>[^)\s]+)\)"
)
_BOLD_RE = re.compile(r"\*\*([^\*\n]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^\*\n]+)\*(?!\*)")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")

def esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def _extract_footnotes(body: str) -> tuple[str, dict[str, str]]:
    notes: dict[str, str] = {}
    kept: list[str] = []
    fenced = False
    for line in body.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
        m = None if fenced else _FN_DEF_RE.match(line.strip())
        if m:
            notes[m.group(1)] = m.group(2).strip()
        else:
            kept.append(line)
    return "\n".join(kept), notes


def _link_label(text: str) -> str:
    return re.sub(r"`([^`\n]+)`", r"<code class='zw-code'>\1</code>", esc(text))


def _render_inline(
    text: str,
    existing_keys: set[str],
    slug_to_keys: dict[str, list[str]],
    footnotes: dict[str, str],
) -> str:
    """Tokenize once so links, labels, code and attribute values are never parsed as Markdown again."""
    fragments: list[str] = []

    def render(m: re.Match[str]) -> str:
        if m["code"]:
            return f"<code class='zw-code'>{esc(m['code'])}</code>"
        if m["wiki"]:
            key, label, exists = resolve_wikilink_target(m["wiki"][2:-2], existing_keys, slug_to_keys)
            if not key:
                return f"<span class='wiki-link-red'>{esc(label)}</span>"
            cat, slg = key.split("/", 1)
            href = f"/dash/wiki/{quote(cat, safe='')}/{quote(slg, safe='')}"
            cls = "wiki-link-blue" if exists else "wiki-link-red"
            tip = "" if exists else " title='존재하지 않는 문서'"
            return f"<a class='{cls}' href='{esc(href)}'{tip}>{esc(label)}</a>"
        if fid := m["fid"]:
            note = footnotes.get(fid, f"각주 [{fid}]")
            return (
                f"<sup class='fn-ref'><button type='button' class='fn-btn' "
                f"data-fn-id='{fid}' data-fn-text='{esc(note)}' "
                f"aria-label='각주 {fid}'>[{fid}]</button></sup>"
            )
        # Only the gateway can issue clickable links to eligible sources.
        return _link_label(m["label"])

    def stash(m: re.Match[str]) -> str:
        fragments.append(render(m))
        return f"\x00{len(fragments)-1}\x00"

    s = esc(_INLINE_RE.sub(stash, text.replace("\x00", "")))
    s = _BOLD_RE.sub(r"<strong>\1</strong>", s)
    s = _ITALIC_RE.sub(r"<em>\1</em>", s)
    return re.sub(r"\x00(\d+)\x00", lambda m: fragments[int(m[1])], s)


def _render_blocks(
    lines: list[str],
    existing_keys: set[str],
    slug_to_keys: dict[str, list[str]],
    footnotes: dict[str, str],
) -> str:
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            out.append(f"<pre class='zw-pre'><code>{esc(chr(10).join(code_lines))}</code></pre>")
            continue
        if stripped.startswith("|"):
            tbl_lines: list[str] = []
            while i < n and lines[i].strip().startswith("|"):
                tbl_lines.append(lines[i].strip())
                i += 1
            out.append(_render_pipe_table(tbl_lines, existing_keys, slug_to_keys, footnotes))
            continue
        if stripped.startswith(("- ", "* ")):
            items: list[str] = []
            while i < n and lines[i].strip().startswith(("- ", "* ")):
                items.append(f"<li>{_render_inline(lines[i].strip()[2:], existing_keys, slug_to_keys, footnotes)}</li>")
                i += 1
            out.append(f"<ul class='zw-list'>{''.join(items)}</ul>")
            continue
        if stripped.startswith("> "):
            quotes: list[str] = []
            while i < n and lines[i].strip().startswith("> "):
                quotes.append(_render_inline(lines[i].strip()[2:], existing_keys, slug_to_keys, footnotes))
                i += 1
            out.append(f"<blockquote class='zw-quote'>{'<br>'.join(quotes)}</blockquote>")
            continue
        para: list[str] = []
        while i < n and lines[i].strip() and not lines[i].strip().startswith(("```", "- ", "* ", "> ", "|")):
            para.append(_render_inline(lines[i].strip(), existing_keys, slug_to_keys, footnotes))
            i += 1
        out.append(f"<p>{' '.join(para)}</p>")
    return "".join(out)


def _render_pipe_table(
    tbl_lines: list[str],
    existing_keys: set[str],
    slug_to_keys: dict[str, list[str]],
    footnotes: dict[str, str],
) -> str:
    def cells(line: str) -> list[str]:
        # A display label's pipe belongs to its wikilink, never to the surrounding table.
        parts = [""]
        for token in re.findall(r"\[\[[^\[\]]+\]\]|`[^`]+`|\||[^|\[`]+|.", line.strip("|")):
            if token == "|":
                parts.append("")
            else:
                parts[-1] += token
        return [cell.strip() for cell in parts]

    rows = [cells(line) for line in tbl_lines]
    if len(rows) >= 2 and all(re.fullmatch(r":?-{2,}:?", c) for c in rows[1] if c):
        head, body_rows = rows[0], rows[2:]
    else:
        head, body_rows = rows[0], rows[1:]
    th = "".join(f"<th>{_render_inline(c, existing_keys, slug_to_keys, footnotes)}</th>" for c in head)
    tb = "".join(
        "<tr>" + "".join(f"<td>{_render_inline(c, existing_keys, slug_to_keys, footnotes)}</td>" for c in r) + "</tr>"
        for r in body_rows
    )
    return f"<div class='zw-tbl-wrap'><table class='zw-table'><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table></div>"


def render_markdown_article(
    body: str,
    *,
    existing_keys: set[str],
    slug_to_keys: dict[str, list[str]],
) -> dict[str, str]:
    """Render article body into collapsible H2/H3 sections, TOC, and footnotes."""
    clean_body, footnotes = _extract_footnotes(body)
    intro: list[str] = []
    sections: list[tuple[int, str, str, list[str]]] = []
    h2_num, h3_num = 0, 0
    in_fence = False

    for line in clean_body.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
        m = None if in_fence else _HEADING_RE.match(line.strip())
        if m:
            lvl, text = len(m.group(1)), m.group(2).strip()
            if lvl == 1:
                lvl = 2
            if lvl == 2:
                h2_num += 1
                h3_num = 0
                num = f"{h2_num}."
            else:
                h2_num = max(h2_num, 1)
                h3_num += 1
                num = f"{h2_num}.{h3_num}."
            sections.append((lvl, num, text, []))
        elif sections:
            sections[-1][3].append(line)
        else:
            intro.append(line)

    toc_items = "".join(
        f"<li class='toc-lvl-{lvl}'><a href='#sec-{idx}'><span class='toc-num'>{esc(num)}</span> {esc(txt)}</a></li>"
        for idx, (lvl, num, txt, _) in enumerate(sections, 1)
    )
    toc_html = (
        f"<details class='zw-toc' open><summary>목차 (TOC)</summary><ol>{toc_items}</ol></details>"
        if toc_items else ""
    )
    intro_html = _render_blocks(intro, existing_keys, slug_to_keys, footnotes)
    sec_parts: list[str] = []
    for idx, (lvl, num, txt, sec_lines) in enumerate(sections, 1):
        inner = _render_blocks(sec_lines, existing_keys, slug_to_keys, footnotes)
        sec_parts.append(
            f"<details id='sec-{idx}' class='zw-sec zw-sec-{lvl}' open>"
            f"<summary class='sec-h{lvl}'><span class='sec-num'>{esc(num)}</span> "
            f"{_render_inline(txt, existing_keys, slug_to_keys, footnotes)}</summary>"
            f"<div class='sec-body'>{inner}</div></details>"
        )
    fn_html = ""
    if footnotes:
        fn_li = "".join(
            f"<li id='fn-{esc(k)}'><strong>[{esc(k)}]</strong> "
            f"{_render_inline(v, existing_keys, slug_to_keys, footnotes)}</li>"
            for k, v in footnotes.items()
        )
        fn_html = f"<section class='zw-footnotes'><h4>각주 · 출처</h4><ol>{fn_li}</ol></section>"
    return {"toc_html": toc_html, "body_html": f"{intro_html}{''.join(sec_parts)}{fn_html}"}
