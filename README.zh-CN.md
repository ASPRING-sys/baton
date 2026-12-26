[English](README.md) | [简体中文](README.zh-CN.md)

<p align="center">
  <a href="https://github.com/ASPRING-sys/agentTree"><img src="https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white" alt="Python 3.12+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT"></a>
  <a href="#"><img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platform: Windows | macOS | Linux"></a>
  <a href="#native-mcp-server-integration"><img src="https://img.shields.io/badge/MCP-JSON--RPC%202.0-purple" alt="MCP: JSON-RPC 2.0"></a>
  <a href="#"><img src="https://img.shields.io/badge/version-0.13.0-orange" alt="Version: 0.13.0"></a>
</p>

# AgentTree

**AgentTree — 单终端 Meta-Harness & 厂商无关的多 Agent 额度路由器**

> 别再用你那稀缺的 5 小时 Claude/Codex 旗舰额度去写样板代码或测试了。AgentTree 把你机器上已安装的所有 CLI 汇聚成一个高可用、容错的算力池——背后是隔离的 Git Worktree、四道闸门的 Merge Buffer，以及自动的额度撞墙 Handoff——原生支持 **Windows（无需 `tmux`/WSL）**、macOS 和 Linux。

```text
$ atree chat --commander codex
AgentTree Global Compute Pool · ~/.agenttree/pool_state.json
- codex: HEALTHY | dsh_pro: HEALTHY | dsh: HEALTHY | gemini: HEALTHY

you> 给我实现带查询计划、窗口函数和 40+ 单元测试的内存 SQL 引擎 MiniQL
⚡ [Root Failover] codex:high 触发 5h 额度限额（已解析重置时间：19:57）
   -> 同终端自动换帅 dsh_pro:high（保留 2 个已合入分支与现场 Worktree）
✓ [Wave 2] n-planner 通过四道 Merge Buffer 门禁合入（101/101 测试全绿）
✓ [Wake-Up] codex 额度恢复 -> 已自动唤醒归队（HEALTHY）
```

---

## 快速开始 — v0.13 单终端 Meta-Harness

在**任意**项目目录中运行——全新的空目录**无需手动 `git init`，也无需先跑 `atree setup`**：

```bash
pip install git+https://github.com/ASPRING-sys/agentTree.git
atree run --commander gemini "Build a Markdown-to-HTML CLI with unit tests"
# 或进入交互式单终端 Commander REPL（自动选择最强的健康 CLI）：
atree chat
# 查看全局实时算力池（0 Token）/ 一键 setup + MCP：
atree pool
atree setup --install-mcp
atree demo    # 零 API Key，10 秒交互式 GUI 演示
```

在任意目录运行 `atree chat` 或 `atree run` 会自动：

- 在尚未成为 Git 仓库的目录中初始化 Git；
- 探测本机所有 CLI 与桌面应用——`DSH NEXT`、`Antigravity`、`Cursor`、`Codex`、`Claude`、`Gemini`、`Qwen`、`Kimi`，以及 `~/.agenttree/config.yaml` 中声明的任意 `custom_providers`；
- 即时生成**自包含 DSH Profile**（无需外部 skill）；
- 把 **Root Commander 与所有 Worker 都保留在同一个终端内**，并支持**同终端实时 Root Failover**（Commander 额度撞墙时自动接替）。

`atree pool` 是全局实时算力池的零 Token 被动视图。`atree demo` **无需任何 API Key** —— 它会启动一个确定性的零 Token 沙箱树，并在浏览器中打开交互式 3 层树与 Handoff 演示。`atree setup --install-mcp` 一键完成本地 CLI 探测、写入 `~/.agenttree/config.yaml` 并注册 MCP Server。

### 接入本机各家 AI 算力（新手安装引导）

