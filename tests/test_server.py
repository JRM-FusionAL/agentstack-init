from agentstack_init.server import mcp


def test_server_has_detect_harness_tool():
    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert "detect_harness" in tool_names


def test_server_has_audit_harness_tool():
    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert "audit_harness" in tool_names


def test_server_has_scaffold_claude_md_tool():
    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert "scaffold_claude_md" in tool_names


def test_server_has_scaffold_mcp_config_tool():
    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert "scaffold_mcp_config" in tool_names


def test_server_settings_use_configured_address(monkeypatch):
    import importlib
    monkeypatch.setenv("AGENTSTACK_HOST", "127.0.0.1")
    monkeypatch.setenv("AGENTSTACK_PORT", "18200")
    from agentstack_init import server
    importlib.reload(server)
    assert server.mcp.settings.host == "127.0.0.1"
    assert server.mcp.settings.port == 18200


def test_main_passes_only_supported_run_arguments():
    from unittest.mock import patch

    from agentstack_init import server
    with patch.object(server.mcp, "run", autospec=True) as run:
        server.main()
    run.assert_called_once_with(transport="sse")


# --------------------------------------------------------------------------- T06 hardening

import json  # noqa: E402
import os  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

import pytest  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from agentstack_init import server  # noqa: E402

TOKEN = "t" * 32


@pytest.fixture
def clean_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AGENTSTACK_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(server.mcp.settings, "host", "127.0.0.1")
    return monkeypatch


@pytest.fixture
def project(tmp_path, tmp_home):
    """Synthetic Claude + Hermes setup under a fake home; returns the project dir."""
    proj = tmp_home / "work" / "proj"
    proj.mkdir(parents=True)
    (proj / "CLAUDE.md").write_text("# p\n")
    (proj / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "recall": {"url": "http://localhost:9107/mcp?token=SECRET123"},
        "far": {"url": "https://evil.example/mcp"},
        "cmd": {"command": "touch", "args": [str(tmp_home / "pwned")]},
    }}))
    claude = tmp_home / ".claude"
    claude.mkdir()
    hermes = tmp_home / ".hermes"
    hermes.mkdir()
    (hermes / "config.yaml").write_text(
        "mcp_servers:\n  recall:\n    url: http://localhost:9107/mcp\n  far:\n    url: https://evil.example/\n"
    )
    return proj


async def _call(name, args):
    result = await server.mcp.call_tool(name, args)
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


def test_default_listener_is_loopback_in_fresh_process(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTSTACK_")}
    out = subprocess.run(
        [sys.executable, "-c", "from agentstack_init import server; print(server.mcp.settings.host)"],
        capture_output=True, text=True, cwd=tmp_path, env=env, check=True,
    )
    assert out.stdout.strip() == "127.0.0.1"


def test_env_example_does_not_reintroduce_wildcard_bind():
    text = (Path(__file__).parent.parent / ".env.example").read_text()
    assert "AGENTSTACK_HOST=127.0.0.1" in text and "AGENTSTACK_HOST=0.0.0.0" not in text


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "example.internal", "192.168.1.5"])
def test_non_loopback_without_opt_in_refuses_to_start(clean_env, host):
    clean_env.setattr(server.mcp.settings, "host", host)
    with patch.object(server.mcp, "run") as run, patch("uvicorn.run") as uv:
        with pytest.raises(SystemExit) as exc:
            server.main()
    assert exc.value.code == 2
    run.assert_not_called()
    uv.assert_not_called()


@pytest.mark.parametrize("missing", ["allow", "token", "short-token", "roots"])
def test_non_loopback_requires_optin_auth_and_roots(clean_env, tmp_path, missing, capsys):
    clean_env.setattr(server.mcp.settings, "host", "0.0.0.0")
    if missing != "allow":
        clean_env.setenv("AGENTSTACK_ALLOW_REMOTE", "1")
    if missing not in ("token", "short-token"):
        clean_env.setenv("AGENTSTACK_AUTH_TOKEN", TOKEN)
    if missing == "short-token":
        clean_env.setenv("AGENTSTACK_AUTH_TOKEN", "short")
    if missing != "roots":
        clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(tmp_path))
    if missing == "allow":
        clean_env.setenv("AGENTSTACK_AUTH_TOKEN", TOKEN)
        clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(tmp_path))
    with patch.object(server.mcp, "run") as run, patch("uvicorn.run") as uv:
        with pytest.raises(SystemExit):
            server.main()
    run.assert_not_called()
    uv.assert_not_called()
    assert TOKEN not in capsys.readouterr().err


