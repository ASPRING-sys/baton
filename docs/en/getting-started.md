[Baton](../../README.md) · [简体中文](../zh-CN/getting-started.md)

# Getting started

Install Python 3.12 or later and Git. Sign in to a coding CLI, then start from your project directory. Baton initializes Git automatically in a new directory by default.

```sh
python -m pip install git+https://github.com/ASPRING-sys/baton.git
cd my-project
baton doctor
baton pool
```

Discovery checks executables and local settings. It cannot establish that an account has quota. Sign in using the same user account and shell environment that will run Baton.

| Tool | Setup |
| --- | --- |
| DSH NEXT | Install the desktop application and sign in. Both DeepSeek profiles use the same installation. |
| Antigravity | Install `agy` from [Antigravity](https://antigravity.google), open a new shell and run `agy login`. Use `antigravity` for this harness and `gemini` for the separate Gemini CLI. |
| Codex | Install the CLI, run `codex login` and opt into automatic routing with `baton config --enable-codex`. |
| Claude Code, Qwen Code, Kimi Code | Install and authenticate `claude`, `qwen` or `kimi`. |

## First task

Use `baton chat` for an interactive session, or `baton run "Fix the failing import test"` for one turn. Use `--commander` with a profile ID from `baton pool` to choose the lead. Run `baton demo` for an offline walkthrough with simulated agents.

| Type | What happens |
| --- | --- |
| `/pool` | Numbered list of every AI you can use, with live status |
| `/swap 3` | Switch the lead to row #3 of `/pool` (add `fast` / `balanced` / `deep` / `extreme` to set thinking depth) |
| `/tree` · `/report` | See progress, files changed, and tokens spent per model |
| `/finalize` | Merge the verified result and clean up this run's merged worktrees and temporary branches |

`baton tree` groups children under each parent. Both `baton tree --json` and the chat command `/tree` retain the original JSON order.

After a successful turn, Commander checks the staged diff and commits direct edits in the isolated Root worktree. Run project tests separately. Review any pre-existing uncommitted changes before continuing.

Review the result before `/finalize`. See [verification and recovery](troubleshooting.md) for project tests and merge failures.

## From an existing coding assistant

Run `baton setup` to install the Root skill in detected skill directories. Use `--skill-dir <directory>` to target a specific directory. Ask the host to use Baton, then check `baton session` from the repository. The host can lead the run without starting a duplicate CLI session. With a verifiable Codex active turn (`CODEX_THREAD_ID`) or explicit long-lived `--host-pid`, `baton init-run` and `atree_init_run` arm [unattended handoff](handoff.md) by default (`--no-daemon` / `daemon: false` disables, `--daemon` / `daemon: true` is strict); manual `daemon start` and `daemon watch` remain opt-in.

To update skills alone, run `baton setup --skills-only`. This leaves model settings and MCP registration unchanged. Baton checks `~/.agents/skills`, `~/.codex/skills`, `~/.claude/skills` and the [shared Antigravity directory](https://antigravity.google/docs/skills/?tab=ide) at `~/.gemini/config/skills` for detected hosts. Use `--skill-dir` for another host.

The first CLI invocation after an upgrade refreshes managed copies, including custom directories registered with the new setup command. Baton installs `baton-root` before renaming a recognized stock `agent-tree-root` entry to `SKILL.md.baton-backup`. It preserves and reports local edits. Set `BATON_SKILL_AUTO_SYNC=0` to opt out. Reload cached skills or start a new conversation if needed.

In an existing Baton run, ask a host with the updated skill or MCP tools to “merge, tag v1.2.3, push and publish a GitHub Release.” Merge approval alone skips tagging and publishing.

## MCP

Baton also ships an MCP server, so Antigravity, Claude Code, Codex or Cursor can drive it:

```json
{ "mcpServers": { "baton": { "command": "baton", "args": ["mcp", "--repo", "."] } } }
```

`baton setup --install-mcp` registers it for Antigravity automatically. For Claude Code: `claude mcp add baton -- baton mcp --repo .`

Set `--repo` to the absolute project path if the client starts outside your repository. Baton orchestrates locally. Agents may send code and prompts to their own providers according to their settings.
