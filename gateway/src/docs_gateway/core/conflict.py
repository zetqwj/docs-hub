"""Structured optimistic-concurrency conflict payload builders (no blind auto-merge)."""

from __future__ import annotations

import difflib
from typing import Any

from docs_gateway.core.storage import Document

MAX_LATEST_MARKDOWN_CHARS = 65536
MAX_DIFF_PREVIEW_LINES = 120
MAX_DIFF_PREVIEW_CHARS = 8192


def _truncate_diff(lines: list[str]) -> str:
    clipped = lines[:MAX_DIFF_PREVIEW_LINES]
    text = "\n".join(clipped)
    if len(lines) > MAX_DIFF_PREVIEW_LINES:
        text += f"\n... ({len(lines) - MAX_DIFF_PREVIEW_LINES} more diff lines truncated)"
    if len(text) > MAX_DIFF_PREVIEW_CHARS:
        text = text[: MAX_DIFF_PREVIEW_CHARS - 20].rstrip() + "\n... (diff truncated)"
    return text


def _unified_diff_preview(
    rel_path: str, latest_raw: str, proposed_raw: str, latest_sha: str
) -> str:
    diff_lines = list(
        difflib.unified_diff(
            latest_raw.splitlines(),
            proposed_raw.splitlines(),
            fromfile=f"latest:{rel_path} ({latest_sha[:8]})",
            tofile=f"proposed:{rel_path}",
            lineterm="",
            n=2,
        )
    )
    if not diff_lines:
        return "(no textual line differences)"
    return _truncate_diff(diff_lines)


def _patch_diff_preview(
    rel_path: str,
    latest_raw: str,
    latest_sha: str,
    edits: list[tuple[str, str]],
) -> str:
    simulated = latest_raw
    clean_sim = True
    for old_text, new_text in edits:
        if simulated.count(old_text) == 1:
            simulated = simulated.replace(old_text, new_text, 1)
        else:
            clean_sim = False
            break
    if clean_sim:
        return _unified_diff_preview(rel_path, latest_raw, simulated, latest_sha)

    lines = [
        f"--- latest:{rel_path} ({latest_sha[:8]})",
        f"+++ requested_patch:{rel_path} (conflict preview)",
    ]
    for idx, (old_text, new_text) in enumerate(edits):
        lines.append(f"@@ edit #{idx} @@")
        for ln in old_text.splitlines() or [""]:
            lines.append(f"-{ln}")
        for ln in new_text.splitlines() or [""]:
            lines.append(f"+{ln}")
    return _truncate_diff(lines)


def build_conflict_details(
    rel_path: str,
    expected_sha256: str,
    latest_doc: Document,
    *,
    proposed_markdown: str | None = None,
    edits: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Return structured 409 conflict_details so agents can logically re-apply intent."""
    latest_raw = latest_doc.raw
    truncated = len(latest_raw) > MAX_LATEST_MARKDOWN_CHARS
    shown_markdown = latest_raw[:MAX_LATEST_MARKDOWN_CHARS] if truncated else latest_raw

    if proposed_markdown is not None:
        diff_preview = _unified_diff_preview(rel_path, latest_raw, proposed_markdown, latest_doc.sha256)
    elif edits:
        diff_preview = _patch_diff_preview(rel_path, latest_raw, latest_doc.sha256, edits)
    else:
        diff_preview = ""

    return {
        "rel_path": rel_path,
        "expected_sha256": expected_sha256.strip(),
        "latest_sha256": latest_doc.sha256,
        "latest_markdown": shown_markdown,
        "latest_markdown_truncated": truncated,
        "diff_preview": diff_preview,
    }
