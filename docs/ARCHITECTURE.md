# AgentTree 架构设计（v0.1）

本文档定义 AgentTree 的系统分层、核心机制、与现有 `ASPRING-sys/agent-skills` 的衔接方式，以及用于并行 Worktree 开发的严格模块归属边界。

---

## 1. 三层分离架构

```mermaid
flowchart TB
    User["用户 (Human Gate / 审批与干预)"]
    Entry["决策层 · 入口总负责人<br/>(Antigravity / Codex / DSH 可切换)"]
    GUI["并行可视化控制台 (Web GUI)<br/>树画布 · Worktree Diff · 边剪枝 · 异常收件箱"]

    User --> Entry
    User --> GUI

    Entry <-->|"薄 Skill + atree CLI / MCP"| Runtime["控制平面 · AgentTree Local Runtime<br/>(Python + FastAPI + SQLite)"]
    GUI <-->|"REST + WebSocket"| Runtime

    subgraph ControlPlane["确定性控制平面 (Deterministic Control Plane)"]
        SM["State Machine &<br/>Escalation Router (纯逻辑)"]
        Store["SQLite Event &<br/>Tree Store"]
        WT["Git Worktree &<br/>Merge Buffer Engine"]
        Sup["Process Tree Supervisor<br/>(Windows Job Object)"]
    end

    Runtime --> SM
    Runtime --> Store
    Runtime --> WT
    Runtime --> Sup

    subgraph ExecutionPlane["异构执行平面 (Execution Plane)"]
        A1["Codex Adapter<br/>(复用 5 项环境清理)"]
        A2["DSH Adapter<br/>(headless + effort overlay)"]
        A3["Mock Adapter<br/>(零 Token 确定性仿真)"]
    end

    Sup --> A1
    Sup --> A2
    Sup --> A3
```

### 1.1 为什么采用「薄 Skill + 厚 Runtime」
- **决策层（Entry Agent / Parent Agent）**：只做语义判断——需求拆解、契约制定、冲突裁决、架构变更。它通过 `atree tree` 读取压缩后的结构化树状态，**不直接读取所有子节点的全量日志**，避免上下文膨胀。
- **控制平面（AgentTree Runtime）**：用确定性代码承担所有不可出错的机制：
  - 节点生命周期与合法状态迁移校验；
  - Git Worktree 创建、隔离路径约束、Merge Buffer 合并与回滚；
  - Windows 进程树托管与递归剪枝（阻止濒死节点继续派生）；
  - 异常分级路由与越级权限验证；
  - 单一事实源（SQLite 事件表），实时推送给并行 GUI。
- **执行平面（Adapters）**：统一封装本机已有工具：
  - **Codex Adapter**：直接复用 `~/.agents/skills/codex-subagent/SKILL.md` 验证过的 5 项进程级环境变量清理、`--ephemeral` 与 `model_reasoning_effort`；
  - **DSH Adapter**：直接复用 `~/.agents/skills/dsh-subagent/SKILL.md` 的 `ELECTRON_RUN_AS_NODE=1`、`DSH NEXT.exe --profile headless` 与 `account-low/account/account-max.yml` 档位覆盖；当 DSH 运行在独立的叶子 Worktree 时，可按节点策略授予 `worktree-write` 写权限（绝不触碰 `main`）；
  - **Mock Adapter**：纯 Python 脚本模拟节点执行、延时、文件改动、合并冲突与 L1–L4 异常，用于零 Token 测试与回归。

---

## 2. 四种行为共用同一棵管理树

