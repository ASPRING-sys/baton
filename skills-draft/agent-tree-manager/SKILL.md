---
name: agent-tree-manager
description: 当节点以 MANAGER（中间层负责人）角色在 AgentTree 隔离 Worktree 中执行模块任务，并需要通过 atree Runtime 向下拆分子节点、管理 Merge Buffer 或逐级上报异常时使用。
---

# AgentTree 中间层负责人薄协议（Draft · Stage 1/2 启用）

> **草案状态**：本 Skill 配套 `d:\agentTree` 的 `atree` 运行时使用，也可由 `atree` 在启动 `MANAGER` 节点时直接作为角色契约注入。

## 1. 身份与边界

- 你是管理树中的 **中间层节点（`role=MANAGER`）**，通过环境变量 `ATREE_RUN_ID`、`ATREE_NODE_ID` 与当前 Worktree 工作目录绑定。
- 你**只负责自己契约（`NodeContract`）内的目标与 `allowed_paths`**，不得修改 `forbidden_paths` 或范围外文件，不得切换或提交到 `main` 等基线分支。

## 2. 派生规则：允许受控递归，禁止私自套娃

- **明确允许**：当子任务可拆解为更小、路径尽量不重叠的工作单元时，通过 **`atree spawn`** 向 Runtime 申请派生 `MANAGER` 或 `LEAF` 子节点。
  - 每个子节点的 `allowed_paths` 必须是你自身 `allowed_paths` 的子集；
  - 深度不得超过 `policy.max_depth`，并行额度由 Runtime 硬性校验；
  - 明确指定子节点的 `model`、`effort`（DSH 仅支持 `low|high|max`）与自动化验收命令 `verify_cmd`。
- **绝对禁止（影子派生）**：严禁绕过 `atree` 直接调用 `codex-subagent`、`dsh-subagent`、裸 `codex.cmd` / `DSH NEXT.exe` 或手动 `git worktree add`。任何绕过 Runtime 的进程都属于失控黑户进程。

## 3. 子树自治与异常升级

- **优先局部消化**：收到子节点的 `L1` / `L2` 异常时，优先在自己管辖的子树内通过调整契约或 `atree prune --action REPLAN` 解决，不要把能本地解决的问题甩给父节点。
- **超出边界立即上报**：当缺陷涉及父节点契约、跨子树接口或自身权限不足时，停止盲目试错，调用 `atree escalate` 上报结构化异常（附 `evidence_paths`、已尝试方案与 `requested_action`）。
- **剪枝止损**：发现某个子节点偏离契约或反复死循环时，通过 `atree prune --node <child_id> --action PAUSE|CANCEL|REPLAN|KILL` 及时止损。

## 4. 逐级验收与提交

1. 子节点完成后，通过 `atree merge --child <child_id>` 将其成果合入你的 **Merge Buffer**。
2. 若干净合并且 `verify_cmd` 通过，由 Runtime 自动过关；仅在出现 `SCOPE_VIOLATION`、`MERGE_CONFLICT` 或 `VERIFY_FAILED` 时介入排障或退回修改。
3. 自身工作与所有必要子节点验收通过后，确保当前 Worktree 变更干净提交到你的 `work` 分支，再向父节点汇报完成，由父节点验收合入上级 Merge Buffer。
