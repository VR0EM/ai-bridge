"""Linux read jail (bwrap). The command line is checked everywhere; real runs only on Linux with bwrap."""
import json
import shutil
import sys
from pathlib import Path

import pytest

from ai_bridge import broker, config, doctor, gemini, installer, jail, jobs, launch, sandbox, store

LINUX_BWRAP = sys.platform.startswith("linux") and shutil.which("bwrap")


def use_config(**cfg):
    config.CONFIG_FILE.write_text(json.dumps(cfg))


@pytest.fixture
def fake_linux(monkeypatch, tmp_path):
    """Pretend to be on Linux with bwrap, so the command line can be inspected anywhere."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # never touch the real ~/.gemini
    monkeypatch.setattr(jail, "is_linux", lambda: True)
    if not LINUX_BWRAP:
        monkeypatch.setattr(jail, "bwrap_path", lambda: "/usr/bin/bwrap")
    use_config(linux_isolation="bwrap")


def mounts(argv):
    """(kind, source, dest) for every bind in a bwrap command line."""
    out, i = [], 0
    while i < len(argv) and argv[i] != "--":
        if argv[i] in {"--bind", "--ro-bind", "--ro-bind-try", "--symlink"}:
            out.append((argv[i], argv[i + 1], argv[i + 2]))
            i += 3
        elif argv[i] in {"--tmpfs", "--proc", "--dev", "--chdir"}:
            out.append((argv[i], argv[i + 1], argv[i + 1]))
            i += 2
        else:
            i += 1
    return out


def test_active_only_on_linux_with_bwrap_mode(monkeypatch):
    cfg = config.load() | {"linux_isolation": "bwrap"}
    monkeypatch.setattr(jail, "is_linux", lambda: False)
    assert not jail.active(cfg)
    monkeypatch.setattr(jail, "is_linux", lambda: True)
    assert jail.active(cfg)
    assert not jail.active(cfg | {"linux_isolation": "none"})


def test_the_jail_shows_only_what_the_run_needs(fake_linux, fake_agy, tmp_path):
    home = Path.home()
    sandbox.ensure_dummy_ca()
    work = store.ensure_dir(store.HOME / "work" / "ask" / "t")
    settings = sandbox.write_settings(store.HOME / "work" / "ask" / "t.settings.json", {})
    args = gemini.build_args("hi", model="gemini-4-neon-high", timeout_s=30, settings_file=settings)
    with launch.agy(args, cwd=work, depth=0) as (argv, env):
        m = mounts(argv)
        sock_dir = str(Path(env[broker.ENV]).parent)
        overlay = json.loads(Path(sock_dir, "mcp_config.json").read_text())
    assert argv[0].endswith("bwrap") and "--die-with-parent" in argv and "--unshare-pid" in argv
    assert ("--tmpfs", str(home), str(home)) in m  # an empty home folder...
    bound = {src for kind, src, _ in m if kind in {"--bind", "--ro-bind", "--ro-bind-try"}}
    # ...with nothing of the user's own in it, except agy's state and this run
    for secret in [home / ".ssh", home / ".claude", home, store.HOME, Path("/")]:
        assert str(secret.resolve()) not in bound and str(secret) not in bound
    assert ("--bind", str(home / ".gemini"), str(home / ".gemini")) in m
    assert ("--ro-bind", str(home / ".gemini" / "config"), str(home / ".gemini" / "config")) in m
    settings_json = str(home / ".gemini" / "antigravity-cli" / "settings.json")
    assert ("--ro-bind-try", settings_json, settings_json) in m
    assert ("--bind", str(work.resolve()), str(work)) in m
    assert ("--ro-bind", str(settings.resolve()), str(settings)) in m
    assert ("--ro-bind", str(sandbox.CA_FILE.resolve()), str(sandbox.CA_FILE)) in m
    assert ("--bind", str(Path(sock_dir).resolve()), sock_dir) in m
    # agy has no MCP config here: nothing to mount over, and none is created
    assert not any(dest.endswith("mcp_config.json") for _, _, dest in m)
    assert not (home / ".gemini" / "config" / "mcp_config.json").exists()
    # the jail starts agy by the same path, with the same arguments
    assert argv[argv.index("--") + 1:] == args
    assert overlay == {"mcpServers": {}}  # the bridge is not registered in agy here (and not mounted)


def test_mcp_overlay_starts_our_server_through_the_broker(fake_linux, fake_agy, tmp_path):
    installer.run([str(fake_agy), "mcp", "add", "--env", "AI_BRIDGE_AGENT=gemini", "ai-bridge", "/x/srv"])
    installer.run([str(fake_agy), "mcp", "add", "other", "/x/other"])
    with launch.agy(["agy", "-p", "x"], cwd=store.ensure_dir(tmp_path / "w"), depth=0) as (argv, env):
        overlay_file = Path(env[broker.ENV]).parent / "mcp_config.json"
        overlay = json.loads(overlay_file.read_text())
        real = Path.home() / ".gemini" / "config" / "mcp_config.json"
        assert ("--ro-bind", str(overlay_file), str(real)) in mounts(argv)
    assert list(overlay["mcpServers"]) == ["ai-bridge"]  # agy's other MCP servers stay out
    srv = overlay["mcpServers"]["ai-bridge"]
    assert srv["command"] == sys.executable and srv["args"][-2:] == ["-m", "ai_bridge.server"]
    assert srv["env"] == {"AI_BRIDGE_AGENT": "gemini", broker.ENV: env[broker.ENV]}


def test_symlink_chain_follows_links_in_folders_too(tmp_path):
    """Like uv: venv/bin/python -> .../cpython-3.13 (a link) /bin/python3.13 -> cpython-3.13.5."""
    real = tmp_path / "cpython-3.13.5" / "bin"
    real.mkdir(parents=True)
    (real / "python3.13").write_text("")
    (tmp_path / "cpython-3.13").symlink_to(tmp_path / "cpython-3.13.5")
    (tmp_path / "venv").mkdir()
    (tmp_path / "venv" / "python").symlink_to(tmp_path / "cpython-3.13" / "bin" / "python3.13")
    (tmp_path / "rel").symlink_to("venv/python")
    chain = [(t, Path(link).name) for t, link in jail.symlink_chain(tmp_path / "rel")]
    assert chain == [("venv/python", "rel"),
                     (str(tmp_path / "cpython-3.13" / "bin" / "python3.13"), "python"),
                     (str(tmp_path / "cpython-3.13.5"), "cpython-3.13")]


def test_the_jail_recreates_links_on_the_way_to_agy(fake_linux, tmp_path):
    home = Path.home()
    real = home / ".local" / "share" / "agy-1.5" / "agy"
    real.parent.mkdir(parents=True)
    real.write_text("")
    (home / ".local" / "share" / "agy").symlink_to(real.parent)
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "agy").symlink_to(home / ".local" / "share" / "agy" / "agy")
    work = store.ensure_dir(tmp_path / "w")
    with launch.agy([str(home / ".local" / "bin" / "agy")], cwd=work, depth=0) as (argv, _):
        m = mounts(argv)
    assert ("--ro-bind", str(real.parent.resolve()), str(real.parent)) in m
    assert ("--symlink", str(home / ".local" / "share" / "agy" / "agy"),
            str(home / ".local" / "bin" / "agy")) in m
    assert ("--symlink", str(real.parent), str(home / ".local" / "share" / "agy")) in m


def test_read_only_roles_get_a_read_only_folder(fake_linux, tmp_path):
    work = store.ensure_dir(tmp_path / "w")
    with launch.agy(["agy"], cwd=work, depth=0, cwd_writable=False) as (argv, _):
        assert ("--ro-bind", str(work.resolve()), str(work)) in mounts(argv)


def test_home_and_secrets_are_never_mounted(fake_linux):
    home = Path.home()
    for bad in [home, home.parent, Path("/"), home / ".ssh" / "x", home / ".claude"]:
        with pytest.raises(jail.JailError):
            jail._safe_mount(bad)


@pytest.mark.parametrize("bad", ["relative/path", "/", "~", "~/", "~/.ssh", "~/.claude/x",
                                 "~/.ai-bridge", "/tmp/../etc", 5])
def test_extra_paths_are_checked(bad):
    use_config(linux_jail_extra_ro=[bad])
    with pytest.raises(ValueError):
        config.load()


def test_isolation_mode_is_checked():
    use_config(linux_isolation="maybe")
    with pytest.raises(ValueError):
        config.load()
    use_config(linux_jail_extra_ro=["/srv/data", "~/.cache/agy"])
    assert config.load()["linux_jail_extra_ro"] == ["/srv/data", "~/.cache/agy"]


def test_without_bwrap_gemini_is_refused(monkeypatch, fake_agy, tmp_path):
    monkeypatch.setattr(jail, "is_linux", lambda: True)
    monkeypatch.setattr(jail.shutil, "which", lambda name: None)
    use_config(linux_isolation="bwrap")
    with pytest.raises(gemini.GeminiError, match="bubblewrap"):
        with launch.agy(["agy"], cwd=tmp_path):
            pass


def test_doctor_reports_the_jail(monkeypatch):
    monkeypatch.setattr(jail, "is_linux", lambda: True)
    use_config(linux_isolation="none")
    assert ("warn", "Linux read isolation") in [(c[0], c[1]) for c in doctor.checks()]
    use_config(linux_isolation="bwrap")
    monkeypatch.setattr(jail.shutil, "which", lambda name: None)
    assert ("fail", "Linux read isolation") in [(c[0], c[1]) for c in doctor.checks()]


# --- Real runs: Linux with bwrap only -----------------------------------------

linux_only = pytest.mark.skipif(not LINUX_BWRAP, reason="needs Linux with bubblewrap")


@linux_only
def test_selftest_hides_the_home_folder():
    use_config(linux_isolation="bwrap")
    r = jail.selftest()
    assert r["ran"], r["error"]
    assert r["home_readable"] is False and r["ssh_visible"] is False


@linux_only
def test_a_jailed_run_reaches_the_bridge_only_through_the_broker(tmp_path, monkeypatch):
    """A stand-in for agy: tries to read a secret in the home folder and the bridge log,
    then posts a note through the broker."""
    monkeypatch.setenv("HOME", str(store.ensure_dir(tmp_path / "home")))  # not the real ~/.gemini
    use_config(linux_isolation="bwrap")
    store.set_enabled(True)
    secret = Path.home() / ".ai-bridge-test-secret"
    secret.write_text("TOPSECRET")
    agy_cfg = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    agy_cfg.parent.mkdir(parents=True, exist_ok=True)
    agy_cfg.write_text('{"permissions": {}}')
    work = store.ensure_dir(store.HOME / "work" / "jailtest")
    code = (
        "import os, sys\n"
        "from ai_bridge import broker\n"
        f"print('secret', os.path.exists({str(secret)!r}))\n"
        f"print('bridge-log', os.path.exists({str(store.LOG_FILE)!r}))\n"
        f"print('claude', os.path.exists(os.path.expanduser('~/.claude')))\n"
        "print('note', broker.call('post_note', {'text': 'hello from the jail'}))\n"
        "open('out.txt', 'w').write('written')\n"
        "import pathlib\n"
        "cfg = pathlib.Path.home() / '.gemini' / 'antigravity-cli' / 'settings.json'\n"
        "try:\n"
        "    cfg.write_text('{}'); print('agy-settings writable')\n"
        "except OSError:\n"
        "    print('agy-settings read-only')\n"
    )
    try:
        store.append("human", "before")
        with launch.agy([sys.executable, "-c", code], cwd=work, depth=0) as (argv, env):
            import subprocess
            r = subprocess.run(argv, cwd=work, env=env, capture_output=True, text=True, timeout=60)
    finally:
        secret.unlink(missing_ok=True)
    assert r.returncode == 0, r.stderr
    assert "secret False" in r.stdout
    assert "bridge-log False" in r.stdout
    assert "claude False" in r.stdout
    assert "note Saved" in r.stdout
    assert store.read_all()[-1]["text"] == "hello from the jail"
    assert (work / "out.txt").read_text() == "written"  # the working folder is writable
    assert "agy-settings read-only" in r.stdout
    assert agy_cfg.read_text() == '{"permissions": {}}'


@linux_only
def test_a_jailed_reviewer_cannot_write_its_folder(home_dir):
    use_config(linux_isolation="bwrap")
    code = "open('new.txt', 'w')"
    with launch.agy([sys.executable, "-c", code], cwd=home_dir, depth=0, cwd_writable=False) as (argv, env):
        import subprocess
        r = subprocess.run(argv, cwd=home_dir, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and not (home_dir / "new.txt").exists()
    assert "reviewer" in jobs.READ_ONLY_ROLES


@linux_only
def test_gemini_mcp_server_works_inside_the_jail(tmp_path):
    """Like agy would start it from the overlay: our server, in the jail, over stdio."""
    import asyncio

    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    use_config(linux_isolation="bwrap")
    store.set_enabled(True)
    work = store.ensure_dir(store.HOME / "work" / "mcptest")
    with launch.agy([sys.executable, "-I", "-m", "ai_bridge.server"], cwd=work, depth=0) as (argv, env):
        params = StdioServerParameters(command=argv[0], args=argv[1:],
                                       env={**env, "AI_BRIDGE_AGENT": "gemini"})

        async def go():
            async with Client(params) as c:
                r = await c.call_tool("post_note", {"text": "mcp in the jail"})
                return " ".join(x.text for x in r.content)

        assert asyncio.run(go()).startswith("Saved")
    assert store.read_all()[-1]["text"] == "mcp in the jail"


@linux_only
def test_killing_a_jailed_run_stops_everything_in_it():
    """Timeouts, cancel and the kill switch use kill_group on agy's process group."""
    import subprocess
    import time

    use_config(linux_isolation="bwrap")
    marker = "aib-kill-marker-7f3a"
    work = store.ensure_dir(store.HOME / "work" / "killtest")
    # The child's marker is put together at run time, so only the child's own
    # command line contains "<marker>-child" (not the run's, nor bwrap's)
    code = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', "
            f"'import time; time.sleep(300)  # {marker}' + '-' + 'child']); "
            f"time.sleep(300)  # {marker}")

    def running(what=marker):
        found = 0
        for d in Path("/proc").iterdir():
            if d.name.isdigit():
                try:
                    found += what in (d / "cmdline").read_bytes().decode(errors="replace")
                except OSError:
                    pass
        return found

    with launch.agy([sys.executable, "-c", code], cwd=work, depth=0) as (argv, env):
        proc = subprocess.Popen(argv, cwd=work, env=env, start_new_session=True)
        for _ in range(50):
            if running(f"{marker}-child"):
                break
            time.sleep(0.1)
        assert running(f"{marker}-child") == 1  # the run started its child
        gemini.kill_group(proc.pid)
        proc.wait(10)
    for _ in range(50):
        if not running():
            break
        time.sleep(0.1)
    assert not running()


def test_the_agent_definition_is_read_only_in_the_jail(fake_linux, tmp_path):
    work = store.ensure_dir(tmp_path / "w")
    with launch.agy(["agy", "-p", "x"], cwd=work, depth=0, role="coder") as (argv, _):
        inner = argv[argv.index("--") + 1:]
        folder = inner[inner.index("--add-dir") + 1]
        assert inner[inner.index("--agent") + 1].startswith("ai-bridge-coder-")
        ro = {dest for kind, _, dest in mounts(argv) if kind == "--ro-bind"}
        rw = {dest for kind, _, dest in mounts(argv) if kind == "--bind"}
        assert folder in ro and folder not in rw
