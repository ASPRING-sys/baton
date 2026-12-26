[English](README.md) | [简体中文](README.zh-CN.md)

<p align="center">
  <a href="https://github.com/ASPRING-sys/agentTree"><img src="https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white" alt="Python 3.12+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT"></a>
  <a href="#"><img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platform: Windows | macOS | Linux"></a>
  <a href="#native-mcp-server-integration"><img src="https://img.shields.io/badge/MCP-JSON--RPC%202.0-purple" alt="MCP: JSON-RPC 2.0"></a>
  <a href="#"><img src="https://img.shields.io/badge/version-0.10.0-orange" alt="Version: 0.10.0"></a>
</p>

# AgentTree

**AgentTree — 厂商无关的多 Agent 额度路由器 & Git Worktree 事务引擎**

> 别再用你那稀缺的 5 小时 Claude/Codex 旗舰额度去写样板代码或测试了。AgentTree 把你机器上已安装的所有 CLI 汇聚成一个高可用、容错的算力池——背后是隔离的 Git Worktree、四道闸门的 Merge Buffer，以及自动的额度撞墙 Handoff——原生支持 **Windows（无需 `tmux`/WSL）**、macOS 和 Linux。

![AgentTree 实时 Worktree 与 Handoff 控制台](docs/assets/dashboard-handoff.png)

---

## 3 行零摩擦快速开始

```bash
pip install git+https://github.com/ASPRING-sys/agentTree.git
atree demo    # 零 API Key，10 秒交互式 3 层树与 Handoff 演示
atree setup   # 自动探测本地 CLI + 写入 ~/.agenttree/config.yaml
              #   + 安装全局 agent-tree-root skill 到
              #   ~/.agents/skills、~/.claude/skills、~/.codex/skills
```

`atree demo` **无需任何 API Key** —— 它会启动一个确定性的零 Token 沙箱树，并在浏览器中打开交互式 3 层树与 Handoff 演示。`atree setup` 会探测本机已安装的每一个 Agent CLI，写入全局 `~/.agenttree/config.yaml`，并把全局 `agent-tree-root` skill 安装到上述三个 harness skill 根目录，让你现有的聊天 Agent 无需离开会话即可驱动 AgentTree。

### 原生 MCP Server 集成

AgentTree 内置一个原生 **JSON-RPC 2.0 MCP Server**，可把编排原语直接暴露给任何 MCP 客户端——包括 Claude Code、Codex、Cursor 与 Antigravity。每个客户端只需一行配置即可接入：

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

- **Claude Code** —— `claude mcp add agenttree -- atree mcp --repo .`
- **Codex** —— 把上面的 `mcpServers` 代码块加入 `~/.codex/config.toml`
- **Cursor** —— 把同一代码块加入项目的 `.cursor/mcp.json`
- **Antigravity / 其他 MCP 宿主** —— 注册 `{"command": "atree", "args": ["mcp", "--repo", "."]}` 服务条目

MCP Server 让单个入口 Agent（`Chat / MCP`）即可触达整个控制平面——spawn、merge、handoff、report——全程无需离开宿主的 IDE。

---

## 架构

```mermaid
flowchart TB
    Entry["入口 Agent<br/>(Chat / MCP)"] --> CP["AgentTree 控制平面<br/>(SQLite WAL + 能力层级路由器 + 冷却表)"]
    CP --> WT["隔离的 Git Worktrees<br/>(已水合 .env / .venv / node_modules)"]
    WT --> MB["四道闸门递归 Merge Buffer<br/>(越界守卫 -> 保存点 -> 三方合并 -> verify_cmd)"]
    MB --> FIN["人工确认 atree finalize -> main"]
    CP -.-> GUI["纯可视化 Web GUI<br/>(atree serve)"]
```

