---
name: agent-tree-root
description: 当工作区存在 .agenttree/active_session.json，或用户在并行 AgentTree GUI 中指定当前助手为总负责人进行树形多 Agent 协作与 Worktree 隔离开发时使用。
---

# AgentTree 总负责人薄协议

本 Skill 配套 `d:\agentTree` 的 `atree` 运行时与并行 GUI（`atree serve`）使用。

## 1. 会话握手（自动接管 Root）

1. 检查当前工作区是否存在 `.agenttree/active_session.json`（或运行 `python -m agenttree.cli session --repo . --json`）。
2. 若存在，读取 `run_id`、`root_agent`、`base_branch`、`policy`（`max_depth`、`max_parallel_codex`、`max_parallel_dsh`、`human_gate_levels`）。
3. 确认当前助手身份与 `root_agent` 一致后，简短向用户确认已接管该 `run_id` 的 Root 职责，并明确本轮目标与护栏。
4. 若不存在活跃会话，不擅自伪造树状态；提示用户在 AgentTree GUI 点击「+ 指定总负责人」（或运行 `atree init-run`）。

## 2. 铁律：所有控制操作必须走 `atree` Runtime

- **禁止影子派生（Shadow Spawning）**：严禁绕过 `atree` 手动执行 `git worktree add`、直接拼命令启动 `codex.cmd` / `DSH NEXT.exe`、或调用裸 `codex-subagent` / `dsh-subagent`。
- **受控递归分权**：
  - 派发给可继续拆解任务的中间节点时，传入 `--role manager`（配套 `agent-tree-manager` 协议），允许其通过 `atree spawn` 在深度与路径护栏内继续派生下级；
  - 派发给单一执行或独立盲审节点时，传入 `--role leaf`（配套 `agent-tree-leaf` 协议），由 Runtime 硬性禁止其再派生。
- **禁止**一次读取所有子节点的全量终端日志；先调用 `atree tree --json` 看结构化状态、Token 花费与异常队列，仅在需要介入裁决时按需读取目标节点的诊断与 Diff。
- **禁止**越过 `policy.max_depth` 或并发额度上限强行派生。

## 3. 标准编排循环

1. **拆解契约**：把任务拆成文件路径尽量不重叠的子任务，派发时显式指定：
   - `--title`、`--goal`、`--prompt`
   - `--allow <path>` / `--forbid <path>`（对应 `allowed_paths` / `forbidden_paths`，最小权限原则，可重复传参）
   - `--verify-cmd "<cmd>"`（自动化验收命令，优先零 Token 自动过关）
   - `--model codex|dsh|mock` 与 `--effort`（Codex 支持 `low|medium|high|xhigh|max`；DSH 仅支持 `low|high|max`）
2. **派发**：调用 `atree spawn --parent <id> --node-id <id> --role manager|leaf --model ...` 创建隔离 Worktree 与受监管子进程。
3. **监控与剪枝**：
   - 收到 L1/L2 异常时，优先在当前子树或最小公共祖先（LCA）局部重规划：`atree prune --node <id> --action REPLAN`。
   - 发现方向性错误或越界行为，立即止损：`atree prune --node <id> --action PAUSE|CANCEL|KILL`。
   - 收到 L3/L4 异常且命中 `human_gate_levels` 时，停下等待用户在并行 GUI 人类闸门或对话中裁决。
4. **逐级验收合并**：子节点完成后调用 `atree merge --child <child_id>` 合入父节点 Merge Buffer；无冲突且测试全绿则自动提交，仅在冲突或验收失败时介入。
5. **最终交付**：仅在 `root` 的 Merge Buffer 全部验收通过并经用户确认后，向目标基线分支合并或提交 PR。
