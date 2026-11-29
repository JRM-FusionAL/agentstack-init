from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx
import yaml

from ..policy import OriginAllowlist, path_within, redact_url


@dataclass
class AuditIssue:
    severity: str   # "error" | "warning"
    code: str
    message: str
    fix: str


@dataclass
class AuditReport:
    harness: str
    issues: list[AuditIssue] = field(default_factory=list)
    score: int = 100
    # Origins a requested connectivity check refused to contact (redacted).
    blocked_destinations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        if not data["blocked_destinations"]:
            del data["blocked_destinations"]  # keep the documented report shape
        return data


@dataclass
class _Ctx:
    """Per-audit controls. Defaults reproduce the local, unrestricted CLI behaviour
    except that no network request is made unless an allowlist is supplied."""
    harness: str
    roots: Sequence[Path] | None = None
    connectivity: OriginAllowlist | None = None
    minimal: bool = False
    blocked: list[str] = field(default_factory=list)

    def readable(self, path: Path) -> bool:
        return self.roots is None or path_within(path, self.roots)

    def show(self, url: str) -> str:
        return redact_url(url, origin_only=self.minimal)


def audit_harness(
    config_dir: Path,
    harness_name: str,
    project_dir: Path,
    *,
    roots: Sequence[Path] | None = None,
    connectivity: OriginAllowlist | None = None,
    minimal: bool = False,
) -> AuditReport:
    """Audit a harness config as data.

    roots: when given, every file read must resolve (realpath) under one of them.
    connectivity: explicit per-harness origin allowlist. None (the default) means
        offline: no network request is made. Server commands are never executed.
    minimal: reduce URLs in the output to scheme://host[:port].
    """
    ctx = _Ctx(harness=harness_name, roots=roots, connectivity=connectivity, minimal=minimal)
    if harness_name == "claude_code":
        issues = _audit_claude_code(config_dir, project_dir, ctx)
    elif harness_name == "hermes":
        issues = _audit_hermes(config_dir, ctx)
    else:
        issues = []

    errors = sum(1 for i in issues if i.severity == "error")
    warnings = sum(1 for i in issues if i.severity == "warning")
    score = max(0, 100 - errors * 20 - warnings * 5)

    return AuditReport(
        harness=harness_name, issues=issues, score=score, blocked_destinations=ctx.blocked
    )


def _audit_claude_code(config_dir: Path, project_dir: Path, ctx: _Ctx) -> list[AuditIssue]:
    issues: list[AuditIssue] = []

    claude_md = project_dir / "CLAUDE.md"
    if not (ctx.readable(claude_md) and claude_md.exists()):
        issues.append(AuditIssue(
            severity="error",
            code="MISSING_CLAUDE_MD",
            message="CLAUDE.md not found at project root",
            fix="Run: agentstack-init init --harness claude_code",
        ))

    servers = _collect_claude_code_servers(config_dir, project_dir, ctx)
    if not servers:
        issues.append(AuditIssue(
            severity="error",
            code="MISSING_MCP_CONFIG",
            message="No MCP servers configured (checked .mcp.json and ~/.claude.json)",
            fix="Run: agentstack-init init --harness claude_code",
        ))
    else:
        issues.extend(_check_mcp_servers(servers, ctx))

    return issues


def _collect_claude_code_servers(config_dir: Path, project_dir: Path, ctx: _Ctx) -> dict:
    """Gather MCP servers from the locations Claude Code actually reads:
    <project>/.mcp.json (project scope), then ~/.claude.json top-level
    mcpServers and its per-project projects[<abs path>].mcpServers entry."""
    servers: dict = {}

    servers.update(_read_mcp_servers_json(project_dir / ".mcp.json", ctx))

    claude_json = config_dir.parent / ".claude.json"
    if not ctx.readable(claude_json):
        return servers
    try:
        user_config = json.loads(claude_json.read_text())
    except (json.JSONDecodeError, OSError):
        return servers

    if not isinstance(user_config, dict):
        return servers
    servers.update(_as_mapping(user_config.get("mcpServers")))
    projects = _as_mapping(user_config.get("projects"))
    project_entry = _as_mapping(projects.get(str(project_dir.resolve())))
    servers.update(_as_mapping(project_entry.get("mcpServers")))
    return servers


def _as_mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _read_mcp_servers_json(path: Path, ctx: _Ctx) -> dict:
    if not ctx.readable(path):
        return {}
    try:
        return _as_mapping(_as_mapping(json.loads(path.read_text())).get("mcpServers"))
    except (json.JSONDecodeError, OSError):
        return {}


def _audit_hermes(config_dir: Path, ctx: _Ctx) -> list[AuditIssue]:
    issues: list[AuditIssue] = []
    config_file = config_dir / "config.yaml"

    try:
        if not ctx.readable(config_file):
            raise OSError("outside permitted roots")
        raw = yaml.safe_load(config_file.read_text()) or {}
        if not isinstance(raw, dict):
            raise yaml.YAMLError("not a mapping")
    except (yaml.YAMLError, OSError):
        issues.append(AuditIssue(
            severity="error",
            code="UNREADABLE_CONFIG",
            message="~/.hermes/config.yaml is missing or unreadable",
            fix="Reinstall Hermes Agent or restore config.yaml",
        ))
        return issues

    # Hermes >= 0.15 stores servers as a top-level `mcp_servers` mapping;
    # older configs used a `mcp.servers` list. Accept either.
    servers = raw.get("mcp_servers") or _as_mapping(raw.get("mcp")).get("servers") or {}
    if not servers:
        issues.append(AuditIssue(
            severity="error",
            code="MISSING_MCP_CONFIG",
            message="No MCP servers configured in ~/.hermes/config.yaml (mcp_servers)",
            fix="Run: agentstack-init init --harness hermes",
        ))
    else:
        issues.extend(_check_mcp_servers(_normalize_servers(servers), ctx))

    return issues


def _normalize_servers(servers: object) -> dict:
    """Hermes stores servers as a name->config mapping or (legacy) a list of
    {name, url, ...} entries; return a name->config mapping either way."""
    if isinstance(servers, dict):
        return servers
    if isinstance(servers, list):
        return {
            str(item.get("name", f"server-{i}")): item
            for i, item in enumerate(servers)
            if isinstance(item, dict)
        }
    return {}


def _check_mcp_servers(servers: dict, ctx: _Ctx) -> list[AuditIssue]:
    """Reachability check for URL-based servers.

    Only runs when an explicit origin allowlist was supplied, and only contacts
    origins that list permits for this harness. ``command``/``args`` entries are
    data and are never read, resolved or executed.
    """
    issues: list[AuditIssue] = []
    if not ctx.connectivity:
        return issues

    for name, server in servers.items():
        if not isinstance(server, dict):
            continue
        url = server.get("url")
        if not (isinstance(url, str) and url.startswith("http")):
            continue
        shown = ctx.show(url)
        if not ctx.connectivity.allows(ctx.harness, url):
            ctx.blocked.append(redact_url(url, origin_only=True))
            continue
        try:
            httpx.get(url, timeout=2.0, follow_redirects=False)
        except Exception:
            issues.append(AuditIssue(
                severity="error",
                code="MCP_SERVER_UNREACHABLE",
                message=f"MCP server '{name}' unreachable at {shown}",
                fix=f"Ensure the service is running: {shown}",
            ))

    return issues
