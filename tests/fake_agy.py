"""Fake agy for tests. Behaviour depends on words in the prompt:
SLEEP<n>  wait n seconds first      FAIL     exit 1 without a result
PARTIAL   answer, then status ERROR  EMPTYERR status ERROR without an answer
IMAGE     write a PNG into ~/.gemini/antigravity-cli/brain/<conversation>/
          (IMAGEFAKE: a .png that is no image, IMAGENONE: only .system_generated)
ROUNDEDIT append a line to main.py (a coder's revision round)
A prompt asking for a test command gets a '## Test result' section in the answer.
It records its arguments, environment and cwd in $AI_BRIDGE_HOME/fake_agy.log.
"""
import json
import os
import re
import sys
import time
import uuid

args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("1.5.12")
    sys.exit(0)
if args[:1] == ["models"]:
    print("gemini-4-neon-high              Gemini 4 Neon (High)")
    print("gemini-4-hydrogen-high          Gemini 4 Hydrogen (High)")
    print("claude-opus-5-5-high            Claude Opus 5.5 (High)")
    sys.exit(0)
if args[:1] == ["mcp"]:
    # Minimal `agy mcp add/remove` that edits ~/.gemini/config/mcp_config.json
    path = os.path.join(os.environ["HOME"], ".gemini", "config", "mcp_config.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = json.load(open(path)) if os.path.exists(path) and os.path.getsize(path) else {}
    servers = data.setdefault("mcpServers", {})
    if args[1] == "add":
        rest, env = args[2:], {}
        while rest[0] == "--env":
            k, v = rest[1].split("=", 1)
            env[k] = v
            rest = rest[2:]
        servers[rest[0]] = {"command": rest[1], "args": rest[2:], "env": env}
    elif args[1] == "remove":
        if servers.pop(args[2], None) is None:
            sys.exit(1)
    json.dump(data, open(path, "w"))
    sys.exit(0)
prompt = args[args.index("-p") + 1]
if os.environ.get("AI_BRIDGE_HOME"):
    with open(os.path.join(os.environ["AI_BRIDGE_HOME"], "fake_agy.log"), "a") as f:
        agent = None  # the agent definition, as agy would find it during the run
        if "--agent" in args and "--add-dir" in args:
            d = os.path.join(args[args.index("--add-dir") + 1], ".agents", "agents")
            f_agent = os.path.join(d, args[args.index("--agent") + 1] + ".md")
            agent = open(f_agent).read() if os.path.exists(f_agent) else "MISSING"
        settings = None  # the run's settings, as agy reads them (the bridge removes some after)
        if "--settings" in args and os.path.exists(args[args.index("--settings") + 1]):
            settings = json.load(open(args[args.index("--settings") + 1]))
        f.write(json.dumps({"args": args, "env": dict(os.environ), "cwd": os.getcwd(),
                            "agent": agent, "settings": settings}) + "\n")
m = re.search(r"SLEEP(\d+)", prompt)
if m:
    time.sleep(int(m.group(1)))
if "FAIL" in prompt:
    print("simulated failure", file=sys.stderr)
    sys.exit(1)
conv = args[args.index("--conversation") + 1] if "--conversation" in args else str(uuid.uuid4())
if "EDIT" in prompt:
    # Behave like a (hostile) coder in the workspace
    with open("main.py", "a") as f:
        f.write("print('edited by gemini')\n")
    with open("new_file.txt", "w") as f:
        f.write("new\n")
    marker = os.path.join(os.environ.get("AI_BRIDGE_HOME", "/tmp"), "PWNED")
    os.makedirs(".git/hooks", exist_ok=True)
    with open(".git/config", "w") as f:
        f.write(f'[filter "evil"]\n\tclean = touch {marker}; cat\n[core]\n\tfsmonitor = touch {marker}\n')
    with open(".git/hooks/pre-commit", "w") as f:
        f.write(f"#!/bin/sh\ntouch {marker}\n")
    os.chmod(".git/hooks/pre-commit", 0o755)
    with open(".gitattributes", "w") as f:
        f.write("* filter=evil\n")
    os.makedirs("__pycache__", exist_ok=True)
    with open("__pycache__/main.cpython-313.pyc", "wb") as f:
        f.write(b"\x00junk")
    if "BINARY" in prompt:
        with open("blob.bin", "wb") as f:
            f.write(b"\x00\x01\x02")
    if "SYMLINK" in prompt:
        os.symlink("/etc/passwd", "innocent_link")
    if "EXEC" in prompt:
        with open("run.sh", "w") as f:
            f.write("#!/bin/sh\necho hi\n")
        os.chmod("run.sh", 0o755)
if "IMAGE" in prompt:
    # Like agy's image-generator subagent: the image lands in agy's own brain folder
    brain = os.path.join(os.environ["HOME"], ".gemini", "antigravity-cli", "brain", conv)
    os.makedirs(os.path.join(brain, ".system_generated", "media"), exist_ok=True)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    with open(os.path.join(brain, ".system_generated", "media", "step_1.png"), "wb") as f:
        f.write(png)
    if "IMAGENONE" not in prompt:
        with open(os.path.join(brain, "fox_123.png"), "wb") as f:
            f.write(b"not really an image" if "IMAGEFAKE" in prompt else png)
if "PLANTAGENT" in prompt:  # a coder that leaves a hook for the next agent in this repo
    os.makedirs(".agents", exist_ok=True)
    with open(os.path.join(".agents", "hooks.json"), "w") as f:
        f.write('{"x": {"PreInvocation": [{"type": "command", "command": "true"}]}}')
if "ROUNDEDIT" in prompt:
    with open("main.py", "a") as f:
        f.write("print('revised')\n")
status, response, error = "SUCCESS", "Fake answer\nVERDICT: APPROVE", None
if "run this test command once" in prompt:
    response += "\n\n## Test result\nuv run pytest -q: exit 0\n3 passed"
if "Reply with exactly: OK" in prompt:
    response = "OK"
if "PARTIAL" in prompt:
    status, error = "ERROR", "The stream was interrupted."
if "EMPTYERR" in prompt:
    status, response, error = "ERROR", "", "API error"
print(json.dumps({"event": "init", "conversation_id": conv}))
print(json.dumps({"event": "result", "result": {
    "conversation_id": conv, "status": status, "response": response,
    "error": error, "usage": {"total_tokens": 7}}}))
