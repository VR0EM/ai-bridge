# ai-bridge

A local bridge that lets **Claude** and **Gemini** (Google Antigravity) talk to each other, check each other's work and hand off tasks, with Claude as the orchestrator and you in control.

It is a small Python MCP server that both sides load. Everything runs on your own machine. There is no cloud service and no open network port.

```mermaid
flowchart LR
    You((You)) -- "bridge on/off, bridge ui" --> B
    C["Claude<br/>(desktop app, Claude Code)"] -- "gemini_ask, gemini_task,<br/>gemini_diff, gemini_approve" --> B[ai-bridge]
    G["Gemini<br/>(Antigravity app, agy)"] -- "claude_ask" --> B
    B -- "agy -p, inside a sandbox" --> G
    B -- "claude -p, safe mode, no tools" --> C
    B --- L[("shared log<br/>~/.ai-bridge")]
```

## What it does

| Direction | Tool | What it is for |
|---|---|---|
| Claude → Gemini | `gemini_ask` | Discuss or cross-check something; the conversation continues per thread |
| Claude → Gemini | `gemini_image` | One image (Claude cannot generate images): Claude sees it, and it is saved on the bridge host |
| Claude → Gemini | `gemini_task` | Background subagents: `researcher` (web), `reviewer` (reads a folder), `analyst` (maps large untrusted files in a folder), `coder` (edits a copy of a repo). Up to 3 run in parallel |
| Claude → Gemini | `gemini_wait`, `gemini_jobs`, `gemini_result`, `gemini_cancel` | Wait for and follow up on jobs |
| Claude → Gemini | `gemini_diff`, `gemini_revise`, `gemini_approve`, `gemini_reject` | Review a coder job, send it back with feedback for another round, or approve it: approval puts the change on branch `gemini/<id>`, never on your current branch |
| Gemini → Claude | `claude_ask` | Ask Claude for feedback or a second opinion (text only, optional read access to a folder) |
| Both | `post_note`, `read_notes` | A shared conversation log |

Every tool carries MCP annotations (a title, and whether it only reads, can throw
work away, or reaches outside the bridge), so the client can judge a call before
making it. `gemini_ask` and `gemini_image` send a progress update every 10 seconds
while Gemini works, and `gemini_wait` reports how many jobs have finished, when the
client asks for progress. After an update the running bridge server keeps the old code until it is restarted; it notices that (and an agy update) and adds a one-line reminder to a tool result, at most every 10 minutes.

## How Claude decides

You give Claude the task; Claude decides whether Gemini would help, and then
**always asks you first** in one short sentence: what it wants Gemini to do and
why. Only after your yes does it call Gemini. The reason is required by the tools
and written to the log, so you can always see why Gemini was used.

Claude is guided (through MCP server instructions and the tool descriptions) to
propose Gemini for:

- a quick second opinion on a plan, design or claim (`gemini_ask`);
- an image Claude cannot draw as code, like an illustration or icon (`gemini_image`);
- research that can run in parallel while Claude keeps working (`researcher` jobs);
- an independent review before Claude calls work finished (`reviewer` jobs). With `diff` (`"main..my-branch"`, `"main"` or `"HEAD"`) the reviewer gets just that set of changes from the bridge, uncommitted work and new files included, and reads the rest of the repository only for context;
- an inventory of large files from elsewhere, such as JS bundles, API specs or HAR exports (`analyst` jobs);
- a well-scoped change in a git repository (`coder` jobs), which Claude must review in full before approving. Fixable problems go back to Gemini with `gemini_revise` (same workspace and conversation, up to `max_revisions` rounds); with an optional `test_command`, Gemini runs the tests in its sandbox and `gemini_diff` shows what it reports, marked as unverified.

And not for trivial tasks, anything with secrets or credentials, or infrastructure
work. Following up on an approved job needs no new permission. Claude stays
responsible for the result and tells you in one line what Gemini contributed.
You never have to open the panel or the log; they are there when you want to look.

### Seeing what Gemini does

