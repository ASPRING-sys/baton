> 历史任务包，仅记录初期实现。当前约定见[运行协议](../PROTOCOL.md)。

# Stage 1 · Packet B：Git Worktree 与递归 Merge Buffer 引擎

- **所属阶段**：Stage 1（Bootstrap Kernel）
- **推荐 `agent-team` 分工与选档**：
  - **Codex（`high`，`workspace-write` 限本包目录）**：实现 `GitWorktreeManager` 及临时 Git 仓库端到端测试（涉及 Git 分支、合并冲突、回滚 savepoint 与 Windows 路径/文件锁细节）。
  - **DSH（`high`，只读盲审，不附 Codex 自评）**：按 `docs/PROTOCOL.md` 第 1、5 节审查越界写拦截、冲突后 Merge Buffer 洁净性、重命名/删除文件绕过路径白名单漏洞、以及回滚后状态一致性。
  - **Gemini（总负责人）**：在 Windows 真机运行完整 Git 集成测试并核查无残留 worktree/分支污染。

---

## 1. 文件范围约束

- **允许创建/修改**：
  - `src/agenttree/worktree/git_manager.py`
  - `src/agenttree/worktree/__init__.py`（仅导出实现类，保持 `WorktreeManager` Protocol 与 `WorktreeInfo`/`MergeResult` 兼容）
  - `tests/test_worktree_manager.py`
- **禁止修改**：
  - `src/agenttree/models.py`、`src/agenttree/state_machine.py`、`src/agenttree/store/*`

---

## 2. 核心契约要求

1. **命名与隔离硬约束**（见 `docs/PROTOCOL.md` 第 1 节）：
   - 分支名严格使用 `atree/<run_id>/<node_id>/work` 与 `atree/<run_id>/<node_id>/buffer`。
   - 目录严格位于 `<repo>/.agenttree/worktrees/<run_id>/<node_id>/work` 与 `.../buffer`，创建前必须调用 `ensure_git_exclude(repo_root)`。
   - **任何操作禁止 checkout 或提交到用户基线分支（如 `main`）**。
2. **四道合并关卡**（见 `docs/PROTOCOL.md` 第 5 节）：
   - **Scope Guard**：合并前对比 `git diff --name-only <child_base_commit>..<child_branch>`（包含重命名源与目标路径 `-M` / `--name-status`），调用 `state_machine.check_changed_files_in_scope`。命中越界文件立即返回 `MergeResult(status="SCOPE_VIOLATION", violating_files=...)`，不污染 Merge Buffer。
   - **Savepoint**：合并前记录父节点 Merge Buffer 的 `HEAD` 为 `savepoint_commit`。
   - **Merge Trial**：在父节点 Merge Buffer 执行 `git merge --no-ff --no-edit <child_branch>`。若发生文本冲突，收集冲突文件后必须立即执行 `git merge --abort`（确保 Buffer 工作区恢复洁净），返回 `MergeResult(status="MERGE_CONFLICT", savepoint_commit=..., conflict_files=...)`。
   - **Verification**：若 `contract.verify_cmd` 非空，在 Merge Buffer 目录内执行验收命令；若退出码非 0，自动回滚 Merge Buffer 到 `savepoint_commit`（`git reset --hard <savepoint_commit>` + `git clean -fd`），返回 `MergeResult(status="VERIFY_FAILED", ...)` 并附截断输出尾。
3. **只读 Diff 摘要接口**：
   - 提供 `get_worktree_stats(worktree_path, base_ref)` 返回改动文件数、增删行数与是否存在未提交变更。

---

## 3. 明确不做的事

- 不操作 SQLite（由上层编排器组合 Store 与 WorktreeManager）。
- 不启动模型进程。

---

## 4. 可执行验收样例（均在 `tmp_path` 独立 Git 仓库执行）

1. **隔离性**：为 `n-a`、`n-b` 分别建 Worktree 改动文件，主仓库 `main` 保持完全干净且 `HEAD` 不变。
2. **越界拦截**：`allowed_paths=["src/a/"]` 的节点修改了 `src/b/x.py`（或把文件重命名到白名单外），合入被拦截并返回 `SCOPE_VIOLATION`，Merge Buffer `HEAD` 不变。
3. **干净自动合入**：两个不冲突子节点依次合入 `root/buffer`，且 `verify_cmd` 通过，均返回 `MERGED` 并产生两个 merge commit。
4. **冲突保洁**：两个子节点修改同一行，第二个合并返回 `MERGE_CONFLICT` 且包含冲突文件名，同时 Merge Buffer 工作区 `git status --porcelain` 为空（无残留冲突标记）。
5. **验收失败回滚**：`verify_cmd` 返回非 0 时返回 `VERIFY_FAILED`，且 Merge Buffer `HEAD` 精确回退到 `savepoint_commit`。
6. `pytest tests/test_worktree_manager.py -v` 全绿。
