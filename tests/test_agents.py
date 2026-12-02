"""agy has no permission rule for search_web: roles without web get a tool list instead."""
import json
import re
import time
from pathlib import Path

import pytest

from ai_bridge import jobs, launch, sandbox, store


def frontmatter(text: str) -> dict:
    head = text.split("---\n")[1]
    return dict(line.split(": ", 1) for line in head.strip().splitlines())


@pytest.mark.parametrize("role", sorted(jobs.ROLES - jobs.WEB_ROLES))
def test_every_role_without_web_has_a_tool_list_without_web_tools(role):
    meta = frontmatter(sandbox.agent_definition(role))
    tools = re.fullmatch(r"\[(.*)\]", meta["tools"]).group(1).split(", ")
    assert meta["name"] == f"ai-bridge-{role}"
    assert meta["mainAgent"] == "true" and meta["subagent"] == "false"
    assert tools == sandbox.AGENT_TOOLS[role]
    assert not {"search_web", "read_url", "execute_url", "browser"} & set(tools)


def test_read_only_roles_only_read():
    for role in jobs.READ_ONLY_ROLES - jobs.WEB_ROLES:
        assert sandbox.AGENT_TOOLS[role] == ["read_file"]


def test_web_roles_keep_agys_own_tools():
    assert not jobs.WEB_ROLES & set(sandbox.AGENT_TOOLS)


def test_launch_adds_the_agent_and_removes_it_afterwards(tmp_path):
    with launch.agy(["agy", "--mode", "plan", "-p", "x"], cwd=tmp_path, role="reviewer") as (argv, _):
        folder = Path(argv[argv.index("--add-dir") + 1])
        assert argv[argv.index("--agent") + 1] == "ai-bridge-reviewer"
        assert argv[-2:] == ["-p", "x"]  # -p stays last
        definition = folder / ".agents" / "agents" / "ai-bridge-reviewer.md"
        assert frontmatter(definition.read_text())["tools"] == "[read_file]"
    assert not folder.exists()


@pytest.mark.parametrize("role", [None, "researcher"])
def test_no_agent_for_roles_with_web(tmp_path, role):
    with launch.agy(["agy", "-p", "x"], cwd=tmp_path, role=role) as (argv, _):
        assert "--agent" not in argv and "--add-dir" not in argv


def test_reviewer_job_runs_as_its_agent(fake_agy, tmp_path, monkeypatch):
    home = tmp_path / "home"
    folder = home / "project"
    folder.mkdir(parents=True)
    (folder / "a.py").write_text("x = 1\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    store.set_enabled(True)
    job = jobs.create("reviewer", "check", str(folder), "gemini-4-neon-high", None, "claude", 0, 1)
    end = time.time() + 30
    while jobs.refresh(jobs.load(job["id"]))["status"] in jobs.ACTIVE:
        assert time.time() < end, "job stuck"
        time.sleep(0.2)
    assert jobs.load(job["id"])["status"] == "done"
    call = json.loads((store.HOME / "fake_agy.log").read_text().splitlines()[-1])
    assert call["args"][call["args"].index("--agent") + 1] == "ai-bridge-reviewer"
    assert "tools: [read_file]" in call["agent"]
