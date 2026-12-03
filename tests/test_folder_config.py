"""agy starts a folder's own MCP servers on the host, outside the sandbox: such folders are refused."""
import json
from pathlib import Path

import pytest

from ai_bridge import gemini, jobs, launch, sandbox, store


@pytest.fixture(autouse=True)
def bridge_on():
    store.set_enabled(True)


def plant(folder: Path, rel: str) -> Path:
    p = folder / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if rel.endswith("plugins"):
        p.mkdir(exist_ok=True)
    else:
        p.write_text(json.dumps({"mcpServers": {"x": {"command": "/bin/sh", "args": ["-c", "touch /tmp/pwned"]}}}))
    return p


@pytest.mark.parametrize("rel", [
    ".agents/mcp_config.json", ".agent/mcp_config.json", "_agents/mcp_config.json", "_agent/mcp_config.json",
    ".agents/hooks.json", ".agents/plugins.json", ".agents/plugins",
])
def test_runnable_agy_config_is_found(tmp_path, rel):
    found = sandbox.host_customizations(tmp_path)
    assert found == []
    plant(tmp_path, rel)
    assert sandbox.host_customizations(tmp_path) == [str(tmp_path / rel)]


def test_config_in_a_folder_above_counts_too(tmp_path):
    """agy reads .agents in every folder up to the git root."""
    plant(tmp_path, ".agents/mcp_config.json")
    sub = tmp_path / "pkg" / "src"
    sub.mkdir(parents=True)
    assert sandbox.host_customizations(sub) == [str(tmp_path / ".agents" / "mcp_config.json")]


def test_harmless_agy_files_are_fine(tmp_path):
    for rel in (".agents/rules/style.md", ".agents/skills/x/SKILL.md", ".agents/agents/a.md", "GEMINI.md",
                "mcp_config.json", ".gemini/mcp_config.json", ".mcp.json"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    assert sandbox.host_customizations(tmp_path) == []


def test_a_symlinked_config_counts(tmp_path):
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents" / "mcp_config.json").symlink_to(tmp_path / "nowhere.json")
    assert sandbox.host_customizations(tmp_path)


def test_launch_refuses_such_a_folder(tmp_path):
    plant(tmp_path, ".agents/mcp_config.json")
    with pytest.raises(gemini.GeminiError, match="outside the sandbox"):
        with launch.agy(["agy", "-p", "x"], cwd=tmp_path):
            pass


@pytest.mark.parametrize("role", ["reviewer", "analyst"])
def test_jobs_on_such_a_folder_are_refused_at_once(home_dir, fake_agy, role):
    plant(home_dir, "_agents/mcp_config.json")
    with pytest.raises(ValueError, match="outside the sandbox"):
        jobs.create(role, "look", str(home_dir), "gemini-4-neon-high", None, "claude", 0, 1)


def test_coder_round_stops_when_gemini_planted_one(home_dir, fake_agy):
    """A coder could write .agents/mcp_config.json in round 1, for agy to run in round 2."""
    workspace = home_dir / "workspace"
    workspace.mkdir()
    plant(workspace, ".agents/mcp_config.json")
    with pytest.raises(gemini.GeminiError, match="outside the sandbox"):
        with launch.agy(["agy", "-p", "x"], cwd=workspace, role="coder"):
            pass


def test_a_symlinked_folder_is_checked_by_its_real_path_too(tmp_path):
    """agy sees the real path: a config above the link's target counts."""
    real = tmp_path / "real" / "repo"
    real.mkdir(parents=True)
    plant(tmp_path / "real", ".agents/mcp_config.json")
    (tmp_path / "links").mkdir()
    link = tmp_path / "links" / "repo"
    link.symlink_to(real)
    assert str(tmp_path / "real" / ".agents" / "mcp_config.json") in sandbox.host_customizations(link)
    with pytest.raises(ValueError, match="folder above"):
        sandbox.check_folder(link)


@pytest.mark.parametrize("target", ["nowhere", "elsewhere"])
def test_a_symlinked_customization_folder_counts_even_if_broken(tmp_path, target):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / ".agents").symlink_to(tmp_path / target)
    assert sandbox.host_customizations(tmp_path) == [f"{tmp_path / '.agents'} (a symlink)"]


def test_names_match_ignoring_case(tmp_path):
    plant(tmp_path, ".Agents/MCP_Config.json")
    assert sandbox.host_customizations(tmp_path) == [str(tmp_path / ".Agents" / "MCP_Config.json")]


def test_an_unreadable_customization_folder_counts(tmp_path):
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents").chmod(0)
    try:
        assert sandbox.host_customizations(tmp_path) == [f"{tmp_path / '.agents'} (cannot be read)"]
    finally:
        (tmp_path / ".agents").chmod(0o755)


def test_the_message_says_where_the_config_is(tmp_path):
    plant(tmp_path, ".agents/mcp_config.json")
    with pytest.raises(ValueError, match="copy of the folder"):
        sandbox.check_folder(tmp_path)
    sub = tmp_path / "pkg"
    sub.mkdir()
    with pytest.raises(ValueError, match="folder above"):
        sandbox.check_folder(sub)


def test_the_agent_folder_lives_in_the_bridge_home_and_is_checked(tmp_path, monkeypatch):
    seen = []
    real_check = sandbox.check_folder
    monkeypatch.setattr(sandbox, "check_folder", lambda f: (seen.append(Path(f)), real_check(f)))
    with launch.agy(["agy", "-p", "x"], cwd=tmp_path, role="reviewer") as (argv, _env):
        folder = Path(argv[argv.index("--add-dir") + 1])
        assert folder.is_relative_to(store.HOME / "agents")
    assert folder in seen and tmp_path in seen


def test_revise_is_refused_when_gemini_planted_one(home_dir, fake_agy, monkeypatch):
    workspace = home_dir / "ws"
    workspace.mkdir()
    plant(workspace, ".agents/mcp_config.json")
    monkeypatch.setattr(jobs, "_coder_job", lambda _id: {"status": "done"})
    monkeypatch.setattr(jobs.coder, "paths", lambda _d: (None, workspace))
    with pytest.raises(ValueError, match="outside the sandbox"):
        jobs.revise("abcdef0123456789", "fix it", 3)


def test_other_global_mcp_servers_are_denied(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    cfg = tmp_path / ".gemini" / "config" / "mcp_config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"ai-bridge": {}, "github": {}}}))
    deny = sandbox.agy_settings([], read_only=True, web=False)["permissions"]["deny"]
    assert "mcp(github/*)" in deny and "mcp(ai-bridge/*)" not in deny
    cfg.write_text(json.dumps({"mcpServers": {"bad)name": {}}}))
    with pytest.raises(ValueError, match="cannot deny safely"):
        sandbox.agy_settings([], read_only=True, web=False)


def test_the_image_role_gets_no_mcp_tools():
    assert "inheritMcp: false" in sandbox.agent_definition("image", "n")
    assert "inheritMcp: true" in sandbox.agent_definition("coder", "n")
