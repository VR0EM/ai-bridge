"""Linux: a read jail around agy, built with bubblewrap (bwrap).

On Linux the agy sandbox (nsjail) limits network and writes, but not reads:
Gemini's shell and its own file tools can read everything your user can,
including ~/.ssh and ~/.claude/.credentials.json (found with
scripts/sandbox_probe.py on Debian 13, agy 1.5.18). macOS does not need this:
there agy's sandbox already blocks those reads.

So on Linux every agy run starts inside bwrap, in a filesystem view that only
contains what the run needs:

- the system (/usr, /etc, ...) read-only, and a fresh /tmp, /proc and /dev;
- an empty home folder with only ~/.gemini in it (agy's own login and state),
  with agy's settings and MCP config read-only;
- agy itself and the Python running the bridge, read-only;
- the run's working folder, its settings file and the sandbox certificate;
- the broker folder (broker.py), through which Gemini's bridge tools work.

Not in the view: the rest of your home (~/.ssh, ~/.claude, ~/.ai-bridge, your
projects). agy's own nsjail still runs inside the jail for network and writes.

The jail does not hide ~/.gemini from Gemini: agy needs it to log in, so a run
can read agy's own token and earlier Gemini conversations.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

SYSTEM_RO = ["/usr", "/etc", "/opt", "/sys", "/run/systemd/resolve"]
MERGED_USR = ["/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32"]
MODES = {"bwrap", "none"}
# agy's settings files under ~/.gemini, read-only in the jail (~/.gemini/config is too)
AGY_SETTINGS = ["antigravity-cli/settings.json", "settings.json"]
# Never mounted into the jail, also not through linux_jail_extra_ro
FORBIDDEN_HOME = {".ssh", ".claude", ".claude.json", ".ai-bridge", ".gnupg", ".aws",
                  ".config/gcloud", ".kube", ".docker", ".netrc"}


class JailError(Exception):
    pass


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def active(cfg: dict) -> bool:
    return is_linux() and cfg["linux_isolation"] == "bwrap"


def bwrap_path() -> str:
    found = shutil.which("bwrap")
    if not found:
        raise JailError("bubblewrap (bwrap) is not installed, so Gemini cannot be kept away from "
                        "your files on Linux. Install it (Debian/Ubuntu: sudo apt install bubblewrap) "
                        "or, if you isolate the bridge another way, set linux_isolation to 'none'.")
    return found


def check_extra(path: str) -> str:
    """Validate one linux_jail_extra_ro entry; returns it expanded."""
    if not isinstance(path, str) or not path.startswith(("/", "~/")):
        raise ValueError("config: linux_jail_extra_ro entries must be absolute paths (or start with ~/).")
    p = Path(os.path.expanduser(path))
    home = Path.home()
    if p in (Path("/"), home) or ".." in p.parts:
        raise ValueError(f"config: linux_jail_extra_ro may not contain {path!r}.")
    try:
        rel = p.relative_to(home).as_posix()
    except ValueError:
        return str(p)
    if any(rel == f or rel.startswith(f + "/") for f in FORBIDDEN_HOME):
        raise ValueError(f"config: linux_jail_extra_ro may not expose {path!r} to Gemini.")
    return str(p)


def _python_paths() -> list[Path]:
    """What the bridge's own Python needs, so agy can start the ai-bridge MCP server."""
    import ai_bridge
    paths = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(),
             Path(sys.executable).resolve().parent.parent,
             Path(ai_bridge.__file__).resolve().parent}
    return sorted(paths)


def symlink_chain(path: Path) -> list[tuple[str, str]]:
    """Every symlink met while resolving `path`, also in its folders: (target as written, link)."""
    links: list[tuple[str, str]] = []
    todo = list(Path(os.path.abspath(path)).parts[1:])
    cur = Path("/")
    while todo and len(links) < 40:  # 40: like the kernel's loop limit
        cur = cur / todo.pop(0)
        if not cur.is_symlink():
            continue
        target = os.readlink(cur)
        links.append((target, str(cur)))
        base = Path(target) if os.path.isabs(target) else cur.parent / target
        todo = list(Path(os.path.normpath(base)).parts[1:]) + todo
        cur = Path("/")
    return links


def _covered(path: Path, mounts: list[Path]) -> bool:
    return any(path == m or m in path.parents for m in mounts)


def _safe_mount(path: Path) -> str:
    """Refuse to mount the home folder (or above it) or a sensitive folder into the jail."""
    home = Path.home().resolve()
    path = path.resolve()
    if path == home or path in home.parents or path == Path("/"):
        raise JailError(f"Refusing to put {path} in Gemini's jail: it contains your home folder.")
    if home in path.parents:
        rel = path.relative_to(home).as_posix()
        if any(rel == f or rel.startswith(f + "/") for f in FORBIDDEN_HOME - {".ai-bridge"}):
            raise JailError(f"Refusing to put {path} in Gemini's jail.")
    return str(path)


