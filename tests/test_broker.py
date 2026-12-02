"""The broker: Gemini's bridge tools served from outside its cage."""
import asyncio
import json
import os
import stat
import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from ai_bridge import broker, config, gemini, launch, store


@pytest.fixture(autouse=True)
def bridge_on():
    store.set_enabled(True)


def test_tools_run_as_gemini_whatever_the_request_says():
    assert broker.handle({"tool": "post_note", "args": {"text": "hi"}}, depth=1)["ok"].startswith("Saved")
    assert store.read_all()[-1]["from"] == "gemini"
    r = broker.handle({"tool": "post_note", "args": {"text": "hi", "agent": "claude"}}, depth=1)
    assert "Unexpected argument" in r["error"]
    assert broker.handle({"tool": "bridge_status", "args": {}}, 1)["ok"].endswith("You are: gemini.")


@pytest.mark.parametrize("bad", [None, [], "x", {"tool": "gemini_task", "args": {}},
                                 {"tool": "post_note", "args": []}, {"tool": "post_note", "args": {}}])
def test_bad_requests_get_an_error(bad):
    assert "error" in broker.handle(bad, 1)


def test_the_kill_switch_applies():
    store.set_enabled(False)
    assert "error" in broker.handle({"tool": "post_note", "args": {"text": "hi"}}, 1)


def test_claude_ask_uses_the_depth_of_the_run(fake_claude):
    max_depth = config.load()["max_depth"]
    r = broker.handle({"tool": "claude_ask", "args": {"question": "q"}}, depth=max_depth)
    assert "Maximum depth" in r["error"]
    r = broker.handle({"tool": "claude_ask", "args": {"question": "is this ok?"}}, depth=1)
    assert "Answer from Claude" in r["ok"]
    call = json.loads((store.HOME / "fake_claude.log").read_text().splitlines()[-1])
    assert call["env"]["AI_BRIDGE_DEPTH"] == "2"
    assert call["env"]["AI_BRIDGE_AGENT"] == "claude"


def test_socket_round_trip_and_cleanup():
    with broker.Broker(1) as b:
        assert stat.S_IMODE(b.dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(b.socket.stat().st_mode) == 0o600
        assert broker.call("post_note", {"text": "via socket"}, str(b.socket)).startswith("Saved")
        with pytest.raises(ValueError, match="Unknown tool"):
            broker.call("gemini_ask", {}, str(b.socket))
        folder = b.dir
    assert not folder.exists()
    assert store.read_all()[-1]["text"] == "via socket"


def test_gemini_mcp_server_forwards_to_the_broker(tmp_path):
    """The server agy starts has no access to the bridge folder; the broker does the work."""
    elsewhere = tmp_path / "not-the-bridge-home"
    with broker.Broker(1) as b:
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "ai_bridge.server"],
            env={**os.environ, "AI_BRIDGE_AGENT": "gemini", "AI_BRIDGE_HOME": str(elsewhere),
                 broker.ENV: str(b.socket)})

        async def go():
            async with Client(params) as c:
                a = await c.call_tool("post_note", {"text": "from inside"})
                s = await c.call_tool("bridge_status", {})
                n = await c.call_tool("read_notes", {"only_new": False})
                return [" ".join(x.text for x in r.content) for r in (a, s, n)]

        posted, status, notes = asyncio.run(go())
    assert posted.startswith("Saved")
    assert "You are: gemini" in status
    assert "from inside" in notes
    assert store.read_all()[-1]["text"] == "from inside"
    assert not (elsewhere / "log.jsonl").exists()


def test_launch_gives_agy_a_broker_and_the_right_depth(tmp_path):
    with launch.agy(["agy", "-p", "x"], cwd=tmp_path, depth=0) as (argv, env):
        assert env["AI_BRIDGE_DEPTH"] == "1"
        sock = env[broker.ENV]
        assert os.path.exists(sock)
        if not sys.platform.startswith("linux"):
            assert argv == ["agy", "-p", "x"]  # no jail on macOS
    assert not os.path.exists(sock)


def test_gemini_ask_runs_with_a_broker(fake_agy):
    asyncio.run(gemini.ask("hello", "t", "gemini-4-neon-high", 30, []))
    call = json.loads((store.HOME / "fake_agy.log").read_text().splitlines()[-1])
    assert call["env"][broker.ENV].endswith("bridge.sock")
