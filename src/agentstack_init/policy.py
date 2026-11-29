"""Access-control helpers for the audit service.

Everything here is pure (no network, no subprocesses) so the CLI and the
MCP server can share one definition of "permitted root", "allowed origin"
and "redacted output".
"""
from __future__ import annotations

import ipaddress
import os
from collections.abc import Iterable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

SUPPORTED_HARNESSES = ("claude_code", "hermes")
MIN_REMOTE_TOKEN_LENGTH = 16
_DEFAULT_PORTS = {"http": 80, "https": 443}


class PolicyError(ValueError):
    """A request or configuration was refused by policy.

    Messages are deliberately generic: they never echo resolved real paths,
    configured roots, or credentials back to the caller.
    """


# --------------------------------------------------------------------------- listener


def is_loopback_host(host: str | None) -> bool:
    """True only for the literal name ``localhost`` or a loopback IP literal.

    ``0.0.0.0``, ``::``, the empty string and every other hostname are treated as
    non-loopback so the check fails closed.
    """
    if not host:
        return False
    candidate = host.strip().lower()
    if candidate == "localhost":
        return True
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def validate_listener(
    host: str,
    *,
    allow_remote: bool,
    token: str | None,
    roots_raw: str | None,
) -> None:
    """Raise PolicyError unless the listener configuration is safe to start."""
    if is_loopback_host(host):
        return
    problems: list[str] = []
    if not allow_remote:
        problems.append("set AGENTSTACK_ALLOW_REMOTE=1 to opt in to a non-loopback listener")
    if not token or len(token) < MIN_REMOTE_TOKEN_LENGTH:
        problems.append(
            "set AGENTSTACK_AUTH_TOKEN to a secret of at least "
            f"{MIN_REMOTE_TOKEN_LENGTH} characters"
        )
    if not parse_roots(roots_raw):
        problems.append("set AGENTSTACK_PERMITTED_ROOTS to the directories clients may audit")
    if problems:
        raise PolicyError(
            "refusing to listen on a non-loopback address: " + "; ".join(problems)
        )


# --------------------------------------------------------------------------- paths


def parse_roots(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part for part in raw.split(os.pathsep) if part.strip()]


def resolve_roots(raw_roots: Iterable[str | Path]) -> list[Path]:
    """Realpath each root (following a symlinked root); drop roots that do not exist."""
    resolved: list[Path] = []
    for raw in raw_roots:
        try:
            root = Path(raw).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if root.is_dir():
            resolved.append(root)
    return resolved


def path_within(path: Path, roots: Sequence[Path]) -> bool:
    """True when the realpath of *path* (all ancestors and the leaf followed) is under a root."""
    try:
        real = Path(os.path.realpath(path))
    except (OSError, ValueError):
        return False
    return any(real == root or real.is_relative_to(root) for root in roots)


def resolve_within(path: str | Path, roots: Sequence[Path], what: str = "path") -> Path:
    """Return the realpath of *path* if it lies under a permitted root, else raise.

    The returned (resolved) path is what callers must use afterwards, so a
    symlink swapped in after the check is not followed.
    """
    if not roots:
        raise PolicyError(f"{what} rejected: no permitted roots are configured")
    try:
        real = Path(os.path.realpath(Path(path).expanduser()))
    except (OSError, ValueError):
        raise PolicyError(f"{what} rejected: not a valid path") from None
    if not any(real == root or real.is_relative_to(root) for root in roots):
        raise PolicyError(f"{what} rejected: outside the permitted roots")
    return real


def display_path(path: Path, *, remote: bool) -> str:
    """Local callers get the full path; remote callers get a home-relative label only."""
    if not remote:
        return str(path)
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return "<redacted>"


# --------------------------------------------------------------------------- URLs


def redact_url(url: str, *, origin_only: bool = False) -> str:
    """Drop userinfo, query string and fragment (and the path too when *origin_only*)."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "<invalid-url>"
    if not parts.scheme or not host:
        return "<invalid-url>"
    shown_host = f"[{host}]" if ":" in host else host
    netloc = shown_host + (f":{port}" if port else "")
    path = "" if origin_only else parts.path
    return f"{parts.scheme}://{netloc}{path}"


def origin_of(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, effective port) for an http(s) URL without userinfo, else None."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not host or "@" in parts.netloc:
        return None
    return scheme, host.lower().rstrip("."), port or _DEFAULT_PORTS[scheme]


class OriginAllowlist:
    """Explicit per-harness set of origins connectivity checks may contact.

    Empty means no destination is allowed. Matching is on the parsed
    (scheme, host, port) tuple, never on string prefixes.
    """

    def __init__(self, by_harness: dict[str, set[tuple[str, str, int]]] | None = None):
        self._by_harness = by_harness or {}

    @classmethod
    def from_entries(cls, entries: Iterable[str]) -> "OriginAllowlist":
        """Entries look like ``claude_code=http://localhost:9107``."""
        table: dict[str, set[tuple[str, str, int]]] = {}
        for entry in entries:
            entry = entry.strip()
            if not entry:
                continue
            harness, sep, origin = entry.partition("=")
            harness = harness.strip()
            if not sep or harness not in SUPPORTED_HARNESSES:
                raise PolicyError(
                    "origin entries must look like <harness>=<scheme://host[:port]> "
                    f"with harness one of {', '.join(SUPPORTED_HARNESSES)}"
                )
            parsed = origin_of(origin.strip())
            if parsed is None:
                raise PolicyError("origin entries must be http(s) origins without credentials")
            table.setdefault(harness, set()).add(parsed)
        return cls(table)

    @classmethod
    def from_env(cls, raw: str | None) -> "OriginAllowlist":
        return cls.from_entries((raw or "").split(","))

    def allows(self, harness: str, url: str) -> bool:
        parsed = origin_of(url)
        return parsed is not None and parsed in self._by_harness.get(harness, set())

    def __bool__(self) -> bool:
        return any(self._by_harness.values())