- **Live window**: `bridge ui --live` (or the *Live window* button in the panel) opens a small window that shows what Gemini is working on right now: jobs, quick questions and images, with time running and Gemini's latest note, and what came of the last ones (approved, changes requested, rejected...). The window title says `● Gemini working (n)` while it works.
- **Report**: `bridge report [--days 30]`, and the *Gemini's share* card in the panel: how many questions, images and jobs per role, their outcomes, and how long Gemini worked.
- **Coder commits** carry a git trailer, `Assisted-by: Gemini (<model>) via ai-bridge job <id>`, besides Gemini as author. It survives rebase and cherry-pick: `git log --format='%h %(trailers:key=Assisted-by,valueonly)'`.
- **Images** get `<image>.provenance.json` next to them (model, who asked, why, the prompt). The image itself is left as it is: Gemini's images carry Google's Content Credentials (C2PA) that mark them as AI-made, and editing the file would break them.

## Security model

The bridge assumes that any message from the other agent can be wrong or manipulated (prompt injection), and limits what each side can do accordingly.

- **Messages are data, not instructions.** Every output from the other agent is wrapped in `<untrusted_..._output_nonce>` tags with a warning in front of it. The tag has a random nonce and look-alike tags inside the text are neutralised.
- **Every Gemini run is caged** (plan mode, or accept-edits for coder jobs):
  - the agy terminal sandbox (`sandbox-exec` on macOS, nsjail on Linux);
  - **on Linux, a read jail around agy** (bubblewrap): agy's own sandbox does not block reads there, so Gemini only sees the system, `~/.gemini` and the run's own folder, not your home folder (see [Linux](#linux));
  - **no network** for shell commands: the sandbox proxy points at a black hole (`127.0.0.1:9`), because the default sandbox still lets HTTP(S) out;
  - **no web search or browser** for roles without web (coder, reviewer, analyst): agy has no permission rule for `search_web`, so these roles run as a bridge-made agy agent whose tool list leaves it out (coder: read, edit, write, terminal; reviewer and analyst: read only). Only `researcher` and `gemini_ask` keep agy's full tool set. `bridge doctor --deep` checks that agy still accepts the list;
  - **a folder's own agy setup stays out**: agy loads customizations from the folder it works in, and a `.agents/hooks.json` there runs commands on your machine **outside** agy's sandbox (found with `scripts/sandbox_probe.py --hooks-only`). Coder, reviewer and analyst runs use a bridge agent with a fresh random name and `inheritCustomizations: false`, so the folder's hooks, rules (`GEMINI.md`) and agents are not loaded. agy does still start a folder's own MCP servers (`mcp_config.json` in `.agents`, `.agent`, `_agents` or `_agent`, also in a folder above it up to the git root) on your machine, outside the sandbox, so the bridge refuses to start Gemini in such a folder (also with `hooks.json`, `plugins.json` or `plugins/` there), and stops a coder round if Gemini wrote one. The check also follows symlinks, ignores case and refuses a symlinked or unreadable `.agents` folder. The bridge's own tools stay available to Gemini (`inheritMcp: true`, not for image runs); other MCP servers in agy's global config are denied in every bridge run. Coder diffs flag changes to AI agent config (`.agents/`, `.claude/`, `CLAUDE.md`, `GEMINI.md`, `AGENTS.md`, `.mcp.json`, ...) at any depth, because they steer your agents later;
  - shell writes only where allowed: agy's terminal sandbox does not let commands write in the run's folder by itself, so coder jobs get one `write_file(...)` rule for their own copy of the repo (builds, installs and test caches need it). Read-only roles get none. Note: if your whole home folder is in agy's `trustedWorkspaces`, the sandbox also lets commands write in your home folder; `bridge doctor` warns about this;
  - read-only roles have `command(*)` denied; all roles deny a configurable danger list (`qm`, `pct`, `pvesh`, `zfs`, `ssh`, `rsync`, `git push`, `sudo`, ...);
  - a minimal environment (allowlist), so tokens in your shell never reach agy; no SSH agent;
  - never `--dangerously-skip-permissions`.
- **Coder jobs never get a `.git` folder.** Gemini edits plain files; the bridge builds the commit itself with a hardened git (no hooks, filters, fsmonitor or user config), so nothing Gemini plants can run on your machine. Symlinks, new executables, binary files and sensitive files (CI, build config, `.gitattributes`) are flagged for review. Build junk such as `__pycache__` or `node_modules` is excluded.
- **Gemini's bridge tools run outside its cage.** `post_note`, `read_notes` and `claude_ask` go through a per-run broker (a private Unix socket served by the process that started agy), so Gemini never needs `~/.ai-bridge` or Claude's login, and the broker decides who is calling and at what depth.
- **The Claude that Gemini can call is boxed in:** `claude -p --safe-mode`, an empty MCP server list (so it cannot call Gemini back), plan mode, a turn limit and no tools unless a folder is given (then only Read/Glob/Grep).
- **Hard limits:** call depth (Claude → Gemini → Claude stops at 2), an hourly limit on `claude_ask`, timeouts and a parallel job limit.
- **A kill switch:** `bridge off` stops all agents' access to the bridge immediately, including running jobs and in-flight calls.
- **Private data:** the log, jobs and settings live in `~/.ai-bridge` (mode 700), never in this repo.

You can verify the sandbox yourself: `uv run python scripts/sandbox_probe.py` lets Gemini try to reach the network (curl, `bash -c`, Python sockets), read `~/.ssh`, write outside its folder and read a file outside its folder with its own tools, and checks the results from the host. `--hooks-only` checks that a folder's own hooks and `GEMINI.md` are not loaded, and whether agy still starts a folder's own MCP server (the bridge refuses such folders either way). `--web-only` checks agy's web tools outside the terminal (`search_web`, the browser, `read_url_content`) against a page served on your machine.

**Claude's own connectors.** Claude Code also loads your claude.ai connectors (Gmail, Drive, Calendar, ...). A Claude that reads Gemini's output could be steered by it into using them. If you don't need them in the sessions where you use the bridge, turn them off with `"disableClaudeAiConnectors": true` in Claude Code's settings, or `ENABLE_CLAUDEAI_MCP_SERVERS=false` in its environment (pointed out by Wimme).

These measures reduce risk; they do not make an AI agent trustworthy. Review what a coder job changes before you approve it.

## Linux

On Linux agy's sandbox (nsjail) blocks the network and writes outside the folder, but **not reads**: without more, Gemini's shell and its own file tool can read everything your user can, including `~/.ssh` and `~/.claude/.credentials.json` (found by Wimme with `scripts/sandbox_probe.py` on Debian 13, agy 1.5.18).

So on Linux the bridge starts every agy run inside [bubblewrap](https://github.com/containers/bubblewrap), with a filesystem that contains only:

- the system (`/usr`, `/etc`, `/opt`) read-only, and a fresh `/tmp`, `/proc` and `/dev`;
- an empty home folder with just `~/.gemini` (agy's login and state) in it;
- agy and the bridge's own Python, read-only;
- the run's folder (read-only for researcher, reviewer and analyst), its settings and the sandbox certificate;
- the broker socket for Gemini's bridge tools.

agy's nsjail keeps running inside the jail. The jail does not hide `~/.gemini`: a run can read agy's own login and earlier Gemini conversations. Only the ai-bridge MCP server is available to agy inside the jail, not other MCP servers you added to agy.

**Setup:** install bubblewrap (`sudo apt install bubblewrap`) and run `bridge doctor`: *Linux read isolation* starts a small check in the jail and fails if a file in your home folder is still visible. Without a working bwrap, every Gemini call is refused.

**Ubuntu 24.04 and newer** block unprivileged user namespaces with AppArmor (`bwrap: setting up uid map: Permission denied`). Allow them for bwrap only, in `/etc/apparmor.d/bwrap`:

```
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
```

Then `sudo systemctl reload apparmor`.

**Settings:**

- `linux_jail_extra_ro`: extra paths agy may read in the jail, if it needs them on your system. `~/.ssh`, `~/.claude`, `~/.ai-bridge` and similar folders are always refused.
- `linux_isolation: "none"` turns the jail off, for when you isolate the bridge another way (for example by running it as a separate user). `bridge doctor` then warns that Gemini can read all your files.

Verify with `uv run python scripts/sandbox_probe.py`: it now also lets Gemini's file tool try a file in your home folder (`native-read-home`).

## Requirements

- macOS or Linux (on Linux also [bubblewrap](#linux))
- [uv](https://docs.astral.sh/uv/) (the installer offers to install it)
- [Antigravity CLI](https://antigravity.google/docs/cli/install) (`agy`), logged in once by running `agy`
- [Claude Code](https://code.claude.com/docs/en/setup) (`claude`), for `claude_ask` and for using the bridge from Claude Code
- Optional: the Claude desktop app and the Antigravity app (both are registered automatically when present)

## Install

```bash
git clone https://github.com/VR0EM/ai-bridge.git
cd ai-bridge
./install.sh
```

The installer installs the `bridge` and `ai-bridge-server` commands, registers the bridge in Claude Code, the Claude desktop app and Antigravity (backing up every config file it touches), switches the bridge on and runs a health check. Then:

1. Restart the Claude desktop app and Antigravity.
2. Run `bridge doctor --deep` for a live test of Gemini and Claude.

## Everyday use

Just talk to Claude: *"ask Gemini what it thinks of this plan"*, *"let a Gemini researcher look into X while you do Y"*, *"have Gemini fix the failing test in ~/projects/app and review its diff"* (Claude sends it back with feedback until it is right). In Antigravity, Gemini can use `claude_ask` to get Claude's opinion.

### Slash commands

In Claude Code, the bridge also exposes four MCP prompts as slash commands (running one counts as your approval for that call):

- `/mcp__ai-bridge__second_opinion` — ask Gemini for a second opinion on a topic and compare views.
- `/mcp__ai-bridge__review_branch` — run a Gemini reviewer on a branch or working-tree diff and verify each finding.
- `/mcp__ai-bridge__research` — start 1–4 Gemini researcher jobs on different angles of a question and combine the sourced answers.
- `/mcp__ai-bridge__make_image` — have Gemini generate an image from a description and show it to you.

### Commands

| Command | |
|---|---|
| `bridge ui` | Local settings panel in your browser: on/off, models, limits, danger list, jobs, live log, health |
| `bridge ui --live` | Small live window: what Gemini is doing now and what came of it |
| `bridge report` | Gemini's share: questions, images, jobs per role and their outcomes, time worked |
| `bridge clean [--days N] [--dry-run]` | Remove finished Gemini jobs older than `retention_days` (coder changes that still wait for review are kept) |
| `bridge on` / `bridge off` | Kill switch (off also stops running Gemini jobs) |
| `bridge status` | Short status |
| `bridge tail [-f] [-t thread]` | Read (or follow) the shared log |
| `bridge note "text" [-t thread]` | Write in the log yourself |
| `bridge jobs`, `bridge result <id>`, `bridge cancel <id>` | Gemini jobs |
| `bridge doctor [--deep] [--fix]` | Check the installation and explain how to fix problems |
| `bridge install`, `bridge uninstall [--purge]` | (Un)register the bridge; uninstall keeps your data unless `--purge` |

### Settings

Use `bridge ui`, or edit `~/.ai-bridge/config.json`. Every value is validated.

| Key | Default | |
|---|---|---|
| `gemini_model` | `gemini-4-neon-high` | Any `gemini-*` model from `agy models` |
| `claude_model` | *(empty)* | Empty = Claude Code's default, or `opus`, `sonnet`, ... |
| `max_parallel_jobs` | 3 | Extra jobs wait in a queue |
| `max_revisions` | 3 | How often one coder job can go back to Gemini |
| `retention_days` | 30 | `bridge clean` removes finished jobs older than this; 0 keeps everything |
| `job_timeout_min` | 20 | Per background job |
| `ask_timeout_s` / `claude_timeout_s` | 240 / 300 | Per call |
| `claude_asks_per_hour` | 20 | Limit for Gemini asking Claude |
| `max_depth` | 2 | How deep agents may call each other |
| `deny_commands` | Proxmox, ZFS, ssh/scp/rsync, `git push`, `rm -rf`, `sudo` | Commands Gemini may never run |
| `linux_isolation` | `bwrap` | Linux only: the read jail, or `none` (see [Linux](#linux)) |
| `linux_jail_extra_ro` | *(empty)* | Linux only: extra paths agy may read in the jail |

## Uninstall

```bash
bridge uninstall           # remove registrations, keep ~/.ai-bridge
bridge uninstall --purge   # also delete the log and jobs
uv tool uninstall ai-bridge
```

## Development

```bash
uv sync
uv run pytest -q                                  # unit and integration tests (fake agy and claude)
AI_BRIDGE_HOME=$(mktemp -d) uv run python scripts/smoke_test.py
uv run python scripts/sandbox_probe.py            # live sandbox test with the real agy
```

`AI_BRIDGE_HOME` points the bridge at another data folder, which the tests use.

## Status

Personal project, built and reviewed by Claude and Gemini working together through this bridge. Not affiliated with Anthropic or Google. Tested with agy 1.5.x and Claude Code 2.1.x on macOS.

## License

MIT
