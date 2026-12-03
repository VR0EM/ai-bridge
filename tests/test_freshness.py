"""The server notices when its own code or agy changed after it started."""
import asyncio
import os
import time

import pytest

from ai_bridge import freshness, server, store


@pytest.fixture
def pkg(tmp_path, monkeypatch):
    d = tmp_path / "pkg"
    d.mkdir()
    (d / "server.py").write_text("x = 1\n")
    (d / "ui.html").write_text("<p>hi</p>\n")
    (d / "notes.txt").write_text("not code\n")
    monkeypatch.setattr(freshness, "PACKAGE", d)
    monkeypatch.setattr(freshness, "agy_stamp", lambda: ("/opt/agy", 1, 1))
    return d


def bump(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


def test_nothing_changed_means_no_note(pkg):
    assert freshness.Freshness().note() is None


def test_changed_code_gives_one_note_then_stays_quiet(pkg, monkeypatch):
    f = freshness.Freshness()
    bump(pkg / "server.py")
    note = f.note()
    assert note == freshness.CODE_NOTE and "/mcp" in note
    assert f.note() is None  # said recently
    monkeypatch.setattr(f, "_noted", time.monotonic() - freshness.NOTE_EVERY_S - 1)
    assert f.note() == freshness.CODE_NOTE  # and again after a while


@pytest.mark.parametrize("name", ["ui.html", "new_module.py"])
def test_served_html_and_new_modules_count(pkg, name):
    f = freshness.Freshness()
    (pkg / name).write_text("changed\n")
    if name == "ui.html":
        bump(pkg / name)
    assert f.note() == freshness.CODE_NOTE


def test_other_files_do_not_count(pkg):
    f = freshness.Freshness()
    (pkg / "notes.txt").write_text("changed a lot\n")
    assert f.note() is None


def test_agy_update_is_noticed(pkg, monkeypatch):
    f = freshness.Freshness()
    monkeypatch.setattr(freshness, "agy_stamp", lambda: ("/opt/agy-2", 2, 2))
    assert f.note() == freshness.AGY_NOTE


def test_no_agy_at_start_means_no_agy_note(pkg, monkeypatch):
    monkeypatch.setattr(freshness, "agy_stamp", lambda: None)
    f = freshness.Freshness()
    monkeypatch.setattr(freshness, "agy_stamp", lambda: ("/opt/agy", 1, 1))
    assert f.note() is None


def test_files_are_checked_at_most_every_few_seconds(pkg):
    f = freshness.Freshness()
    assert f.note() is None
    bump(pkg / "server.py")
    assert f.note() is None  # checked a moment ago
    f._checked -= freshness.CHECK_EVERY_S
    assert f.note() == freshness.CODE_NOTE


def test_tool_results_carry_the_note(monkeypatch):
    class Stale:
        def note(self):
            return "NOTE"
    monkeypatch.setattr(server, "FRESHNESS", Stale())
    assert server._with_note("answer") == "answer\n\nNOTE"
    assert server._with_note(["text", "image"]) == ["text", "image", "NOTE"]

    class Fresh:
        def note(self):
            return None
    monkeypatch.setattr(server, "FRESHNESS", Fresh())
    assert server._with_note("answer") == "answer"


def test_registered_tools_go_through_the_note(monkeypatch):
    store.set_enabled(True)

    class Stale:
        def note(self):
            return "RESTART"
    monkeypatch.setattr(server, "FRESHNESS", Stale())
    tool = server.mcp._tool_manager.get_tool("bridge_status")
    assert tool.fn is not server.bridge_status and tool.fn.__wrapped__ is server.bridge_status
    assert tool.fn().endswith("RESTART")


def test_async_tools_keep_their_context_and_schema():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert "ctx" not in tools["bridge_status"].input_schema.get("properties", {})
    ask = server.mcp._tool_manager.get_tool("post_note")
    assert ask.fn.__wrapped__ is server.post_note
