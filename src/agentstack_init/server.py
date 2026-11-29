from __future__ import annotations

import hmac
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

from .harness.audit import audit_harness as _audit_harness
from .harness.detect import detect_harness as _detect_harness
from .harness.scaffold import scaffold_claude_md as _scaffold_claude_md
from .harness.scaffold import scaffold_mcp_config as _scaffold_mcp_config
from .policy import (
    SUPPORTED_HARNESSES,
    OriginAllowlist,
    PolicyError,
    display_path,
    is_loopback_host,
    parse_roots,
    resolve_roots,
    resolve_within,
    validate_listener,
)

load_dotenv()

# Loopback unless the operator explicitly chooses otherwise (see main()).
HOST = os.getenv("AGENTSTACK_HOST", "127.0.0.1")
PORT = int(os.getenv("AGENTSTACK_PORT", "8200"))

mcp = FastMCP("agentstack-init", host=HOST, port=PORT)


def _is_remote() -> bool:
    """Every client of a non-loopback listener is treated as remote."""
    return not is_loopback_host(mcp.settings.host)


def _permitted_roots() -> list[Path]:
    """Operator-selected roots, read per call. A shared listener has no default."""
    configured = parse_roots(os.getenv("AGENTSTACK_PERMITTED_ROOTS"))
    if configured:
        return resolve_roots(configured)
    if _is_remote():
        return []
    return resolve_roots([Path.home(), Path.cwd()])


def _scoped(path: str, what: str) -> Path:
    return resolve_within(path, _permitted_roots(), what)


@mcp.tool()
def detect_harness(project_dir: str = ".") -> dict:
    """Detect which AI harnesses (Claude Code, Hermes) are installed."""
    remote = _is_remote()
    results = _detect_harness(_scoped(project_dir, "project_dir"))
    return {
        "harnesses": [
            {
                "name": h.name,
                "version": h.version,
                "config_root": display_path(h.config_root, remote=remote),
                "known_issues": h.known_issues,
            }
            for h in results
        ]
    }


@mcp.tool()
def audit_harness(config_dir: str, harness_name: str, project_dir: str = ".") -> dict:
    """Audit a harness config for broken MCP wiring, missing CLAUDE.md, and unreachable servers."""
    if harness_name not in SUPPORTED_HARNESSES:
        raise PolicyError("unsupported harness")
    roots = _permitted_roots()
    config = resolve_within(config_dir, roots, "config_dir")
    project = resolve_within(project_dir, roots, "project_dir")
    # Connectivity checks are opt-in and limited to the operator's origin allowlist.
    connectivity = None
    if os.getenv("AGENTSTACK_CHECK_CONNECTIVITY") == "1":
        connectivity = OriginAllowlist.from_env(os.getenv("AGENTSTACK_ORIGIN_ALLOWLIST"))
    report = _audit_harness(
        config,
        harness_name,
        project,
        roots=roots,
        connectivity=connectivity,
        minimal=_is_remote(),
    )
    return report.to_dict()


@mcp.tool()
def scaffold_claude_md(harness_name: str, project_name: str) -> str:
    """Generate a CLAUDE.md scaffold tuned for the specified harness."""
    return _scaffold_claude_md(harness_name, project_name)


@mcp.tool()
def scaffold_mcp_config(harness_name: str) -> str:
    """Generate a ready-to-paste MCP server config block for the specified harness."""
    return _scaffold_mcp_config(harness_name)


class BearerAuthMiddleware:
    """Reject every HTTP request that lacks the shared bearer token."""

    def __init__(self, app, token: str):
        self.app = app
        self._token = token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        scheme, _, credential = headers.get(b"authorization", b"").decode("latin-1").partition(" ")
        if scheme.lower() == "bearer" and hmac.compare_digest(credential.encode(), self._token):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b"unauthorized"
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"text/plain"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b"Bearer"),
            ],
        })
        await send({"type": "http.response.body", "body": body})


def main() -> None:
    token = os.getenv("AGENTSTACK_AUTH_TOKEN") or None
    try:
        validate_listener(
            mcp.settings.host,
            allow_remote=os.getenv("AGENTSTACK_ALLOW_REMOTE") == "1",
            token=token,
            roots_raw=os.getenv("AGENTSTACK_PERMITTED_ROOTS"),
        )
    except PolicyError as exc:
        print(f"agentstack-init: {exc}", file=sys.stderr)
        raise SystemExit(2) from None

    if token:
        import uvicorn

        app = BearerAuthMiddleware(mcp.sse_app(), token)
        uvicorn.run(app, host=mcp.settings.host, port=mcp.settings.port)
        return
    mcp.run(transport="sse")


if __name__ == "__main__":
    main()
