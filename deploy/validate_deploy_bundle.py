#!/usr/bin/env python3
"""Stdlib-only validator for the Docs Hub Tailscale Sidecar deploy bundle."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REQUIRED_FILES = (
    "compose/docs-hub.first-login.compose.yaml",
    "compose/docs-hub.steady.compose.yaml",
    "tailscale/serve-config.json",
    "tailscale/acl-docs-hub.hujson",
    "backup/3tier-backup-runbook.md",
    "backup/sync_to_backup_nas.sh",
    "pre-flight/workstation-preguards.md",
    "RUNBOOK_DEPLOY.md",
)

TAILSCALE_IMAGE = "tailscale/tailscale:v1.106.4"

GATEWAY_ENV_VARS = (
    'HOME: "/data/state"',
    'API_PORT: "8780"',
    'OWNER_UI_HOST: "127.0.0.1"',
    'OWNER_UI_PORT: "8781"',
    'APPROVAL_BASE_URL: "https://docs-hub.<TAILNET_DOMAIN>"',
    'OWNER_TAILSCALE_LOGINS: "<OWNER_TAILSCALE_LOGIN>"',
    'OWNER_CHALLENGE_SECRET_FILE: "/data/state/secrets/owner_challenge_secret"',
    'SIYUAN_ENABLED: "true"',
    'SIYUAN_URL: "http://127.0.0.1:6806"',
    'SIYUAN_TOKEN_FILE: "/siyuan/secrets/auth_code"',
    'SIYUAN_PRIVATE_POLL_SECONDS: "7"',
)

AGENT_HOSTS = ("workstation-a", "runtime-node-a", "bot-node-a")
AGENT_DENY_PORTS = ("443", "6806", "8781", "22", "445")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
SECRET_PATTERNS = (
    ("Tailscale auth key", re.compile(r"tskey-[A-Za-z0-9_-]{8,}")),
    ("GitHub token", re.compile(r"(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained PAT", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Private key header", re.compile(r"BEGIN (?:RSA|OPENSSH|EC|DSA|PRIVATE) KEY")),
    ("Real tailnet domain", re.compile(r"\btail[0-9a-f]{5,}\.ts\.net\b")),
)


def strip_hujson(text: str) -> str:
    """Strip // comments (outside strings) and trailing commas from HuJSON."""
    out: list[str] = []
    i, n, in_str, esc = 0, len(text), False, False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            esc = (not esc and ch == "\\")
            if not esc and ch == '"':
                in_str = False
            i += 1
        elif ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
        else:
            out.append(ch)
            i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def active_lines(text: str) -> str:
    """Return non-comment, non-blank lines joined by newline."""
    return "\n".join(ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#"))


def validate_serve_config(deploy_dir: Path) -> list[str]:
    """Validate tailscale/serve-config.json schema and routes."""
    errors: list[str] = []
    try:
        data = json.loads((deploy_dir / "tailscale/serve-config.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"serve-config.json invalid JSON: {exc}"]

    if data.get("TCP", {}).get("443", {}).get("HTTPS") is not True:
        errors.append("serve-config.json: TCP.443.HTTPS must be true")
    funnel = data.get("AllowFunnel", {})
    if not funnel or any(v is not False for v in funnel.values()):
        errors.append("serve-config.json: AllowFunnel must explicitly disable Funnel (false)")

    handlers: dict[str, dict[str, str]] = {}
    for entry in data.get("Web", {}).values():
        if isinstance(entry, dict) and isinstance(entry.get("Handlers"), dict):
            handlers.update(entry["Handlers"])
    expected = {
        "/": "http://127.0.0.1:6806",
        "/approve": "http://127.0.0.1:8781/approve",
        "/dash": "http://127.0.0.1:8781/dash",
    }
    for route, target in expected.items():
        actual = handlers.get(route, {}).get("Proxy")
        if actual != target:
            errors.append(f"serve-config.json: route '{route}' expected '{target}', got '{actual}'")
    return errors


def validate_acl(deploy_dir: Path) -> list[str]:
    """Validate tailscale/acl-docs-hub.hujson structure, isolation, and mandatory tests."""
    errors: list[str] = []
    try:
        raw = (deploy_dir / "tailscale/acl-docs-hub.hujson").read_text(encoding="utf-8")
        data = json.loads(strip_hujson(raw))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"acl-docs-hub.hujson invalid HuJSON: {exc}"]

    hosts = data.get("hosts", {})
    for key in ("docs-hub", "docs-hub-v6"):
        if key not in hosts:
            errors.append(f"acl: missing host entry '{key}'")

    owner_443_ok, agent_8780_ok = False, False
    for idx, rule in enumerate(data.get("acls", [])):
        srcs, dsts = rule.get("src", []), rule.get("dst", [])
        if any("docs-hub" in s for s in srcs):
            errors.append(f"acl: rule #{idx} must not allow outbound src from docs-hub")
        for dst in dsts:
            if re.search(r"docs-hub(?:-v6)?:\*", dst):
                errors.append(f"acl: forbidden wildcard destination '{dst}'")
            if re.search(r"docs-hub(?:-v6)?:\d+-\d+", dst):
                errors.append(f"acl: forbidden port range destination '{dst}'")
        dst_ports = {d.rsplit(":", 1)[-1] for d in dsts if "docs-hub" in d}
        owner_443_ok |= ("owner-laptop" in srcs and dst_ports == {"443"})
        agent_8780_ok |= (set(AGENT_HOSTS).issubset(set(srcs)) and dst_ports == {"8780"})

    if not owner_443_ok:
        errors.append("acl: missing owner -> docs-hub:443-only rule")
    if not agent_8780_ok:
        errors.append("acl: missing agent hosts -> docs-hub:8780-only rule")
    errors.extend(_validate_acl_tests(data.get("tests", [])))
    return errors


def _validate_acl_tests(tests: list[dict]) -> list[str]:
    """Check mandatory accept and deny assertions in ACL tests."""
    errors: list[str] = []
    by_src: dict[str, tuple[set[str], set[str]]] = {}
    for entry in tests:
        acc, den = by_src.setdefault(entry.get("src", ""), (set(), set()))
        acc.update(entry.get("accept", []))
        den.update(entry.get("deny", []))

    if "docs-hub:443" not in by_src.get("owner-laptop", (set(), set()))[0]:
        errors.append("acl tests: missing accept test owner-laptop -> docs-hub:443")
    for agent in AGENT_HOSTS:
        acc, den = by_src.get(agent, (set(), set()))
        if "docs-hub:8780" not in acc:
            errors.append(f"acl tests: missing accept test {agent} -> docs-hub:8780")
        for port in AGENT_DENY_PORTS:
            if f"docs-hub:{port}" not in den:
                errors.append(f"acl tests: missing deny test {agent} -> docs-hub:{port}")
    hub_acc, hub_den = by_src.get("docs-hub", (set(), set()))
    if hub_acc or not hub_den:
        errors.append("acl tests: missing outbound deny test proving docs-hub cannot reach other hosts")
    return errors


def validate_compose_file(path: Path, expect_boot_timeout: bool) -> list[str]:
    """Validate one Tailscale Sidecar Docker Compose variant."""
    errors: list[str] = []
    text = path.read_text(encoding="utf-8")
    active = active_lines(text)

    required_tokens = (
        "down -v",
        TAILSCALE_IMAGE,
        "TS_HOSTNAME: docs-hub",
        'TS_USERSPACE: "true"',
        'TS_AUTH_ONCE: "true"',
        "TS_SERVE_CONFIG: /config/serve-config.json",
        "tailscale-docs-hub-state:/var/lib/tailscale",
        "./data/docs:/data/docs",
        "docs-gateway-state:/data/state",
        "siyuan-docs-workspace:/siyuan/workspace",
        "docs-hub-net",
        '--accessAuthCode="$$AUTH_CODE"',
    )
    for token in required_tokens:
        if token not in text:
            errors.append(f"{path.name}: missing required directive/comment '{token}'")

    for env_line in GATEWAY_ENV_VARS:
        if env_line not in active:
            errors.append(f"{path.name}: missing aligned docs-gateway env '{env_line}'")

    if "SIYUAN_ACCESS_AUTH_CODE_FILE" in text:
        errors.append(f"{path.name}: forbidden unsupported env SIYUAN_ACCESS_AUTH_CODE_FILE")
    if active.count("siyuan-docs-secrets:/siyuan/secrets:ro") != 2:
        errors.append(f"{path.name}: siyuan-docs-secrets:/siyuan/secrets:ro must be mounted on both docs-gateway and siyuan-docs")

    has_timeout = "TS_BOOT_TIMEOUT" in active
    if expect_boot_timeout != has_timeout:
        msg = "must define" if expect_boot_timeout else "must NOT define"
        errors.append(f"{path.name}: compose {msg} TS_BOOT_TIMEOUT")

    if len(re.findall(r'network_mode:\s*"?service:tailscale-docs-hub"?', active)) != 2:
        errors.append(f"{path.name}: expected 2 services using service:tailscale-docs-hub")
    if re.search(r'network_mode:\s*"?host"?', active):
        errors.append(f"{path.name}: forbidden network_mode: host")
    if re.search(r"^\s+ports:\s*$", active, re.MULTILINE):
        errors.append(f"{path.name}: forbidden host ports publishing")
    for bad_mount in ("/home/", "/var/run/docker.sock"):
        if bad_mount in active:
            errors.append(f"{path.name}: forbidden host mount '{bad_mount}'")
    return errors


def validate_runbook(deploy_dir: Path) -> list[str]:
    """Validate ownership, TS_USERSPACE defense note, and smoke checks in RUNBOOK_DEPLOY.md."""
    text = (deploy_dir / "RUNBOOK_DEPLOY.md").read_text(encoding="utf-8")
    checks = (
        ("chown -R 1000:1000 /data/state" in text, "missing 'chown -R 1000:1000 /data/state' for gateway user"),
        (all(t in text for t in ("TS_USERSPACE", "8781", "6806")), "missing TS_USERSPACE defense-in-depth boundary note"),
        ("GET https://docs-hub.<TAILNET_DOMAIN>/approve" in text, "missing GET /approve smoke verification"),
        ("GET https://docs-hub.<TAILNET_DOMAIN>/dash" in text, "missing GET /dash smoke verification"),
    )
    return [f"RUNBOOK_DEPLOY.md: {msg}" for ok, msg in checks if not ok]


def validate_backup_script(deploy_dir: Path) -> list[str]:
    """Validate backup/sync_to_backup_nas.sh defaults and rsync compatibility."""
    active = active_lines((deploy_dir / "backup/sync_to_backup_nas.sh").read_text(encoding="utf-8"))
    checks = (
        ("DRY_RUN=1" in active, "must default to DRY_RUN=1"),
        ("--apply" in active and "--dry-run" in active, "must support --dry-run and --apply flags"),
        ("--rsync-path=" in active, "must pass --rsync-path for NAS rsync compatibility"),
        ("--protect-args" not in active, "must NOT pass --protect-args"),
    )
    return [f"sync_to_backup_nas.sh: {msg}" for ok, msg in checks if not ok]


def validate_hygiene(deploy_dir: Path) -> list[str]:
    """Scan all files under deploy_dir for secrets and non-loopback IPv4 literals."""
    errors: list[str] = []
    for path in sorted(deploy_dir.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        rel = path.relative_to(deploy_dir)
        text = path.read_text(encoding="utf-8")
        for match in IPV4_RE.finditer(text):
            if match.group(0) != "127.0.0.1":
                errors.append(f"{rel}: forbidden non-loopback IPv4 literal '{match.group(0)}'")
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                errors.append(f"{rel}: detected forbidden secret pattern ({label})")
    return errors


def validate_all(deploy_dir: Path) -> list[str]:
    """Run all bundle validators and return a list of error strings."""
    errors = [f"missing required deliverable: {rel}" for rel in REQUIRED_FILES if not (deploy_dir / rel).is_file()]
    if errors:
        return errors
    errors.extend(validate_serve_config(deploy_dir))
    errors.extend(validate_acl(deploy_dir))
    errors.extend(validate_compose_file(deploy_dir / "compose/docs-hub.first-login.compose.yaml", True))
    errors.extend(validate_compose_file(deploy_dir / "compose/docs-hub.steady.compose.yaml", False))
    errors.extend(validate_runbook(deploy_dir))
    errors.extend(validate_backup_script(deploy_dir))
    errors.extend(validate_hygiene(deploy_dir))
    return errors


def main() -> int:
    deploy_dir = Path(__file__).resolve().parent
    errors = validate_all(deploy_dir)
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print(f"PASS: deploy bundle validated cleanly ({deploy_dir})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
