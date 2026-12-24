# AgentTree 自举式开发与 `agent-team` 协作执行手册

本文档把 `agentTree` 的研发拆解为 **Stage 0 → Stage 1 → Stage 2 → Stage 3** 四个渐进阶段，并严格对齐你 `~/.agents/skills/agent-team/SKILL.md` 的三模型分工、推理选档与盲审验收习惯，确保**每一阶段的产出都立刻反馈并服务于下一阶段的开发**。

---

## 1. 三模型固定定位（沿用 `agent-team` 习惯）

| 成员 | 核心职责 | 读写权限 | 常用推理档位 |
| --- | --- | --- | --- |
| **Gemini（Antigravity 主助手）** | 总负责人：架构与协议定稿、任务包派发、并行 GUI 与交互体验实现、跨模块整合、独立运行复现与最终验收 | 读写 | —（当前主会话模型） |
| **Codex（GPT）** | 确定性引擎实现与深度排错：SQLite 状态存储、Git Worktree / Merge Buffer 引擎、Windows Job Object 进程树与并发/异常恢复、回归测试 | 默认只读；获明确授权后在指定文件范围 `workspace-write` | 常规模块 `medium`；并发/Worktree/恢复 `high`；跨层间歇故障 `xhigh` |
| **DSH（DeepSeek Flash）** | 独立规格与不变量审计：状态机反例、并发与回滚边界、协议漏洞、盲审 Codex 交付（首轮不透露 Codex 自评） | Stage 0–1 全程只读；Stage 2 起可在独立叶子 Worktree 内按需开放写权限写单测/文档 | 单点核对 `low`；边界/状态机/事务反例 `high`；疑难矛盾 `max` |

> **盲审与验收铁律**（复用 `agent-team`）：
> 1. 同一工作区同一时间仅一人写入（在 Stage 1 `atree` Worktree 引擎可用前尤其遵守）。
> 2. DSH 独立审查时，**只给契约（`PROTOCOL.md` / `schemas/`）和目标代码，不附 Codex 自评**；要求其先列「契约内缺陷 + 最小反例」，再单列「契约外加固建议」。
> 3. DSH 只读环境若遇 `spawn EPERM`，直接对 `models.py` / `state_machine.py` 等纯函数做进程内检验，或交回最小复现样例由主助手运行。

---

## 2. 自举式四阶段路线与反馈闭环

```mermaid
flowchart LR
    S0["Stage 0（今日已完成）<br/>冻结协议 + 纯逻辑状态机 +<br/>Schema + 测试基座 + 任务包"]
    S1["Stage 1（Codex 恢复后第一枪）<br/>SQLite Store + Git Worktree/Merge Buffer +<br/>Windows Job Object + Mock/Codex/DSH 适配 + atree CLI"]
    S2["Stage 2（首次自举反馈！）<br/>用 Stage 1 的 atree 管理独立 Worktree<br/>开发并行 Web GUI + 薄 Skill + 会话握手"]
    S3["Stage 3（完全体自举！）<br/>Antigravity 接管 Root + 并行 GUI 实时监控<br/>完善 L0-L4 自动化恢复、额度感知调度与 Benchmark"]

    S0 -->|"按 agent-team 串行/盲审开工"| S1
    S1 -->|"反馈点 #1: 摆脱单工作区限制<br/>DSH 可在独立 Worktree 写测试"| S2
    S2 -->|"反馈点 #2: 可视化树 + 边剪枝 +<br/>人类闸门直接接管后续开发"| S3
```

### Stage 0：零 Codex 额度的前置底座（已完成）
- **产出**：`docs/`（架构、冻结协议、本手册、4 份标准化任务包）、`schemas/`、`src/agenttree/`（冻结 Pydantic 模型、纯逻辑状态机与异常路由器、握手模块、抽象接口协议、`atree doctor` CLI）、`skills-draft/agent-tree-root/SKILL.md`、`tests/`（全部通过）。
- **额度恢复前可选动作（零 Codex 消耗）**：如果你愿意，现在就可以单开一次只读 **DSH（`high`）**，盲审 `docs/PROTOCOL.md` + `src/agenttree/state_machine.py`，提前挖出状态机或回滚协议里的边界漏洞。

### Stage 1：自举内核（Bootstrap Kernel）—— Codex 恢复后立刻启动
按顺序（或分包）完成 3 个核心任务包，所有任务包均已预写好完整输入/范围/验收样例：