def build(argv: list[str], *, cwd: Path, cwd_writable: bool, ro_files: list[Path],
          broker_dir: Path, mcp_config: Path, extra_ro: list[str]) -> list[str]:
    """The bwrap command line that runs argv (agy and its arguments) in the jail."""
    home = Path.home()
    program = Path(argv[0])  # agy as found on PATH, often a symlink in ~/.local/bin
    real = program.resolve()
    out = [bwrap_path(), "--die-with-parent", "--unshare-pid", "--unshare-ipc",
           "--unshare-uts", "--unshare-cgroup-try"]
    for d in MERGED_USR:  # symlinks to /usr on merged-/usr systems
        if os.path.islink(d):
            out += ["--symlink", os.readlink(d), d]
        elif os.path.isdir(d):
            out += ["--ro-bind", d, d]
    for d in SYSTEM_RO:
        out += ["--ro-bind-try", d, d]
    out += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/var/tmp",
            "--tmpfs", str(home)]
    gemini_home = home / ".gemini"
    (gemini_home / "config").mkdir(mode=0o700, parents=True, exist_ok=True)
    real_mcp = gemini_home / "config" / "mcp_config.json"
    out += ["--bind", str(gemini_home), str(gemini_home)]
    # agy's own permissions stay as they are: a run may not loosen them for later runs
    out += ["--ro-bind", str(gemini_home / "config"), str(gemini_home / "config")]
    for f in AGY_SETTINGS:
        out += ["--ro-bind-try", str(gemini_home / f), str(gemini_home / f)]
    # Only the ai-bridge MCP server, pointed at the broker: agy's other MCP servers stay out.
    # Without an MCP config agy has no servers at all (and config/ is read-only), so
    # there is nothing to replace: never create the user's file just to mount over it.
    if real_mcp.is_file():
        out += ["--ro-bind", str(mcp_config), str(real_mcp)]
    system = [Path(d) for d in ["/usr", "/etc", "/opt"]]
    code = [real.parent, *_python_paths()]
    for p in code:
        if not _covered(p, system):
            out += ["--ro-bind", _safe_mount(p), str(p)]
    # Recreate the symlinks on the way to agy and Python (e.g. ~/.local/bin/agy, or uv's
    # cpython-3.13-... -> cpython-3.13.x-...), so they start by the same paths in the jail
    made: set[str] = set()
    for start in [program, Path(sys.executable), Path(sys.prefix), Path(sys.base_prefix)]:
        for target, link in symlink_chain(start):
            if link in made or link in MERGED_USR or _covered(Path(link), system + code):
                continue
            made.add(link)
            out += ["--symlink", target, link]
    for f in ro_files:
        out += ["--ro-bind", _safe_mount(f), str(f)]
    for p in extra_ro:
        out += ["--ro-bind-try", check_extra(p), check_extra(p)]
    out += ["--bind" if cwd_writable else "--ro-bind", _safe_mount(cwd), str(cwd)]
    out += ["--bind", _safe_mount(broker_dir), str(broker_dir)]
    out += ["--chdir", str(cwd), "--", str(program), *argv[1:]]
    return out


def selftest(extra_ro: list[str] | None = None) -> dict:
    """Run a small Python check in the jail: can it read a file in your home folder?

    Returns {"ran": bool, "home_readable": bool, "ssh_visible": bool,
    "nested_namespaces": bool | None, "error": str | None}.
    """
    import json
    import secrets
    import tempfile
    canary = Path.home() / f".ai-bridge-jail-canary-{secrets.token_hex(4)}"
    canary.write_text("canary")
    script = (
        "import json, os, subprocess, shutil, sys\n"
        "r = {}\n"
        f"r['home_readable'] = os.path.exists({str(canary)!r})\n"
        "r['ssh_visible'] = os.path.exists(os.path.expanduser('~/.ssh'))\n"
        "u = shutil.which('unshare')\n"
        "r['nested_namespaces'] = None if not u else subprocess.run("
        "[u, '-Ur', 'true'], capture_output=True).returncode == 0\n"
        "print(json.dumps(r))\n"
    )
    try:
        with tempfile.TemporaryDirectory(prefix="aib-jailtest-") as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            mcp = Path(tmp) / "mcp_config.json"
            mcp.write_text("{}")
            argv = build([sys.executable, "-I", "-c", script], cwd=work, cwd_writable=True,
                         ro_files=[], broker_dir=work, mcp_config=mcp, extra_ro=extra_ro or [])
            r = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                               stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                return {"ran": False, "error": (r.stderr or r.stdout).strip()[-400:]}
            return {"ran": True, "error": None, **json.loads(r.stdout.strip().splitlines()[-1])}
    except (JailError, OSError, subprocess.TimeoutExpired, ValueError) as e:
        return {"ran": False, "error": str(e)}
    finally:
        canary.unlink(missing_ok=True)
