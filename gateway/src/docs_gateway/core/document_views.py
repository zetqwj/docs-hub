"""Body-relative, one-based Markdown document views."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from docs_gateway.core.storage import Document

_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def markdown_lines(lines: list[str]) -> Iterator[tuple[int, str]]:
    """Yield original one-based line numbers and text outside code fences."""
    fence = ""
    for number, line in enumerate(lines, 1):
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker and (marker[1][0] != "`" or "`" not in marker[2]):
            fence = marker[1]
            continue
        yield number, line


def outline(lines: list[str]) -> list[dict[str, Any]]:
    """Track open sections and ignore ATX-like text inside fenced code."""
    result = []
    stack: list[dict[str, Any]] = []
    for number, line in markdown_lines(lines):
        match = _HEADING.match(line)
        if not match:
            continue
        level = len(match[1])
        title = re.sub(r"(?:^|[ \t]+)#+$", "", (match[2] or "").strip()).strip()
        while stack and stack[-1]["level"] >= level:
            stack.pop()["line_end"] = number - 1
        item = {"level": level, "title": title, "line_start": number, "line_end": len(lines)}
        result.append(item)
        stack.append(item)
    return result


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    raise ValueError("Expected a boolean flag")


def _line(value: Any, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if type(value) is not int or value < 1:
        raise ValueError("Line numbers must be positive integers")
    return value


def document_view(doc: Document, options: dict[str, Any]) -> dict[str, Any]:
    lines = doc.body.splitlines(keepends=True)
    total = len(lines)
    result = {
        "rel_path": doc.rel_path, "meta": doc.meta, "sha256": doc.sha256,
        "body": doc.body, "total_lines": total, "truncated": False,
    }
    if _flag(options.get("include_raw", not any(options.get(k) for k in ("heading","outline_only","start_line","end_line")))):
        result["raw"] = doc.raw
    toc = _flag(options.get("outline_only", False))
    heading = options.get("heading")
    ranged = any(options.get(k) is not None for k in ("start_line", "end_line"))
    if sum([toc, heading is not None, ranged]) > 1:
        raise ValueError("Choose one of outline_only, heading or a line range")
    if toc:
        result.update(body="", outline=outline(lines), truncated=bool(lines))
        return result
    if heading is not None:
        if not isinstance(heading, str) or not heading.strip():
            raise ValueError("Expected a non-empty heading")
        needle = heading.strip().casefold()
        matches = [h for h in outline(lines) if needle in h["title"].casefold()]
        if not matches:
            raise LookupError("Heading not found")
        section = next((h for h in matches if h["title"].casefold() == needle), matches[0])
        start, end = section["line_start"], section["line_end"]
        key = "section_range"
    elif ranged:
        start = _line(options.get("start_line"), 1)
        end = min(_line(options.get("end_line"), total), total)
        if start > end:
            raise ValueError("Line range is reversed or outside the body")
        key = "returned_range"
    else:
        return result
    result[key] = {"start_line": start, "end_line": end}
    result.update(body="".join(lines[start - 1:end]), truncated=start > 1 or end < total)
    return result
