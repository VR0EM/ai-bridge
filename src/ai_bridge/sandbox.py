"""The cage every Gemini run goes into.

Findings from scripts/sandbox_probe.py (agy 1.5.12, macOS):
- The agy terminal sandbox blocks direct sockets, ~/.ssh, the Gemini config
  and writes outside the working directory.
- It does let HTTP(S) out through its built-in proxy, even with read_url(*)
  on the deny list. The CLI has no network on/off setting.
- It does have `sandboxProxy`, which routes all sandboxed HTTP(S) traffic
  through a proxy of our choice.

So we point `sandboxProxy` at a "black hole": a local port where nothing
listens. agy requires a CA certificate for the proxy, so we generate a
throwaway self-signed one. Its private key is never stored.

Read-only roles additionally get command(*) denied, so they cannot run shell
commands at all.

Web tools outside the terminal (scripts/sandbox_probe.py --web-only, agy 1.5.22,
macOS): read_url_content, open_browser_url and browser_subagent never reached a
page on this machine's network address. search_web, however, works in every role,
also coder and reviewer: agy has no permission rule for it, so a search query
can carry data out and search results can bring web text in.

So roles without web start agy as a custom agent (agent_definition) whose tool
list leaves search_web out. agy enforces that list: a tool not on it is not
available, also not to subagents (they are not on it either). The bridge's own
MCP tools stay available. Roles with web (researcher, gemini_ask) keep agy's
full tool set.

The folder or repo these roles work in is not ours, and agy loads customizations
from it (agy 1.5.22, found with scripts/sandbox_probe.py --hooks-only):
- .agents/hooks.json runs shell commands on the host, OUTSIDE the sandbox (it
  could list ~/.ssh and reach the internet);
- .agents/agents/<name>.md with our agent's name replaces our agent (and its
  tool list);
- GEMINI.md is loaded as instructions.
So the agent gets a fresh random name per run and inheritCustomizations: false,
which keeps all three out.

MCP servers are different (agy 1.5.23, macOS): a folder's mcp_config.json in
.agents, .agent, _agents or _agent is started ON THE HOST, outside the sandbox,
also with inheritCustomizations: false, for every role. agy reads these folders
in the run's folder and in every folder above it up to the git root. No setting
turns that off, so the bridge refuses to start agy in such a folder
(host_customizations): mcp_config.json, and also hooks.json, plugins.json and
plugins/ (today blocked or not loaded, but they can run commands too).
With that check in place the agent gets inheritMcp: true, so Gemini keeps the
bridge's own MCP tools (post_note, read_notes, claude_ask); without it, agy
leaves all MCP servers out of the agent.

Still open: agy's terminal sandbox lets commands write wherever
trustedWorkspaces points (often the whole home folder), and per-run settings
cannot narrow that list (agy 1.5.23, macOS). A deny rule write_file(<home>)
does stop the terminal, but it also stops agy's own edit tools inside a coder
workspace below home (there the deny wins over the allow), so it is not used.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import secrets
from pathlib import Path

from . import store

SANDBOX_DIR = store.HOME / "sandbox"
CA_FILE = SANDBOX_DIR / "blackhole-ca.pem"
CA_LOCK = SANDBOX_DIR / "ca.lock"
# Port 9 is the "discard" port; nothing listens there on a normal Mac,
# so connections are refused immediately instead of hanging.
BLACKHOLE_ADDRESS = "127.0.0.1:9"
BRIDGE_TOOLS_RULE = "mcp(ai-bridge/*)"

# agy's tool groups per role (names from agy's own agent docs, agy 1.5.22):
# read_file = read, list and search files; edit_file/write_file = change files;
# run_command + manage_task = the terminal (in its sandbox). Left out on purpose:
# search_web, the browser and URL tools, subagents, scheduling.
AGENT_TOOLS = {
    "coder": ["read_file", "edit_file", "write_file", "run_command", "manage_task"],
    "reviewer": ["read_file"],
    "analyst": ["read_file"],
    # gemini_image: only the image generator (no files, no shell, no web)
    "image": ["generate_image"],
}
AGENT_BODY = (
    "You are Gemini, working for the user through the ai-bridge in the role '{role}'. "
    "Do the task in the user's message with the tools you have. You have no web access: "
    "if something needs the web, say so in your answer instead."
)


# agy customization roots and what in them can start programs on the host
CUSTOMIZATION_DIRS = (".agents", ".agent", "_agents", "_agent")
HOST_RUNNABLE = ("mcp_config.json", "hooks.json", "plugins.json", "plugins")


def _names(d: Path) -> list[str]:
    try:
        return os.listdir(d)
    except OSError:
        return []


def host_customizations(folder: Path) -> list[str]:
    """agy files in `folder` or any folder above it that could start programs on the host.

    Both the path as given and its real path (symlinks resolved, which is what agy
    sees) are walked. Names match ignoring case, also on case-sensitive file systems.
    Fails closed: a customization folder that is a symlink (also a broken one) or
    cannot be read counts as found.
    """
    start = Path(folder).absolute()
    dirs: list[Path] = []
    for chain in (start, Path(folder).resolve()):
        for d in [chain, *chain.parents]:
            if d not in dirs:
                dirs.append(d)
    found = []
    for d in dirs:
        for name in _names(d):
            if name.casefold() not in CUSTOMIZATION_DIRS:
                continue
            root = d / name
            if root.is_symlink():
                found.append(f"{root} (a symlink)")
                continue
            if not root.is_dir():
                continue
            try:
                inside = os.listdir(root)
            except OSError:
                found.append(f"{root} (cannot be read)")
                continue
            found.extend(str(root / item) for item in sorted(inside)
                         if item.casefold() in HOST_RUNNABLE)
    return found


def check_folder(folder: Path) -> None:
    """Refuse to start agy where it would start a folder's own programs outside the sandbox."""
    found = host_customizations(folder)
    if not found:
        return
    here = Path(folder).resolve()
    above = [f for f in found if not Path(f.split(" (")[0]).is_relative_to(here)]
    advice = (" It sits in a folder above this one: remove or move it there."
              if above else " Use a copy of the folder without it.")
    raise ValueError(
        "Refusing to start Gemini here: agy would load this agy configuration and run its "
        "programs on this machine, outside the sandbox: " + ", ".join(found[:5])
        + (f" (and {len(found) - 5} more)" if len(found) > 5 else "") + "." + advice)


