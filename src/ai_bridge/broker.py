"""The broker: Gemini's bridge tools, served from outside Gemini's cage.

Every agy run the bridge starts gets its own broker: a Unix socket in a fresh
private folder, served by a thread in the process that started agy. The
ai-bridge MCP server that agy starts (AI_BRIDGE_AGENT=gemini) finds the socket
in AI_BRIDGE_BROKER and forwards every tool call to it.

So the Gemini side needs neither the bridge's data folder (~/.ai-bridge) nor
Claude's login: on Linux the jail (jail.py) hides both from Gemini, and
claude_ask still works. The broker also fixes who is calling: always 'gemini',
at the depth of the run it belongs to, whatever the request says.

Protocol: one JSON line {"tool": name, "args": {...}} per connection, answered
by one JSON line {"ok": text} or {"error": text}.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import socketserver
import tempfile
import threading
from pathlib import Path

from . import actions, claude, gemini, store

ENV = "AI_BRIDGE_BROKER"
MAX_REQUEST = 256 * 1024
CLIENT_TIMEOUT_S = 3700  # longer than the longest claude_timeout_s

# Tool name -> (action, allowed argument names). The agent is never an argument.
TOOLS = {
    "post_note": (actions.post_note, {"text", "thread"}),
    "read_notes": (actions.read_notes, {"only_new", "since_id", "thread", "limit"}),
    "bridge_status": (actions.bridge_status, set()),
    "claude_ask": (actions.claude_ask, {"question", "thread", "path", "new_conversation"}),
}
EXPECTED_ERRORS = (store.BridgeOff, ValueError, TypeError, gemini.GeminiError, claude.ClaudeError)


def handle(request: object, depth: int) -> dict:
    """Run one tool call for a Gemini run at `depth`. Never raises."""
    if not isinstance(request, dict) or not isinstance(request.get("args", {}), dict):
        return {"error": "Malformed request."}
    name, args = request.get("tool"), request.get("args", {})
    if name not in TOOLS:
        return {"error": f"Unknown tool {name!r}."}
    func, allowed = TOOLS[name]
    extra = set(args) - allowed
    if extra:
        return {"error": f"Unexpected argument(s): {', '.join(sorted(extra))}."}
    try:
        if name == "claude_ask":
            text = asyncio.run(func("gemini", depth, **args))
        else:
            text = func("gemini", **args)
        return {"ok": text}
    except EXPECTED_ERRORS as e:
        return {"error": str(e)}
    except Exception as e:  # report, never take the broker down
        return {"error": f"Bridge error: {type(e).__name__}: {e}"}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline(MAX_REQUEST + 1)
        if len(line) > MAX_REQUEST:
            reply = {"error": "Request too large."}
        else:
            try:
                reply = handle(json.loads(line), self.server.depth)
            except (json.JSONDecodeError, UnicodeDecodeError):
                reply = {"error": "Malformed request."}
        self.wfile.write(json.dumps(reply).encode() + b"\n")


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class Broker:
    """Context manager: serves Gemini's tools for one agy run at `depth`."""

    def __init__(self, depth: int):
        self.depth = depth
        self.dir: Path | None = None
        self.socket: Path | None = None
        self._server: _Server | None = None

    def __enter__(self) -> "Broker":
        # mkdtemp makes a 0700 folder; the system temp keeps the socket path short
        self.dir = Path(tempfile.mkdtemp(prefix="aib-"))
        self.socket = self.dir / "bridge.sock"
        self._server = _Server(str(self.socket), _Handler)
        self._server.depth = self.depth
        os.chmod(self.socket, 0o600)
        threading.Thread(target=self._server.serve_forever, name="ai-bridge-broker", daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)


def call(tool: str, args: dict, path: str | None = None) -> str:
    """Client side (the MCP server inside agy): run `tool` through the broker."""
    path = path or os.environ[ENV]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(CLIENT_TIMEOUT_S)
        s.connect(path)
        s.sendall(json.dumps({"tool": tool, "args": args}).encode() + b"\n")
        with s.makefile("rb") as f:
            line = f.readline()
    if not line:
        raise ValueError("The bridge broker closed the connection without an answer.")
    reply = json.loads(line)
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply["ok"]
