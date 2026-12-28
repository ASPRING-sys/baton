# Baton

[English](README.md) · [简体中文](README.zh-CN.md) · [MIT](LICENSE) · [v0.18.0](https://github.com/ASPRING-sys/baton/tree/v0.18.0)

**Stretch your frontier quota. Continue work across models.**

Baton dynamically delegates scoped subtasks from your lead coding agent to right-sized models in isolated Git worktrees—so frontier models spend tokens on architecture and review instead of grinding through repetitive implementation—and can hand unfinished work to an eligible successor when monitoring is configured and a model hits its limit.

## 1. Dynamic delegation & token efficiency

Instead of letting one frontier model drag the whole repo and multi-round debug traces through a single bloated context, Baton splits work by complexity and keeps every worker's context narrow:

```text
Lead (Frontier)  ── plan, split contracts, gate-check & merge
                      ├── Module A  ──► right-sized worker (isolated worktree, narrow context)
                      ├── Module B  ──► right-sized worker (isolated worktree, narrow context)
                      └── Bulk/Tests ──► fast, low-cost model (offloads high-volume work)
```

In a controlled three-module comparison (same task, same lead model, 18 hidden tests):

| Metric | Single agent | Baton | Change |
| --- | ---: | ---: | ---: |
| Hidden tests passed | 18/18 | 18/18 | same pass count |
| Lead-model tokens observed | 185,037 tok | 52,870 tok | **71% less** |
| Elapsed time | 94.0 s | 72.4 s | **23% less time** |
| Total tokens | 185,037 | 170,362 | **8% less** |

This measures observed lead-model tokens (not subscription quota or cost) from a single comparison run; uncached start-up input was higher due to orchestration overhead. [Read the full comparison and caveats](docs/en/benchmarks.md).

## 2. Cross-model quota handoff

When monitoring is configured and an eligible successor is available, another agent can inherit the task tree, saved worktree commits, and journal after a limit is hit:

```text
Codex     ── implementation ── quota reached
                                │ 1,327 lines of work preserved
DeepSeek                        └── continued ── 101/101 tests passed
```

[Read the handoff test details](docs/en/benchmarks.md)

## What Baton handles

- **Dynamic tiered delegation.** Keep high-tier models on planning and review while routing bounded coding, tests, and bulk edits to faster or lower-cost models (`smart_hybrid` prioritizes resetting subscriptions for core work and cheap high-cache models for high-volume bulk tasks).
- **Isolated parallel worktrees.** Each worker gets its own Git worktree, edit-checked path scope (not enforced read isolation), and isolated Python/test environment—helping limit conflicts.
- **Cross-vendor recovery.** With monitoring configured and an eligible successor available, another model can inherit the task tree, saved work, and Baton journal when a provider hits cooldown or a host exits.
- **Merge gates & cost review.** Check edited paths against allowed path scopes and run test gates before merging, and inspect per-model tokens, cache splits, and optional cost estimates via `baton report`.

Baton runs natively on Windows without WSL or tmux, and also supports macOS and Linux.

## Quick start

Install Python 3.12+ and Git, then sign in to at least one supported agent CLI.

```sh
python -m pip install git+https://github.com/ASPRING-sys/baton.git
cd my-project
baton pool
baton chat
```

If Codex is your only CLI, enable it before starting chat with `baton config --enable-codex`.
[Check setup and sign-in](docs/en/getting-started.md) if the pool is empty.

### In a terminal

Try a multi-part task in `baton chat`.

> Refactor the parser, add edge-case tests, run the test suite and show me the diff.

| In chat | Action |
| --- | --- |
| `/pool` | See available models, tiers, and cooldowns |
| `/swap 2` | Switch to the second entry in the pool |
| `/tree` · `/report` | Review task delegation, diff, and per-model usage |
| `/finalize` | Merge into the base branch and clean up this run’s worktrees |

For a single turn, run `baton run "Fix the failing import test"`.

<a id="native-mcp-server-integration"></a>

### In your current coding agent

Run `baton setup` to install the Root skill for detected hosts. You can also [connect through MCP](docs/en/getting-started.md#mcp).

Ask the host to run your task with Baton. The host stays in charge.
For unattended handoff, [enable the background observer](docs/en/handoff.md) before the host exits or reaches its limit.
Monitoring does not start a second copy of your current agent.

## Guides

| I want to… | Guide |
| --- | --- |
| Set up a CLI or IDE | [Getting started](docs/en/getting-started.md) |
| Choose routing and review usage | [Configuration](docs/en/configuration.md) |
| Add a tool or upgrade a model | [Registry](docs/en/registry.md) |
| Continue after quota exhaustion or host exit | [Handoff](docs/en/handoff.md) |
| Look up a command | [CLI reference](docs/en/cli-reference.md) |
| Understand isolation and merge checks | [Architecture](docs/en/architecture.md) |
| Compare measured runs | [Benchmarks](docs/en/benchmarks.md) |
| Generate and validate media | [Multimodal tools](docs/en/multimodal.md) |
| Diagnose failures or recover work | [Troubleshooting](docs/en/troubleshooting.md) |

## Acknowledgments and license

See [projects that inspired Baton](docs/en/architecture.md#credits). Released under the [MIT License](LICENSE).
