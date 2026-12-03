import json
import subprocess
import time
from pathlib import Path

import pytest

from ai_bridge import config, jobs, store


def sh(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    home = tmp_path / "home"
    r = home / "projects" / "app"
    r.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (r / "main.py").write_text("print('hello')\n")
    (r / ".gitignore").write_text("*.log\n")
    sh("init", "-q", "-b", "main", cwd=r)
    sh("add", "-A", cwd=r)
    sh("commit", "-qm", "initial", cwd=r)
    return r


@pytest.fixture(autouse=True)
def bridge_on():
    store.set_enabled(True)


def start(repo, task):
    return jobs.create("coder", task, str(repo), "gemini-4-neon-high", None, "claude", 0, 1)


def wait(job_id, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        job = jobs.refresh(jobs.load(job_id))
        if job["status"] not in jobs.ACTIVE:
            return job
        time.sleep(0.2)
    raise AssertionError("job stuck")


def test_coder_changes_end_up_on_a_branch_only_after_approval(fake_agy, repo):
    head_before = sh("rev-parse", "HEAD", cwd=repo).strip()
    job = start(repo, "EDIT please add a line")
    done = wait(job["id"])
    assert done["status"] == "done", done
    info = done["coder"]
    assert info["changed"]
    # Nothing touched the real repo yet
    assert sh("rev-parse", "HEAD", cwd=repo).strip() == head_before
    assert sh("status", "--porcelain", cwd=repo) == ""
    _, patch = jobs.diff(job["id"])
    assert "edited by gemini" in patch and "new_file.txt" in patch
    assert ".git/" not in patch  # Gemini's planted .git folder is never content
    assert "__pycache__" not in patch  # build junk is excluded by default
    approved = jobs.approve(job["id"])
    assert approved["status"] == "approved"
    branch = approved["branch"]
    assert sh("rev-parse", "--abbrev-ref", "HEAD", cwd=repo).strip() == "main"
    assert "edited by gemini" in sh("show", f"{branch}:main.py", cwd=repo)
    assert sh("rev-parse", f"{branch}^", cwd=repo).strip() == head_before
    trailers = sh("log", "-1", "--format=%(trailers:key=Assisted-by,valueonly)", branch, cwd=repo)
    assert trailers.strip() == f"Gemini (gemini-4-neon-high) via ai-bridge job {job['id']}"
    assert not (jobs.job_dir(job["id"]) / "workspace").exists()


def test_planted_git_config_hooks_and_filters_never_run(fake_agy, repo):
    done = wait(start(repo, "EDIT")["id"])
    assert done["status"] == "done"
    jobs.approve(done["id"])
    assert not (store.HOME / "PWNED").exists()


def test_risk_flags(fake_agy, repo):
    done = wait(start(repo, "EDIT SYMLINK EXEC BINARY")["id"])
    risks = "\n".join(done["coder"]["risks"])
    assert "symlink: innocent_link -> /etc/passwd" in risks
    assert "made executable: run.sh" in risks
    assert "sensitive file changed: .gitattributes" in risks
    assert "binary file: blob.bin" in risks


def test_coder_settings_allow_commands_but_no_web(fake_agy, repo):
    log = store.HOME / "fake_agy.log"
    wait(start(repo, "EDIT")["id"])
    call = json.loads(log.read_text().splitlines()[0])
    args = call["args"]
    assert args[args.index("--mode") + 1] == "accept-edits"
    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
    assert "command(*)" not in settings["permissions"]["deny"]
    assert "read_url(*)" in settings["permissions"]["deny"]
    assert settings["sandboxProxy"]["http"]["address"] == "127.0.0.1:9"
    # the shell may write in the job's own copy, and nowhere else
    workspace = Path(call["cwd"]).resolve()
    assert workspace.name == "workspace" and workspace != repo.resolve()
    assert [r for r in settings["permissions"]["allow"] if r.startswith("write_file(")] == \
        [f"write_file({workspace})"]
    # agy has no permission rule for search_web: the coder runs as an agent without it
    assert args[args.index("--agent") + 1].startswith("ai-bridge-coder-")
    assert "tools: [read_file, edit_file, write_file, run_command, manage_task]" in call["agent"]
    assert not Path(args[args.index("--add-dir") + 1]).exists()  # cleaned up after the run


def test_no_changes_and_reject(fake_agy, repo):
    done = wait(start(repo, "do nothing")["id"])
    assert done["status"] == "done" and not done["coder"]["changed"]
    with pytest.raises(ValueError, match="no changes"):
        jobs.approve(done["id"])
    assert jobs.reject(done["id"])["status"] == "rejected"


def test_one_coder_per_repo_and_root_required(fake_agy, repo):
    config.save({"max_parallel_jobs": 2})
    first = start(repo, "SLEEP5 EDIT")
    with pytest.raises(ValueError, match="already coding"):
        start(repo, "EDIT again")
    with pytest.raises(ValueError, match="root folder of a git repository"):
        jobs.create("coder", "x", str(repo.parent), "gemini-4-neon-high", None, "claude", 0, 1)
    jobs.cancel(first["id"])


def test_dirty_repo_is_reported(fake_agy, repo):
    (repo / "main.py").write_text("uncommitted\n")
    job = start(repo, "EDIT")
    assert job["repo"]["dirty"] is True
    wait(job["id"])


# --- Revision rounds (gemini_revise) ------------------------------------------

def agy_calls():
    return [json.loads(line) for line in (store.HOME / "fake_agy.log").read_text().splitlines()]


def prompt_of(call):
    return call["args"][call["args"].index("-p") + 1]


def test_revise_continues_in_the_same_workspace_and_conversation(fake_agy, repo):
    first = wait(start(repo, "EDIT add a greeting")["id"])
    assert first["status"] == "done" and first["round"] == 1
    conv = first["conversation_id"]
    job = jobs.revise(first["id"], "ROUNDEDIT also print 'revised'", max_revisions=3)
    assert job["status"] == "queued" and job["round"] == 2
    done = wait(job["id"])
    assert done["status"] == "done", done.get("error")
    call = agy_calls()[-1]
    assert call["args"][call["args"].index("--conversation") + 1] == conv
    prompt = prompt_of(call)
    assert "revision round 2" in prompt and "ROUNDEDIT also print 'revised'" in prompt
    assert "Change request:" not in prompt  # the conversation already has the task
    info = done["coder"]
    assert info["round"] == 2 and "main.py" in info["since_previous"]
    assert "new_file.txt" not in info["since_previous"]  # round 1's work, unchanged
    assert info["commit"] != first["coder"]["commit"]
    # One commit with every round, on top of the original base
    jobs.approve(done["id"])
    branch = f"gemini/{done['id']}"
    main_py = sh("show", f"{branch}:main.py", cwd=repo)
    assert "edited by gemini" in main_py and "revised" in main_py
    assert sh("rev-parse", f"{branch}^", cwd=repo).strip() == first["repo"]["base"]
    assert not (Path(store.HOME) / "PWNED").exists()


def test_revise_without_a_saved_conversation_retells_the_task(fake_agy, repo):
    first = wait(start(repo, "EDIT add a greeting")["id"])
    jobs.update(first["id"], conversation_id=None)
    wait(jobs.revise(first["id"], "ROUNDEDIT more", max_revisions=3)["id"])
    prompt = prompt_of(agy_calls()[-1])
    assert "--conversation" not in agy_calls()[-1]["args"]
    assert "Original change request:\nEDIT add a greeting" in prompt and "ROUNDEDIT more" in prompt


def test_revise_limits(fake_agy, repo):
    job = wait(start(repo, "EDIT x")["id"])
    with pytest.raises(ValueError, match="max_revisions"):
        jobs.revise(job["id"], "ROUNDEDIT", max_revisions=0)
    wait(jobs.revise(job["id"], "ROUNDEDIT", max_revisions=1)["id"])
    with pytest.raises(ValueError, match="already revised 1"):
        jobs.revise(job["id"], "ROUNDEDIT", max_revisions=1)
    jobs.approve(job["id"])
    with pytest.raises(ValueError, match="status: approved"):
        jobs.revise(job["id"], "ROUNDEDIT", max_revisions=5)


def test_revise_refuses_running_rejected_and_other_roles(fake_agy, repo, home_dir):
    slow = start(repo, "SLEEP3 EDIT x")
    with pytest.raises(ValueError, match="status: (queued|running)"):
        jobs.revise(slow["id"], "ROUNDEDIT", max_revisions=3)
    wait(slow["id"])
    jobs.reject(slow["id"])
    with pytest.raises(ValueError):
        jobs.revise(slow["id"], "ROUNDEDIT", max_revisions=3)
    other = wait(jobs.create("reviewer", "check", str(repo), "gemini-4-neon-high", None, "claude", 0, 1)["id"])
    with pytest.raises(ValueError, match="not a coder job"):
        jobs.revise(other["id"], "x", max_revisions=3)


def test_a_cancelled_round_can_be_revised_again(fake_agy, repo):
    job = wait(start(repo, "EDIT x")["id"])
    slow = jobs.revise(job["id"], "SLEEP30 ROUNDEDIT", max_revisions=3)
    time.sleep(1)
    jobs.cancel(slow["id"])
    again = wait(jobs.revise(job["id"], "ROUNDEDIT for real", max_revisions=3)["id"])
    assert again["status"] == "done" and again["round"] == 3


def test_a_requeued_job_gets_a_fresh_start_grace(fake_agy, repo):
    job = wait(start(repo, "EDIT x")["id"])
    jobs.update(job["id"], created="2020-01-01T00:00:00+00:00")
    with jobs._lock(job["id"]):  # hold the lock: the new worker cannot start yet
        j = jobs._read(job["id"])
        j.update(status="queued", queued=jobs.now(), worker_started=False)
        jobs._write(j)
        assert jobs.refresh(dict(j))["status"] == "queued"  # not declared dead


def test_test_command_is_passed_on_and_reported(fake_agy, repo):
    job = jobs.create("coder", "EDIT x", str(repo), "gemini-4-neon-high", None, "claude", 0, 1,
                      test_command="uv run pytest -q")
    done = wait(job["id"])
    assert "run this test command once in the terminal: uv run pytest -q" in prompt_of(agy_calls()[-1])
    _, text = jobs.result(done["id"])
    assert jobs.test_report(text).startswith("## Test result")
    # Kept for revision rounds
    wait(jobs.revise(done["id"], "ROUNDEDIT", max_revisions=3)["id"])
    assert "uv run pytest -q" in prompt_of(agy_calls()[-1])


@pytest.mark.parametrize("bad", ["a\nb", "x" * 301])
def test_test_command_is_checked(fake_agy, repo, bad):
    with pytest.raises(ValueError, match="test_command"):
        jobs.create("coder", "EDIT x", str(repo), "gemini-4-neon-high", None, "claude", 0, 1, test_command=bad)


def test_test_command_is_only_for_coders(fake_agy, home_dir):
    with pytest.raises(ValueError, match="only for coder"):
        jobs.create("reviewer", "x", str(home_dir), "gemini-4-neon-high", None, "claude", 0, 1,
                    test_command="pytest")


def test_review_tools_show_rounds_and_the_reported_test_result(fake_agy, repo, monkeypatch):
    """The tools Claude uses, called in-process (the repo lives in a fake home)."""
    from ai_bridge import server
    monkeypatch.setattr(server, "AGENT", "claude")
    out = server.gemini_task("EDIT add a greeting", "user asked for it", role="coder", path=str(repo),
                             test_command="uv run pytest -q")
    job_id = out.split()[2]
    wait(job_id)
    diff = server.gemini_diff(job_id)
    assert "REPORTED BY GEMINI" in diff and "3 passed" in diff
    assert "Changed in this round" not in diff
    assert "gemini_revise" in diff
    assert "round 2" in server.gemini_revise(job_id, "ROUNDEDIT please also print 'revised'")
    wait(job_id)
    diff = server.gemini_diff(job_id)
    assert "Round 2: the diff below holds all rounds together" in diff
    assert "Changed in this round:\n main.py" in diff
    log = [e["text"] for e in store.read_all()]
    assert any("revision round 2: ROUNDEDIT" in t for t in log)
    assert any(t.startswith(f"[job {job_id} coder] round 2 done") for t in log)
    with pytest.raises(Exception, match="Feedback is empty"):
        server.gemini_revise(job_id, "  ")


@pytest.mark.parametrize("path, why", [
    (".gitattributes", "sensitive"), (".GitHub/workflows/x.yml", "sensitive"),
    ("MAKEFILE", "sensitive"), ("packages/web/package.json", "sensitive"),
    ("docker/Dockerfile.dev", "sensitive"), ("tests/conftest.py", "sensitive"),
    (".agents/hooks.json", "agent"), ("sub/.agents/agents/x.md", "agent"),
    ("CLAUDE.md", "agent"), ("docs/GEMINI.md", "agent"), (".mcp.json", "agent"),
    (".claude/settings.json", "agent"), (".cursor/rules/a.mdc", "agent"),
    ("src/app.py", None), ("README.md", None), ("docs/agents-overview.md", None),
])
def test_sensitive_paths_any_depth_any_case(path, why):
    from ai_bridge import coder
    got = coder.sensitive(path)
    assert (got is None) if why is None else (why in got.lower() and got)


def test_planted_agent_config_is_flagged(fake_agy, repo):
    done = wait(start(repo, "PLANTAGENT")["id"])
    risks = "\n".join(done["coder"]["risks"])
    assert "AI agent config changed (steers Claude, Gemini or other agents later): .agents/hooks.json" in risks
