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
    name = sandbox.agent_name(role)
    meta = frontmatter(sandbox.agent_definition(role, name))
    tools = re.fullmatch(r"\[(.*)\]", meta["tools"]).group(1).split(", ")
    assert meta["name"] == name
    assert meta["mainAgent"] == "true" and meta["subagent"] == "false"
    # the work folder's own hooks, rules and agents stay out (they run outside the sandbox)
    assert meta["inheritCustomizations"] == "false"
    # but the bridge's own MCP tools stay (folders with their own MCP config are refused)
    assert meta["inheritMcp"] == "true"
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
        name = argv[argv.index("--agent") + 1]
        assert re.fullmatch(r"ai-bridge-reviewer-[0-9a-f]{12}", name)
        assert argv[-2:] == ["-p", "x"]  # -p stays last
        definition = folder / ".agents" / "agents" / f"{name}.md"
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
    assert call["args"][call["args"].index("--agent") + 1].startswith("ai-bridge-reviewer-")
    assert "tools: [read_file]" in call["agent"]


def test_writable_folder_becomes_a_write_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    work = tmp_path / "home" / "jobs" / "1" / "workspace"
    work.mkdir(parents=True)
    allow = sandbox.agy_settings([], read_only=False, web=False, writable=work)["permissions"]["allow"]
    assert allow == [sandbox.BRIDGE_TOOLS_RULE, f"write_file({work.resolve()})"]
    assert "write_file" not in json.dumps(sandbox.agy_settings([], read_only=False, web=False))


@pytest.mark.parametrize("bad", ["home", "root", "parens"])
def test_writable_folder_is_refused_when_too_broad(tmp_path, monkeypatch, bad):
    home = tmp_path / "home"
    (home / "a(b)").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    path = {"home": home, "root": Path("/"), "parens": home / "a(b)"}[bad]
    with pytest.raises(ValueError):
        sandbox.agy_settings([], read_only=False, web=False, writable=path)


def test_read_only_roles_never_get_a_write_rule(tmp_path):
    with pytest.raises(ValueError):
        sandbox.agy_settings([], read_only=True, web=False, writable=tmp_path)


def test_agent_names_differ_per_run():
    """A repo cannot plant .agents/agents/<our name>.md: it cannot know the name."""
    names = {sandbox.agent_name("coder") for _ in range(20)}
    assert len(names) == 20


@pytest.mark.parametrize("bad", ["a?b", "a[b]", "a,b", "a\nb"])
def test_writable_folder_refuses_rule_syntax(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    path = tmp_path / "home" / bad
    path.mkdir(parents=True)
    with pytest.raises(ValueError):
        sandbox.agy_settings([], read_only=False, web=False, writable=path)