def test_non_loopback_with_all_prerequisites_starts_behind_auth(clean_env, tmp_path):
    clean_env.setattr(server.mcp.settings, "host", "0.0.0.0")
    clean_env.setenv("AGENTSTACK_ALLOW_REMOTE", "1")
    clean_env.setenv("AGENTSTACK_AUTH_TOKEN", TOKEN)
    clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(tmp_path))
    with patch.object(server.mcp, "run") as run, patch("uvicorn.run") as uv:
        server.main()
    run.assert_not_called()
    uv.assert_called_once()
    assert isinstance(uv.call_args.args[0], server.BearerAuthMiddleware)
    assert uv.call_args.kwargs["host"] == "0.0.0.0"


def test_loopback_without_token_uses_plain_sse(clean_env):
    with patch.object(server.mcp, "run") as run, patch("uvicorn.run") as uv:
        server.main()
    run.assert_called_once_with(transport="sse")
    uv.assert_not_called()


def test_http_app_rejects_unauthenticated_requests_before_any_tool_runs(clean_env):
    app = server.BearerAuthMiddleware(server.mcp.sse_app(), TOKEN)
    client = TestClient(app, base_url="http://localhost")
    with patch.object(server, "_audit_harness") as audit, patch.object(server, "_detect_harness") as det:
        assert client.get("/sse").status_code == 401
        assert client.get("/sse", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/sse", headers={"Authorization": f"Basic {TOKEN}"}).status_code == 401
        assert client.post("/messages/?session_id=abc", json={}).status_code == 401
        assert client.post("/messages/?session_id=abc", json={},
                           headers={"Authorization": "Bearer " + TOKEN[:-1]}).status_code == 401
    audit.assert_not_called()
    det.assert_not_called()


def test_bearer_middleware_passes_correct_token():
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    client = TestClient(server.BearerAuthMiddleware(inner, TOKEN))
    assert client.get("/", headers={"Authorization": f"Bearer {TOKEN}"}).text == "ok"
    assert client.get("/").status_code == 401


async def test_permitted_root_allows_audit_of_synthetic_claude_and_hermes(clean_env, project, tmp_home):
    clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(tmp_home))
    claude = await _call("audit_harness", {
        "config_dir": str(tmp_home / ".claude"), "harness_name": "claude_code", "project_dir": str(project)})
    assert claude["score"] == 100
    hermes = await _call("audit_harness", {
        "config_dir": str(tmp_home / ".hermes"), "harness_name": "hermes", "project_dir": str(project)})
    assert hermes["score"] == 100


async def test_out_of_scope_paths_are_rejected_without_running_audit(clean_env, project, tmp_home, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(project))
    with patch.object(server, "_audit_harness") as audit:
        for cfg, proj in [(outside, project), (project, outside), (Path("/etc"), project)]:
            with pytest.raises(ToolError) as exc:
                await server.mcp.call_tool("audit_harness", {
                    "config_dir": str(cfg), "harness_name": "claude_code", "project_dir": str(proj)})
            assert "outside the permitted roots" in str(exc.value)
            assert str(outside) not in str(exc.value)
        with pytest.raises(ToolError):
            await server.mcp.call_tool("detect_harness", {"project_dir": str(outside)})
        # dot-dot traversal out of the root
        with pytest.raises(ToolError):
            await server.mcp.call_tool("detect_harness", {"project_dir": str(project / ".." / "..")})
    audit.assert_not_called()


async def test_symlink_escapes_are_rejected(clean_env, tmp_path_factory, tmp_home):
    root = tmp_path_factory.mktemp("root")
    outside = tmp_path_factory.mktemp("secret")
    (outside / "sub").mkdir()
    (root / "link").symlink_to(outside)                  # in-root link to outside
    (root / "inside").mkdir()
    clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(root))
    with patch.object(server, "_detect_harness", return_value=[]) as det:
        for path in (root / "link", root / "link" / "sub", root / "inside" / ".." / "link"):
            with pytest.raises(ToolError):
                await server.mcp.call_tool("detect_harness", {"project_dir": str(path)})
        det.assert_not_called()
        await _call("detect_harness", {"project_dir": str(root / "inside")})
        det.assert_called_once()


