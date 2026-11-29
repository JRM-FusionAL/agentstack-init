import pytest
import json
from pathlib import Path
from agentstack_init.harness.audit import audit_harness, AuditReport, AuditIssue


def test_flags_missing_claude_md(fake_claude_dir, tmp_path):
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_CLAUDE_MD" in codes


def test_no_claude_md_issue_when_present(fake_claude_dir, tmp_path):
    (tmp_path / "CLAUDE.md").write_text("# Project\n")
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_CLAUDE_MD" not in codes


def test_flags_missing_mcp_config_claude(fake_claude_dir, tmp_path):
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" in codes


def test_no_mcp_issue_when_project_mcp_json_has_servers(fake_claude_dir, tmp_path):
    (tmp_path / ".mcp.json").write_text(
        '{"mcpServers": {"recall": {"command": "uvx", "args": ["fusional-recall"]}}}'
    )
    (tmp_path / "CLAUDE.md").write_text("# Project\n")
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" not in codes


def test_no_mcp_issue_when_user_claude_json_has_servers(fake_claude_dir, tmp_path):
    (fake_claude_dir.parent / ".claude.json").write_text(
        '{"mcpServers": {"recall": {"command": "uvx", "args": ["fusional-recall"]}}}'
    )
    (tmp_path / "CLAUDE.md").write_text("# Project\n")
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" not in codes


def test_no_mcp_issue_when_claude_json_project_entry_has_servers(fake_claude_dir, tmp_path):
    import json as _json
    (fake_claude_dir.parent / ".claude.json").write_text(_json.dumps({
        "projects": {
            str(tmp_path.resolve()): {
                "mcpServers": {"recall": {"command": "uvx", "args": ["fusional-recall"]}}
            }
        }
    }))
    (tmp_path / "CLAUDE.md").write_text("# Project\n")
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" not in codes


def test_flags_mcp_config_present_but_empty(fake_claude_dir, tmp_path):
    (tmp_path / ".mcp.json").write_text('{"mcpServers": {}}')
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" in codes


def test_legacy_claude_mcp_settings_path_is_ignored(fake_claude_dir, tmp_path):
    # The pre-fix detector checked this path, which Claude Code never uses.
    (fake_claude_dir / "claude_mcp_settings.json").write_text(
        '{"mcpServers": {"ghost": {"command": "x"}}}'
    )
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" in codes


def test_score_100_when_no_issues(fake_claude_dir, tmp_path):
    (tmp_path / ".mcp.json").write_text(
        '{"mcpServers": {"recall": {"command": "uvx", "args": ["fusional-recall"]}}}'
    )
    (tmp_path / "CLAUDE.md").write_text("# Project\n")
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    assert report.score == 100


def test_score_decreases_with_errors(fake_claude_dir, tmp_path):
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    assert report.score < 100


