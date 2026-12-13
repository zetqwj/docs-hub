"""Pluggable token stores and strict secret-redaction utilities."""

from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Callable, Iterable, Mapping, Protocol, runtime_checkable

from docs_hub_mcp.detector import PROJECT_SLUG_RE

ENV_TOKEN_VAR = "DOCS_HUB_TOKEN"
KEYCHAIN_SERVICE_PREFIX = "docs-hub-token:"
REDACTED_MARKER = "[REDACTED]"

_BEARER_RE = re.compile(r"(?i)(bearer\s+)([^\s\"',;]+)")
_AUTH_HEADER_RE = re.compile(r"(?im)(authorization\s*:\s*)(.+)$")
_JSON_SECRET_RE = re.compile(
    r'(?i)("(?:token|api_key|apikey|password|passwd|secret|access_key|auth_token|private_key)"\s*:\s*")([^"]*)(")'
)
_KNOWN_PREFIX_RE = re.compile(
    r"\b(?:nas_tok|ndg|tskey|ghp|gho|sk)-[A-Za-z0-9._-]{6,}\b"
)


class TokenStoreError(RuntimeError):
    """Base exception for token store retrieval failures."""


class TokenNotFoundError(TokenStoreError):
    """Raised when a required token is not configured or missing."""


@runtime_checkable
class TokenStore(Protocol):
    """Protocol for pluggable project/runtime authentication token stores."""

    def get_token(self, project: str | None = None) -> str:
        """Retrieve a bearer token for the given project or runtime."""
        ...

    def source_name(self, project: str | None = None) -> str:
        """Return a safe, non-secret description of where the token comes from."""
        ...


def redact_secrets(text: str, known_tokens: Iterable[str] = ()) -> str:
    """Scrub known tokens and common credential patterns from text."""
    if not text:
        return text
    result = text
    for token in sorted(
        {t for t in known_tokens if isinstance(t, str) and len(t) >= 4},
        key=len,
        reverse=True,
    ):
        result = result.replace(token, REDACTED_MARKER)
    result = _BEARER_RE.sub(rf"\1{REDACTED_MARKER}", result)
    result = _AUTH_HEADER_RE.sub(rf"\1{REDACTED_MARKER}", result)
    result = _JSON_SECRET_RE.sub(rf"\1{REDACTED_MARKER}\3", result)
    result = _KNOWN_PREFIX_RE.sub(REDACTED_MARKER, result)
    return result


def redact_obj(obj: Any, known_tokens: Iterable[str] = ()) -> Any:
    """Recursively redact secrets across JSON-like Python structures."""
    tokens = tuple(t for t in known_tokens if isinstance(t, str) and len(t) >= 4)
    if isinstance(obj, str):
        return redact_secrets(obj, tokens)
    if isinstance(obj, list):
        return [redact_obj(item, tokens) for item in obj]
    if isinstance(obj, tuple):
        return [redact_obj(item, tokens) for item in obj]
    if isinstance(obj, dict):
        cleaned: dict[Any, Any] = {}
        for key, value in obj.items():
            key_norm = str(key).strip().lower().replace("-", "_")
            if key_norm in {
                "token",
                "api_key",
                "apikey",
                "password",
                "passwd",
                "secret",
                "authorization",
                "access_token",
                "auth_token",
            }:
                cleaned[key] = REDACTED_MARKER
            else:
                cleaned[key] = redact_obj(value, tokens)
        return cleaned
    return obj


class EnvTokenStore:
    """Token store backed solely by a dedicated runtime environment variable.

    Used by Bot/Infra runtimes (`DOCS_HUB_TOKEN`) so they stay completely isolated
    from local per-project macOS Keychain entries.
    """

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        var_name: str = ENV_TOKEN_VAR,
    ) -> None:
        self._env = env
        self._var_name = var_name

    def get_token(self, project: str | None = None) -> str:
        source = os.environ if self._env is None else self._env
        token = source.get(self._var_name, "").strip()
        if not token:
            raise TokenNotFoundError(
                f"Environment variable '{self._var_name}' is not set or empty."
            )
        return token

    def source_name(self, project: str | None = None) -> str:
        return f"env:{self._var_name}"

    def __repr__(self) -> str:
        return f"EnvTokenStore(var_name={self._var_name!r})"


