"""Test setup: every test runs against a throwaway AI_BRIDGE_HOME and a fake agy."""
import atexit
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

# Must happen before ai_bridge is imported: module paths are resolved at import time.
_HOME = Path(tempfile.mkdtemp(prefix="ai-bridge-test-"))
os.environ["AI_BRIDGE_HOME"] = str(_HOME)
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
os.environ.pop("AI_BRIDGE_DEPTH", None)

import pytest  # noqa: E402

FAKE_AGY = Path(__file__).parent / "fake_agy.py"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"


@pytest.fixture(autouse=True)
def clean_home():
    for child in _HOME.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink()
    if sys.platform.startswith("linux"):
        # The fakes log into AI_BRIDGE_HOME, which the jail hides; tests/test_jail.py turns it on
        (_HOME / "config.json").write_text('{"linux_isolation": "none"}')
    yield _HOME


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    """Put a fake `agy` first on PATH (behaviour is driven by words in the prompt)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    target = bin_dir / "agy"
    target.write_text(f"#!{sys.executable}\n" + FAKE_AGY.read_text())
    target.chmod(target.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return target


@pytest.fixture
def home_dir():
    """A real folder inside the user's home (the reviewer only accepts those)."""
    d = Path(tempfile.mkdtemp(prefix="ai-bridge-review-", dir=Path.home()))
    (d / "main.py").write_text("print('hello')\n")
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """Put a fake `claude` first on PATH."""
    bin_dir = tmp_path / "cbin"
    bin_dir.mkdir()
    target = bin_dir / "claude"
    target.write_text(f"#!{sys.executable}\n" + FAKE_CLAUDE.read_text())
    target.chmod(target.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return target


# The user's own agy and Claude desktop settings: no test may ever change them
_REAL_CONFIGS = [Path.home() / ".gemini" / "config" / "mcp_config.json",
                 Path.home() / ".gemini" / "antigravity-cli" / "settings.json",
                 Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
                 Path.home() / ".config" / "Claude" / "claude_desktop_config.json"]


def _snapshot():
    return {p: (p.read_bytes() if p.exists() else None) for p in _REAL_CONFIGS}


@pytest.fixture(autouse=True, scope="session")
def real_configs_untouched():
    before = _snapshot()
    yield
    changed = [p for p, data in _snapshot().items() if data != before[p]]
    for p in changed:  # put them back, then fail loudly
        if before[p] is None:
            p.unlink(missing_ok=True)
        else:
            p.write_bytes(before[p])
    assert not changed, f"Tests changed real config files (restored): {[str(p) for p in changed]}"
