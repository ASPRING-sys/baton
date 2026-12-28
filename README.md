# Baton

[English](README.md) · [简体中文](README.zh-CN.md) · [MIT](LICENSE) · [v0.18.0](https://github.com/ASPRING-sys/baton/tree/v0.18.0)

**Stretch your frontier quota. Never stop mid-task.**

Baton dynamically delegates scoped subtasks from your lead coding agent to right-sized models in isolated Git worktrees—so frontier models spend tokens on architecture and review instead of grinding through repetitive implementation—and seamlessly hands unfinished work to another model when a quota runs out.

## 1. Dynamic delegation & token efficiency

Instead of letting one frontier model drag the whole repo and multi-round debug traces through a single bloated context, Baton splits work by complexity and keeps every worker's context narrow:

```text
Lead (Frontier)  ── plan, split contracts, gate-check & merge
                      ├── Module A  ──► right-sized worker (isolated worktree, narrow context)
                      ├── Module B  ──► right-sized worker (isolated worktree, narrow context)
                      └── Bulk/Tests ──► fast, low-cost model (protects 5h subscription quota)
```

In a controlled three-module comparison (same task, same lead model, 18 hidden tests):

| Metric | Single agent | Baton | Change |
| --- | ---: | ---: | ---: |
| Hidden tests passed | 18/18 | 18/18 | same pass count |
| Flagship-model quota used | 185,037 tok | 52,870 tok | **71% less** |
| Elapsed time | 94.0 s | 72.4 s | **23% less time** |
| Total tokens | 185,037 | 170,362 | **8% less** |

Uncached start-up input was higher due to orchestration overhead; this was a single comparison run. [Read the full comparison and caveats](docs/en/benchmarks.md).

## 2. Seamless quota handoff

When a model still hits its limit mid-run, another agent inherits the exact task tree, saved worktree commits, and journal:

```text
Codex     ── implementation ── quota reached
                                │ 1,327 lines of work preserved
DeepSeek                        └── continued ── 101/101 tests passed
```

[Read the handoff test details](docs/en/benchmarks.md)

## What Baton handles

- **Dynamic tiered delegation.** Keep high-tier models on planning and review while routing bounded coding, tests, and bulk edits to faster or lower-cost models (`smart_hybrid` prioritizes resetting subscriptions for core work and cheap high-cache models for high-volume bulk tasks).
- **Isolated parallel worktrees.** Each worker gets its own Git worktree, narrow file scope, and isolated Python/test environment—cutting context bloat and preventing conflicts.
- **Cross-vendor recovery.** A successor inherits the task tree, saved work, and Baton journal when a provider hits cooldown or a host exits.
- **Merge gates & cost review.** Enforce path-scope and test gates before merging, and inspect per-model tokens, cache splits, and optional cost estimates via `baton report`.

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
