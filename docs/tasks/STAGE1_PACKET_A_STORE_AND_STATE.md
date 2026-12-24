# Stage 1 · Packet A：SQLite TreeStore 与审计事件总线

- **所属阶段**：Stage 1（Bootstrap Kernel，可与 Packet B 逻辑独立；在未启用 Worktree 前按单写者顺序先做 A 再做 B，或由 Gemini 分开验收）
- **推荐 `agent-team` 分工与选档**：
  - **Codex（`medium`，`workspace-write` 限本包目录）**：实现 `SQLiteTreeStore` 及单元测试。
  - **DSH（`high`，只读盲审，不附 Codex 自评）**：按 `docs/PROTOCOL.md` 与 `src/agenttree/state_machine.py` 审计事务原子性、WAL 并发、状态迁移竞态与 `terminating` 派生锁边界。
  - **Gemini（总负责人）**：执行测试、检查 diff、裁决 DSH 报出的契约内缺陷。

---

## 1. 文件范围约束

- **允许创建/修改**：
  - `src/agenttree/store/sqlite_store.py`
  - `src/agenttree/store/__init__.py`（仅导出实现类，不破坏 `TreeStore` Protocol 签名）
  - `tests/test_sqlite_store.py`
- **禁止修改**：
  - `src/agenttree/models.py`、`src/agenttree/state_machine.py`、`schemas/*`、`docs/PROTOCOL.md`

---

## 2. 核心契约要求

1. **SQLite 模式与原子性**：
   - 启用 `PRAGMA journal_mode=WAL`、`PRAGMA foreign_keys=ON`、`PRAGMA busy_timeout=5000`。
   - 至少包含 `runs`、`nodes`、`events`（状态变更/异常/控制指令审计日志）、`merges` 四张表。
2. **所有写入必须经由 `state_machine.py` 校验**：
   - `add_child_node`：在写事务内读取父节点与 Run Policy，调用 `validate_spawn`；若父节点 `terminating=True` 或状态非法或超深或路径越界，必须抛异常回滚，不得落库。
   - `transition_node`：在写事务内读取当前状态，调用 `can_transition`；非法迁移直接报错，成功则原子更新 `nodes` 并追加 `events`。
   - `record_escalation`：调用 `route_escalation` 计算 `routed_target_id`、`cc_node_ids`、`pause_node_ids`；若为 L4（`pause_node_ids` 非空），在同一事务内把对应活跃节点置为 `PAUSED` 并写审计事件。
   - `apply_control_action`：调用 `compute_prune_plan`；对 `CANCEL`/`KILL` 先自顶向下写 `terminating=1`，再按 `affected_bottom_up` 更新状态并落审计事件；对 `REPLAN` 保持 `target_node_id` 存活回到 `RUNNING` 且不改动 `COMPLETED` 子节点。
3. **增量事件查询（服务 Stage 2 WebSocket GUI）**：
   - 提供 `list_events(run_id, after_seq=0, limit=200)` 返回严格递增 `seq` 的事件流。

---

## 3. 明确不做的事

- 不实现 FastAPI HTTP/WebSocket 服务（留给 Stage 2）。
- 不调用 `git` 或启动子进程。

---

## 4. 可执行验收样例

1. 创建 Run 后，非法迁移 `COMPLETED -> RUNNING` 被拒绝且原状态不变。
2. `apply_control_action(..., CANCEL)` 执行后，被取消子树节点均标为 `terminating=True` 且后续 `add_child_node` 被原子拒绝。
3. 并发线程同时对同一父节点执行 `CANCEL` 与 `add_child_node`，不会出现「父节点已 `CANCELLED` 但新子节点处于 `PENDING/RUNNING`」的孤儿态。
4. L4 异常落库时，同一事务内 `scope` 中活跃节点自动变 `PAUSED`，已 `COMPLETED` 节点保持 `COMPLETED`。
5. `pytest tests/test_sqlite_store.py -v` 全绿。