| 任务包 | 文件 | 建议分工与选档 | 验收门槛 |
| --- | --- | --- | --- |
| **Packet A**：SQLite Store & 异常事件总线 | [STAGE1_PACKET_A_STORE_AND_STATE.md](tasks/STAGE1_PACKET_A_STORE_AND_STATE.md) | Codex（`medium`）实现 `src/agenttree/store/`；DSH（`high`）盲审并发写入、WAL、递归查询与事件一致性 | 并发事务测试 + 状态机非法迁移拦截测试全绿 |
| **Packet B**：Git Worktree & Merge Buffer 引擎 | [STAGE1_PACKET_B_WORKTREE_ENGINE.md](tasks/STAGE1_PACKET_B_WORKTREE_ENGINE.md) | Codex（`high`）实现 `src/agenttree/worktree/`；DSH（`high`）盲审越界写、文本冲突中止、回滚 savepoint 不变量 | 临时 Git 仓库集成测试：隔离、越界拦截、干净自动合入、冲突保洁、失败回滚全绿 |
| **Packet C**：进程树监管、Adapters 与 `atree` CLI | [STAGE1_PACKET_C_SUPERVISOR_ADAPTERS.md](tasks/STAGE1_PACKET_C_SUPERVISOR_ADAPTERS.md) | Codex（`high`）实现 `src/agenttree/supervisor/` 与 `cli.py`；Gemini 实测验证 Mock 树与真实 Codex/DSH 冒烟 | 用 Mock Adapter 零 Token 跑通「建树 → 异常升级 → 剪枝强杀无孤儿进程 → 逐级合并」端到端测试 |

> **自举反馈点 #1**：Stage 1 验收通过并打标签 `v0.1-kernel` 后，你在 `d:\agentTree` 中已经拥有可用的 `atree` CLI + Git Worktree 隔离 + Merge Buffer。进入 Stage 2 时，**直接用 `atree` 为前后端/测试分配独立 Worktree**，把真实开发过程作为 `v0.1-kernel` 的第一批实战压力测试！

### Stage 2：并行可视化 GUI 与入口 Agent 握手（用 Stage 1 的 `atree` 开发）
- **任务包**：[STAGE2_PACKET_GUI_AND_HANDSHAKE.md](tasks/STAGE2_PACKET_GUI_AND_HANDSHAKE.md)
- **分工**：
  - **Gemini（总负责人）**：主导 Web GUI（FastAPI + WebSocket + React Flow / 轻量前端）视觉布局、树画布、边剪枝交互、Worktree Diff 抽屉、人类审批闸门，并用浏览器实机截图验收。
  - **Codex（`medium`）**：补齐 FastAPI 控制接口与 WebSocket 断线重连/事件增量同步。
  - **DSH（独立 Worktree 写入）**：批量生成 API 契约测试、前端状态同步边界测试用例与文档。
- **薄 Skill 上线**：将 `skills-draft/agent-tree-root` 完善后通过 `SkillDesk` 导入 `~/.agents/skills/`。

> **自举反馈点 #2**：Stage 2 完成后，你在 GUI 中选择 `d:\agentTree`、指定 `Root = Antigravity`，再切回 Antigravity 自动握手开聊——**用 AgentTree 完整体（GUI + Runtime + 三模型）来开发 Stage 3**！

### Stage 3：异构额度调度、深度异常自愈与 Benchmark
- 在真实自举开发日志的基础上收集指标，跑对照组实验：
  1. **单 Agent** vs **扁平多 Agent** vs **AgentTree 树形隔离**；
  2. 量化三项核心假设：**Token 消耗（上下文隔离）**、**返工与冲突率（递归 Merge Buffer）**、**同等质量下的 Codex 订阅额度占比（异构调度）**。

---

## 3. Codex 额度恢复后的「一键开工指令」

等 Codex 额度恢复，你回到本工作区只需要对我说一句：
> 「Codex 额度恢复了，按 `BOOTSTRAP_PLAN.md` 用 `agent-team` 开始执行 Stage 1 Packet A（以及 B/C）」

我会严格按照 `agent-team` 协议：
1. 先汇报本轮分工、选档理由和验收样例；
2. 派 Codex 在规定文件范围实现并跑测试；
3. 隐去 Codex 自评，派 DSH 独立按 `PROTOCOL.md` 盲审反例；
4. 我亲自复核 diff 与测试结果，只将经证实的契约内缺陷交回修复，通过后再推进下一包。