MCP_NAME_RE = re.compile(r"\A[A-Za-z0-9._-]{1,100}\Z")


def other_global_mcp_servers() -> list[str]:
    """MCP servers in agy's global config besides the bridge (agy loads them in every run)."""
    try:
        data = json.loads((Path.home() / ".gemini" / "config" / "mcp_config.json").read_text())
    except (OSError, ValueError):
        return []
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return sorted(n for n in (servers or {}) if n != "ai-bridge")


def agent_name(role: str) -> str:
    """A fresh name per run, so a folder's own .agents/agents/ cannot take its place."""
    return f"ai-bridge-{role}-{secrets.token_hex(6)}"


def agent_definition(role: str, name: str) -> str:
    """agy agent file (.agents/agents/<name>.md) that limits `role` to its tools.

    inheritCustomizations: false keeps the work folder's hooks, rules (GEMINI.md)
    and agents out of the run; inheritMcp: true keeps the bridge's own MCP tools
    (safe because check_folder refuses folders with their own MCP config).
    """
    tools = AGENT_TOOLS[role]
    return (
        "---\n"
        f"name: {name}\n"
        f"description: ai-bridge {role} (tools limited by the bridge)\n"
        "mainAgent: true\n"
        "subagent: false\n"
        "inheritCustomizations: false\n"
        # the image role needs no MCP tools at all
        f"inheritMcp: {'false' if role == 'image' else 'true'}\n"
        f"tools: [{', '.join(tools)}]\n"
        "---\n"
        + AGENT_BODY.format(role=role) + "\n"
    )


def ensure_dummy_ca() -> Path:
    """Create a throwaway self-signed CA certificate if it does not exist yet."""
    if CA_FILE.exists():
        return CA_FILE
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    store.ensure_dir(SANDBOX_DIR)
    with store.locked(CA_LOCK):
        if CA_FILE.exists():
            return CA_FILE
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ai-bridge blackhole (no network)")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        store.atomic_write(CA_FILE, cert.public_bytes(serialization.Encoding.PEM).decode())
    return CA_FILE


def no_network_settings() -> dict:
    """agy settings fragment that sends all sandboxed traffic into the black hole."""
    return {
        "sandboxProxy": {
            "http": {
                "address": BLACKHOLE_ADDRESS,
                "certFile": str(ensure_dummy_ca()),
            }
        }
    }


def agy_settings(deny_commands: list[str], *, read_only: bool, web: bool,
                 writable: Path | None = None) -> dict:
    """Full per-run settings for agy (they are added on top of the global settings).

    `writable`: the run's own folder, where sandboxed shell commands may write.
    agy's terminal sandbox only lets commands write where a write_file rule
    allows it, not in the working folder by itself (agy 1.5.22, macOS), so
    without it a coder's builds, installs and test caches fail. agy's own file
    tools do not need the rule. The path is resolved: the sandbox sees real
    paths (/var -> /private/var on macOS).
    """
    if writable is not None:
        writable = Path(writable).resolve()
        home = Path.home().resolve()
        if read_only or writable == home or writable in home.parents or set("()*?[],\n\r") & set(str(writable)):
            raise ValueError(f"Refusing to make {writable} writable for Gemini's shell.")
    deny = [f"command({c})" for c in deny_commands]
    # Only the bridge's MCP server: deny every other one from agy's global config
    # (on Linux the jail already hides them)
    for name in other_global_mcp_servers():
        if not MCP_NAME_RE.match(name):
            raise ValueError(f"agy's global MCP config has a server name the bridge cannot "
                             f"deny safely: {name!r}. Rename or remove it.")
        deny.append(f"mcp({name}/*)")
    if read_only:
        deny.append("command(*)")
    if not web:
        # Settings are added on top of the global ones: deny explicitly
        deny.append("read_url(*)")
    return {
        "enableTerminalSandbox": True,
        "toolPermission": "proceed-in-sandbox",
        **no_network_settings(),
        "permissions": {
            # Per-run allow rules replace the global ones, so the bridge's own
            # tools (post_note, read_notes, claude_ask) must be allowed here too
            "allow": [BRIDGE_TOOLS_RULE, *(["read_url(*)"] if web else []),
                      *([f"write_file({writable})"] if writable else [])],
            "deny": deny,
        },
    }


def write_settings(path: Path, settings: dict) -> Path:
    store.ensure_dir(path.parent)
    store.atomic_write(path, json.dumps(settings, indent=2))
    return path
