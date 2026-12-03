"""Notice when a running MCP server is out of date.

An MCP server process lives as long as the Claude session that started it. After
an update (git pull, a merged PR) it keeps running the old code, and after an agy
update the sandbox findings of `bridge doctor --deep` may no longer hold. Both
fail silently, so the server remembers what it started with and adds one line to
a tool result when that changed. At most once per NOTE_EVERY_S, and the files are
checked at most once per CHECK_EVERY_S (a few stat calls, no subprocess).
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
CHECK_EVERY_S = 30
NOTE_EVERY_S = 600

CODE_NOTE = ("Note for Claude: the ai-bridge code on disk changed after this bridge server started "
             "(an update?), so it still runs the old code. Tell the user to restart the bridge: in "
             "Claude Code run /mcp and reconnect ai-bridge, or start a new session.")
AGY_NOTE = ("Note for Claude: agy (the Antigravity CLI) was updated after this bridge server started. "
            "Suggest the user runs `bridge doctor --deep` to check that Gemini's sandbox still holds.")


def code_stamp() -> tuple:
    """Name, size and modification time of every file the server runs or serves."""
    stamp = []
    for p in sorted(PACKAGE.iterdir()):
        if p.suffix in {".py", ".html"}:
            try:
                st = p.stat()
            except OSError:
                continue
            stamp.append((p.name, st.st_size, st.st_mtime_ns))
    return tuple(stamp)


def agy_stamp() -> tuple | None:
    """Where agy really lives and its binary's size and time (an update replaces it)."""
    found = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
    try:
        real = os.path.realpath(found)
        st = os.stat(real)
    except OSError:
        return None
    return (real, st.st_size, st.st_mtime_ns)


class Freshness:
    def __init__(self) -> None:
        self.code = code_stamp()
        self.agy = agy_stamp()
        self._lock = threading.Lock()
        self._checked = 0.0
        self._noted = -NOTE_EVERY_S
        self._changes: list[str] = []

    def note(self) -> str | None:
        """A line to add to a tool result, or None when nothing changed (or it was said recently)."""
        now = time.monotonic()
        with self._lock:
            if now - self._checked >= CHECK_EVERY_S:
                self._checked = now
                changes = []
                if code_stamp() != self.code:
                    changes.append(CODE_NOTE)
                if self.agy is not None and agy_stamp() != self.agy:
                    changes.append(AGY_NOTE)
                self._changes = changes
            if not self._changes or now - self._noted < NOTE_EVERY_S:
                return None
            self._noted = now
            return "\n".join(self._changes)
