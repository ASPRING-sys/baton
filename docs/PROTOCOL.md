# AgentTree 协议与契约规范（v0.1 Frozen Baseline）

本规范是 Stage 1 编码和 `agent-team` 独立盲审（Codex 实现 vs DSH 反例审计）的**唯一裁决依据**。凡本规范未放开的边界，实现不得擅自放宽或缩小；需要变更契约时必须先升级文档并同步更新 `schemas/` 与 `src/agenttree/models.py`。

---

## 1. 核心标识符与命名约定

| 对象 | 格式 | 示例 |
| --- | --- | --- |
| Run ID | `run-<YYYYMMDD>-<6位小写十六进制>` | `run-20261224-a1b2c3` |
| Node ID | Root 固定 `root`；子节点为 `n-<slug>`（如 `n-a1`、`n-a1-1` 或 `n-<8位十六进制>`，正则 `^n-[a-z0-9][a-z0-9_-]{0,31}\Z`），全 Run 唯一 | `root`, `n-a1`, `n-a1-1` |
| Workspace 分支 | `atree/<run_id>/<node_id>/work` | `atree/run-20261224-a1b2c3/n-a1/work` |
| Merge Buffer 分支 | `atree/<run_id>/<node_id>/buffer`（仅非叶子节点按需创建） | `atree/run-20261224-a1b2c3/root/buffer` |
| Worktree 目录 | `<repo>/.agenttree/worktrees/<run_id>/<node_id>/work` 与 `.../buffer` | 隔离在 `.agenttree/` 下且被 `.git/info/exclude` 忽略 |

**分支隔离硬约束**：
1. 任何子 Agent 禁止直接检出或提交到 `main` / `master` 或基线分支。
2. 只有当 `root` 的 Merge Buffer 通过全部验收且获得人类确认（或显式启用自动合入策略）时，才允许向用户目标分支发起最终 merge/PR。

---

## 2. 节点状态机（Node Lifecycle）

节点状态枚举（`NodeStatus`）：

- `PENDING`：已创建契约，等待调度或前置依赖（`depends_on`）满足。
- `RUNNING`：正在执行（已绑定 Worktree 与进程/会话）。
- `WAITING_CHILDREN`：已派生子节点，等待子节点结果或 Merge Buffer 事件。
- `PAUSED`：已被 `PAUSE` 挂起（保留 Worktree 与现场，禁止新派生）。
- `ESCALATED`：已向上抛出未决异常（L1–L4），等待父节点或 Root 决策。
- `READY_TO_MERGE`：可写节点已成功退出并提交工作成果，等待合并。
- `MERGING`：正在将成果合入父节点 Merge Buffer 并运行自动验收。
- `COMPLETED`：自身产物已通过验证并成功合并入父节点 Merge Buffer（Root 节点完成即进入 `COMPLETED`）。
- `FAILED`：执行失败或验收未通过，等待父节点决定重试、`REPLAN` 或剪枝。
- `CANCELLED`：经由 `CANCEL` / `KILL` / `REPLAN` 终止（终态）。

### 合法迁移表（必须由 `state_machine.py` 强制校验）

| 当前状态 | 允许迁移到的目标状态 |
| --- | --- |
| `PENDING` | `RUNNING`, `PAUSED`, `CANCELLED` |
| `RUNNING` | `WAITING_CHILDREN`, `PAUSED`, `ESCALATED`, `READY_TO_MERGE`, `COMPLETED`, `FAILED`, `CANCELLED` |
| `WAITING_CHILDREN` | `RUNNING`, `PAUSED`, `ESCALATED`, `READY_TO_MERGE`, `FAILED`, `CANCELLED` |
| `PAUSED` | `RUNNING`, `WAITING_CHILDREN`, `CANCELLED` |
| `ESCALATED` | `RUNNING`, `WAITING_CHILDREN`, `PAUSED`, `FAILED`, `CANCELLED` |
| `READY_TO_MERGE` | `MERGING`, `RUNNING`, `WAITING_CHILDREN`, `PAUSED`, `ESCALATED`, `FAILED`, `CANCELLED` |
| `MERGING` | `COMPLETED`, `FAILED`, `ESCALATED`, `CANCELLED` |
| `FAILED` | `RUNNING`（仅当 `retry_count < max_retries` 或经 `REPLAN`）, `ESCALATED`, `CANCELLED` |
| `COMPLETED` | *(终态，禁止迁移)* |
| `CANCELLED` | *(终态，禁止迁移)* |

