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