1. **入口 Agent** —— 你现有的聊天（Claude Code / Codex / Gemini / Antigravity / DSH）或任意 MCP 客户端下达高层目标。
2. **控制平面** —— 本地 SQLite-WAL 存储记录每个节点、Handoff 与事件；能力层级路由器为每个节点挑选合适的模型，冷却表追踪各厂商的 5 小时额度墙。
3. **隔离的 Git Worktrees** —— 每个节点拥有独立 Worktree，并水合好 `.env` / `.venv` / `node_modules`，并行 Agent 永不冲突。
4. **四道闸门递归 Merge Buffer** —— 子节点改动须依次通过 越界守卫 → 保存点 → 三方合并 → `verify_cmd`，才会流向父节点。
5. **人工确认 finalize** —— 已验收的 root buffer 只有在*你*确认后（`atree finalize --cleanup`）才会合入 `main`。
6. *（可选旁路）* **纯可视化 Web GUI**（`atree serve`）—— 只读的实时控制台，绝不阻塞聊天工作流。

---

## 实测 A/B 基准（可复现、诚实）

在 **3 模块 LogPulse 基准测试**（18 个隐藏验收测试）上的真实实测结果，两条测试臂的 Root 模型均为 `DeepSeek-V4-Pro:low`：

| 指标 | 单 Agent | AgentTree | 变化 |
| --- | ---: | ---: | ---: |
| 隐藏验收测试 | 18/18 | 18/18 | ✅ 通过 |
| 墙钟耗时 | 93.97s | 72.42s | **-22.9%** |
| 实测总 Token | 185,037 | 170,362 | **-7.9%** |
| 高阶 `V4-Pro` 额度 | 185,037 | 52,870 | **-71.4%** |
| 加权额度成本 | 277.56 | 114.55 | **-58.7%** |
| 未缓存冷启动输入 | 5,136 | 14,699 | ⚠️ +9,563 |

本次运行中，3 个并行叶子节点在 **13.86s** 内完成；Root 模型把主要预算花在规划、审查与合并上，而非重复编写样板代码。`-71.4%` 的高阶额度节省是核心亮点：稀缺的旗舰额度只消耗了 **52,870 Token**，而不是全部的 **185,037**。

> **⚠️ 诚实的权衡说明 —— 采用前请务必阅读。** AgentTree 确实存在冷启动与编排开销：未缓存冷启动输入更高（5,136 → 14,699 Token），因为控制平面需要为每个 Worktree 重新水合上下文。**单个文件的小改动请保持单 Agent。** AgentTree 在 **3+ 并行模块**、或需要保护稀缺高阶额度时收益最明显——这正是本基准设计时要压测的场景。

---

## 为什么选 AgentTree？（对比）

| 能力 | **AgentTree** | AWS CLI Agent Orchestrator (CAO) | Claude Squad / Vibe Kanban | 单厂商原生 Swarm |
| --- | --- | --- | --- | --- |
| **操作系统支持** | **Windows 原生（零 `tmux`、Job Object）+ macOS + Linux** | 仅 Unix（`tmux 3.3+`，Windows 需 WSL） | 跨平台（由 Agent 托管） | 跨平台 |
| **路由理念** | **动态能力层级池 + 5h 冷却 + 自动 Handoff** | 静态角色 Markdown Profile | 人工看板派发 | 单一厂商、固定模型 |
| **脏状态交接与崩溃恢复** | **Good/Bad 脏状态回滚 + `atree resume` + 陈旧锁清理 + `.env`/`.venv`/`node_modules` 水合** | 手动恢复会话 | 仅会话内恢复 | 仅会话内恢复 |
| **MCP + CLI 支持** | **原生 MCP Server + 6 个无头 CLI 适配器** | MCP 编排原语 | 仅 CLI/聊天 | 仅厂商 SDK/CLI |
| **Token 账本** | **按模型/节点的实测 Token 与缓存命中账本** | 无 / 估算 | 无 | 仅厂商控制台 |

在本表中，AgentTree 是唯一一个把你机器上*每一个* CLI 都当作可替代算力单元，再把昂贵的那几个挡在冷却表和自动 Handoff 路径之后——同时给你一份「实测而非估算」的成本账本的方案。

---

## 核心能力