| 供应商 / 模型 | 安装与登录（最多两步） | 说明 |
| --- | --- | --- |
| **DeepSeek DSH NEXT**（`V4-Pro` / `V4.1-Flash`） | 安装桌面端 App 并登录。 | **无需额外配置 CLI** —— AgentTree 自动探测并生成自包含 effort profiles。 |
| **Google Antigravity CLI（`agy`）** —— `Gemini 4 Neon/Carbon/Helium/Hydrogen` 与 `Claude Opus/Sonnet 5.5` | **Windows PowerShell：** 运行 `irm https://antigravity.google/cli/install.ps1 \| iex`，打开一个**新**终端，再运行 `agy login`。<br>**macOS / Linux：** 从 `https://antigravity.google` 安装 `agy` CLI，然后运行 `agy login`。 | ⚠️ Google 已将个人 Google 账号从旧版 `gemini` CLI 迁移至 `agy` CLI —— 个人 Gemini 账号请使用 `agy`。 |
| **OpenAI Codex CLI**（`GPT-6.3-Astra` / `GPT-6.2-Sol`） | `npm install -g @openai/codex` → `codex login` | 使用 OpenAI 账号登录。 |
| **Claude Code / Qwen / Kimi / 旧版 Gemini CLI** | Claude Code：安装后运行 `claude` 登录 · Qwen：`npm install -g @qwen-code/qwen-code` 后运行 `qwen` · Kimi：安装 `kimi` CLI 后登录 · 旧版 Gemini：`npm install -g @google/gemini-cli` | 旧版 `@google/gemini-cli` 对个人用户现已需要 **Gemini API Key 或 Vertex AI** —— 建议优先使用上面的 `agy`。 |

### 模式 2 — <a id="native-mcp-server-integration"></a>原生 MCP Server 与 IDE Chat-First 集成

更喜欢待在 Antigravity / Claude Code / Codex / Cursor 里？AgentTree 内置原生 **JSON-RPC 2.0 MCP Server**，把同样的编排原语暴露给任何 MCP 客户端：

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
    ME["模式 1：单终端 Meta-Harness<br/>(atree chat / atree run)"] --> POOL
    IDE["模式 2：IDE / MCP 入口<br/>(atree mcp)"] --> POOL
    POOL["全局实时算力池<br/>(~/.agenttree/pool_state.json)<br/>熔断器：HEALTHY -> COOLDOWN -> HALF_OPEN<br/>(唤醒探测)"] --> WT["隔离的 Git Worktrees<br/>(已水合 .env / .venv / node_modules)"]
    WT --> MB["四道闸门递归 Merge Buffer<br/>(越界守卫 -> 保存点 -> 三方合并 -> verify_cmd)"]
    MB --> FIN["人工确认 atree finalize -> main"]
    POOL -.-> GUI["可选旁路可视化大屏<br/>(atree serve / atree demo)"]
