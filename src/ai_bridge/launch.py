"""Start agy the same way everywhere: with a broker, and on Linux inside the jail.

Used by gemini_ask, the job worker, the doctor and the sandbox probe, so
every agy run the bridge makes gets the same cage.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import broker, config, gemini, installer, jail, sandbox, store


def _mcp_overlay(path: Path, socket: Path) -> Path:
    """agy's MCP config as the jail shows it: only ai-bridge, started by our Python, via the broker."""
    servers = {}
    try:
        entry = installer.read_json(installer.agy_mcp_file()).get("mcpServers", {}).get(installer.NAME)
    except (OSError, ValueError):
        entry = None
    if isinstance(entry, dict):  # registered: keep agy's own keys, replace how it starts
        servers[installer.NAME] = {
            **{k: v for k, v in entry.items() if k not in {"command", "args", "env"}},
            "command": sys.executable,
            "args": ["-I", "-m", "ai_bridge.server"],
            "env": {"AI_BRIDGE_AGENT": "gemini", broker.ENV: str(socket)},
        }
    path.write_text(json.dumps({"mcpServers": servers}))
    return path


@contextmanager
def _agent(args: list[str], role: str | None):
    """Start agy as the bridge's agent for `role`, if the role has a tool list.

    The definition lives in its own temporary folder, passed with --add-dir:
    nothing is written to the user's repo or home folder. Yields (args, folder).
    """
    if role not in sandbox.AGENT_TOOLS:
        yield args, None
        return
    # In the bridge's own private folder, not a shared /tmp, and checked like the run's folder
    folder = Path(tempfile.mkdtemp(prefix="aib-agent-", dir=store.ensure_dir(store.HOME / "agents")))
    try:
        sandbox.check_folder(folder)
        agents = folder / ".agents" / "agents"
        agents.mkdir(parents=True)
        name = sandbox.agent_name(role)
        (agents / f"{name}.md").write_text(sandbox.agent_definition(role, name))
        yield [args[0], "--add-dir", str(folder), "--agent", name, *args[1:]], folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _settings_file(args: list[str]) -> list[Path]:
    if "--settings" in args:
        return [Path(args[args.index("--settings") + 1])]
    return []


@contextmanager
def agy(args: list[str], *, cwd: Path, depth: int | None = None, cwd_writable: bool = True,
        cfg: dict | None = None, role: str | None = None, check_folder: bool = True):
    """Yield (argv, env) for one agy run started from call depth `depth`.

    `role` (a job role) limits agy's tools to sandbox.AGENT_TOOLS[role], if listed.
    The broker lives for the duration of the with-block: start agy and wait for
    it inside the block.
    """
    cfg = cfg or config.load()
    depth = gemini.current_depth() if depth is None else depth
    try:
        if check_folder:  # only scripts/sandbox_probe.py turns this off, to watch agy itself
            sandbox.check_folder(Path(cwd))
    except ValueError as e:
        raise gemini.GeminiError(str(e)) from None
    with broker.Broker(depth + 1) as b, _agent(args, role) as (args, agent_dir):
        env = gemini.child_env(depth)
        env[broker.ENV] = str(b.socket)
        argv = args
        if jail.active(cfg):
            ro = _settings_file(args)
            if sandbox.CA_FILE.exists():
                ro.append(sandbox.CA_FILE)
            if agent_dir:
                ro.append(agent_dir)
            try:
                argv = jail.build(args, cwd=Path(cwd), cwd_writable=cwd_writable, ro_files=ro,
                                  broker_dir=b.dir,
                                  mcp_config=_mcp_overlay(b.dir / "mcp_config.json", b.socket),
                                  extra_ro=cfg["linux_jail_extra_ro"])
            except jail.JailError as e:
                raise gemini.GeminiError(str(e)) from None
        yield argv, env
