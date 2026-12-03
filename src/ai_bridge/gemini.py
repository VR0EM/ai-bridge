"""Calling Gemini through the Antigravity CLI (agy), headless.

Shared by gemini_ask (synchronous) and the background workers:
- Every run gets the cage from sandbox.py (terminal sandbox, black-hole proxy,
  deny list) through a per-run --settings file.
- agy gets a minimal environment (allowlist), so tokens or keys in your
  shell environment never reach it. No SSH agent.
- agy runs in its own process group, so a timeout or cancel kills everything it started.
- Never --dangerously-skip-permissions.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
from pathlib import Path

from . import config, sandbox, store

WORK_DIR = store.HOME / "work" / "ask"
THREADS_FILE = store.HOME / "threads.json"
THREADS_LOCK = store.HOME / "threads.lock"

FORBIDDEN_FLAGS = ("--dangerously-skip-permissions",)
CONV_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9-]{7,63}\Z")
MAX_PROMPT = 20000

ENV_ALLOW = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "TERM",
             "TZ", "__CF_USER_TEXT_ENCODING"}
ENV_ALLOW_PREFIXES = ("LC_", "XDG_")

ASK_PREAMBLE = (
    "You are being consulted by Claude, the orchestrator, through the user's ai-bridge. "
    "This is a discussion: give your own insight, criticism or alternative angle. "
    "Do not take actions, do not run commands and do not modify files. "
    "Answer in the language of the question, concise and concrete.\n\n"
)


IMAGE_WORK_DIR = store.HOME / "work" / "image"
IMAGE_DIR = store.HOME / "images"
IMAGE_MAX_BYTES = 5_000_000
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
IMAGE_PREAMBLE = (
    "You are making one image for Claude, the orchestrator, through the user's ai-bridge. "
    "Use your image generator to create exactly one image for the request below. "
    "Do not copy, move or edit files and do not run commands: the bridge collects the image itself. "
    "Then reply with one short sentence describing what you made.\n\n"
    "Image request:\n"
)


class GeminiError(Exception):
    pass


def agy_path() -> str:
    found = shutil.which("agy")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "agy"
    if fallback.exists():
        return str(fallback)
    raise GeminiError("agy not found. Install the Antigravity CLI.")


def current_depth() -> int:
    try:
        return int(os.environ.get("AI_BRIDGE_DEPTH", "0"))
    except ValueError:
        return 0


def check_model(model: str) -> str:
    if not isinstance(model, str) or not config.MODEL_RE.match(model):
        raise ValueError("Only gemini models are allowed, e.g. gemini-4-neon-high (see: agy models).")
    return model


def check_prompt(text: str, what: str = "Prompt") -> str:
    text = (text or "").strip()
    if not text:
        raise ValueError(f"{what} is empty.")
    if len(text) > MAX_PROMPT:
        raise ValueError(f"{what} too long ({len(text)} characters, max {MAX_PROMPT}).")
    return text


def _load_threads() -> dict:
    try:
        data = json.loads(THREADS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def get_conversation(thread: str) -> str | None:
    with store.locked(THREADS_LOCK, shared=True):
        conv = _load_threads().get(thread)
    return conv if isinstance(conv, str) and CONV_RE.match(conv) else None


def save_conversation(thread: str, conversation_id: str | None) -> None:
    with store.locked(THREADS_LOCK):
        data = _load_threads()
        if conversation_id and CONV_RE.match(conversation_id):
            data[thread] = conversation_id
        else:
            data.pop(thread, None)
        store.atomic_write(THREADS_FILE, json.dumps(data, indent=2))


def child_env(depth: int | None = None) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k in ENV_ALLOW or k.startswith(ENV_ALLOW_PREFIXES)}
    env["AI_BRIDGE_DEPTH"] = str((current_depth() if depth is None else depth) + 1)
    # Anything agy starts (including its own ai-bridge MCP server) speaks as Gemini
    env["AI_BRIDGE_AGENT"] = "gemini"
    if "AI_BRIDGE_HOME" in os.environ:
        env["AI_BRIDGE_HOME"] = os.environ["AI_BRIDGE_HOME"]
    return env


def build_args(prompt: str, *, model: str, timeout_s: int, settings_file: Path,
               mode: str = "plan", conversation_id: str | None = None) -> list[str]:
    args = [
        agy_path(),
        "--output-format", "stream-json",
        "--mode", mode,
        "--sandbox",
        "--settings", str(settings_file),
        "--model", check_model(model),
        "--print-timeout", f"{int(timeout_s)}s",
    ]
    if conversation_id:
        if not CONV_RE.match(conversation_id):
            raise GeminiError("Invalid conversation id.")
        args += ["--conversation", conversation_id]
    # -p must come last: it takes the next argument as the prompt.
    # The prompt never starts with '-', so it cannot be mistaken for a flag.
    if prompt.startswith("-"):
        prompt = " " + prompt
    args += ["-p", prompt]
    if any(a.startswith(FORBIDDEN_FLAGS) for a in args[:-1]):
        raise GeminiError("Forbidden flag in agy call.")
    return args


def parse_stream(stdout: str) -> dict:
    """Extract conversation_id, response, status and error from stream-json output."""
    conversation_id = None
    result = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event") == "init":
            conversation_id = event.get("conversation_id") or conversation_id
        elif event.get("event") == "result":
            result = event.get("result", {})
            conversation_id = result.get("conversation_id") or conversation_id
    if result is None:
        raise GeminiError("No result received from agy.")
    return {
        "conversation_id": conversation_id,
        "status": result.get("status"),
        "response": (result.get("response") or "").strip(),
        "error": result.get("error"),
        "usage": result.get("usage") or {},
        "duration_s": result.get("duration_seconds"),
    }


def outcome(parsed: dict) -> tuple[str, str | None]:
    """Decide what a run produced: ('ok', None), ('partial', warning) or raise.

    agy sometimes reports ERROR after the full answer was already streamed
    (e.g. the connection dropped while the Mac went to sleep). An answer is
    never thrown away: it is returned with a warning.
    """
    if parsed["status"] == "SUCCESS" and parsed["response"]:
        return "ok", None
    if parsed["response"]:
        return "partial", f"agy reported {parsed['status']}: {parsed.get('error') or 'unknown error'}"
    raise GeminiError(f"agy status {parsed['status']}: {parsed.get('error') or 'no answer'}")


def kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def _prepare(question: str, thread: str, model: str, timeout_s: int,
             deny_commands: list[str]) -> tuple[list[str], Path]:
    workdir = store.ensure_dir(WORK_DIR / thread)
    settings_file = sandbox.write_settings(
        WORK_DIR / f"{thread}.settings.json",
        sandbox.agy_settings(deny_commands, read_only=True, web=True),
    )
    conversation_id = get_conversation(thread)
    prompt = ("Follow-up question:\n" + question) if conversation_id else ASK_PREAMBLE + question
    args = build_args(prompt, model=model, timeout_s=timeout_s,
                      settings_file=settings_file, conversation_id=conversation_id)
    return args, workdir


async def _stop(proc) -> None:
    kill_group(proc.pid)
    with contextlib.suppress(BaseException):
        await asyncio.wait_for(asyncio.shield(proc.wait()), 5)  # reap: no zombies


async def _run(argv: list[str], workdir: Path, env: dict, timeout_s: int,
               doing: str = "answering") -> tuple[bytes, bytes, int]:
    """Run agy; stop it on the kill switch, a timeout or cancellation."""
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=workdir, env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    task = asyncio.ensure_future(proc.communicate())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s + 30
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=2)
            if done:
                out, err = task.result()
                return out, err, proc.returncode
            if not store.is_enabled():  # the kill switch also stops a running call
                await _stop(proc)
                raise store.BridgeOff(f"The bridge was switched off while Gemini was {doing}.")
            if loop.time() > deadline:
                await _stop(proc)
                raise GeminiError(f"Gemini did not answer within {timeout_s} seconds.")
    except BaseException:
        # Cancelled by the client (or any error): never leave agy running
        task.cancel()
        await _stop(proc)
        raise


async def _run_parsed(args: list[str], workdir: Path, timeout_s: int, doing: str,
                      role: str | None = None) -> dict:
    """Start agy the bridge's way (broker, and on Linux the jail), run it and parse its stream."""
    from . import launch  # launch imports this module
    with launch.agy(args, cwd=workdir, role=role) as (argv, env):
        out, err, returncode = await _run(argv, workdir, env, timeout_s, doing)
    stdout = out.decode("utf-8", errors="replace")
    stderr = err.decode("utf-8", errors="replace")
    try:
        return parse_stream(stdout)
    except GeminiError:
        tail = (stderr or stdout).strip()[-800:]
        raise GeminiError(f"agy returned no usable answer (exit {returncode}). {tail}") from None


