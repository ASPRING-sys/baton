[Baton](../../README.md) · [简体中文](../zh-CN/cli-reference.md)

# CLI reference

| Command | Purpose |
| --- | --- |
| `baton chat` | Interactive session in one terminal (auto Git init, auto-detects AIs, live failover) |
| `baton run "<task>"` | One-shot task with a final report |
| `baton pool [--modality all] [--probe] [--reset] [--json]` | Show / probe / reset the AI pool (add `--modality all` for code + media providers) |
| `baton generate --modality image\|video\|audio --out <path> "<prompt>"` | Generate a media asset with the best available provider |
| `baton verify-asset <file>` | Verify a generated asset's real format, size and dimensions |
| `baton setup [--install-mcp]` | Detect CLIs, write `~/.baton/config.yaml`, optionally register MCP |
| `baton mcp --repo .` | MCP server for IDE chats |
| `baton init-run` · `spawn` · `merge` · `handoff` · `resume` · `finalize` | Low-level orchestration primitives |
| `baton report` · `tree` · `metrics` | Progress, token ledger, efficiency trend |
| `baton prune` · `escalate` · `config` · `doctor` · `session` | Control, escalation, configuration, diagnostics |

Run `baton --help` for the command list or `baton spawn --help` for a command’s flags. For baselines, see [pytest-gate](troubleshooting.md). For monitoring, see [daemon](handoff.md).

`baton init-run` and MCP `atree_init_run` default to automatic handoff with a verified Codex turn or explicit host PID (`--host-pid` / `host_pid`). Use `--no-daemon` (`daemon: false`) to disable it. Use `--daemon` (`daemon: true`) to report startup failure as an error. The run survives either way. Retry `baton daemon start --takeover` with a valid binding.

## Resolve a pending escalation

Find the event ID in `baton report --json` under `pending_escalations`. Only after the user explicitly approves that event and decision, run e.g.

```sh
baton resolve --event <id> --decision APPROVE_CONTINUE --confirmed
```

`APPROVE_CONTINUE` resumes eligible nodes unless another decision is pending for them. `DISMISS` closes the event without lifting a pause. For subtree control use `PAUSE`, `CANCEL`, `REPLAN` or `KILL`. The target defaults to the source. Use `--target` only within the event scope or source ancestry. A decision does not authorize finalization.

## Chat commands

In `baton chat`, type while the lead is working. Plain messages wait in order for the next turn. When a daemon takes over, the open chat shows the new lead and its saved replies. Queued messages go to the current lead once it is free. Use `baton chat --resume` to reconnect. Unsent messages live only in the open client.

| Type | What happens |
| --- | --- |
| `/status` | Show the lead, local or external activity, and queue length |
| `/interrupt [correction]` | Stop this client's current turn. If safe, checkpoint unfinished edits in the Root buffer. Run the correction before queued messages. |
| `/pool` | Numbered list of every AI you can use, with live status |
| `/swap 3` | Switch the lead to row #3 of `/pool` (add `fast` / `balanced` / `deep` / `extreme` to set thinking depth) |
| `/tree` · `/report` | See progress, files changed, and tokens spent per model |
| `/finalize` | Merge the verified result and clean up this run's merged worktrees and temporary branches |

Use `/tree` or `/report` while work is running. Wait until idle for `/swap` or `/finalize`. Interrupting cannot stop another client's turn or undo actions already taken. If a checkpoint fails, review the preserved changes before continuing.

`baton tree` groups children under each parent. Both `baton tree --json` and the chat command `/tree` retain the original JSON order.

## Finalization and cleanup

All three entry points use one delivery pipeline. Choose one when the user has approved all steps.

| Entry point | Example |
| --- | --- |
| CLI | `baton finalize --tag v1.2.3 --push --release` |
| Terminal chat | `/finalize --tag v1.2.3 --push --release` |
| MCP | Call `atree_finalize` with `{"run_id":"<id>","confirmed":true,"tag":"v1.2.3","push":true,"release":true}` |

MCP retains the `atree_` tool names and requires explicit user approval of the requested steps. It does not accept new shell verification commands. After interruption, inspect `atree_report` for the original run ID. After merge, pass only `run_id`, `confirmed: true` and `resume_delivery: true` to reconcile delivery.

Use `baton finalize --detach` to keep finalization running independently. See [delivery and recovery](handoff.md#handoff-during-finalization) for `--tag`, `--push`, `--release` and `--resume-delivery`.

Use `baton finalize --keep-worktrees` or `/finalize --keep-worktrees` to retain the checkouts and branches. The old `--cleanup` flag still works. Cleanup starts only after a successful merge. Baton reports any worktree it cannot safely remove in `cleanup_warnings`. Run history and metrics remain available.

`finalize` replays merged workers' verification commands in merge order in a separate checkout, running each distinct command once. Add a combined check with `baton finalize --verify-cmd "python -m pytest -q"`. Use repeatable commands with available dependencies and no publishing side effects. Diverging branches require a verification command. Failed checks leave the target branch and task worktrees in place. A fast-forward without configured checks still performs Git checks only.