### 派生护栏（Spawn Invariants）
1. 只有处于 `RUNNING`、`WAITING_CHILDREN` 或 `READY_TO_MERGE` 的非叶节点可以派生子节点；处于 `PAUSED`、`ESCALATED`、`CANCELLED`、`COMPLETED`、`FAILED`、或已标记 `terminating=true` 的节点**严格禁止派生**。
2. `leaf` 角色节点或 `node.depth >= run.max_depth` 时，**严格禁止派生**。
3. 子节点的 `allowed_paths` 必须是父节点 `allowed_paths` 的子集（当父节点存在路径限制时），不允许子节点越权扩大写范围。

---

## 3. 分级异常上报协议（L0–L4 Escalation）

对应 Schema：[schemas/escalation.schema.json](../schemas/escalation.schema.json)

| 级别 | 名称 | 默认路由目标 | 运行时自动动作 |
| --- | --- | --- | --- |
| `L0` | `LOCAL_RECOVERABLE` | 节点本地自处理（仅记录事件） | 无 |
| `L1` | `TASK_BLOCKED` | 直接父节点 | 源节点转 `ESCALATED` |
| `L2` | `SUBTREE_DESIGN_FLAW` | 直接父节点（父无法解决则逐级上传至 LCA/Root） | 源节点转 `ESCALATED`，可选暂停同子树受影响兄弟 |
| `L3` | `GLOBAL_ARCH_FLAW` | 若源节点 `can_escalate_root=true` 则直达 `root`（同时抄送父路径）；否则逐级上报直接父节点 | 源节点转 `ESCALATED`；若开启人工闸门则通知 GUI |
| `L4` | `CRITICAL_SAFETY` | 强制直达 `root` + 人类闸门 | Runtime **立即自动 `PAUSE`** 受影响 `scope` 内的全部活跃节点 |

**核心约束**：
1. 越级上报（L3/L4 直达 `root`）**绝不赋予上报者跨子树写权限或控制权**。
2. 跨节点冲突（如 `n-a1` 与 `n-b2`）的默认裁决者为两者的最小公共祖先 `LCA(a, b)`。
3. 上报必须携带结构化字段：`source_node_id`, `severity`, `error_type`, `scope`, `summary`, `evidence_paths`, `local_resolution_failed`, `requested_action`。

---

## 4. 控制指令与剪枝协议（Control Signals）

| 指令 | 含义 | 对子树进程与 Worktree 的确定性要求 |
| --- | --- | --- |
| `PAUSE` | 挂起子树调度 | 标记 `PAUSED`，阻止新派生；运行中任务待当前原子步骤结束后挂起，保留 Worktree |
| `CANCEL` | 优雅递归终止 | 先自顶向下加锁 `terminating=true` 禁止新派生，再自底向上终止进程树并清理锁，保留可审计提交记录，置为 `CANCELLED` |
| `KILL` | 紧急强制终止 | 立即通过 OS 进程组 / Windows Job Object 强杀整棵子树，置为 `CANCELLED`，标记未提交现场为脏状态 |
| `REPLAN` | 保留有效成果并重规划 | 取消目标子树中未合并的活跃子节点，保留已成功合入 Merge Buffer 的安全提交，使父节点回到 `RUNNING` 重新拆解 |

---

## 5. 递归 Merge Buffer 与越界检查

只有 `READY_TO_MERGE` 节点可以发起合并。派发与合并都先获取父缓冲区文件锁，再获取 Run 文件锁。验收期间释放 Run 锁，保留缓冲区锁。开始前将父缓冲区 HEAD 和 `MERGING` 状态一起写入 SQLite。结束时在同一事务内记账、更新节点状态、删除待处理记录。

`resume` 只回滚已释放缓冲区锁的未完成合并，保留中断节点的工作文件和提交。回滚失败时保留记录并禁止最终合入。仅当 Root 处于 `RUNNING`、无活跃进程、所有子节点均为 `COMPLETED` 或 `CANCELLED`、无待处理合并或未解决的 L1–L4 事件时才允许 `finalize`。L0 仅记录事件。

每个子节点向父节点提交（`atree submit` / `atree merge`）必须依次通过四道确定性关卡：

