"""Stable source fingerprints and links between known articles."""
from __future__ import annotations

import hashlib
import re

_LABEL_TO_CAT = {"project": "projects", "projects": "projects", "idea": "ideas", "ideas": "ideas",
                 "concept": "concepts", "concepts": "concepts", "article": "articles", "articles": "articles"}
SLUG_RE = re.compile(r"^[\w-]+$")
WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]+)\]\]")
_LINK = re.compile(r"\[\[(?:(\w+)[:/])?([\w-]+)(?:\|([^\[\]\n]*))?\]\]", re.IGNORECASE)
_LITERAL = re.compile(r"```[\s\S]*?```|`[^`\n]+`|^(?:#|\[\^|[-*] |\|).*$", re.MULTILINE)


def compute_digest(docs: list[dict[str, str]]) -> str:
    """Compute a deterministic SHA-256 digest across sorted source documents."""
    h = hashlib.sha256()
    for d in sorted(docs, key=lambda x: x["rel_path"]):
        h.update(d["rel_path"].encode("utf-8"))
        h.update(b"\x00")
        h.update(d.get("sha256", hashlib.sha256(d["content"].encode("utf-8")).hexdigest()).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _link_first(body: str, title: str, key: str, *, exact: bool = False) -> str:
    # A long title may contain the exact noun phrase used by the writer.
    phrases = [title]
    if not exact and len(title.split()) > 2:
        words = title.split()
        phrases.extend(" ".join(words[i:i+2]) for i in range(len(words)-1))
    for phrase in phrases:
        tokens = re.compile(
            rf"{_LITERAL.pattern}|{_LINK.pattern}|\[[^\n]*?\]\([^)]+\)|(?<!\w){re.escape(phrase)}", re.MULTILINE,
        )
        for match in tokens.finditer(body):
            if match[0] == phrase:
                return body[:match.start()] + f"[[{key}|{phrase}]]" + body[match.end():]
    return body


def parse_wikilink_token(raw_inner: str) -> tuple[str | None, str, str]:
    """Parse `[[target|label]]` into `(explicit_category_or_none, slug, display_label)`."""
    if "|" in raw_inner:
        target_part, label_part = raw_inner.split("|", 1)
    else:
        target_part, label_part = raw_inner, ""
    target = target_part.strip()
    label = label_part.strip() or target
    explicit_cat: str | None = None
    slug_raw = target
    for sep in (":", "/"):
        if sep in target:
            prefix, rest = target.split(sep, 1)
            mapped = _LABEL_TO_CAT.get(prefix.strip().lower()) or _LABEL_TO_CAT.get(prefix.strip())
            if mapped:
                explicit_cat = mapped
                slug_raw = rest.strip()
                if not label_part.strip():
                    label = slug_raw
                break
    slug = slug_raw.strip().lower()
    return explicit_cat, slug, label


def resolve_wikilink_target(
    raw_inner: str,
    existing_keys: set[str],
    slug_to_keys: dict[str, list[str]],
    *,
    default_category: str = "concepts",
) -> tuple[str, str, bool]:
    """Resolve wikilink to `(page_key, display_label, exists)`."""
    cat, slug, label = parse_wikilink_token(raw_inner)
    if not SLUG_RE.match(slug):
        return "", label, False
    if cat is not None:
        key = f"{cat}/{slug}"
        return key, label, key in existing_keys
    matches = slug_to_keys.get(slug) or []
    if matches:
        return matches[0], label, True
    return f"{default_category}/{slug}", label, False


def extract_wikilinks(body: str, existing_keys: set[str], slug_to_keys: dict[str, list[str]]) -> list[str]:
    """Extract deduplicated target page keys referenced via `[[...]]` in markdown body."""
    found: list[str] = []
    for match in WIKILINK_RE.finditer(body):
        key, _, _ = resolve_wikilink_target(match.group(1), existing_keys, slug_to_keys)
        if key and key not in found:
            found.append(key)
    return found


def connect(pages):
    """Build links at read time, so hidden pages also disappear from navigation."""
    by_slug = {}
    for key in pages:
        by_slug.setdefault(key.split("/")[1], []).append(key)
    for key, page in pages.items():
        body = page["body"]
        for other, target in pages.items():
            if other != key:
                body = _link_first(body, target["title"], other, exact=True)
        page["body"] = body
        page["links"] = [k for k in extract_wikilinks(body, set(pages), by_slug) if k in pages and k != key]
    for key, page in pages.items():
        page["backlinks"] = [k for k, p in pages.items() if key in p["links"]]
    return pages
