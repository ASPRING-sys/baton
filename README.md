[English](README.md) | [简体中文](README.zh-CN.md)

<p align="center">
  <a href="https://github.com/ASPRING-sys/agentTree"><img src="https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white" alt="Python 3.12+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT"></a>
  <a href="#"><img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platform: Windows | macOS | Linux"></a>
  <a href="#native-mcp-server-integration"><img src="https://img.shields.io/badge/MCP-JSON--RPC%202.0-purple" alt="MCP: JSON-RPC 2.0"></a>
  <a href="#"><img src="https://img.shields.io/badge/version-0.10.0-orange" alt="Version: 0.10.0"></a>
</p>

# AgentTree

**AgentTree — Vendor-Agnostic Multi-Agent Quota Router & Git Worktree Transaction Engine**

> Don't burn your scarce 5-hour Claude/Codex flagship quota writing boilerplate or tests. AgentTree turns all CLIs installed on your machine into one resilient, fault-tolerant compute pool backed by isolated Git Worktrees, 4-gate Merge Buffers, and automatic quota-wall Handoff — natively on **Windows (no `tmux`/WSL required)**, macOS, and Linux.

![AgentTree Live Worktree & Handoff Dashboard](docs/assets/dashboard-handoff.png)

---

## 3-Line Zero-Friction Quickstart

```bash
pip install git+https://github.com/ASPRING-sys/agentTree.git
atree demo    # Zero API keys, 10s interactive 3-level tree & handoff tour
atree setup   # Auto-detects local CLIs + writes ~/.agenttree/config.yaml
              #   + installs global agent-tree-root skill into
              #   ~/.agents/skills, ~/.claude/skills, ~/.codex/skills
```

`atree demo` needs **no API keys** — it boots a deterministic zero-token sandbox tree and opens an interactive 3-level tree & handoff tour in your browser. `atree setup` discovers every locally installed agent CLI, writes your global `~/.agenttree/config.yaml`, and installs the global `agent-tree-root` skill into all three harness skill roots so your existing chat agent can drive AgentTree without leaving its session.

### Native MCP Server Integration

AgentTree ships a native **JSON-RPC 2.0 MCP server** that exposes orchestration primitives directly to any MCP client — Claude Code, Codex, Cursor, and Antigravity included. Plug it in with one line per client:

```json
{
  "mcpServers": {
    "agenttree": {
      "command": "atree",
      "args": ["mcp", "--repo", "."]
    }
  }
}
```

- **Claude Code** — `claude mcp add agenttree -- atree mcp --repo .`
- **Codex** — add the `mcpServers` block above to `~/.codex/config.toml`
- **Cursor** — add the same block to your project's `.cursor/mcp.json`
- **Antigravity / other MCP hosts** — register the `{"command": "atree", "args": ["mcp", "--repo", "."]}` server entry

The MCP server lets a single entry agent (`Chat / MCP`) reach the whole control plane — spawn, merge, handoff, report — without ever leaving its host IDE.

---

## Architecture

```mermaid
flowchart TB
    Entry["Entry Agent<br/>(Chat / MCP)"] --> CP["AgentTree Control Plane<br/>(SQLite WAL + Capability-Tier Router + Cooldown Table)"]
    CP --> WT["Isolated Git Worktrees<br/>(Hydrated .env / .venv / node_modules)"]
    WT --> MB["4-Gate Recursive Merge Buffer<br/>(Scope Guard -> Savepoint -> 3-Way Merge -> verify_cmd)"]
    MB --> FIN["Human-Confirmed atree finalize -> main"]
    CP -.-> GUI["Pure-Visualizer Web GUI<br/>(atree serve)"]
```

