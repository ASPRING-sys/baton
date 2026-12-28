[Baton](../../README.md) · [简体中文](../zh-CN/handoff.md)

# Handoff and background monitoring

## Interactive handoff

In `baton chat`, check `/pool` and use `/swap 2 balanced` to transfer the lead to entry 2. On a confirmed quota error Baton can choose an eligible replacement. If none is available, check the cooldowns or recover manually.

## Unattended handoff

The current host is the Root. `baton init-run` and MCP `atree_init_run` start a background monitor by default when Baton can verify the active Codex turn (`root_agent=codex` with `CODEX_THREAD_ID` or `thread_id`) or a long-lived host PID (`--host-pid` / `host_pid`). Monitoring does not start another inference session.

Check `daemon` in the initialization result. With no reliable binding the run continues unmonitored. `--no-daemon` (MCP `daemon: false`) disables monitoring. `--daemon` (`daemon: true`) returns an error if startup fails. Keep the same run and retry `baton daemon start --takeover` with a valid binding. Manual `daemon start` and `daemon watch` only observe unless you pass `--takeover`.

```sh
# New run inside Codex with CODEX_THREAD_ID (arms detached takeover by default)
baton init-run --root-agent codex --goal "Fix the failing import tests"
# Strict mode: --daemon | Disable: --no-daemon
```

```sh
# Existing run with explicit successor order (manual start/watch stay opt-in)
baton daemon start --takeover --targets antigravity,dsh/deepseek-v4-pro
baton daemon status
```

Use `baton daemon stop` to stop observing. With `--host-pid`, even a normal exit can trigger a successor. Stop monitoring first if you intend to abandon the task.

## Trigger conditions

- Codex automatically binds the current thread's active turn, or specify `--thread-id <UUID> --turn-id <UUID>`. Two consecutive samples must show blocked ordinary usage and the same ended, failed turn with `usageLimitExceeded`. Low quota, unknown state and an isolated `interrupted` do not qualify. Some Desktop versions omit terminal errors. Use manual takeover if necessary. Arm again after a completed or changed turn.
- To continue on host exit, pass `--host-pid <PID>` for the long-lived host process. PID alone ignores ambient Codex threads. Supply both PID and thread explicitly to monitor both. Never bind a temporary launcher shell. **Normal process exit also authorizes takeover.** Stop the daemon before intentionally abandoning a task.
- Other hosts can use PID mode. A trusted terminal hook may issue `baton daemon notify --instance <service.instance> --event quota_exhausted` only after the original model has stopped on quota failure. Only the current PID-only takeover instance accepts this event. No hooks are installed automatically.
- Each run has one observer. A repeated start returns the existing instance without replacing its binding. Stop it and wait for `running: false` before rebinding. Defaults are 24 hours, 5 seconds between PID-only checks and 30 seconds for thread monitoring. Configure seconds with `--duration` and `--interval`. Stop takes effect between observations or model turns. No system service is installed. Logoff, shutdown or a platform killing the process group can terminate the monitor.

## Successor selection and context

With the bundled registry the default order is `antigravity,dsh/deepseek-v4-pro,codex,dsh`. Only installed, enabled providers outside cooldown are eligible. A successor hitting quota can transfer to a different family. Already attempted families are excluded. Initial takeover waits for an eligible candidate, idle workers and settled merges.

After confirmed terminal quota failure or host exit, Baton rechecks the binding and Root buffer. Stable edits are saved in a local handoff commit. Check `savepoint_commit` in the `root_swapped` event. A PID-only notification cannot authorize saving while the host is alive. Changing files defer takeover. Conflicts, partially staged files and unfinished Git operations require manual review. Claimed transfers are never automatically replayed after a crash.

Successors get the existing tree, checkout and Baton journal, without importing the desktop transcript. Each successor gets up to three turns by default (`--max-turns 1..10`). Another turn requires both a changed commit and a final line of `[BATON_CONTINUE]`. Inspect `root_agent`, `last_action`, `journal` and `events` in `daemon status`. Finalization still requires human confirmation. This does not replace the desktop chat model.

For observation only use `baton daemon start`, or foreground `baton daemon once` and `baton daemon watch`. Foreground `watch --thread-id <UUID> --turn-id <UUID> --takeover` retains the original single Codex to agy Gemini turn. Codex App Server and `agy usage --json` provide passive usage checks without inference probes. Event logs omit prompts, account IDs and raw errors.

## Handoff during finalization

After merge approval, run `baton finalize --detach`. With detached takeover armed, CLI finalization already uses this mode. The CLI waits while an independent worker verifies, merges and cleans up. If your host closes or runs out of quota, the worker can continue as long as its process survives. These fixed steps use no model calls.

If tagging and pushing were also approved, include them in the same command, for example `baton finalize --verify-cmd "python -m pytest -q" --tag v1.2.3 --push`. Delivery options automatically start an independent worker.

- `--tag` creates a local annotated tag. `--push` atomically pushes the verified base branch and any selected tag to the single origin push destination. Changed destinations, conflicting tags and non-fast-forward updates stop delivery.
- Add `--release` only with explicit approval, both options and a github.com origin. Baton checks `GH_TOKEN`, then `GITHUB_TOKEN`, then an existing noninteractive Git Credential Manager login. It stops before merging if no credential is available. GitHub generates the release notes. Plain `finalize` only merges and cleans up.
- Check `delivery` in `baton report --run-id <id> --json` or `baton daemon status --run-id <id>`. Wait while the worker is running. A previously armed `daemon start --takeover` can take over an interrupted delivery after the merge is recorded if no new session is active. Stopping the monitor leaves a running delivery worker alone.
- Investigate failed steps first. After a recorded merge, `baton finalize --run-id <id> --resume-delivery` checks the original targets and completes pending steps. It cannot repeat verification, merge again or add authorization. If the matching merge record is missing, inspect the branch and run before retrying.

## Manual recovery

- `--keep-wip` commits unfinished edits as a savepoint during handoff; `--clean-rollback` discards them; `--timeout` bounds the wait.
- `baton resume` recovers crashed runs: skips live workers, preserves interrupted files, rolls back unfinished merge trials, cleans stale locks; `--root-agent` swaps the lead.
- To continue in a different host, check `root_agent` in `baton report --repo . --json`. From the incoming host run `baton resume --repo . --run-id <id> --root-agent antigravity --expect-root codex` to transfer the existing tree to agy Gemini. The default is `MANUAL_HANDOFF`. Use `--reason QUOTA_EXHAUSTED` for a confirmed quota failure. Opening another chat alone does not change ownership.

See [troubleshooting](troubleshooting.md) if a merge or verification is pending.