class MacOSKeychainStore:
    """Reads project-scoped tokens from macOS Keychain via `/usr/bin/security`."""

    def __init__(
        self,
        *,
        service_prefix: str = KEYCHAIN_SERVICE_PREFIX,
        timeout_seconds: float = 5.0,
        security_bin: str = "/usr/bin/security",
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self._service_prefix = service_prefix
        self._timeout_seconds = timeout_seconds
        self._security_bin = security_bin
        self._runner = runner or subprocess.run

    def _service_name(self, project: str | None) -> str:
        if not project or not PROJECT_SLUG_RE.match(project):
            raise TokenStoreError(
                "A valid project slug from .docs-hub.json is required for macOS Keychain lookup."
            )
        return f"{self._service_prefix}{project}"

    def get_token(self, project: str | None = None) -> str:
        service = self._service_name(project)
        cmd = [self._security_bin, "find-generic-password", "-s", service, "-w"]
        try:
            proc = self._runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=self._timeout_seconds,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TokenStoreError(
                f"macOS Keychain lookup timed out for service '{service}'."
            ) from exc
        except FileNotFoundError as exc:
            raise TokenStoreError(
                f"macOS Keychain CLI not found at '{self._security_bin}'."
            ) from exc
        except OSError as exc:
            raise TokenStoreError(
                f"macOS Keychain lookup failed for service '{service}': {exc.strerror or exc}"
            ) from exc

        if proc.returncode != 0:
            if proc.returncode == 44:
                raise TokenNotFoundError(
                    f"No macOS Keychain entry found for service '{service}'."
                )
            raise TokenStoreError(
                f"macOS Keychain lookup failed for service '{service}' (exit code {proc.returncode})."
            )

        token = (proc.stdout or "").strip()
        if not token:
            raise TokenNotFoundError(
                f"macOS Keychain entry for service '{service}' is empty."
            )
        return token

    def source_name(self, project: str | None = None) -> str:
        if project and PROJECT_SLUG_RE.match(project):
            return f"macos-keychain:{self._service_prefix}{project}"
        return "macos-keychain"

    def __repr__(self) -> str:
        return f"MacOSKeychainStore(service_prefix={self._service_prefix!r})"


class InMemoryTokenStore:
    """Deterministic in-memory token store for unit testing."""

    def __init__(
        self,
        tokens: Mapping[str, str] | None = None,
        *,
        default_token: str | None = None,
    ) -> None:
        self._tokens = dict(tokens or {})
        self._default_token = default_token

    def get_token(self, project: str | None = None) -> str:
        if project is not None and project in self._tokens:
            value = self._tokens[project].strip()
            if value:
                return value
        if self._default_token and self._default_token.strip():
            return self._default_token.strip()
        label = project or "<default>"
        raise TokenNotFoundError(f"No in-memory token configured for '{label}'.")

    def source_name(self, project: str | None = None) -> str:
        return f"in-memory:{project}" if project else "in-memory"

    def __repr__(self) -> str:
        return f"InMemoryTokenStore(projects={sorted(self._tokens.keys())!r})"


def resolve_token_store(
    env: Mapping[str, str] | None = None,
    *,
    env_var: str = ENV_TOKEN_VAR,
    keychain_timeout: float = 5.0,
) -> TokenStore:
    """Select EnvTokenStore for Bot/Infra runtimes, else MacOSKeychainStore.

    When `DOCS_HUB_TOKEN` is set, Keychain is never consulted so Bot/Infra
    runtimes stay strictly isolated from local project Keychain tokens.
    """
    source = os.environ if env is None else env
    if source.get(env_var, "").strip():
        return EnvTokenStore(env=source, var_name=env_var)
    return MacOSKeychainStore(timeout_seconds=keychain_timeout)