1. **Entry Agent** — your existing chat (Claude Code / Codex / Gemini / Antigravity / DSH) or any MCP client issues a high-level goal.
2. **Control Plane** — a local SQLite-WAL store holds every node, handoff, and event; the Capability-Tier Router picks the right model per node and the Cooldown Table tracks the 5-hour quota wall per vendor.
3. **Isolated Git Worktrees** — every node gets its own worktree with `.env` / `.venv` / `node_modules` hydrated, so parallel agents never collide.
4. **4-Gate Recursive Merge Buffer** — child changes flow upward through Scope Guard → Savepoint → 3-Way Merge → `verify_cmd` before they ever touch the parent.
5. **Human-Confirmed finalize** — the verified root buffer lands on `main` only after *you* say yes (`atree finalize --cleanup`).
6. *(optional side-car)* **Pure-Visualizer Web GUI** (`atree serve`) — a read-only real-time dashboard that never blocks the chat loop.

---

## Measured A/B Benchmark (Reproducible & Honest)

Real measured results on the **3-module LogPulse benchmark** — 18 hidden acceptance tests, identical `DeepSeek-V4-Pro:low` Root model in both arms:

| Metric | Solo Agent | AgentTree | Delta |
| --- | ---: | ---: | ---: |
| Hidden Acceptance Tests | 18/18 | 18/18 | ✅ Pass |
| Wall-Clock Time | 93.97s | 72.42s | **-22.9%** |
| Total Measured Tokens | 185,037 | 170,362 | **-7.9%** |
| High-Tier `V4-Pro` Quota | 185,037 | 52,870 | **-71.4%** |
| Weighted Quota Cost | 277.56 | 114.55 | **-58.7%** |
| Uncached Cold-Start Input | 5,136 | 14,699 | ⚠️ +9,563 |

In this run, 3 parallel leaves finished in **13.86s**; the Root model spent the bulk of its budget planning, reviewing, and merging instead of re-writing boilerplate. The `-71.4%` high-tier saving is the headline: the scarce flagship quota touched only **52,870 tokens** instead of the full **185,037**.

> **⚠️ Honest trade-off — read this before you adopt.** AgentTree has real cold-start and orchestration overhead: uncached cold-start input is higher (5,136 → 14,699 tokens) because the control plane re-hydrates context per worktree. **Keep tiny 1-file edits single-agent.** AgentTree pays off when you have **3+ parallel modules**, or when you must protect scarce high-tier quota — exactly the cases this benchmark was designed to stress.

---

## Why AgentTree? (Comparison)

| Capability | **AgentTree** | AWS CLI Agent Orchestrator (CAO) | Claude Squad / Vibe Kanban | Single-Vendor Native Swarms |
| --- | --- | --- | --- | --- |
| **OS Support** | **Windows Native (zero `tmux`, Job Objects) + macOS + Linux** | Unix only (`tmux 3.3+`, WSL on Windows) | Cross-platform (agent-hosted) | Cross-platform |
| **Routing Philosophy** | **Dynamic Capability-Tier Pool + 5h Cooldown + Auto Handoff** | Static role-based Markdown profiles | Human-driven kanban assignment | Single vendor, fixed model |
| **Dirty-State Handoff & Crash Recovery** | **Good/Bad dirty rollback + `atree resume` + stale-lock cleanup + `.env`/`.venv`/`node_modules` hydration** | Manual session recovery | In-session only | In-session only |
| **MCP + CLI Support** | **Native MCP server + 6 headless CLI adapters** | MCP orchestration primitives | CLI/chat only | Vendor SDK/CLI only |
| **Token Ledger** | **Measured per-model/per-node token & cache-hit ledger** | None / estimates | None | Vendor dashboard only |

AgentTree is the only option in this table that treats *every* CLI on your machine as a fungible unit of compute, then protects the expensive ones behind a cooldown table and an automatic handoff path — while giving you a measured, not estimated, cost ledger.

---

## Core Capabilities

