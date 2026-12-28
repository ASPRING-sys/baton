[Baton](../../README.zh-CN.md) · [English](../en/architecture.md)

# 运行架构

```mermaid
flowchart TB
    ME["单终端入口：baton chat / baton run"] --> POOL
    IDE["IDE 聊天入口（MCP）：baton mcp"] --> POOL
    POOL["全局活体算力池（~/.baton/pool_state.json）<br/>熔断状态机：HEALTHY -> COOLDOWN -> HALF_OPEN"] --> WT["隔离 Git Worktrees<br/>（每个 AI 任务独立副本）"]
    WT --> MB["四道闸门递归 Merge Buffer<br/>越界检查 -> 保存点 -> 三方合并 -> verify_cmd"]
    MB --> FIN["人工确认合入：baton finalize -> base branch"]
    POOL -.-> GUI["可选本机可视化大屏（baton serve / demo）"]
```

## 任务树

- **Root** 对整件事和最终汇报负责，可以派发 Manager 和/或 Leaf。
- **Manager** 拥有自己的 Merge Buffer 和自主拆解权，但只在划算时才拆：至少要有两块文件边界不重叠、各自有独立验证命令的实质模块；小活或强耦合的活（通常 ≤2 个文件）直接自己实现。
- **Leaf** 只负责执行契约，被 Runtime 硬性禁止再派生下级。
- 每个节点都在自己的 Git Worktree 和允许路径内干活，再通过同一套四关 Merge Buffer 逐级向上汇合；树深受 `max_depth` 限制（默认 3）。

## 工作树与合并检查

子任务向上合并时，Baton 检查改动范围、记录保存点、尝试合并，并执行已配置的验证命令。验证失败时，合并缓冲区会回到保存点。项目测试需要显式配置。

- Run、节点、事件、保存点全部落盘在 SQLite（WAL）。Worktree 按仓库隔离，只有全局算力池跨项目共享。

- 进程树通过 Windows Job Object 或 POSIX 进程组级联终止，不留僵尸子进程。

- Windows 原生优化：Job Object 进程树清理、`BATON_WORKTREES_ROOT` 短路径防 `MAX_PATH`、安全的 `mklink /J` 目录联接清理、全链路 UTF-8、`GIT_TERMINAL_PROMPT=0` 防交互卡死。

另见[验证与恢复](troubleshooting.md)、[换帅](handoff.md)和[合入与清理](cli-reference.md)。

<a id="credits"></a>

## 致谢

Baton 汲取了 [`awslabs/cli-agent-orchestrator`](https://github.com/awslabs/cli-agent-orchestrator)（MCP 编排与多 CLI 枢纽）、[`smtg-ai/claude-squad`](https://github.com/smtg-ai/claude-squad)（Worktree 隔离）、[`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban)（人工验收流）以及 [`kimi-code`](https://github.com/MoonshotAI/kimi-code) / [`qwen-code`](https://github.com/qwenLM/qwen-code) 的优秀思路，特此致谢。

同时，Baton 本身也是通过自身多 CLI 接力工作流自举开发出来的——特别致谢全程轮流接棒的 **GPT（OpenAI Codex）**、**Gemini（Google Antigravity）**、**DeepSeek（DSH NEXT）** 与 **Claude**。