1. **路径白名单检查（Scope Guard）**：对比 `git diff --name-only <base_commit>..<child_head>`，若存在不在 `allowed_paths` 内的文件改动（或命中 `forbidden_paths`），**直接拒绝合并**并返回 `SCOPE_VIOLATION` 诊断。
2. **洁净合并试探（Merge Trial）**：在父节点的 `Merge Buffer` Worktree 执行三方合并（禁止影响父节点自身 `Workspace` 与 `main`）。
   - 若有文本冲突，中止脏合并（保持 Merge Buffer 干净），返回冲突文件列表，唤醒父 Agent 处理。
3. **自动化验收（Verification Command）**：若契约指定了 `verify_cmd`，在 Merge Buffer 中执行验收命令。
   - 通过 → 正式提交 Merge Buffer，子节点转 `COMPLETED`（零父节点 Token 消耗）；
   - 失败 → 回退 Merge Buffer 到合并前 savepoint，子节点转 `FAILED` 并附带截断后的失败日志，交父节点决策。
4. **回滚语义**：若后续发现某已合入子节点存在严重缺陷，仅需在父节点 Merge Buffer 上回退对应 merge commit（或重置至该 merge 前的 savepoint commit）并重跑剩余子节点的验收。

---

## 6. 工作区握手协议（Workspace Handshake）

对应 Schema：[schemas/session_handshake.schema.json](../schemas/session_handshake.schema.json)

当用户在并行 GUI 中选定目标仓库与总负责人并启动 Run 时，Runtime 在目标仓库写入：
`<target_repo>/.agenttree/active_session.json`

关键字段：
- `schema_version`: `"0.1"`
- `run_id`: 当前 Run 标识
- `repo_root`: 规范化后的目标仓库绝对路径
- `base_branch`: 起始基线分支与 `base_commit`
- `root_agent`: `"antigravity" | "codex" | "dsh" | "human"`
- `runtime_url`: 本地控制平面地址（如 `http://127.0.0.1:18731`）
- `db_path`: SQLite 状态库路径
- `policy`: `{ max_depth, max_parallel_codex, human_gate_levels: ["L3", "L4"] }`

**安全要求**：写入前必须确保 `.agenttree/` 已出现在目标仓库的 `.git/info/exclude` 中，防止任何 Agent 的 `git add .` 误将运行态文件提交进 Git 历史。

---

## 7. 零额外额度消耗的效率量度（Passive Efficiency Telemetry）

为回答「随着工作流迭代，Token 效率是否变高、同等任务消耗额度是否变少」且**不消耗用户真实额度跑测试**，Runtime 在日常运行中被动采集并计算以下指标（详见 `src/agenttree/metrics.py`）：

1. **实测运营指标（Measured）**：
   - `total_attempts` / `accepted_attempts` / `rework_attempts`（失败/取消/回滚次数）
   - `prompt_bytes` / `context_bytes` / `output_bytes` 及供应商回传的真实 Token（缺失时用确定性字节估算并明确标注 `measured_token_coverage`）
   - **有效 Token 占比（`useful_token_ratio`）** = `accepted_tokens / total_tokens`（`total_tokens == 0` 时返回 `null`，不得虚报 1.0）
   - **上下文隔离率（`context_isolation_ratio`）** = `1 - avg(non_root_node_context_bytes / repo_code_bytes)`（仅统计非 Root 子节点，不截断负值以便暴露上下文膨胀）
   - **一次通过自动合并率（`first_pass_auto_merge_rate`）** = `first_pass_auto_merged_count / total_terminal_non_root_attempts`（分母包含 `ACCEPTED`、`FAILED`、`ROLLED_BACK`，防止剔除失败尝试导致虚高）
   - **低成本卸载率（`dsh_offload_ratio`）** = 由 DSH 完成并验收的子任务占比
2. **等价额度估算与反事实基线（Estimated Counterfactual，零额外调用）**：
   - 使用可配置模型×档位权重（默认 `dsh:low=0.3`, `dsh:high=1.0`, `antigravity=4.0`, `codex:medium=5.0`, `codex:high=10.0`）汇总真实树运行总成本（含协调与返工开销），对比「同一批验收子任务若全由 `codex:high` 加载全仓上下文串行执行」的反事实基线，按 `workflow_version` 输出趋势曲线。