- **Chat-First, Zero-Config Workflow** — stay in your existing agent chat. `atree setup` detects local CLIs and installs the global `agent-tree-root` skill; the runtime handles the rest.
- **3-Level Recursive Merge Buffer with 4 Deterministic Gates** — scope validation, savepoint, 3-way merge, and `verify_cmd` execution are enforced by the runtime, not by prompt hope.
- **Universal Capability-Tier Quota Fallback** — `PEER_SWAP → DOWNGRADE/UPGRADE → ESCALATE` seamlessly reroutes work when a model hits quota, timeout, or capability limits, preserving the worktree and context via `atree handoff`.
- **Cross-Platform Process-Tree Kill** — Windows Job Objects and POSIX process groups guarantee no orphaned agents survive `PAUSE`, `CANCEL`, or `KILL`.
- **Real Measured Token & Cache-Hit Ledger** — per-model, per-node, and per-run accounting with cache-hit ratios and workflow-efficiency trends, not estimates.
- **Optional Pure-Visualizer Web GUI** — `atree serve` opens a real-time dashboard for worktrees, handoffs, tokens, and quota; strictly a viewer, never blocks the chat loop.
- **Six Supported CLIs** — DeepSeek DSH NEXT (V4.1-Flash & V4-Pro), OpenAI Codex CLI, Claude Code CLI, Gemini CLI, Qwen Code, and Kimi Code CLI.

---

## CLI Compatibility Matrix (100% Honest Status)

| CLI | Headless Flags (exact) | Token Parsing | Cache Parsing | Status |
| --- | --- | --- | --- | --- |
| **DeepSeek DSH NEXT** (V4.1-Flash) | `--profile headless --patch <profile.yml> --permission-mode <read-only\|workspace-write> --approval-policy never --json -` | ✅ Measured (`--json` NDJSON `step_end`) | ✅ `cacheRead`/`cacheWrite` | **Live-Verified** |
| **DeepSeek DSH NEXT** (V4-Pro) | `--profile headless --patch <self-contained overlay> --permission-mode <…> --approval-policy never --json -` | ✅ Measured | ✅ `cacheRead`/`cacheWrite` | **Live-Verified** |
| **OpenAI Codex CLI** | `codex exec -c 'approval_policy="never"' -c 'model_reasoning_effort=<effort>' --ephemeral --json [--no-subagents] -s <sandbox> -` | ✅ Measured (`--json` `turn.completed`) | ✅ `cached_input_tokens` | **Live-Verified** |
| **Claude Code CLI** | `claude -p --output-format json --permission-mode <acceptEdits\|plan> [--add-dir <root>]` | ✅ Measured (`usage`) | ✅ `cache_read_input_tokens` | Flag-Aligned & Unit-Tested |
| **Gemini CLI** | `gemini -p "" --output-format json [--yolo]` | ✅ Measured (`stats.models`) | ✅ `tokens.cached` | Flag-Aligned & Unit-Tested |
| **Qwen Code** | `qwen -p "" --output-format json [--yolo]` | ✅ Measured (`stats.models`) | ✅ `tokens.cached` | Flag-Aligned & Unit-Tested |
| **Kimi Code CLI** | `kimi --print --output-format stream-json [--auto]` | ✅ JSONL / estimate fallback | ⚠️ provider-dependent | Flag-Aligned & Unit-Tested |

> **Status legend.** **Live-Verified** = exercised against a real binary with measured token + cache accounting in a full run. **Flag-Aligned & Unit-Tested** = adapter flags match the vendor's documented headless interface and are covered by unit tests, but not yet exercised end-to-end against a live binary. When a provider does not expose cache or usage, AgentTree falls back to a deterministic local estimate — and *marks it as estimated* in the ledger so you never confuse a guess with a measurement.

---

## Battle-Hardening & Reliability Highlights