```

1. **双入口、单控制平面** —— 要么在一个终端内驱动一切（`atree chat` / `atree run`），要么通过 MCP 接入你现有的 IDE 对话。二者共用同一个全局算力池与 Run 账本。
2. **全局实时算力池** —— `~/.agenttree/pool_state.json` 跨项目、跨 Run 追踪各供应商健康状态。Worktree 保持隔离，只有算力池是共享的。
3. **Git 工作树** —— 每个节点独立检出。运行时可能复制本地环境文件并共享依赖目录，请只使用可信的仓库和验收命令。
4. **四道闸门递归 Merge Buffer** —— 子节点改动须依次通过 越界守卫 → 保存点 → 三方合并 → `verify_cmd`，才会流向父节点。
5. **人工确认 finalize** —— 已验收的 root buffer 只有在*你*确认后（`atree finalize --cleanup`）才会合入 `main`。
6. **可选旁路可视化大屏** —— `atree serve`（以及零 Key 的 `atree demo`）在本地浏览器提供可选的状态大屏，用于随时查看任务树进度、交接卡片与分模型 Token 账单（仅限本机访问）。

### 熔断器唤醒探测（Circuit-Breaker Wake-Up Probe）

模型额度撞墙时，AgentTree 不再盲目封禁 5 小时，而是把每个供应商建模为熔断器：`HEALTHY -> COOLDOWN -> HALF_OPEN`。

- **真实重置时间** —— 解析供应商返回的 `try again in X min`、`Retry-After` 响应头、`resets at HH:MM` 等提示，精确安排冷却结束时刻。
- **零 Token 被动检查** —— 启动时与 `atree pool` 直接读取已存健康状态，不消耗任何 Token。
- **降级前先探测** —— 当备用模型也撞额度时，AgentTree 会**先**探测此前冷却的更强模型（`HALF_OPEN`），再考虑降级到更弱档位，让恢复的旗舰模型无缝回归算力池。

### 统一 `Harness / Model` 目录与四档 Thinking 语义

AgentTree v0.12 把**你思考时使用的档位**（4 个规范 Thinking 档位）与**每个 CLI 原生接受的参数**解耦——从此无需记忆各家不同的 effort 参数。

| 规范档位 | DSH NEXT（3 档 `low/high/max`） | Codex CLI（4 档 `low/medium/high/xhigh`） | Claude Code（4 档 `low/medium/high/max`） | 固定 Effort CLI（Gemini / Qwen / Kimi） |
| --- | --- | --- | --- | --- |
| `fast` | `low` | `low` | `low` | 固定（无 effort 参数） |
| `balanced` | `low` | `medium` | `medium` | 固定（无 effort 参数） |
| `deep` | `high` | `high` | `high` | 固定（无 effort 参数） |
| `extreme` | `max` | `xhigh` | `max` | 固定（无 effort 参数） |

`atree pool` 以带编号的 1-based 行渲染统一目录——零 Token 消耗：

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

按编号选择任意一行，或直接传入规范档位——零记忆成本：

```text
/swap 2                                    # 切换到 /pool 的第 2 行
/swap 1 deep                               # 切换到第 1 行，使用 "deep" 档位
atree run --commander dsh/deepseek-v4.1-flash --effort fast "..."
```

旧别名如 `dsh`、`dsh_pro`、`codex` 仍**100% 兼容**，与 `dsh/deepseek-v4.1-flash` 等 Profile ID 以及 `fast` / `balanced` / `deep` / `extreme` 规范档位并存。

---

## 历史 A/B 实验结果

当前仓库未附 LogPulse 工作负载、隐藏测试或原始记录。下表数字来自单次实验。比较新运行时，请另行收集聊天宿主的 Root 用量，并检查报告中的实测覆盖率。

两组实验都使用 `DeepSeek-V4-Pro:low` 作为 Root，任务覆盖 LogPulse 的三个模块和 18 项隐藏验收测试。

| 指标 | 单 Agent | AgentTree | 变化 |
| --- | ---: | ---: | ---: |
| 隐藏验收测试 | 18/18 | 18/18 | ✅ 通过 |
| 墙钟耗时 | 93.97s | 72.42s | **-22.9%** |
| 实测总 Token | 185,037 | 170,362 | **-7.9%** |
| 高阶 `V4-Pro` 额度 | 185,037 | 52,870 | **-71.4%** |
| 加权额度成本 | 277.56 | 114.55 | **-58.7%** |
| 未缓存冷启动输入 | 5,136 | 14,699 | ⚠️ +9,563 |

本次实验中，三个并行叶子节点耗时 13.86 秒。高阶模型用量下降了 71.4%，未缓存输入从 5,136 增至 14,699 Token。以上结果仅适用于本次任务，其他任务的编排开销和收益需要单独测量。

---

## 诚实的实时额度撞墙混沌测试（`MiniQL`）

另一次实时测试在仅剩约 **10% ChatGPT Plus / Codex 5 小时额度**的情况下，在隔离沙箱中开发 `MiniQL`（一个内存事务型 SQL 引擎）：

- `codex:xhigh` 完成了 Wave 1 —— **1,905 行、54 个测试、`797,332` 实测 Token、94.9% 缓存命中** —— 随后在 Wave 2 撞上真实的 5 小时额度墙。
- AgentTree 自动捕获额度墙、冷却 `codex`，并原地故障转移到本地 DeepSeek 算力池。
- `--keep-wip` 保存点（`fca7e6da`）保留了 **1,327 行未完成代码**。
- 最终通过四道闸门 Merge Buffer 干净落地 **13 个文件 / 4,089 行 / 101/101 测试通过**。

如实说明：这次实时测试还暴露并立即修复了 **3 个真实的韧性边界问题** —— Codex 参数弃用告警的优先级、自动切换时避免使用 `MAX` effort，以及为 `handoff` 增加 `--timeout`。

---

## 为什么选 AgentTree？（对比）

| 能力 | **AgentTree** | AWS CLI Agent Orchestrator (CAO) | Claude Squad / Vibe Kanban | 单厂商原生 Swarm |
| --- | --- | --- | --- | --- |
| **操作系统支持** | **Windows 原生（零 `tmux`、Job Object）+ macOS + Linux** | 仅 Unix（`tmux 3.3+`，Windows 需 WSL） | 跨平台（由 Agent 托管） | 跨平台 |
| **路由理念** | **全局实时算力池 + 熔断唤醒探测 + 自动 Handoff** | 静态角色 Markdown Profile | 人工看板派发 | 单一厂商、固定模型 |
| **脏状态交接与崩溃恢复** | **Good/Bad 脏状态回滚 + `--keep-wip` 保存点 + `atree resume` + 陈旧锁清理 + `.env`/`.venv`/`node_modules` 水合** | 手动恢复会话 | 仅会话内恢复 | 仅会话内恢复 |
| **MCP + CLI 支持** | **单终端 Meta-Harness + 原生 MCP Server + 6 个无头 CLI 适配器 + 自定义供应商** | MCP 编排原语 | 仅 CLI/聊天 | 仅厂商 SDK/CLI |
| **Token 账本** | **按模型/节点的实测 Token 与缓存命中账本** | 无 / 估算 | 无 | 仅厂商控制台 |

---

## 核心能力

- **单终端 Meta-Harness** —— `atree chat` / `atree run` 在一个终端内驱动 Root Commander 与全部 Worker，零配置自动 `git init`、发现 CLI/应用、生成自包含 DSH Profile，并支持实时 Root Failover。
- **3 层递归 Merge Buffer + 4 道确定性闸门** —— 越界校验、保存点、三方合并与 `verify_cmd` 执行全部由 Runtime 硬性保障，而非依赖 Prompt 软约束。
- **额度兜底** —— 供应商报告额度耗尽时，运行时将其冷却、可原地 Handoff，并通过 `--keep-wip` 保存工作区。
- **进程控制** —— `PAUSE` 暂停调度。`CANCEL` 和 `KILL` 由持有进程的运行时终止 Windows Job Object 或 POSIX 进程组。
- **用量统计** —— 优先使用供应商返回的用量，缺失时估算。解读总量前请检查 JSON 报告的 `root_usage_recorded` 字段。
- **合并条件** —— 可写节点成功退出后进入 `READY_TO_MERGE`。最终合入前，所有失败节点都需要重试成功或明确取消。升级前请先停止旧版运行时。
- **六个受支持的 CLI + 自定义供应商** —— DeepSeek DSH NEXT（V4.1-Flash & V4-Pro）、OpenAI Codex CLI、Claude Code CLI、Gemini CLI、Qwen Code、Kimi Code CLI，以及 `~/.agenttree/config.yaml` 中任意 `custom_providers` YAML。

---

## CLI 兼容性矩阵（100% 诚实状态）

| CLI | 无头参数（精确） | Token 解析 | 缓存解析 | 状态 |
| --- | --- | --- | --- | --- |
| **DeepSeek DSH NEXT**（V4.1-Flash） | `--profile headless --patch <自包含 profile.yml> --permission-mode <read-only\|workspace-write> --approval-policy never --json -` | ✅ 实测（`--json` NDJSON `step_end`） | ✅ `cacheRead`/`cacheWrite` | **实测验证** |
| **DeepSeek DSH NEXT**（V4-Pro） | `--profile headless --patch <自包含 overlay> --permission-mode <…> --approval-policy never --json -` | ✅ 实测 | ✅ `cacheRead`/`cacheWrite` | **实测验证** |
| **OpenAI Codex CLI** | `codex exec -c 'approval_policy="never"' -c 'model_reasoning_effort=<effort>' --ephemeral --json [--no-subagents] -s <sandbox> -` | ✅ 实测（`--json` `turn.completed`） | ✅ `cached_input_tokens` | **实测验证** |
| **Claude Code CLI** | `claude -p --output-format json --permission-mode <acceptEdits\|plan> [--add-dir <root>]` | ✅ 实测（`usage`） | ✅ `cache_read_input_tokens` | 参数对齐 & 单测覆盖 |
| **Google Antigravity CLI（`agy`）** | `agy -p --output-format json --disable-slash-commands --model <id>-<effort> --effort <level> --mode <plan\|accept-edits> [--dangerously-skip-permissions]` | ✅ 解析 / 估算回退（尚未真实无头实测） | ⚠️ 待真实无头运行验证 | **参数对齐 & 单测覆盖** |
| **Gemini CLI** | `gemini -p "" --output-format json [--yolo]` | ✅ 实测（`stats.models`） | ✅ `tokens.cached` | 参数对齐 & 单测覆盖 |
| **Qwen Code** | `qwen -p "" --output-format json [--yolo]` | ✅ 实测（`stats.models`） | ✅ `tokens.cached` | 参数对齐 & 单测覆盖 |
| **Kimi Code CLI** | `kimi --print --output-format stream-json [--auto]` | ✅ JSONL / 估算回退 | ⚠️ 视版本而定 | 参数对齐 & 单测覆盖 |

> **状态图例。** **实测验证** = 已在真实二进制上跑通完整运行，并取得实测 Token 与缓存账本。**参数对齐 & 单测覆盖** = 适配器参数与厂商文档化的无头接口一致、且已由单元测试覆盖，但尚未针对真实二进制做端到端演练。当厂商不暴露缓存或用量时，AgentTree 会回退到确定性的本地估算——并*在账本中明确标注为「估算」*，让你绝不会把猜测误当成实测。由 `atree` 生成的 DSH Profile 均为自包含，无需安装外部 skill；额外 CLI 可通过 `~/.agenttree/config.yaml` 的 `custom_providers` 声明。

---

## 久经沙场 & 可靠性亮点

- **交接** —— 请等待执行进程退出。`--keep-wip` 将未完成的修改提交到节点分支（作为撞墙保存点）；`--clean-rollback` 丢弃从基准提交开始的改动；可用 `--timeout` 限制等待时间。
- **`atree resume`** 跳过活跃进程和待合并节点，保留中断节点的现场，并按父缓冲区保存点回滚未验收的合并。可用 `--root-agent` 更换 Root。
- **供应商错误** —— 识别到额度耗尽或模型下架后触发兜底；真实重置时间驱动熔断器。临时网络故障可在重试预算内延迟后用同一模型重试。进程超时需要人工检查。
- **Windows 人体工学** —— Job Object 进程树终止、`ATREE_WORKTREES_ROOT` 短路径 `MAX_PATH` 保护、安全的 `mklink /J` 目录联接清理、全链路 UTF-8，以及 `GIT_TERMINAL_PROMPT=0`，确保任何子 Agent 都不会卡在交互式 Git 提示上。

---

## 精简 CLI 参考

**核心命令（4 个）**

| 命令 | 用途 |
| --- | --- |
| `atree chat [--repo .]` | 交互式单终端 Commander REPL；自动选择最强的健康 CLI 并自动初始化 Git |
| `atree run [--commander <m>] "<goal>"` | 任意目录一键式单终端 Meta-Harness Run（Root + Worker + 实时 Root Failover） |
| `atree pool [--json]` | 零 Token 查看全局实时算力池（`~/.agenttree/pool_state.json`） |
| `atree setup [--install-mcp] [--json]` | 探测本地 CLI、写入 `~/.agenttree/config.yaml`，可选注册 MCP |

**GUI 与 IDE**

| 命令 | 用途 |
| --- | --- |
| `atree demo` | 零 Key、10 秒交互式 3 层树与 Handoff 演示（沙箱仓库） |
| `atree serve [--port 18731]` | 启动本机 FastAPI/WebSocket 操作控制台 |
| `atree mcp --repo .` | 启动原生 JSON-RPC 2.0 MCP Server，供 Claude Code / Codex / Cursor / Antigravity 使用 |

**编排原语**

| 命令 | 用途 |
| --- | --- |
| `atree init-run --goal "…" [--root-agent <m>]` | 初始化新 Run 与 Root Merge Buffer（空目录自动 `git init`） |
| `atree spawn --node-id <id> --role manager\|leaf --model <m> …` | 在隔离 Git Worktree 中派生子节点 |
| `atree merge --child <id>` | 将通过验收的子节点 Worktree 合入父节点 Merge Buffer |
| `atree handoff --node <id> --to-model <m> [--resume\|--clean-rollback\|--keep-wip] [--timeout <s>]` | 将节点（Worktree + Buffer + 上下文）原地交接给其他模型 |
| `atree resume [--run-id <id>] [--root-agent <m>] [--no-clean-locks]` | 恢复崩溃/额度耗尽的 Run 并清理陈旧锁 |
| `atree finalize [--cleanup]` | 人工确认后将已验收的 root buffer 合入 `main` 并清理 |
| `atree report [--json]` | 输出 Markdown 摘要：树状态、Token 账单、Diff 与 finalize 状态 |
| `atree tree [--json]` | 显示紧凑的结构化树状态 |
| `atree prune --node <id> --action PAUSE\|CANCEL\|REPLAN\|KILL` | 控制子树 |
| `atree escalate --node <id> --severity L0..L4 …` | 发出结构化的 L0–L4 升级事件 |
| `atree metrics [--trend]` | 零额度效率指标或跨版本趋势 |
| `atree config [--enable-codex\|--disable-claude\|…]` | 查看/更新全局路由、effort、额度开关与 `custom_providers` |
| `atree doctor [--repo .]` | 检查 Python/Git/Node、已探测 CLI、技能库与路由配置 |
| `atree session [--repo .]` | 查看当前工作区的握手会话 |

---

## 致谢与灵感

AgentTree 建立在前人的思想与代码之上。我们由衷感谢：

- **[`awslabs/cli-agent-orchestrator`](https://github.com/awslabs/cli-agent-orchestrator)**（Apache-2.0）—— 我们的 MCP 编排原语与多 CLI 枢纽架构的灵感来源。
- **[`smtg-ai/claude-squad`](https://github.com/smtg-ai/claude-squad)** —— 构成我们事务引擎核心的 Git Worktree 多 Agent 隔离范式。
- **[`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban)** —— 塑造我们 finalize 闸门的人机协同看板体验。
- **[`MoonshotAI/kimi-code`](https://github.com/MoonshotAI/kimi-code)** 与 **[`qwenLM/qwen-code`](https://github.com/qwenLM/qwen-code)** —— 我们对齐 Kimi 与 Qwen 适配器所依据的开源 CLI。

## 许可证

**MIT** © 2026 AgentTree Contributors。详见 [LICENSE](LICENSE)。
