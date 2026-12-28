# Baton

[English](README.md) · [简体中文](README.zh-CN.md) · [MIT](LICENSE) · [v0.18.0](https://github.com/ASPRING-sys/baton/tree/v0.18.0)

**One task. Any agent. Keep going.**

Baton coordinates the coding agents you already use. They can work in parallel in separate Git worktrees, and another agent can pick up unfinished work when one reaches its quota.

## A handoff in practice

During a test building an in-memory SQL engine, Codex ran out of quota. DeepSeek continued in the same checkout.

```text
Codex     ── implementation ── quota reached
                                │ 1,327 lines of work preserved
DeepSeek                        └── continued ── 101/101 tests passed
```

[Read the test results and limitations](docs/en/benchmarks.md)

## What Baton handles

- **Routing.** Register models and command-line tools in one local configuration file.
- **Parallel work.** Agents can split independent tasks and verify changes in isolated worktrees.
- **Recovery.** A successor inherits the task tree, saved work and Baton journal.
- **Review.** Inspect changes and token use before you authorize a merge.

Baton runs on Windows without WSL or tmux. It also supports macOS and Linux.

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

Try a small task in `baton chat`.

> Fix the failing import test, run the relevant tests and show me the diff.

| In chat | Action |
| --- | --- |
| `/pool` | See available models and cooldowns |
| `/swap 2` | Switch to the second entry in the pool |
| `/tree` · `/report` | Review progress, changes and usage |
| `/finalize` | Merge into the base branch and clean up this run’s worktrees |

For a single turn, run `baton run "Fix the failing import test"`.

<a id="native-mcp-server-integration"></a>

### In your current coding agent

Run `baton setup` to install the Root skill for detected hosts. You can also [connect through MCP](docs/en/getting-started.md#mcp).

Ask the host to run your task with Baton. The host stays in charge.
For unattended handoff, [enable the background observer](docs/en/handoff.md) before the host exits or reaches its limit.
Monitoring does not start a second copy of your current agent.

## What does it cost?

In one three-module comparison, both approaches passed all 18 hidden tests.
Baton used **71% fewer lead-model tokens** and **8% fewer tokens overall**.
Uncached input increased. [See the full comparison](docs/en/benchmarks.md) before extrapolating to your project.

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
