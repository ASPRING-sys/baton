[English](README.md) | [简体中文](README.zh-CN.md)

<p align="center">
  <a href="https://github.com/ASPRING-sys/agentTree"><img src="https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white" alt="Python 3.12+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT"></a>
  <a href="#"><img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platform: Windows | macOS | Linux"></a>
  <a href="#native-mcp-server-integration"><img src="https://img.shields.io/badge/MCP-JSON--RPC%202.0-purple" alt="MCP: JSON-RPC 2.0"></a>
  <a href="#"><img src="https://img.shields.io/badge/version-0.13.0-orange" alt="Version: 0.13.0"></a>
</p>

# AgentTree

**AgentTree — Single-Terminal Meta-Harness & Vendor-Agnostic Multi-Agent Quota Router**

> Don't burn your scarce 5-hour Claude/Codex flagship quota writing boilerplate or tests. AgentTree turns all CLIs installed on your machine into one resilient, fault-tolerant compute pool backed by isolated Git Worktrees, 4-gate Merge Buffers, and automatic quota-wall Handoff — natively on **Windows (no `tmux`/WSL required)**, macOS, and Linux.

```text
$ atree chat --commander codex
AgentTree Global Compute Pool · ~/.agenttree/pool_state.json
- codex: HEALTHY | dsh_pro: HEALTHY | dsh: HEALTHY | gemini: HEALTHY

you> Build a transactional MiniQL engine with planner, window functions, and 40+ tests
⚡ [Root Failover] codex:high hit 5h usage limit (reset parsed: 19:57)
   -> auto-swapped to dsh_pro:high in the same terminal (2 merged branches + worktree preserved)
✓ [Wave 2] n-planner merged via 4-gate buffer (101/101 tests passed)
✓ [Wake-Up] codex recovered -> rejoined pool as HEALTHY automatically
```

---

## Quickstart — v0.13 Single-Terminal Meta-Harness

Run it inside **any** project folder — a brand-new empty directory needs **no manual `git init` and no `atree setup`**:

```bash
pip install git+https://github.com/ASPRING-sys/agentTree.git
atree run --commander gemini "Build a Markdown-to-HTML CLI with unit tests"
# Or interactive single-terminal Commander REPL (auto-picks strongest healthy CLI):
atree chat
# Inspect global live compute pool (0 tokens) / one-shot setup + MCP:
atree pool
atree setup --install-mcp
atree demo    # Zero-API-key 10s interactive GUI tour
```

Running `atree chat` or `atree run` in any folder automatically:

- initializes Git if the folder is not yet a repository;
- discovers every local CLI and desktop app — `DSH NEXT`, `Antigravity`, `Cursor`, `Codex`, `Claude`, `Gemini`, `Qwen`, `Kimi`, plus any `custom_providers` declared in `~/.agenttree/config.yaml`;
- generates **self-contained DSH profiles** on the fly (no external skills required);
- keeps **both the Root Commander and all Workers inside one terminal**, including **live same-terminal Root Failover** if the Commander hits a quota wall.

`atree pool` is a zero-token passive view of the global live compute pool. `atree demo` needs **no API keys** — it boots a deterministic zero-token sandbox tree and opens an interactive 3-level tree & handoff tour in your browser. `atree setup --install-mcp` discovers local CLIs, writes `~/.agenttree/config.yaml`, and registers the MCP server in one shot.

### Connecting Local AI Accounts (CLI Onboarding Guide)

| Provider / Models | Setup (2 steps or less) | Notes |
| --- | --- | --- |
| **DeepSeek DSH NEXT** (`V4-Pro` / `V4.1-Flash`) | Install the desktop app and sign in. | **Zero extra CLI setup** — AgentTree auto-discovers it and creates self-contained effort profiles. |
| **Google Antigravity CLI (`agy`)** — `Gemini 4 Neon/Carbon/Helium/Hydrogen` & `Claude Opus/Sonnet 5.5` | **Windows PowerShell:** run `irm https://antigravity.google/cli/install.ps1 \| iex`, open a **new** terminal, then run `agy login`.<br>**macOS / Linux:** install `agy` CLI from `https://antigravity.google`, then run `agy login`. | ⚠️ Google migrated personal Google accounts off the legacy `gemini` CLI onto `agy` CLI — use `agy` for personal Gemini accounts. |
| **OpenAI Codex CLI** (`GPT-6.3-Astra` / `GPT-6.2-Sol`) | `npm install -g @openai/codex` → `codex login` | Sign in with your OpenAI account. |
| **Claude Code / Qwen / Kimi / Legacy Gemini CLI** | Claude Code: install and run `claude` to log in · Qwen: `npm install -g @qwen-code/qwen-code` then `qwen` · Kimi: install `kimi` CLI then log in · Legacy Gemini: `npm install -g @google/gemini-cli` | Legacy `@google/gemini-cli` now requires a **Gemini API Key or Vertex AI** for personal users — prefer `agy` above. |

