"""Pure-stdlib YAML frontmatter parser and serializer for Markdown documents."""

from __future__ import annotations

import json
import re
from typing import Any

_KEY_LINE_RE = re.compile(r"^([A-Za-z0-9_.-]+):(?:\s*(.*))?$")


def _parse_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text or text in ("null", "Null", "NULL", "~"):
        return None
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if (text.startswith('"') and text.endswith('"')) or (
        text.startswith("'") and text.endswith("'")
    ):
        if text.startswith('"'):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text[1:-1]
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        return _parse_inline_list(text[1:-1])
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    return text


def _parse_inline_list(inner: str) -> list[Any]:
    stripped = inner.strip()
    if not stripped:
        return []
    items: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for ch in stripped:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            current.append(ch)
        elif ch == ",":
            items.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if current:
        items.append("".join(current).strip())
    return [_parse_scalar(item) for item in items if item]


def parse_yaml_block(yaml_text: str) -> dict[str, Any]:
    """Parse a flat/list YAML block used in document frontmatter."""
    result: dict[str, Any] = {}
    lines = yaml_text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        match = _KEY_LINE_RE.match(line)
        if not match:
            idx += 1
            continue
        key, value_raw = match.group(1), (match.group(2) or "").strip()
        if value_raw:
            result[key] = _parse_scalar(value_raw)
            idx += 1
            continue
        list_items: list[Any] = []
        idx += 1
        while idx < len(lines):
            sub = lines[idx]
            sub_stripped = sub.strip()
            if not sub_stripped or sub_stripped.startswith("#"):
                idx += 1
                continue
            if sub_stripped.startswith("- "):
                list_items.append(_parse_scalar(sub_stripped[2:]))
                idx += 1
                continue
            break
        result[key] = list_items if list_items else None
    return result


def parse_frontmatter(markdown: str) -> tuple[dict[str, Any], str]:
    """Split markdown into (frontmatter_dict, body_str)."""
    if not markdown.startswith("---\n") and not markdown.startswith("---\r\n"):
        return {}, markdown
    lines = markdown.splitlines(keepends=True)
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, markdown
    yaml_text = "".join(lines[1:end_idx])
    body = "".join(lines[end_idx + 1 :])
    if body.startswith("\r\n"):
        body = body[2:]
    elif body.startswith("\n"):
        body = body[1:]
    return parse_yaml_block(yaml_text), body


def _format_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    needs_quote = (
        not text
        or text in ("null", "true", "false", "~")
        or any(ch in text for ch in (":", "#", "[", "]", "{", "}", ",", "\n", '"', "'"))
        or text.startswith((" ", "-", "?"))
        or text.endswith(" ")
    )
    if needs_quote:
        return json.dumps(text, ensure_ascii=False)
    return text


def serialize_frontmatter(meta: dict[str, Any], body: str) -> str:
    """Serialize metadata dict and markdown body into canonical frontmatter markdown."""
    if not meta:
        return body
    lines = ["---"]
    for key, value in meta.items():
        if isinstance(value, list):
            formatted = ", ".join(_format_scalar(v) for v in value)
            lines.append(f"{key}: [{formatted}]")
        else:
            lines.append(f"{key}: {_format_scalar(value)}")
    lines.append("---")
    header = "\n".join(lines)
    if not body:
        return header + "\n"
    return f"{header}\n\n{body.lstrip(chr(10))}"