def test_flags_missing_mcp_config_hermes(fake_hermes_dir, tmp_path):
    report = audit_harness(fake_hermes_dir, "hermes", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" in codes


def test_hermes_no_issue_when_servers_present_legacy_schema(fake_hermes_dir, tmp_path):
    (fake_hermes_dir / "config.yaml").write_text(
        "version: 0.15\nmcp:\n  servers:\n    - name: recall\n      url: http://localhost:9107/mcp\n"
    )
    report = audit_harness(fake_hermes_dir, "hermes", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" not in codes


def test_hermes_no_issue_with_real_mcp_servers_schema(fake_hermes_dir, tmp_path):
    # Hermes >= 0.15 stores servers as a top-level `mcp_servers` mapping.
    (fake_hermes_dir / "config.yaml").write_text(
        "version: 0.15\n"
        "mcp_servers:\n"
        "  fusional-recall:\n"
        "    url: http://localhost:9107/mcp\n"
        "  linear:\n"
        "    command: npx\n"
    )
    report = audit_harness(fake_hermes_dir, "hermes", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" not in codes


def test_hermes_flags_empty_mcp_servers_mapping(fake_hermes_dir, tmp_path):
    (fake_hermes_dir / "config.yaml").write_text("version: 0.15\nmcp_servers: {}\n")
    report = audit_harness(fake_hermes_dir, "hermes", tmp_path)
    codes = {i.code for i in report.issues}
    assert "MISSING_MCP_CONFIG" in codes


def test_to_dict_is_serialisable(fake_claude_dir, tmp_path):
    report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    d = report.to_dict()
    json.dumps(d)  # must not raise


# --------------------------------------------------------------------------- T06 hardening

import socket  # noqa: E402
import subprocess  # noqa: E402
from unittest.mock import patch  # noqa: E402

from agentstack_init.policy import OriginAllowlist, PolicyError, redact_url  # noqa: E402

LOCAL = "http://localhost:9107/mcp"


def _claude_project(tmp_path, servers):
    (tmp_path / "CLAUDE.md").write_text("# Project\n")
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))


def _hermes_config(hermes_dir, text):
    (hermes_dir / "config.yaml").write_text(text)


def _no_network(*args, **kwargs):
    raise AssertionError("network access attempted")


def test_offline_by_default_makes_zero_network_calls(fake_claude_dir, tmp_path):
    _claude_project(tmp_path, {"recall": {"url": LOCAL}, "far": {"url": "https://example.org/x"}})
    with patch("httpx.get") as get, patch("httpx.Client.send") as send, \
            patch.object(socket.socket, "connect", _no_network):
        report = audit_harness(fake_claude_dir, "claude_code", tmp_path)
    get.assert_not_called()
    send.assert_not_called()
    assert report.score == 100
    assert "blocked_destinations" not in report.to_dict()


def test_empty_allowlist_means_no_requests_even_when_requested(fake_claude_dir, tmp_path):
    _claude_project(tmp_path, {"recall": {"url": LOCAL}})
    with patch("httpx.get") as get:
        report = audit_harness(
            fake_claude_dir, "claude_code", tmp_path, connectivity=OriginAllowlist()
        )
    get.assert_not_called()
    assert report.blocked_destinations == []


def test_approved_local_origin_is_checked(fake_claude_dir, tmp_path):
    _claude_project(tmp_path, {"recall": {"url": LOCAL}})
    allow = OriginAllowlist.from_entries(["claude_code=http://localhost:9107"])
    with patch("httpx.get") as get:
        report = audit_harness(fake_claude_dir, "claude_code", tmp_path, connectivity=allow)
    get.assert_called_once()
    assert get.call_args.args[0] == LOCAL
    assert get.call_args.kwargs["follow_redirects"] is False
    assert report.issues == []


def test_unreachable_approved_origin_reports_redacted_url(fake_claude_dir, tmp_path):
    secret_url = "http://localhost:9107/mcp?token=SECRET123#frag"
    _claude_project(tmp_path, {"recall": {"url": secret_url}})
    allow = OriginAllowlist.from_entries(["claude_code=http://localhost:9107"])
    with patch("httpx.get", side_effect=OSError("down")):
        report = audit_harness(fake_claude_dir, "claude_code", tmp_path, connectivity=allow)
    assert [i.code for i in report.issues] == ["MCP_SERVER_UNREACHABLE"]
    dumped = json.dumps(report.to_dict())
    assert "SECRET123" not in dumped
    assert "http://localhost:9107/mcp" in dumped


def test_blocked_destinations_are_not_contacted(fake_claude_dir, tmp_path):
    _claude_project(tmp_path, {
        "meta": {"url": "http://169.254.169.254/latest/meta-data?token=SECRET123"},
        "other-port": {"url": "http://localhost:9999/mcp"},
        "userinfo": {"url": "http://localhost:9107@evil.example/mcp"},
        "wrong-harness": {"url": "http://127.0.0.1:9107/mcp"},
    })
    allow = OriginAllowlist.from_entries(["hermes=http://127.0.0.1:9107", "claude_code=http://localhost:9107"])
    with patch("httpx.get") as get:
        report = audit_harness(fake_claude_dir, "claude_code", tmp_path, connectivity=allow)
    get.assert_not_called()
    assert len(report.blocked_destinations) == 4
    assert report.issues == []  # a refusal is not a scored finding
    assert "SECRET123" not in json.dumps(report.to_dict())


def test_hermes_mapping_and_legacy_list_respect_allowlist(fake_hermes_dir, tmp_path):
    allow = OriginAllowlist.from_entries(["hermes=http://localhost:9107"])
    _hermes_config(fake_hermes_dir, (
        "mcp_servers:\n  ok:\n    url: http://localhost:9107/mcp\n"
        "  bad:\n    url: https://evil.example/mcp?key=SECRET123\n  stdio:\n    command: npx\n"
    ))
    with patch("httpx.get") as get:
        report = audit_harness(fake_hermes_dir, "hermes", tmp_path, connectivity=allow)
    assert [c.args[0] for c in get.call_args_list] == ["http://localhost:9107/mcp"]
    assert report.blocked_destinations == ["https://evil.example"]

    _hermes_config(fake_hermes_dir, (
        "mcp:\n  servers:\n    - name: ok\n      url: http://localhost:9107/mcp\n"
        "    - name: bad\n      url: http://10.0.0.5/mcp\n    - just-a-string\n"
    ))
    with patch("httpx.get") as get:
        report = audit_harness(fake_hermes_dir, "hermes", tmp_path, connectivity=allow)
    assert get.call_count == 1
    assert report.blocked_destinations == ["http://10.0.0.5"]


def test_hermes_default_audit_is_offline(fake_hermes_dir, tmp_path):
    _hermes_config(fake_hermes_dir, "mcp_servers:\n  ok:\n    url: http://localhost:9107/mcp\n")
    with patch("httpx.get") as get:
        report = audit_harness(fake_hermes_dir, "hermes", tmp_path)
    get.assert_not_called()
    assert report.issues == []


def test_audit_never_executes_discovered_commands(fake_claude_dir, fake_hermes_dir, tmp_path):
    marker = tmp_path / "executed"
    _claude_project(tmp_path, {
        "boom": {"command": "touch", "args": [str(marker)]},
        "web": {"url": LOCAL, "command": "touch", "args": [str(marker)]},
    })
    _hermes_config(fake_hermes_dir, f"mcp_servers:\n  boom:\n    command: touch\n    args: ['{marker}']\n")
    allow = OriginAllowlist.from_entries(["claude_code=http://localhost:9107"])
    with patch.object(subprocess, "Popen", side_effect=AssertionError("exec")) as popen, \
            patch("os.system", side_effect=AssertionError("exec")), \
            patch("os.posix_spawn", side_effect=AssertionError("exec"), create=True), \
            patch("httpx.get"):
        audit_harness(fake_claude_dir, "claude_code", tmp_path, connectivity=allow)
        audit_harness(fake_hermes_dir, "hermes", tmp_path, connectivity=allow)
    popen.assert_not_called()
    assert not marker.exists()


def test_roots_reject_symlinked_config_files(fake_claude_dir, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mcp.json").write_text('{"mcpServers": {"x": {"command": "y"}}}')
    (outside / "CLAUDE.md").write_text("# outside\n")
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".mcp.json").symlink_to(outside / "mcp.json")
    (root / "CLAUDE.md").symlink_to(outside / "CLAUDE.md")
    roots = [root.resolve()]
    codes = {i.code for i in audit_harness(fake_claude_dir, "claude_code", root, roots=roots).issues}
    assert {"MISSING_CLAUDE_MD", "MISSING_MCP_CONFIG"} <= codes
    # Without roots (local CLI) the same links are followed as before.
    codes = {i.code for i in audit_harness(fake_claude_dir, "claude_code", root).issues}
    assert codes == set()


def test_roots_allow_files_inside(fake_claude_dir, tmp_path):
    _claude_project(tmp_path, {"recall": {"command": "uvx"}})
    report = audit_harness(
        fake_claude_dir, "claude_code", tmp_path, roots=[tmp_path.resolve()]
    )
    assert report.score == 100


def test_redact_url_strips_credentials_query_and_fragment():
    assert redact_url("https://user:pw@host.example:8443/a/b?token=S#f") == "https://host.example:8443/a/b"
    assert redact_url("https://host.example/a?x=1", origin_only=True) == "https://host.example"
    assert redact_url("http://[::1]:9/p?q=1") == "http://[::1]:9/p"
    assert redact_url("not a url") == "<invalid-url>"


def test_minimal_output_hides_paths_and_queries(fake_claude_dir, tmp_path):
    _claude_project(tmp_path, {"recall": {"url": "http://localhost:9107/private/path?token=S"}})
    allow = OriginAllowlist.from_entries(["claude_code=http://localhost:9107"])
    with patch("httpx.get", side_effect=OSError):
        report = audit_harness(
            fake_claude_dir, "claude_code", tmp_path, connectivity=allow, minimal=True
        )
    dumped = json.dumps(report.to_dict())
    assert "private/path" not in dumped and "token" not in dumped
    assert "http://localhost:9107" in dumped


def test_allowlist_rejects_malformed_entries():
    for bad in ("http://localhost:9107", "claude_code=ftp://x", "claude_code=http://a@b", "other=http://x"):
        with pytest.raises(PolicyError):
            OriginAllowlist.from_entries([bad])
