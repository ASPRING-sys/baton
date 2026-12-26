[English](README.md) | [简体中文](README.zh-CN.md)

# AgentTree

**面向 Claude Code、Codex CLI、Gemini (Antigravity) 与 DeepSeek 的厂商无关多 Agent 额度路由器 & Git Worktree 事务引擎。**

AgentTree 把你已有的编程 Agent 变成可递归分权、事务化合并的工程团队：每个节点拥有独立 Git Worktree，每个父节点拥有分层 Merge Buffer，稀缺的高阶模型额度只花在最值得的地方。

![AgentTree 实时 Worktree 与 Handoff 控制台](docs/assets/dashboard-handoff.png)

## 3 行零摩擦快速开始

```bash
pip install git+https://github.com/ASPRING-sys/agentTree.git
atree demo    # 零 API Key，10 秒交互式 3 层树与 Handoff 演示
atree setup   # 自动探测 Claude/Codex/DSH CLI 并安装全局 agent-tree-root skill
```

## 实测 A/B 基准

在 **3 模块 LogPulse 基准测试**（18 个隐藏验收测试）上的真实实测结果，Root 模型均为 `DeepSeek-V4-Pro:low`：

| 指标 | 单 Agent | AgentTree | 变化 |
| --- | ---: | ---: | ---: |
| 隐藏验收测试 | 18/18 | 18/18 | 全部通过 |
| 墙钟耗时 | 93.97s | 72.42s | **-22.9%** |
| 实测总 Token | 185,037 | 170,362 | **-7.9%** |
| 高阶模型（`V4-Pro`）额度 | 185,037 | 52,870 | **-71.4%** |
| 加权额度成本 | 277.56 | 114.55 | **-58.7%** |

本次运行中，3 个并行叶子节点在 **13.86s** 内完成；Root 模型把主要预算花在规划、审查与合并上，而不是重复编写样板代码。

> **诚实的权衡说明：** AgentTree 存在冷启动与编排开销。它最适合 3+ 并行模块，或需要保护稀缺高阶额度的场景——单个文件的小改动请保持单 Agent。

## 为什么选 AgentTree？（对比 AWS CAO 与单厂商原生 Swarm）

| 能力 | AgentTree | AWS CLI Agent Orchestrator (CAO) | 单厂商原生 Swarm (Claude / Codex) |
| --- | --- | --- | --- |
| **操作系统支持** | **Windows 原生（Job Object，零 `tmux`）+ macOS + Linux** | 仅 Unix（`tmux 3.3+`，Windows 需 WSL） | 跨平台 |
| **路由与额度** | **动态能力层级池 + 5h 限额冷却 + 自动 Handoff** | 静态角色 Markdown Profile | 仅单一厂商 |
| **脏状态与崩溃恢复** | **Good/Bad 脏状态交接 + `atree resume` + 陈旧锁清理 + `.env`/`.venv`/`node_modules` Worktree 水合** | 手动恢复会话 | 仅会话内恢复 |
| **多 CLI 池** | **Claude Code、Codex、Gemini CLI、DeepSeek（DSH Flash / V4-Pro）、Qwen Code、Kimi Code** | 14 个 CLI（静态角色） | 1 家厂商 |

## 核心能力

- **Chat-First 零配置工作流** — 留在你熟悉的 Agent 对话中。`atree setup` 自动探测本地 CLI 并安装全局 `agent-tree-root` skill，其余交给 Runtime。
- **3 层递归 Merge Buffer + 4 道确定性闸门** — 越界校验、冲突检测、契约检查与 `verify_cmd` 执行全部由 Runtime 硬性保障，而非依赖 Prompt 软约束。
- **通用能力层级额度兜底** — `PEER_SWAP -> DOWNGRADE/UPGRADE -> ESCALATE` 在模型额度耗尽、超时或能力不足时无缝改道，并通过 `atree handoff` 原地保留 Worktree 与上下文。
- **跨平台进程树强杀** — Windows Job Object 与 POSIX 进程组双保险，`PAUSE` / `CANCEL` / `KILL` 后绝不残留孤儿 Agent。
- **真实的 Token 与缓存命中账本** — 按模型、节点、运行维度记录实测 Token、缓存命中率与工作流效率趋势，而非估算。
- **可选纯可视化 Web GUI** — `atree serve` 提供实时 Worktree、Handoff、Token 与额度面板；它纯粹是观察器，绝不阻塞对话工作流。
- **支持的 CLI** — Claude Code、Codex、Gemini CLI、DeepSeek（DSH Flash / V4-Pro）、Qwen Code、Kimi Code。

## CLI 参考

| 命令 | 用途 |
| --- | --- |
| `atree demo` | 零 Key、10 秒交互式 3 层树与 Handoff 演示 |
| `atree setup` | 自动探测 Claude/Codex/DSH CLI 并安装全局 `agent-tree-root` skill |
| `atree doctor` | 检查本地 Python/Git/CLI、技能库与路由配置 |
| `atree config` | 查看或更新全局路由与额度开关（`~/.agenttree/config.yaml`） |
| `atree init-run` | 初始化新 Run 与 Root Merge Buffer（空目录自动 `git init`） |
| `atree spawn` | 在独立 Git Worktree 中派生 manager 或 leaf 子节点 |
| `atree merge` | 将通过验收的子节点 Worktree 合入父节点 Merge Buffer |
| `atree handoff` | 将节点（Worktree + Buffer + 上下文）无缝交接给其他模型 |
| `atree resume` | 从持久化状态恢复被中断的 Run，并清理陈旧锁（可选 `--root-agent <model>` 用于 Root 额度交接） |
| `atree prune` | 对子树发送 `PAUSE`、`CANCEL`、`REPLAN` 或 `KILL` |
| `atree report` | 输出 Markdown 摘要：树状态、Token 账单、Diff 与 finalize 状态 |
| `atree finalize --cleanup` | 人工确认后将已验收的 Root Buffer 合入主分支并清理 |
| `atree serve` | 启动本地 FastAPI/WebSocket 服务与可选 Worktree GUI |

## 许可证

MIT © 2026 AgentTree Contributors。详见 [LICENSE](LICENSE)。
