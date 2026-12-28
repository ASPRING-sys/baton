# Baton

[English](README.md) · [简体中文](README.zh-CN.md) · [MIT](LICENSE) · [v0.18.3](https://github.com/ASPRING-sys/baton/tree/v0.18.3)

**Stretch your frontier quota. Continue work across models.**

Baton delegates work by task complexity. The lead model plans and reviews while workers implement and test in parallel Git worktrees. With monitoring enabled and an eligible successor available, another model can continue when a quota runs out.

## 1. Dynamic delegation & token efficiency

On multi-module tasks, code and debugging logs can fill the lead model’s context. Baton gives each worker a focused task and sends the results back for review.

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

The 71% figure measures lead-model tokens in one comparison. Subscription quota and cost need separate measurements. Orchestration also increased uncached input. [See the full comparison](docs/en/benchmarks.md).

## 2. Cross-model quota handoff

A successor can pick up the task tree, saved worktree commits and journal. Here is an example from an SQL engine project.

```text
Codex     ── implementation ── quota reached
                                │ 1,327 lines of work preserved
DeepSeek                        └── continued ── 101/101 tests passed
```

[Read the handoff test details](docs/en/benchmarks.md)

## What Baton handles

- **Dynamic tiered delegation.** Keep high-tier models on planning and review while routing bounded coding, tests, and bulk edits to faster or lower-cost models (`smart_hybrid` prioritizes resetting subscriptions for core work and cheap high-cache models for high-volume bulk tasks).
- **Isolated worktrees and path checks.** Each worker gets its own Git worktree. Baton checks changed paths before merging. Path contracts do not restrict file reads.
- **Cross-vendor recovery.** With monitoring configured and an eligible successor available, another model can inherit the task tree, saved work, and Baton journal when a provider hits cooldown or a host exits.
- **Merge checks and usage reports.** Run configured checks before merging. Use `baton report` to inspect per-model token counts, cache usage and optional cost estimates.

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
With a verifiable Codex active turn (`CODEX_THREAD_ID`) or explicit long-lived `--host-pid`, `baton init-run` and `atree_init_run` arm [unattended handoff](docs/en/handoff.md) by default; otherwise enable the background observer manually.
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
