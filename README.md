# AgentTree

**树形 Agent 协作运行时与 Worktree 可视化控制台**（Hierarchical Agent Orchestration Runtime & Parallel Worktree GUI）。

AgentTree 将多 Agent 协作抽象为一棵严格的管理树，并与你现有的入口 Agent（Antigravity / Codex / DSH 等）**并行运行**：
- **任务自上而下分解**：通过契约（Scope / 验收标准 / 预算 / 深度上限）向下派发。
- **控制权自上而下传播**：支持在并行 GUI 或由父节点对任意子树执行 `PAUSE` / `CANCEL` / `REPLAN` / `KILL`。
- **异常自下而上升级**：L0–L4 分级中断，优先在当前子树及最小公共祖先（LCA）解决，高权限节点支持受控越级上报 Root（越级上报 ≠ 越级管理）。
- **成果自下而上提交**：每个节点拥有独立 Git Worktree（`Workspace`），每个非叶子节点拥有分层 `Merge Buffer`，实现自动化优先的嵌套事务提交。

---

## 核心设计原则：薄 Skill + 厚 Runtime

1. **复用原生入口与订阅额度**：用户在 GUI 中指定总负责人（例如 Antigravity），再进入对应入口开启会话，不重复造聊天客户端。
2. **确定性控制平面**：Worktree 隔离、进程树生命周期、递归剪枝、权限校验、异常路由和 Merge Buffer 全部由本地 Python Runtime（`atree` + SQLite）硬性保证，不把系统可靠性押在 Prompt 软约束上。
3. **自举式开发（Self-Hosting Bootstrap）**：每个阶段的交付成果会立刻回馈到下一阶段的开发流程中（见 [docs/BOOTSTRAP_PLAN.md](docs/BOOTSTRAP_PLAN.md)）。

---

## 仓库结构

```text
agentTree/
├── docs/
│   ├── ARCHITECTURE.md      # 控制平面 / 决策层 / 执行平面分层与模块边界
│   ├── PROTOCOL.md          # v0.1 冻结契约：状态机、Worktree/Merge Buffer、L0-L4 异常、剪枝与会话握手
│   ├── BOOTSTRAP_PLAN.md    # Stage 0 -> 3 自举路线与 agent-team（Gemini/Codex/DSH）协作手册
│   └── tasks/               # Codex 额度恢复后可直接派发的标准化任务包
├── schemas/                 # JSON Schema 契约（供 CLI/GUI/DSH 独立校验）
├── skills-draft/            # 薄 Skill 草案（Stage 1/2 落地后通过 SkillDesk 导入 ~/.agents）
├── src/agenttree/           # Python 3.13 核心包（纯逻辑层与 I/O 接口严格分离）
└── tests/                   # 契约与状态机自动化测试（当前即可零额度运行）
```

---

## 快速检查（当前 Stage 0 即可运行）

```powershell
# 运行前置契约与状态机测试
$env:PYTHONPATH = "src"
python -m pytest -v

# 检查本地运行环境与技能库连接
python -m agenttree.cli doctor
```

---

## 下一步（Codex 额度恢复后）

1. 先按 [docs/BOOTSTRAP_PLAN.md](docs/BOOTSTRAP_PLAN.md) 的 Stage 1 顺序派发 [docs/tasks/STAGE1_PACKET_A_STORE_AND_STATE.md](docs/tasks/STAGE1_PACKET_A_STORE_AND_STATE.md)、[STAGE1_PACKET_B_WORKTREE_ENGINE.md](docs/tasks/STAGE1_PACKET_B_WORKTREE_ENGINE.md) 与 [STAGE1_PACKET_C_SUPERVISOR_ADAPTERS.md](docs/tasks/STAGE1_PACKET_C_SUPERVISOR_ADAPTERS.md)。
2. 也可以在 Codex 额度恢复**之前**，先用只读 DSH 对 [docs/PROTOCOL.md](docs/PROTOCOL.md) 与 `src/agenttree/state_machine.py` 做一轮无副作用的反例审计。