async def ask(question: str, thread: str, model: str, timeout_s: int, deny_commands: list[str]) -> dict:
    # File and lock work runs off the event loop
    args, workdir = await asyncio.to_thread(_prepare, question, thread, model, timeout_s, deny_commands)
    parsed = await _run_parsed(args, workdir, timeout_s, "answering")
    _, warning = outcome(parsed)
    await asyncio.to_thread(save_conversation, thread, parsed["conversation_id"])
    parsed["warning"] = warning
    return parsed


# --- Images -----------------------------------------------------------------
# agy has no image tool of its own in headless mode: the model hands the request
# to its image-generator subagent, which saves the result in agy's brain folder
# for that conversation. The bridge picks it up there, so Gemini needs no shell.

def image_kind(data: bytes) -> str | None:
    """'png', 'jpeg' or 'webp' from the first bytes; None for anything else."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def brain_dir(conversation_id: str) -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "brain" / conversation_id


def find_image(conversation_id: str | None) -> tuple[bytes, str]:
    """The newest image Gemini made in this conversation, checked on its bytes."""
    if not conversation_id or not CONV_RE.match(conversation_id):
        raise GeminiError("No valid conversation id from agy, so no image to collect.")
    base = brain_dir(conversation_id)
    candidates = []
    if base.is_dir():
        for p in base.rglob("*"):
            rel = p.relative_to(base)
            if ".system_generated" in rel.parts or p.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            if p.is_symlink() or not p.is_file():
                continue
            st = p.stat()
            candidates.append((st.st_mtime, p, st.st_size))
    if not candidates:
        raise GeminiError("Gemini made no image (nothing new in its brain folder).")
    _, path, size = max(candidates)
    if size > IMAGE_MAX_BYTES:
        raise GeminiError(f"The image is too large ({size} bytes, limit {IMAGE_MAX_BYTES}).")
    data = path.read_bytes()
    kind = image_kind(data)
    if kind is None:
        raise GeminiError(f"'{path.name}' is not a PNG, JPEG or WebP image.")
    return data, kind


def _prepare_image(request: str, model: str, timeout_s: int,
                   deny_commands: list[str]) -> tuple[list[str], Path]:
    name = os.urandom(6).hex()
    workdir = store.ensure_dir(IMAGE_WORK_DIR / name)
    settings_file = sandbox.write_settings(
        IMAGE_WORK_DIR / f"{name}.settings.json",
        sandbox.agy_settings(deny_commands, read_only=True, web=False),
    )
    # default mode: in plan mode agy does not start the image generator
    args = build_args(IMAGE_PREAMBLE + request, model=model, timeout_s=timeout_s,
                      settings_file=settings_file, mode="default")
    return args, workdir


def _save_image(data: bytes, kind: str, conversation_id: str) -> Path:
    store.ensure_dir(IMAGE_DIR)
    path = IMAGE_DIR / f"{conversation_id[:8]}-{os.urandom(3).hex()}.{'jpg' if kind == 'jpeg' else kind}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


async def image(request: str, model: str, timeout_s: int, deny_commands: list[str]) -> dict:
    """Let Gemini make one image; return it with its saved path and Gemini's description."""
    args, workdir = await asyncio.to_thread(_prepare_image, request, model, timeout_s, deny_commands)
    try:
        parsed = await _run_parsed(args, workdir, timeout_s, "making an image", role="image")
    finally:  # the work folder and its settings are only needed during the run
        shutil.rmtree(workdir, ignore_errors=True)
        Path(f"{workdir}.settings.json").unlink(missing_ok=True)
    if parsed["status"] != "SUCCESS" and not parsed["response"]:
        raise GeminiError(f"agy status {parsed['status']}: {parsed.get('error') or 'no image'}")
    try:
        data, kind = await asyncio.to_thread(find_image, parsed["conversation_id"])
    except GeminiError as e:
        # Gemini usually says why (e.g. "image generation quota exceeded, resets in 3h")
        said = (parsed.get("response") or "").strip()[:600]
        raise GeminiError(f"{e} Gemini said: {said}" if said else str(e)) from None
    path = await asyncio.to_thread(_save_image, data, kind, parsed["conversation_id"])
    return {**parsed, "data": data, "kind": kind, "path": str(path)}