### Mode 2 — <a id="native-mcp-server-integration"></a>Native MCP Server & IDE Chat-First Integration

Prefer staying inside Antigravity / Claude Code / Codex / Cursor? AgentTree ships a native **JSON-RPC 2.0 MCP server** exposing the same orchestration primitives to any MCP client:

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
    ME["Mode 1: Single-Terminal Meta-Harness<br/>(atree chat / atree run)"] --> POOL
    IDE["Mode 2: IDE / MCP Entry<br/>(atree mcp)"] --> POOL
    POOL["Global Live Compute Pool<br/>(~/.agenttree/pool_state.json)<br/>Circuit-Breaker: HEALTHY -> COOLDOWN -> HALF_OPEN<br/>(Wake-Up Probe)"] --> WT["Isolated Git Worktrees<br/>(Hydrated .env / .venv / node_modules)"]
    WT --> MB["4-Gate Recursive Merge Buffer<br/>(Scope Guard -> Savepoint -> 3-Way Merge -> verify_cmd)"]
    MB --> FIN["Human-Confirmed atree finalize -> main"]
    POOL -.-> GUI["Optional live visualizer<br/>(atree serve / atree demo)"]
```

1. **Two entries, one control plane** — either drive everything from one terminal (`atree chat` / `atree run`) or plug your existing IDE chat in through MCP. Both feed the same global pool and run ledger.
2. **Global Live Compute Pool** — `~/.agenttree/pool_state.json` tracks provider health across projects and runs. Worktrees stay isolated; only the pool is shared.
3. **Git worktrees** — workers have separate checkouts. Environment files may be copied and dependency directories may be shared. Only use trusted repositories and verification commands.
4. **4-Gate Recursive Merge Buffer** — child changes flow upward through Scope Guard → Savepoint → 3-Way Merge → `verify_cmd` before they ever touch the parent.
5. **Human-Confirmed finalize** — the verified root buffer lands on `main` only after *you* say yes (`atree finalize --cleanup`).
6. **Optional live visualizer** — `atree serve` (and zero-key `atree demo`) opens a local browser dashboard to inspect tree progress, handoff history, and per-model token spend alongside your terminal. Keep it on localhost.

### Circuit-Breaker Wake-Up Probe

Instead of banning a model for a blind five hours when it hits a quota wall, AgentTree models each provider as a circuit breaker: `HEALTHY -> COOLDOWN -> HALF_OPEN`.

- **Real reset times** — parses provider messages such as `try again in X min`, `Retry-After` headers, and `resets at HH:MM` to schedule the exact cooldown end.
- **Zero-token passive check** — startup and `atree pool` inspect stored health state without spending a single token.
- **Probe before downgrade** — when a replacement model hits quota, AgentTree probes previously cooled, stronger models (`HALF_OPEN`) **before** falling back to a weaker tier, so recovered flagship models seamlessly rejoin the pool.

### Unified `Harness / Model` Catalog & 4-Tier Thinking Semantics

AgentTree v0.12 separates **what you think in** (4 canonical thinking tiers) from **what each CLI natively accepts** — so you never have to memorize per-CLI effort flags again.

| Canonical Tier | DSH NEXT (3-level `low/high/max`) | Codex CLI (4-level `low/medium/high/xhigh`) | Claude Code (4-level `low/medium/high/max`) | Fixed-Effort CLIs (Gemini / Qwen / Kimi) |
| --- | --- | --- | --- | --- |
| `fast` | `low` | `low` | `low` | fixed (no effort flag) |
| `balanced` | `low` | `medium` | `medium` | fixed (no effort flag) |
| `deep` | `high` | `high` | `high` | fixed (no effort flag) |
| `extreme` | `max` | `xhigh` | `max` | fixed (no effort flag) |

`atree pool` renders the unified catalog with numbered 1-based rows — zero tokens spent:

```text
$ atree pool
+---+-------------------------+------+----------------------+---------+
| # | Harness / Model         | Tier | Native Efforts       | Status  |
+---+-------------------------+------+----------------------+---------+
| 1 | dsh / DeepSeek-V4-Pro   | 1    | low / high / max     | HEALTHY |
| 2 | dsh / DeepSeek-V4.1-Flash | 2  | low / high / max     | HEALTHY |
| 3 | codex / GPT-6.3-Astra   | 1    | low / medium / high / xhigh | HEALTHY |
| 4 | claude / Claude-Opus    | 1    | low / medium / high / max   | HEALTHY |
| 5 | gemini / Gemini-CLI     | 1    | fixed (no effort flag)     | HEALTHY |
```

Pick any row by number, or pass a canonical tier — zero memorization:

```text
/swap 2                                    # switch to row #2 of /pool
/swap 1 deep                               # switch to row #1, thinking tier "deep"
atree run --commander dsh/deepseek-v4.1-flash --effort fast "..."
```

Legacy aliases such as `dsh`, `dsh_pro`, and `codex` remain **100% supported** alongside profile ids like `dsh/deepseek-v4.1-flash` and canonical tiers like `fast` / `balanced` / `deep` / `extreme`.

---

## Historical A/B result

The LogPulse workload, hidden tests and raw traces are absent from this checkout. The figures below describe one experiment. To compare new runs, collect the chat host’s Root usage separately and check the report’s measurement coverage.

Both arms used the same `DeepSeek-V4-Pro:low` Root model on three LogPulse modules with 18 hidden acceptance tests.

| Metric | Solo Agent | AgentTree | Delta |
| --- | ---: | ---: | ---: |
| Hidden Acceptance Tests | 18/18 | 18/18 | ✅ Pass |
| Wall-Clock Time | 93.97s | 72.42s | **-22.9%** |
| Total Measured Tokens | 185,037 | 170,362 | **-7.9%** |
| High-Tier `V4-Pro` Quota | 185,037 | 52,870 | **-71.4%** |
| Weighted Quota Cost | 277.56 | 114.55 | **-58.7%** |
| Uncached Cold-Start Input | 5,136 | 14,699 | ⚠️ +9,563 |

In this experiment, the three parallel leaves finished in 13.86 seconds. High-tier usage fell by 71.4%, while uncached input rose from 5,136 to 14,699 tokens. The results apply to this workload. Measure the orchestration overhead on your own tasks before drawing conclusions about savings.

---

## Honest Live Quota-Wall Chaos Test (`MiniQL`)

A separate live test ran with roughly **10% of a ChatGPT Plus / Codex 5-hour quota** remaining, inside an isolated sandbox building `MiniQL` (an in-memory transactional SQL engine):

- `codex:xhigh` completed Wave 1 — **1,905 lines, 54 tests, `797,332` measured tokens, 94.9% cache hit** — then breached its real 5-hour quota wall on Wave 2.
- AgentTree caught the quota wall, cooled `codex`, and failed over in place to the local DeepSeek pool.
- The `--keep-wip` Savepoint (`fca7e6da`) preserved **1,327 lines of WIP**.
- The run landed **13 files / 4,089 lines / 101/101 passing tests** cleanly through the 4-gate Merge Buffer.

To be fully honest: this live test also uncovered and immediately fixed **3 real resilience edge cases** — Codex flag deprecation warning precedence, avoiding `MAX` effort on auto-swap, and adding `handoff --timeout`.

---

## Why AgentTree? (Comparison)

| Capability | **AgentTree** | AWS CLI Agent Orchestrator (CAO) | Claude Squad / Vibe Kanban | Single-Vendor Native Swarms |
| --- | --- | --- | --- | --- |
| **OS Support** | **Windows Native (zero `tmux`, Job Objects) + macOS + Linux** | Unix only (`tmux 3.3+`, WSL on Windows) | Cross-platform (agent-hosted) | Cross-platform |
| **Routing Philosophy** | **Global Live Compute Pool + Circuit-Breaker Wake-Up Probe + Auto Handoff** | Static role-based Markdown profiles | Human-driven kanban assignment | Single vendor, fixed model |
| **Dirty-State Handoff & Crash Recovery** | **Good/Bad dirty rollback + `--keep-wip` Savepoint + `atree resume` + stale-lock cleanup + `.env`/`.venv`/`node_modules` hydration** | Manual session recovery | In-session only | In-session only |
| **MCP + CLI Support** | **Single-terminal Meta-Harness + Native MCP server + 6 headless CLI adapters + custom providers** | MCP orchestration primitives | CLI/chat only | Vendor SDK/CLI only |
| **Token Ledger** | **Measured per-model/per-node token & cache-hit ledger** | None / estimates | None | Vendor dashboard only |

---

## Core Capabilities

- **Single-Terminal Meta-Harness** — `atree chat` / `atree run` drives Root Commander and all Workers in one terminal, with zero-config auto `git init`, CLI/app discovery, self-contained DSH profiles, and live Root Failover.
- **3-Level Recursive Merge Buffer with 4 Deterministic Gates** — scope validation, savepoint, 3-way merge, and `verify_cmd` execution are enforced by the runtime, not by prompt hope.
- **Quota fallback** — when a provider reports exhausted quota, the runtime cools it, can hand off in place, and preserves the checkout via `--keep-wip`.
- **Process control** — `PAUSE` suspends scheduling. For `CANCEL` and `KILL`, the owning runtime terminates the Windows Job Object or POSIX process group.
- **Usage accounting** — provider usage is preferred. Missing values are estimated. Check `root_usage_recorded` in the JSON report before interpreting totals.
- **Merge readiness** — writable nodes enter `READY_TO_MERGE` on successful exit. Finish or explicitly cancel all failed children before finalizing. Restart older runtimes before adopting this lifecycle.
- **Six Supported CLIs + custom providers** — DeepSeek DSH NEXT (V4.1-Flash & V4-Pro), OpenAI Codex CLI, Claude Code CLI, Gemini CLI, Qwen Code, and Kimi Code CLI, plus any `custom_providers` YAML in `~/.agenttree/config.yaml`.

---

## CLI Compatibility Matrix (100% Honest Status)

| CLI | Headless Flags (exact) | Token Parsing | Cache Parsing | Status |
| --- | --- | --- | --- | --- |
| **DeepSeek DSH NEXT** (V4.1-Flash) | `--profile headless --patch <self-contained profile.yml> --permission-mode <read-only\|workspace-write> --approval-policy never --json -` | ✅ Measured (`--json` NDJSON `step_end`) | ✅ `cacheRead`/`cacheWrite` | **Live-Verified** |
| **DeepSeek DSH NEXT** (V4-Pro) | `--profile headless --patch <self-contained overlay> --permission-mode <…> --approval-policy never --json -` | ✅ Measured | ✅ `cacheRead`/`cacheWrite` | **Live-Verified** |
| **OpenAI Codex CLI** | `codex exec -c 'approval_policy="never"' -c 'model_reasoning_effort=<effort>' --ephemeral --json [--no-subagents] -s <sandbox> -` | ✅ Measured (`--json` `turn.completed`) | ✅ `cached_input_tokens` | **Live-Verified** |
| **Claude Code CLI** | `claude -p --output-format json --permission-mode <acceptEdits\|plan> [--add-dir <root>]` | ✅ Measured (`usage`) | ✅ `cache_read_input_tokens` | Flag-Aligned & Unit-Tested |
| **Google Antigravity CLI (`agy`)** | `agy -p --output-format json --disable-slash-commands --model <id>-<effort> --effort <level> --mode <plan\|accept-edits> [--dangerously-skip-permissions]` | ✅ Parsed / estimate fallback (no live headless run yet) | ⚠️ Pending real headless run | **Flag-Aligned & Unit-Tested** |
| **Gemini CLI** | `gemini -p "" --output-format json [--yolo]` | ✅ Measured (`stats.models`) | ✅ `tokens.cached` | Flag-Aligned & Unit-Tested |
| **Qwen Code** | `qwen -p "" --output-format json [--yolo]` | ✅ Measured (`stats.models`) | ✅ `tokens.cached` | Flag-Aligned & Unit-Tested |
| **Kimi Code CLI** | `kimi --print --output-format stream-json [--auto]` | ✅ JSONL / estimate fallback | ⚠️ provider-dependent | Flag-Aligned & Unit-Tested |

> **Status legend.** **Live-Verified** = exercised against a real binary with measured token + cache accounting in a full run. **Flag-Aligned & Unit-Tested** = adapter flags match the vendor's documented headless interface and are covered by unit tests, but not yet exercised end-to-end against a live binary. When a provider does not expose cache or usage, AgentTree falls back to a deterministic local estimate — and *marks it as estimated* in the ledger so you never confuse a guess with a measurement. DSH profiles generated by `atree` are self-contained, so no external skill install is required; extra CLIs can be declared via `custom_providers` in `~/.agenttree/config.yaml`.

---

## Battle-Hardening & Reliability Highlights

- **Handoff** — wait for the worker to exit. `--keep-wip` commits pending edits to the worker branch (a quota-wall Savepoint); `--clean-rollback` discards changes since the base commit; use `--timeout` to bound the wait.
- **`atree resume`** skips live workers and ready commits, preserves interrupted worker files and rolls back unfinished merge trials using the parent savepoint. Use `--root-agent` for Root failover.
- **Provider errors** — recognized quota and unavailable-model errors trigger fallback; real reset times drive the circuit breaker. Temporary network errors can retry on the same model with jitter within the retry budget. Process timeouts require review.
- **Windows Ergonomics** — Job Object process-tree termination, `ATREE_WORKTREES_ROOT` short-path `MAX_PATH` protection, safe `mklink /J` junction cleanup, UTF-8 everywhere, and `GIT_TERMINAL_PROMPT=0` so no child agent ever hangs on an interactive Git prompt.

---

## Streamlined CLI Reference

**Core Commands (4)**

| Command | Purpose |
| --- | --- |
| `atree chat [--repo .]` | Interactive single-terminal Commander REPL; auto-picks the strongest healthy CLI and auto-initializes Git |
| `atree run [--commander <m>] "<goal>"` | One-shot single-terminal Meta-Harness run in any folder (Root + Workers + live Root Failover) |
| `atree pool [--json]` | Zero-token view of the global live compute pool (`~/.agenttree/pool_state.json`) |
| `atree setup [--install-mcp] [--json]` | Detect local CLIs, write `~/.agenttree/config.yaml`, optionally register MCP |

**GUI & IDE**

| Command | Purpose |
| --- | --- |
| `atree demo` | Zero-key 10s interactive 3-level tree & handoff tour in a sandbox repo |
| `atree serve [--port 18731]` | Start the local FastAPI/WebSocket control dashboard |
| `atree mcp --repo .` | Start the native JSON-RPC 2.0 MCP server for Claude Code / Codex / Cursor / Antigravity |

**Orchestration Primitives**

| Command | Purpose |
| --- | --- |
| `atree init-run --goal "…" [--root-agent <m>]` | Initialize a new run + Root Merge Buffer (auto-`git init` on empty dirs) |
| `atree spawn --node-id <id> --role manager\|leaf --model <m> …` | Spawn a child node in an isolated Git worktree |
| `atree merge --child <id>` | Merge a verified child worktree into its parent Merge Buffer |
| `atree handoff --node <id> --to-model <m> [--resume\|--clean-rollback\|--keep-wip] [--timeout <s>]` | In-place handoff of a node (worktree + buffer + context) to another model |
| `atree resume [--run-id <id>] [--root-agent <m>] [--no-clean-locks]` | Recover a crashed/exhausted run and clean stale locks |
| `atree finalize [--cleanup]` | Human-confirmed merge of the verified root buffer into `main`, then clean up |
| `atree report [--json]` | Render Markdown summary: tree, tokens, diff stat, finalize status |
| `atree tree [--json]` | Display the compact structured tree status |
| `atree prune --node <id> --action PAUSE\|CANCEL\|REPLAN\|KILL` | Control a subtree |
| `atree escalate --node <id> --severity L0..L4 …` | Emit a structured L0–L4 escalation event |
| `atree metrics [--trend]` | Zero-quota efficiency metrics or cross-version trend |
| `atree config [--enable-codex\|--disable-claude\|…]` | View/update global routing, effort, quota switches, and `custom_providers` |
| `atree doctor [--repo .]` | Check Python/Git/Node, detected CLIs, skills, and routing config |
| `atree session [--repo .]` | Inspect the active workspace handshake session |

---

## Acknowledgments & Inspiration

AgentTree builds on ideas and code that came before it. We're grateful to:

- **[`awslabs/cli-agent-orchestrator`](https://github.com/awslabs/cli-agent-orchestrator)** (Apache-2.0) — the inspiration for our MCP orchestration primitives and multi-CLI hub architecture.
- **[`smtg-ai/claude-squad`](https://github.com/smtg-ai/claude-squad)** — the Git Worktree multi-agent isolation pattern at the heart of our transaction engine.
- **[`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban)** — the human-in-the-loop kanban ergonomics that shaped our finalize gate.
- **[`MoonshotAI/kimi-code`](https://github.com/MoonshotAI/kimi-code)** and **[`qwenLM/qwen-code`](https://github.com/qwenLM/qwen-code)** — the open CLIs we aligned our Kimi and Qwen adapters against.

## License

**MIT** © 2026 AgentTree Contributors. See [LICENSE](LICENSE).
