[Baton](../../README.md) · [简体中文](../zh-CN/troubleshooting.md)

# Verification and recovery

## No eligible agent

Run `baton doctor`, then `baton pool`. Check the executable, sign-in, disabled providers and cooldowns. Use `baton report --json` to identify the current owner before a [manual handoff](handoff.md).

## Existing pytest failures

`baton init-run --goal "Fix regression" --verify-timeout 900` persists a per-command limit for merge and final checks across processes. The default is 600 seconds. The worker deadline uses `spawn --timeout` separately.

When a pytest suite already has failures, add the regression test to the original code and record that baseline. Run the comparison on the patched checkout with the same tests, environment and arguments. Run each command from the corresponding repository root, using a Python environment with both Baton and pytest. Substitute your test ID and an absolute path outside the worktrees.

```sh
baton pytest-gate --record /tmp/before.json -- -q tests
baton pytest-gate --baseline /tmp/before.json --require-red tests/test_api.py::test_limit -- -q tests
```

A successful recording means the suite ran to completion. Existing failures are allowed by ID. New failures, missing tests, passes or failures turning into skips, collection errors and incomplete runs block the comparison. Repeat `--require-red` for each test that must fail on the baseline and pass on the candidate. Check changes in failure reasons manually. Run single-process pytest without fail-fast, parallel plugins or collection-only mode. The comparison command can serve as a worker's `--verify-cmd`.

## Failed verification

- For `VERIFY_FAILED`, use `repairs` to fix only the scoped child checkout. From the repo run `baton merge --repo . --child <id> --retry-verify` to checkpoint edits and rerun all gates, counting the execution once. If the host cannot edit that checkout, use `delegate_repair` to start a new attempt inside the child and merge normally after `READY_TO_MERGE`. Both executions remain metered.

`finalize` replays merged workers' verification commands in merge order in a separate checkout, running each distinct command once. Add a combined check with `baton finalize --verify-cmd "python -m pytest -q"`. Use repeatable commands with available dependencies and no publishing side effects. Diverging branches require a verification command. Failed checks leave the target branch and task worktrees in place. A fast-forward without configured checks still performs Git checks only.

## Interrupted tasks and timeouts

- `--keep-wip` commits unfinished edits as a savepoint during handoff; `--clean-rollback` discards them; `--timeout` bounds the wait.
- `baton resume` recovers crashed runs: skips live workers, preserves interrupted files, rolls back unfinished merge trials, cleans stale locks; `--root-agent` swaps the lead.
- To continue in a different host, check `root_agent` in `baton report --repo . --json`. From the incoming host run `baton resume --repo . --run-id <id> --root-agent antigravity --expect-root codex` to transfer the existing tree to agy Gemini. The default is `MANUAL_HANDOFF`. Use `--reason QUOTA_EXHAUSTED` for a confirmed quota failure. Opening another chat alone does not change ownership.

- Transient network errors retry on the same model with jitter; quota/deprecated-model errors trigger failover.
- Windows: Job Object process-tree termination, short worktree paths for `MAX_PATH`, safe junction cleanup, UTF-8 everywhere, `GIT_TERMINAL_PROMPT=0` so no agent hangs on a Git prompt.

Use `baton finalize --keep-worktrees` or `/finalize --keep-worktrees` to retain the checkouts and branches. The HTTP endpoint accepts `POST /api/runs/{run_id}/finalize?cleanup=false`. The old `--cleanup` flag still works. Cleanup starts only after a successful merge. Baton reports any worktree it cannot safely remove in `cleanup_warnings`. Run history and metrics remain available.

Read [usage and cost estimates](configuration.md) for incomplete cache data or unexpected token totals.
