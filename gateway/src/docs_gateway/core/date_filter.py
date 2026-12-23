"""Shared YYYY-MM-DD date-range validation and document date extraction."""

from __future__ import annotations

import os
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

DOCUMENT_TZ = ZoneInfo(os.getenv("DOCS_HUB_DATE_TZ") or "UTC")
_YMD_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_YMD_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")



def normalize_ymd(raw: Any) -> str | None:
    """Parse strict YYYY-MM-DD string, returning canonical string or None if invalid."""
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    if not _YMD_RE.match(val):
        return None
    try:
        parsed = date.fromisoformat(val)
    except ValueError:
        return None
    return parsed.isoformat()


def parse_date_range(
    from_date: Any, to_date: Any
) -> tuple[str | None, str | None, str | None]:
    """Validate optional inclusive YYYY-MM-DD bounds; return (from_ymd, to_ymd, error_msg)."""
    from_raw = "" if from_date is None else str(from_date).strip()
    to_raw = "" if to_date is None else str(to_date).strip()

    from_ymd: str | None = None
    if from_raw:
        from_ymd = normalize_ymd(from_raw)
        if from_ymd is None:
            return None, None, f"Invalid from_date {from_raw!r}; expected YYYY-MM-DD"

    to_ymd: str | None = None
    if to_raw:
        to_ymd = normalize_ymd(to_raw)
        if to_ymd is None:
            return None, None, f"Invalid to_date {to_raw!r}; expected YYYY-MM-DD"

    if from_ymd and to_ymd and from_ymd > to_ymd:
        return None, None, f"Invalid date range: from_date ({from_ymd}) is after to_date ({to_ymd})"

    return from_ymd, to_ymd, None


def date_ymd_to_int(ymd: str | None) -> int | None:
    """Convert canonical YYYY-MM-DD to YYYYMMDD integer for numeric range filtering."""
    norm = normalize_ymd(ymd)
    if norm is None:
        return None
    return int(norm.replace("-", ""))


def extract_doc_date_ymd(
    meta: dict[str, Any] | None,
    *,
    file_path: Path | None = None,
    rel_path: str = "",
) -> str:
    """Extract canonical YYYY-MM-DD from frontmatter, or file mtime."""
    safe_meta = meta or {}
    for key in ("updated", "date"):
        raw = str(safe_meta.get(key) or "").strip()
        if not raw:
            continue
        m = _YMD_PREFIX_RE.match(raw)
        if m:
            norm = normalize_ymd(m.group(1))
            if norm is not None:
                return norm

    if file_path is not None:
        try:
            mtime = file_path.stat().st_mtime
            return datetime.fromtimestamp(mtime, tz=DOCUMENT_TZ).strftime("%Y-%m-%d")
        except OSError:
            pass
    return ""


def date_in_range(doc_ymd: str, from_date: str | None, to_date: str | None) -> bool:
    """Return True iff doc_ymd satisfies optional inclusive [from_date, to_date] bounds."""
    if not from_date and not to_date:
        return True
    norm = normalize_ymd(doc_ymd)
    if norm is None:
        return False
    if from_date and norm < from_date:
        return False
    if to_date and norm > to_date:
        return False
    return True
