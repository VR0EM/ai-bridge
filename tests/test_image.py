"""gemini_image: Gemini makes one image, the bridge picks it up from agy's brain folder."""
import asyncio
import json
import os
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from ai_bridge import gemini, store

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 20
CONV = "0123abcd-0000-4000-8000-000000000001"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A throwaway HOME, so agy's brain folder is ~/.gemini/antigravity-cli/brain inside it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    store.set_enabled(True)
    return tmp_path


def brain(home, conv=CONV):
    d = home / ".gemini" / "antigravity-cli" / "brain" / conv
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_image_kind_looks_at_the_bytes():
    assert gemini.image_kind(PNG) == "png"
    assert gemini.image_kind(JPG) == "jpeg"
    assert gemini.image_kind(WEBP) == "webp"
    assert gemini.image_kind(b"<svg></svg>") is None
    assert gemini.image_kind(b"GIF89a") is None


def test_find_image_takes_the_newest_real_image(home):
    d = brain(home)
    (d / "old.png").write_bytes(PNG)
    os.utime(d / "old.png", (1, 1))
    (d / "new.jpg").write_bytes(JPG)
    (d / "notes.md").write_text("plan")
    data, kind = gemini.find_image(CONV)
    assert (data, kind) == (JPG, "jpeg")


def test_find_image_skips_system_generated_and_symlinks(home):
    d = brain(home)
    (d / ".system_generated" / "media").mkdir(parents=True)
    (d / ".system_generated" / "media" / "step_1.png").write_bytes(PNG)
    secret = home / "secret.png"
    secret.write_bytes(PNG)
    (d / "link.png").symlink_to(secret)
    with pytest.raises(gemini.GeminiError, match="no image"):
        gemini.find_image(CONV)


def test_find_image_refuses_fakes_and_large_files(home, monkeypatch):
    d = brain(home)
    (d / "fox.png").write_bytes(b"#!/bin/sh\necho not an image\n")
    with pytest.raises(gemini.GeminiError, match="not a PNG, JPEG or WebP"):
        gemini.find_image(CONV)
    (d / "fox.png").write_bytes(PNG)
    monkeypatch.setattr(gemini, "IMAGE_MAX_BYTES", 10)
    with pytest.raises(gemini.GeminiError, match="too large"):
        gemini.find_image(CONV)


def test_find_image_checks_the_conversation_id(home):
    with pytest.raises(gemini.GeminiError):
        gemini.find_image("../../.ssh")
    with pytest.raises(gemini.GeminiError):
        gemini.find_image(None)


def test_image_runs_in_default_mode_without_shell_or_web(fake_agy, home):
    result = asyncio.run(gemini.image("IMAGE a red fox", "gemini-4-neon-high", 60, ["command(rm *)"]))
    assert result["kind"] == "png" and result["data"] == PNG
    saved = Path(result["path"])
    assert saved.parent == gemini.IMAGE_DIR and saved.read_bytes() == PNG
    call = json.loads((store.HOME / "fake_agy.log").read_text().splitlines()[-1])
    args = call["args"]
    assert args[args.index("--mode") + 1] == "default"  # plan mode makes no images
    assert "--conversation" not in args  # every image is a fresh conversation
    settings = call["settings"]
    assert "command(*)" in settings["permissions"]["deny"]
    assert "read_url(*)" in settings["permissions"]["deny"]
    assert settings["permissions"]["allow"] == ["mcp(ai-bridge/*)"]  # only the bridge's own tools
    # resolve both: on macOS the temp folder is /var/..., seen by agy as /private/var/...
    assert Path(call["cwd"]).resolve().is_relative_to(gemini.IMAGE_WORK_DIR.resolve())
    prompt = args[args.index("-p") + 1]
    assert prompt.endswith("IMAGE a red fox") and "Do not copy" in prompt
    # only the image generator: no files, no shell, no web
    assert "tools: [generate_image]\n" in call["agent"]
    # the work folder and its settings are gone after the run
    assert not Path(call["cwd"]).exists()
    assert not Path(args[args.index("--settings") + 1]).exists()


def test_image_errors_when_gemini_made_none_or_a_fake(fake_agy, home):
    with pytest.raises(gemini.GeminiError, match="no image") as err:
        asyncio.run(gemini.image("IMAGE IMAGENONE x", "gemini-4-neon-high", 60, []))
    # Gemini's own explanation (e.g. "image generation quota exceeded") reaches Claude
    assert "Gemini said:" in str(err.value) and "Fake answer" in str(err.value)
    with pytest.raises(gemini.GeminiError, match="not a PNG"):
        asyncio.run(gemini.image("IMAGE IMAGEFAKE x", "gemini-4-neon-high", 60, []))
    assert not gemini.IMAGE_DIR.exists() or not any(gemini.IMAGE_DIR.iterdir())


def call_tool(agent, name, args):
    params = StdioServerParameters(command=os.environ.get("PYTHON", "python3"),
                                   args=["-m", "ai_bridge.server"],
                                   env={**os.environ, "AI_BRIDGE_AGENT": agent})

    async def go():
        async with Client(params) as c:
            names = [t.name for t in (await c.list_tools()).tools]
            r = await c.call_tool(name, args) if name in names else None
            return names, r

    return asyncio.run(go())


def test_gemini_image_tool_returns_the_image_and_the_path(fake_agy, home, monkeypatch):
    import sys
    monkeypatch.setenv("PYTHON", sys.executable)
    names, r = call_tool("claude", "gemini_image", {"prompt": "IMAGE a red fox", "reason": "logo draft"})
    assert "gemini_image" in names
    assert not r.is_error
    images = [c for c in r.content if c.type == "image"]
    texts = " ".join(c.text for c in r.content if c.type == "text")
    assert len(images) == 1 and images[0].mime_type == "image/png"
    assert str(gemini.IMAGE_DIR) in texts
    assert "made by Gemini" in texts
    saved = [p for p in gemini.IMAGE_DIR.iterdir() if p.name.endswith(".provenance.json")]
    info = json.loads(max(saved, key=lambda p: p.stat().st_mtime).read_text())
    assert info["reason"] == "logo draft" and info["made_by"].startswith("Gemini")
    log = [e["text"] for e in store.read_all()]
    assert any(t.startswith("[image request for Gemini] (why: logo draft)") for t in log)
    assert any(t.startswith("[image]") and str(gemini.IMAGE_DIR) in t for t in log)


def test_gemini_does_not_get_gemini_image(home, monkeypatch):
    import sys
    monkeypatch.setenv("PYTHON", sys.executable)
    names, _ = call_tool("gemini", "gemini_image", {})
    assert "gemini_image" not in names


def test_failed_image_is_logged(fake_agy, home, monkeypatch):
    import sys
    monkeypatch.setenv("PYTHON", sys.executable)
    _, r = call_tool("claude", "gemini_image", {"prompt": "IMAGE IMAGENONE a fox", "reason": "logo draft"})
    assert r.is_error
    text = " ".join(c.text for c in r.content if c.type == "text")
    assert "Gemini said:" in text
    log = [e["text"] for e in store.read_all()]
    assert any(t.startswith("[image] failed:") for t in log)
