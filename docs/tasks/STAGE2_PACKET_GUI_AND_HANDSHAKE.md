# Stage 2 · 并行树形事务 GUI、本地 Daemon 与入口 Agent 无感握手

- **所属阶段**：Stage 2（**首次自举阶段**：使用 Stage 1 的 `atree` 为后端 API、Web GUI、测试分配独立 Worktree 并通过 Merge Buffer 验收合入）
- **推荐 `agent-team` 分工与选档**：
  - **Gemini（总负责人）**：主导 Web GUI 交互设计、画布视觉体验、浏览器实机截图验收与薄 Skill 定稿。
  - **Codex（`medium`，独立 Worktree）**：实现 FastAPI REST + WebSocket 实时事件推送、断线增量补发、Diff/日志只读接口。
  - **DSH（`low`/`high`，独立叶子 Worktree）**：批量编写 FastAPI 接口契约测试、WebSocket 状态重放边界测试与使用文档。

---

## 1. 核心目标

让用户实现完整工作流：
1. 打开 **AgentTree 并行 GUI**（`atree serve` 启动本地 FastAPI + 静态 Web UI）；
2. 选择目标 Git 仓库、指定总负责人（`Antigravity` / `Codex` / `DSH`）、配置护栏（`max_depth`、`max_parallel_codex`、`human_gate_levels`）并点击 **Start Run**；
3. GUI 自动写入 `.agenttree/active_session.json`（握手文件）；用户进入 Antigravity 开启会话，薄 Skill `agent-tree-root` 自动发现并接管 Root；
4. 全程在并行 GUI 中实时监控树结构、Worktree 状态与 Diff，并随时点击边上的剪刀执行剪枝，或在 L3/L4 人类闸门弹窗中审批。

---

## 2. 模块与接口范围

- **后端 (`src/agenttree/server/`)**：
  - `POST /api/runs`（创建 Run + 写 `.agenttree/active_session.json`）
  - `GET /api/runs/{run_id}/tree`（返回节点树、Worktree 改动统计与可合并性预警）
  - `GET /api/runs/{run_id}/nodes/{node_id}/diff`（返回截断安全的 Worktree Diff 与日志尾）
  - `POST /api/runs/{run_id}/nodes/{node_id}/control`（下发 `PAUSE` / `CANCEL` / `REPLAN` / `KILL`）
  - `POST /api/runs/{run_id}/escalations/{event_id}/resolve`（人类闸门决策：放行 / 降级 / 剪枝）
  - `WS /ws/runs/{run_id}?after_seq=N`（基于 SQLite `events.seq` 实时推送）
- **前端 (`web/`)**：
  - 交互式树画布（支持缩放/拖拽、节点状态灯、模型+effort 徽章、分支与 `+add -del` 统计）；
  - 边健康度着色（绿：可干净合并 / 黄：兄弟文件重叠预警 / 红：L2–L4 异常）+ 悬停剪刀菜单；
  - 右侧抽屉（Diff 预览、日志尾、契约详情、一键打开 Worktree 目录）；
  - 顶部栏（Run 选择、总负责人状态、额度/并行数统计、异常收件箱）。
- **薄 Skill 上线**：
  - 完善 `skills-draft/agent-tree-root/SKILL.md` 并由用户通过 `SkillDesk` 导入 `~/.agents/skills/`。

---

## 3. 验收门槛（自举反馈点 #2）

1. 浏览器实机打开 GUI，使用 `MockAdapter` 演练「Start Run → 实时长出 3 层树 → 兄弟文件冲突标黄 → 点击边剪刀执行 `CANCEL` 与 `REPLAN` → L4 弹窗人工审批」全流程无报错。
2. 在真实仓库中通过 GUI 指定 `Antigravity` 为 Root，新开 Antigravity 会话验证自动读取 `.agenttree/active_session.json` 成功接管。
3. 验收通过后打标签 `v0.2-gui`，进入 Stage 3 完全体自举。