1. **任务自上而下分解**：父节点提交 `NodeContract`（目标、允许改动路径、禁止改动接口、验收命令、预算与最大深度），Runtime 校验后创建子节点及对应 Worktree。
2. **控制权自上而下传播**：`PAUSE`、`CANCEL`、`REPLAN`、`KILL` 均沿管理树边向下传播，由 Runtime 原子生效并记录审计日志。
3. **异常自下而上升级**：遵循 L0–L4 分级中断协议（详见 [PROTOCOL.md](PROTOCOL.md)）。跨子树冲突由最小公共祖先（LCA）裁决；具备 `can_escalate_root` 权限的审查类叶子节点可在 L3/L4 直报 Root，但**越级上报不赋予越级修改权**。
4. **成果自下而上提交（嵌套事务 Merge Buffer）**：
   - 每个节点拥有独立工作分支与 Worktree（`Workspace`）。
   - 每个非叶子节点拥有一个集成缓冲区分支/Worktree（`Merge Buffer`）。
   - 子节点完成后先由 Runtime 尝试自动化合并到父节点 Merge Buffer 并执行验收测试：
     - **干净合并 + 测试通过** → 自动进入 `MERGED`（不消耗父 Agent Token）；
     - **文本冲突 / 测试失败 / 越界修改** → 标记 `CONFLICT` 或 `VERIFY_FAILED`，生成结构化诊断包并唤醒父 Agent 处理；
     - **超出父节点契约边界** → 升级为 L2/L3 异常向上报告。

> **管理树与依赖图解耦**：管理归属始终是一棵严格的树（每个非根节点只有一个 `parent_id`），任务间的数据/接口依赖通过可选的 `depends_on: list[node_id]`（DAG 边）记录，避免为了迁就树结构扭曲真实工程依赖。

---

## 3. 并行 GUI 与入口 Agent 的协作流

1. 用户在 **AgentTree GUI** 中选择目标仓库（如 `d:\agentTree`）、指定总负责人类型（如 `Antigravity` / `Codex` / `DSH`）、配置全局护栏（最大深度、并行 Codex 上限、L3/L4 是否需要人工闸门），点击 **Start Run**。
2. Runtime 在目标仓库写入 `.agenttree/active_session.json`（并确保 `.agenttree/` 被写入 `.git/info/exclude`，不污染版本库），同时将 Root 节点登记为 `RUNNING`。
3. 用户切换到入口 Agent（例如 Antigravity），薄 Skill `agent-tree-root` 检测到 `.agenttree/active_session.json`，自动接管该 Run 的 Root 身份；用户在入口 Agent 中下达真实需求。
4. 任务执行中，GUI 实时渲染：
   - 节点卡片（模型、effort、状态、Worktree 分支与 diff 统计、耗时/重试）；
   - 边状态（契约摘要、可合并性/冲突预警、异常红灯、悬停剪刀剪枝按钮）；
   - 人类审批闸门（当触发高风险异常或额度阈值时暂停并等待用户放行/改契约/剪枝）。

---

## 4. 模块归属表（面向并行 Worktree 防冲突）

为便于 Stage 1 起使用 `agent-team` 乃至 `agentTree` 自身并行开发，仓库按单一职责切分模块，各任务包严禁跨边界修改：

| 模块路径 | 职责 | 依赖规则 | 适合执行方 |
| --- | --- | --- | --- |
| `src/agenttree/models.py` | 冻结的 Pydantic v2 数据模型与枚举 | 零内部依赖 | Gemini 定契约，DSH 审边界 |
| `src/agenttree/state_machine.py` | 纯函数状态迁移、LCA、异常路由、范围校验 | 仅依赖 `models.py`（无 I/O，支持 DSH 进程内测试） | Gemini + DSH 审反例 |
| `src/agenttree/handshake.py` | `.agenttree/active_session.json` 握手与 git exclude | 仅依赖 `models.py` + 标准库 | Gemini |
| `src/agenttree/store/` | SQLite 持久化、事件日志、并发事务锁 | 依赖 `models.py`, `state_machine.py` | Codex 实现，DSH 盲审 |
| `src/agenttree/worktree/` | Git Worktree、Merge Buffer、越界检测与回滚 | 依赖 `models.py` | Codex 实现，DSH 盲审 |
| `src/agenttree/supervisor/` | Windows Job Object 进程树监管与 Mock/Codex/DSH 适配 | 依赖 `models.py`, `store`, `worktree` | Codex 实现，Gemini 实测验收 |
| `src/agenttree/server/` & `web/` | FastAPI/WebSocket API 与树形事务 GUI | 依赖 `store`, `worktree`, `supervisor` | Gemini 主导交互与视觉，Codex 补并发/状态细节 |
| `skills-draft/` | 面向入口 Agent 与子节点的薄 Skill | 对齐 `PROTOCOL.md` 与 `cli.py` | Gemini |