- **Chat-First 零配置工作流** —— 留在你熟悉的 Agent 对话中。`atree setup` 自动探测本地 CLI 并安装全局 `agent-tree-root` skill，其余交给 Runtime。
- **3 层递归 Merge Buffer + 4 道确定性闸门** —— 越界校验、保存点、三方合并与 `verify_cmd` 执行全部由 Runtime 硬性保障，而非依赖 Prompt 软约束。
- **通用能力层级额度兜底** —— `PEER_SWAP → DOWNGRADE/UPGRADE → ESCALATE` 在模型额度耗尽、超时或能力不足时无缝改道，并通过 `atree handoff` 原地保留 Worktree 与上下文。
- **跨平台进程树强杀** —— Windows Job Object 与 POSIX 进程组双保险，`PAUSE` / `CANCEL` / `KILL` 后绝不残留孤儿 Agent。
- **真实实测 Token 与缓存命中账本** —— 按模型、节点、运行维度记录实测 Token、缓存命中率与工作流效率趋势，而非估算。
- **可选纯可视化 Web GUI** —— `atree serve` 提供实时 Worktree、Handoff、Token 与额度面板；纯粹是观察器，绝不阻塞对话工作流。
- **六个受支持的 CLI** —— DeepSeek DSH NEXT（V4.1-Flash & V4-Pro）、OpenAI Codex CLI、Claude Code CLI、Gemini CLI、Qwen Code、Kimi Code CLI。

---

## CLI 兼容性矩阵（100% 诚实状态）

| CLI | 无头参数（精确） | Token 解析 | 缓存解析 | 状态 |
| --- | --- | --- | --- | --- |
| **DeepSeek DSH NEXT**（V4.1-Flash） | `--profile headless --patch <profile.yml> --permission-mode <read-only\|workspace-write> --approval-policy never --json -` | ✅ 实测（`--json` NDJSON `step_end`） | ✅ `cacheRead`/`cacheWrite` | **实测验证** |
| **DeepSeek DSH NEXT**（V4-Pro） | `--profile headless --patch <自包含 overlay> --permission-mode <…> --approval-policy never --json -` | ✅ 实测 | ✅ `cacheRead`/`cacheWrite` | **实测验证** |
| **OpenAI Codex CLI** | `codex exec -c 'approval_policy="never"' -c 'model_reasoning_effort=<effort>' --ephemeral --json [--no-subagents] -s <sandbox> -` | ✅ 实测（`--json` `turn.completed`） | ✅ `cached_input_tokens` | **实测验证** |
| **Claude Code CLI** | `claude -p --output-format json --permission-mode <acceptEdits\|plan> [--add-dir <root>]` | ✅ 实测（`usage`） | ✅ `cache_read_input_tokens` | 参数对齐 & 单测覆盖 |
| **Gemini CLI** | `gemini -p "" --output-format json [--yolo]` | ✅ 实测（`stats.models`） | ✅ `tokens.cached` | 参数对齐 & 单测覆盖 |
| **Qwen Code** | `qwen -p "" --output-format json [--yolo]` | ✅ 实测（`stats.models`） | ✅ `tokens.cached` | 参数对齐 & 单测覆盖 |
| **Kimi Code CLI** | `kimi --print --output-format stream-json [--auto]` | ✅ JSONL / 估算回退 | ⚠️ 视版本而定 | 参数对齐 & 单测覆盖 |

> **状态图例。** **实测验证** = 已在真实二进制上跑通完整运行，并取得实测 Token 与缓存账本。**参数对齐 & 单测覆盖** = 适配器参数与厂商文档化的无头接口一致、且已由单元测试覆盖，但尚未针对真实二进制做端到端演练。当厂商不暴露缓存或用量时，AgentTree 会回退到确定性的本地估算——并*在账本中明确标注为「估算」*，让你绝不会把猜测误当成实测。

---

## 久经沙场 & 可靠性亮点

