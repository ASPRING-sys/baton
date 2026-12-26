[English](README.md) | [简体中文](README.zh-CN.md)

# AgentTree

**Vendor-Agnostic Multi-Agent Quota Router & Git Worktree Transaction Engine** for Claude Code, Codex CLI, Gemini (Antigravity), and DeepSeek.

AgentTree turns your existing coding agents into a recursively delegated, transactionally merged engineering team: every node gets an isolated Git worktree, every parent owns a layered Merge Buffer, and scarce high-tier model quotas are routed only where they matter most.

![AgentTree Live Worktree & Handoff Dashboard](docs/assets/dashboard-handoff.png)

## 3-Line Zero-Friction Quickstart

```bash
pip install git+https://github.com/ASPRING-sys/agentTree.git
atree demo    # Zero API keys, 10s interactive 3-level tree & handoff tour
atree setup   # Auto-detect Claude/Codex/DSH CLIs & install global agent-tree-root skill
```

## Measured A/B Benchmark

Real measured results on the **3-module LogPulse benchmark** (18 hidden acceptance tests), using the same `DeepSeek-V4-Pro:low` Root model:

| Metric | Solo Agent | AgentTree | Delta |
| --- | ---: | ---: | ---: |
| Hidden Acceptance Tests | 18/18 | 18/18 | Pass |
| Wall-Clock Time | 93.97s | 72.42s | **-22.9%** |
| Total Measured Tokens | 185,037 | 170,362 | **-7.9%** |
| High-Tier Model (`V4-Pro`) Quota | 185,037 | 52,870 | **-71.4%** |
| Weighted Quota Cost | 277.56 | 114.55 | **-58.7%** |

In this run, 3 parallel leaves completed in **13.86s**, and the Root model spent most of its budget planning, reviewing, and merging instead of writing boilerplate.

> **Honest trade-off:** AgentTree has a cold-start and orchestration overhead. It pays off best for 3+ parallel modules or when protecting scarce high-tier quotas — keep tiny single-file edits single-agent.

## Why AgentTree? (Comparison)

| Capability | AgentTree | AWS CLI Agent Orchestrator (CAO) | Single-Vendor Swarms (Claude / Codex) |
| --- | --- | --- | --- |
| **OS Support** | **Windows Native (Job Object, zero `tmux`) + macOS + Linux** | Unix-only (`tmux 3.3+`, requires WSL on Windows) | Cross-platform |
| **Routing & Quota** | **Dynamic Capability-Tier Pool + 5h Limit Cooldown + Auto Handoff** | Static role-based Markdown profiles | Single vendor only |
| **Dirty State & Crash Recovery** | **Good/Bad dirty handoff + `atree resume` + stale lock cleanup + `.env`/`.venv`/`node_modules` Worktree hydration** | Manual session recovery | In-session only |
| **Multi-CLI Pool** | **Claude Code, Codex, Gemini CLI, DeepSeek (DSH Flash / V4-Pro), Qwen Code, Kimi Code** | 14 CLIs (static roles) | 1 vendor |

## Core Capabilities

- **Chat-First, Zero-Config Workflow** — stay in your existing agent chat. `atree setup` detects local CLIs and installs the global `agent-tree-root` skill; the runtime handles the rest.
- **3-Level Recursive Merge Buffer with 4 Deterministic Gates** — scope validation, conflict detection, contract checks, and `verify_cmd` execution are enforced by the runtime, not by prompt hope.
- **Universal Capability-Tier Quota Fallback** — `PEER_SWAP -> DOWNGRADE/UPGRADE -> ESCALATE` seamlessly reroutes work when a model hits quota, timeout, or capability limits, preserving the worktree and context via `atree handoff`.
- **Cross-Platform Process-Tree Kill** — Windows Job Objects and POSIX process groups guarantee no orphaned agents survive `PAUSE`, `CANCEL`, or `KILL`.
- **Real Measured Token & Cache-Hit Ledger** — per-model, per-node, and per-run accounting with cache-hit ratios and workflow efficiency trends, not estimates.
- **Optional Pure-Visualizer Web GUI** — `atree serve` opens a real-time dashboard for worktrees, handoffs, tokens, and quota; it is strictly a viewer and never blocks the chat loop.
- **Supported CLIs** — Claude Code, Codex, Gemini CLI, DeepSeek (DSH Flash / V4-Pro), Qwen Code, and Kimi Code.

## CLI Reference

| Command | Purpose |
| --- | --- |
| `atree demo` | Zero-key 10-second interactive 3-level tree & handoff tour |
| `atree setup` | Auto-detect Claude/Codex/DSH CLIs and install the global `agent-tree-root` skill |
| `atree doctor` | Check local Python/Git/CLIs, skills, and routing config |
| `atree config` | View or update global routing and quota switches (`~/.agenttree/config.yaml`) |
| `atree init-run` | Initialize a new run and Root Merge Buffer (auto-inits Git on empty dirs) |
| `atree spawn` | Spawn a manager or leaf child in an isolated Git worktree |
| `atree merge` | Merge a verified child worktree into its parent Merge Buffer |
| `atree handoff` | Hand off a node (worktree + buffer + context) to another model |
| `atree resume` | Resume an interrupted run from its persisted state, cleaning stale locks (optional `--root-agent <model>` for Root quota handoff) |
| `atree prune` | Send `PAUSE`, `CANCEL`, `REPLAN`, or `KILL` to a subtree |
| `atree report` | Render a Markdown summary: tree, tokens, diff, and finalize status |
| `atree finalize --cleanup` | Human-confirmed merge of the verified root buffer into the base branch, then clean up |
| `atree serve` | Start the local FastAPI/WebSocket daemon and optional worktree GUI |

## License

MIT © 2026 AgentTree Contributors. See [LICENSE](LICENSE).
