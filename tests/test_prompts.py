"""End-to-end tests of the MCP prompts (slash commands) over stdio."""
import asyncio
import os
import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError

from ai_bridge import server


def _params(agent: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "ai_bridge.server"],
        env={**os.environ, "AI_BRIDGE_AGENT": agent},
    )


def _message_text(result) -> str:
    assert len(result.messages) == 1
    assert result.messages[0].role == "user"
    return result.messages[0].content.text


def test_claude_lists_four_prompts_and_gemini_lists_none():
    async def list_for(agent: str):
        async with Client(_params(agent)) as c:
            return (await c.list_prompts()).prompts

    claude_prompts = asyncio.run(list_for("claude"))
    assert {p.name for p in claude_prompts} == {
        "second_opinion",
        "review_branch",
        "research",
        "make_image",
    }
    assert all(p.title and p.description for p in claude_prompts)

    gemini_prompts = asyncio.run(list_for("gemini"))
    assert gemini_prompts == []


def test_prompts_render_approval_tool_reason_and_input():
    async def go():
        async with Client(_params("claude")) as c:
            return {
                "second_opinion": _message_text(
                    await c.get_prompt("second_opinion", {"topic": "SQLite vs JSONL for the log"})
                ),
                "review_with_branch": _message_text(
                    await c.get_prompt("review_branch", {"base": "main", "branch": "feature"})
                ),
                "review_without_branch": _message_text(
                    await c.get_prompt("review_branch", {"base": "main"})
                ),
                "review_default": _message_text(await c.get_prompt("review_branch", {})),
                "research_default": _message_text(
                    await c.get_prompt("research", {"question": "Compare bwrap and nsjail"})
                ),
                "research_3": _message_text(
                    await c.get_prompt("research", {"question": "Compare bwrap and nsjail", "angles": "3"})
                ),
                "make_image": _message_text(
                    await c.get_prompt("make_image", {"description": "A clean diagram of a bridge"})
                ),
            }

    texts = asyncio.run(go())

    for text in texts.values():
        first_line = text.splitlines()[0]
        assert "approval" in first_line
        assert "do not ask again" in first_line
        assert "needs a new yes" in first_line
        assert "untrusted" in text
        assert "secrets" in text

    so = texts["second_opinion"]
    assert "gemini_ask" in so
    assert 'reason="user ran /second_opinion"' in so
    assert "SQLite vs JSONL for the log" in so

    rb_branch = texts["review_with_branch"]
    assert "gemini_task" in rb_branch and 'role="reviewer"' in rb_branch
    assert "gemini_wait" in rb_branch and "gemini_result" in rb_branch
    assert 'reason="user ran /review_branch"' in rb_branch
    assert "main..feature" in rb_branch

    for key in ("review_without_branch", "review_default"):
        rb_base = texts[key]
        assert "gemini_task" in rb_base and 'role="reviewer"' in rb_base
        assert 'reason="user ran /review_branch"' in rb_base
        assert '"""\nmain\n"""' in rb_base
        assert "main.." not in rb_base

    r_def = texts["research_default"]
    assert "2 Gemini researcher jobs" in r_def
    assert "gemini_task" in r_def and 'role="researcher"' in r_def
    assert "gemini_wait" in r_def and "gemini_result" in r_def
    assert 'reason="user ran /research"' in r_def
    assert "Compare bwrap and nsjail" in r_def

    r_3 = texts["research_3"]
    assert "3 Gemini researcher jobs" in r_3
    assert "Compare bwrap and nsjail" in r_3

    img = texts["make_image"]
    assert "gemini_image" in img
    assert 'reason="user ran /make_image"' in img
    assert "A clean diagram of a bridge" in img


def test_invalid_arguments_return_errors_over_mcp():
    bad_calls = [
        ("second_opinion", {"topic": ""}),
        ("second_opinion", {"topic": "   "}),
        ("second_opinion", {"topic": "a" * 4001}),
        ("review_branch", {"base": "main", "branch": "--output=x"}),
        ("review_branch", {"base": "-main"}),
        ("review_branch", {"base": ""}),
        ("review_branch", {"base": "main branch"}),
        ("review_branch", {"base": "main", "branch": "feat\nure"}),
        ("review_branch", {"base": "main", "branch": "a" * 201}),
        ("research", {"question": "valid question", "angles": "0"}),
        ("research", {"question": "valid question", "angles": "9"}),
        ("research", {"question": "valid question", "angles": "two"}),
        ("research", {"question": ""}),
        ("research", {"question": "q" * 4001}),
        ("make_image", {"description": ""}),
        ("make_image", {"description": "d" * 4001}),
    ]

    async def go():
        async with Client(_params("claude")) as c:
            for name, args in bad_calls:
                with pytest.raises(MCPError):
                    await c.get_prompt(name, args)

    asyncio.run(go())


def test_prompt_validators_boundaries_and_value_errors():
    assert "a" * 4000 in server.second_opinion("a" * 4000)
    assert "1 Gemini researcher job" in server.research("q", angles=1)
    assert "4 Gemini researcher jobs" in server.research("q", angles="4")
    assert "b" * 200 in server.review_branch("main", "b" * 200)

    for bad in (0, 5, 9, -1, True, False, "0", "9", "abc", "2.5"):
        with pytest.raises(ValueError, match="1 to 4"):
            server.research("valid", angles=bad)

    with pytest.raises(ValueError, match="empty"):
        server.second_opinion("   ")
    with pytest.raises(ValueError, match="4000"):
        server.make_image("x" * 4001)
    with pytest.raises(ValueError, match="'-'"):
        server.review_branch("main", "--output=x")
    with pytest.raises(ValueError, match="whitespace or control"):
        server.review_branch("main", "feat\x00x")