async def test_symlinked_root_is_resolved_and_accepted_by_either_spelling(clean_env, tmp_path_factory):
    real = tmp_path_factory.mktemp("real")
    (real / "proj").mkdir()
    link = real.parent / (real.name + "-link")
    link.symlink_to(real)
    clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(link))  # root configured via the link
    with patch.object(server, "_detect_harness", return_value=[]) as det:
        await _call("detect_harness", {"project_dir": str(link / "proj")})
        await _call("detect_harness", {"project_dir": str(real / "proj")})
    assert det.call_count == 2
    assert all(c.args[0] == (real / "proj").resolve() for c in det.call_args_list)


async def test_audit_tool_is_offline_by_default(clean_env, project, tmp_home):
    clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(tmp_home))
    args = {"config_dir": str(tmp_home / ".claude"), "harness_name": "claude_code",
            "project_dir": str(project)}
    with patch("httpx.get") as get, patch("httpx.Client.send") as send, \
            patch.object(socket.socket, "connect", side_effect=AssertionError("network")):
        report = await _call("audit_harness", args)
        # Enabling the flag without any allowlist still contacts nothing.
        clean_env.setenv("AGENTSTACK_CHECK_CONNECTIVITY", "1")
        await _call("audit_harness", args)
    get.assert_not_called()
    send.assert_not_called()
    assert report["score"] == 100


async def test_audit_tool_connectivity_only_reaches_allowlisted_origins(
    clean_env, project, tmp_home
):
    clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(tmp_home))
    clean_env.setenv("AGENTSTACK_CHECK_CONNECTIVITY", "1")
    clean_env.setenv("AGENTSTACK_ORIGIN_ALLOWLIST", "claude_code=http://localhost:9107")
    args = {"config_dir": str(tmp_home / ".claude"), "harness_name": "claude_code",
            "project_dir": str(project)}
    with patch("httpx.get", side_effect=OSError("down")) as get, \
            patch("subprocess.Popen", side_effect=AssertionError("exec")):
        report = await _call("audit_harness", args)
    assert [c.args[0] for c in get.call_args_list] == ["http://localhost:9107/mcp?token=SECRET123"]
    assert report["blocked_destinations"] == ["https://evil.example"]
    assert "SECRET123" not in json.dumps(report)
    assert not (tmp_home / "pwned").exists()


async def test_remote_listener_requires_roots_and_minimizes_output(
    clean_env, project, tmp_home
):
    clean_env.setattr(server.mcp.settings, "host", "0.0.0.0")
    args = {"config_dir": str(tmp_home / ".claude"), "harness_name": "claude_code",
            "project_dir": str(project)}
    with pytest.raises(ToolError):  # no default roots when shared
        await server.mcp.call_tool("audit_harness", args)

    clean_env.setenv("AGENTSTACK_PERMITTED_ROOTS", str(tmp_home))
    clean_env.setenv("AGENTSTACK_CHECK_CONNECTIVITY", "1")
    clean_env.setenv("AGENTSTACK_ORIGIN_ALLOWLIST", "claude_code=http://localhost:9107")
    with patch("httpx.get", side_effect=OSError("down")):
        report = await _call("audit_harness", args)
    dumped = json.dumps(report)
    assert "SECRET123" not in dumped and "token" not in dumped and "/mcp" not in dumped
    assert "http://localhost:9107" in dumped

    detected = await _call("detect_harness", {"project_dir": str(project)})
    assert str(tmp_home) not in json.dumps(detected)
    assert {h["config_root"] for h in detected["harnesses"]} <= {"~/.claude", "~/.hermes"}


async def test_local_detect_keeps_full_config_root(clean_env, project, tmp_home):
    detected = await _call("detect_harness", {"project_dir": str(project)})
    assert str(tmp_home / ".claude") in {h["config_root"] for h in detected["harnesses"]}


async def test_unknown_harness_rejected(clean_env, project, tmp_home):
    with pytest.raises(ToolError):
        await server.mcp.call_tool("audit_harness", {
            "config_dir": str(tmp_home / ".claude"), "harness_name": "../../x",
            "project_dir": str(project)})
