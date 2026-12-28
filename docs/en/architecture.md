[Baton](../../README.md) · [简体中文](../zh-CN/architecture.md)

# How a run works

```mermaid
flowchart TB
    ME["Terminal: baton chat / baton run"] --> POOL
    IDE["IDE chat via MCP: baton mcp"] --> POOL
    POOL["Global AI pool (~/.baton/pool_state.json)<br/>HEALTHY -> COOLDOWN -> HALF_OPEN"] --> WT["Isolated Git worktrees<br/>(one per AI task)"]
    WT --> MB["4-gate merge buffer<br/>scope guard -> savepoint -> 3-way merge -> verify_cmd"]
    MB --> FIN["You approve: baton finalize -> base branch"]
    POOL -.-> GUI["Optional dashboard (baton serve / demo)"]
```

## The task tree

- **Root** owns the task and the final report. It can delegate to Managers and/or Leaves.
- **Managers** have their own Merge Buffer and autonomous delegation authority. They split only when profitable — at least two substantial modules with disjoint file boundaries and independent verify commands. For small or tightly coupled work (usually ≤2 files) they implement directly.
- **Leaves** execute their contract and are hard-blocked from spawning further agents.
- Every node runs inside its allowed paths in its own Git worktree and merges upward through the same 4-gate Merge Buffer. Tree depth is bounded by `max_depth` (default 3).

## Worktrees and merge checks

Before a child change reaches its parent, Baton checks the allowed paths, records a savepoint, attempts the merge and runs the configured verification command. If verification fails, the merge buffer returns to the savepoint. A project test suite only runs when configured.

- Runs, nodes, events and savepoints are stored in SQLite (WAL). Worktrees are isolated; only the AI pool is shared across projects.

- Process trees are killed cleanly via Windows Job Objects or POSIX process groups.

- Windows: Job Object process-tree termination, short worktree paths for `MAX_PATH`, safe junction cleanup, UTF-8 everywhere, `GIT_TERMINAL_PROMPT=0` so no agent hangs on a Git prompt.

See [verification](troubleshooting.md), [handoff](handoff.md) and [finalization](cli-reference.md).

## Credits

Baton builds on ideas from [`awslabs/cli-agent-orchestrator`](https://github.com/awslabs/cli-agent-orchestrator) (MCP orchestration, multi-CLI hub), [`smtg-ai/claude-squad`](https://github.com/smtg-ai/claude-squad) (worktree isolation), [`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban) (human-in-the-loop review), and the open [`kimi-code`](https://github.com/MoonshotAI/kimi-code) / [`qwen-code`](https://github.com/qwenLM/qwen-code) CLIs. Thank you.

Baton was also dogfooded and co-built using its own multi-CLI workflow across **GPT (OpenAI Codex)**, **Gemini (Google Antigravity)**, **DeepSeek (DSH NEXT)**, and **Claude** — including live quota-wall handoffs during development.