- **Good 脏状态 vs. Bad 脏状态** —— 因*额度/超时*而中断的节点会以保存点形式保留 WIP，供下一模型原地续跑；留下*坏代码*的节点则通过 `--clean-rollback` 回滚到基准提交，并把提炼出的「踩坑笔记」留给继任者。
- **`atree resume [--root-agent <model>]`** —— 从持久化状态恢复被中断的运行：清理陈旧的 `.git/index.lock`、把崩溃节点重置到最近保存点、并在 Root 自身额度耗尽时切换到一个全新模型。
- **三方供应商错误分类** —— 路由器能区分 `404 MODEL_DEPRECATED`（绕开已退役模型改道）与 `429/402 QUOTA_COOLDOWN`（进入 5 小时冷却表并交接）与 `TRANSIENT_NETWORK`（带抖动重试）—— 让一次不稳定的 Wi-Fi 绝不会被误判成额度耗尽。
- **Windows 人体工学** —— Job Object 零孤儿进程树强杀、`ATREE_WORKTREES_ROOT` 短路径 `MAX_PATH` 保护、安全的 `mklink /J` 目录联接清理、全链路 UTF-8，以及 `GIT_TERMINAL_PROMPT=0`，确保任何子 Agent 都不会卡在交互式 Git 提示上。

---

## 完整 CLI 参考

| 命令 | 用途 |
| --- | --- |
| `atree demo` | 零 Key、10 秒交互式 3 层树与 Handoff 演示（沙箱仓库） |
| `atree setup [--json]` | 探测本地 CLI、写入 `~/.agenttree/config.yaml`、安装全局 `agent-tree-root` skill |
| `atree mcp --repo .` | 启动原生 JSON-RPC 2.0 MCP Server，供 Claude Code / Codex / Cursor / Antigravity 使用 |
| `atree doctor [--repo .]` | 检查 Python/Git/Node、已探测 CLI、技能库与路由配置 |
| `atree config [--enable-codex\|--disable-claude\|…]` | 查看/更新全局路由、effort 与额度开关 |
| `atree session [--repo .]` | 查看当前工作区的握手会话 |
| `atree init-run --goal "…" [--root-agent <m>]` | 初始化新 Run 与 Root Merge Buffer（空目录自动 `git init`） |
| `atree spawn --node-id <id> --role manager\|leaf --model <m> …` | 在隔离 Git Worktree 中派生子节点 |
| `atree tree [--json]` | 显示紧凑的结构化树状态 |
| `atree merge --child <id>` | 将通过验收的子节点 Worktree 合入父节点 Merge Buffer |
| `atree handoff --node <id> --to-model <m> [--resume\|--clean-rollback\|--keep-wip]` | 将节点（Worktree + Buffer + 上下文）原地交接给其他模型 |
| `atree resume [--run-id <id>] [--root-agent <m>] [--no-clean-locks]` | 恢复崩溃/额度耗尽的 Run 并清理陈旧锁 |
| `atree prune --node <id> --action PAUSE\|CANCEL\|REPLAN\|KILL` | 控制子树 |
| `atree escalate --node <id> --severity L0..L4 …` | 发出结构化的 L0–L4 升级事件 |
| `atree report [--json]` | 输出 Markdown 摘要：树状态、Token 账单、Diff 与 finalize 状态 |
| `atree metrics [--trend]` | 零额度效率指标或跨版本趋势 |
| `atree finalize [--cleanup]` | 人工确认后将已验收的 root buffer 合入 `main` 并清理 |
| `atree serve [--port 18731]` | 启动 FastAPI/WebSocket 服务与纯可视化 Web GUI |

---

## 致谢与灵感

AgentTree 建立在前人的思想与代码之上。我们由衷感谢：

- **[`awslabs/cli-agent-orchestrator`](https://github.com/awslabs/cli-agent-orchestrator)**（Apache-2.0）—— 我们的 MCP 编排原语与多 CLI 枢纽架构的灵感来源。
- **[`smtg-ai/claude-squad`](https://github.com/smtg-ai/claude-squad)** —— 构成我们事务引擎核心的 Git Worktree 多 Agent 隔离范式。
- **[`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban)** —— 塑造我们 finalize 闸门的人机协同看板体验。
- **[`MoonshotAI/kimi-code`](https://github.com/MoonshotAI/kimi-code)** 与 **[`qwenLM/qwen-code`](https://github.com/qwenLM/qwen-code)** —— 我们对齐 Kimi 与 Qwen 适配器所依据的开源 CLI。

## 许可证

**MIT** © 2026 AgentTree Contributors。详见 [LICENSE](LICENSE)。