- **Good Dirty State vs. Bad Dirty State** — a node that dies on *quota/timeout* keeps its WIP as a Savepoint so the next model resumes mid-flight; a node that leaves *broken code* is rolled back with `--clean-rollback` to its base commit, with distilled pitfall notes preserved for the successor.
- **`atree resume [--root-agent <model>]`** — recovers an interrupted run from persisted state: cleans stale `.git/index.lock` files, resets crashed nodes to their last savepoint, and fails the Root over to a fresh model when its own quota is exhausted.
- **3-Way Provider Error Classification** — the router distinguishes `404 MODEL_DEPRECATED` (re-route around a retired model) from `429/402 QUOTA_COOLDOWN` (enter the 5-hour cooldown table and hand off) from `TRANSIENT_NETWORK` (retry with jitter) — so a flaky Wi-Fi connection never masquerades as a burned quota.
- **Windows Ergonomics** — Job Object zero-orphan process-tree kill, `ATREE_WORKTREES_ROOT` short-path `MAX_PATH` protection, safe `mklink /J` junction cleanup, UTF-8 everywhere, and `GIT_TERMINAL_PROMPT=0` so no child agent ever hangs on an interactive Git prompt.

---

## Complete CLI Reference

| Command | Purpose |
| --- | --- |
| `atree demo` | Zero-key 10s interactive 3-level tree & handoff tour in a sandbox repo |
| `atree setup [--json]` | Detect local CLIs, write `~/.agenttree/config.yaml`, install global `agent-tree-root` skill |
| `atree mcp --repo .` | Start the native JSON-RPC 2.0 MCP server for Claude Code / Codex / Cursor / Antigravity |
| `atree doctor [--repo .]` | Check Python/Git/Node, detected CLIs, skills, and routing config |
| `atree config [--enable-codex\|--disable-claude\|…]` | View/update global routing, effort, and quota switches |
| `atree session [--repo .]` | Inspect the active workspace handshake session |
| `atree init-run --goal "…" [--root-agent <m>]` | Initialize a new run + Root Merge Buffer (auto-`git init` on empty dirs) |
| `atree spawn --node-id <id> --role manager\|leaf --model <m> …` | Spawn a child node in an isolated Git worktree |
| `atree tree [--json]` | Display the compact structured tree status |
| `atree merge --child <id>` | Merge a verified child worktree into its parent Merge Buffer |
| `atree handoff --node <id> --to-model <m> [--resume\|--clean-rollback\|--keep-wip]` | In-place handoff of a node (worktree + buffer + context) to another model |
| `atree resume [--run-id <id>] [--root-agent <m>] [--no-clean-locks]` | Recover a crashed/exhausted run and clean stale locks |
| `atree prune --node <id> --action PAUSE\|CANCEL\|REPLAN\|KILL` | Control a subtree |
| `atree escalate --node <id> --severity L0..L4 …` | Emit a structured L0–L4 escalation event |
| `atree report [--json]` | Render Markdown summary: tree, tokens, diff stat, finalize status |
| `atree metrics [--trend]` | Zero-quota efficiency metrics or cross-version trend |
| `atree finalize [--cleanup]` | Human-confirmed merge of the verified root buffer into `main`, then clean up |
| `atree serve [--port 18731]` | Start the FastAPI/WebSocket daemon + Pure-Visualizer Web GUI |

---

## Acknowledgments & Inspiration

AgentTree builds on ideas and code that came before it. We're grateful to:

- **[`awslabs/cli-agent-orchestrator`](https://github.com/awslabs/cli-agent-orchestrator)** (Apache-2.0) — the inspiration for our MCP orchestration primitives and multi-CLI hub architecture.
- **[`smtg-ai/claude-squad`](https://github.com/smtg-ai/claude-squad)** — the Git Worktree multi-agent isolation pattern at the heart of our transaction engine.
- **[`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban)** — the human-in-the-loop kanban ergonomics that shaped our finalize gate.
- **[`MoonshotAI/kimi-code`](https://github.com/MoonshotAI/kimi-code)** and **[`qwenLM/qwen-code`](https://github.com/qwenLM/qwen-code)** — the open CLIs we aligned our Kimi and Qwen adapters against.

## License

**MIT** © 2026 AgentTree Contributors. See [LICENSE](LICENSE).
