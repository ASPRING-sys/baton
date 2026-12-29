> 历史任务包，仅记录初期实现。当前约定见[运行协议](../PROTOCOL.md)。

# Stage 1 · Packet C：Windows 进程树监管、异构 Adapters 与 `atree` CLI 闭环

- **所属阶段**：Stage 1（Bootstrap Kernel，依赖 Packet A 与 Packet B 完成）
- **推荐 `agent-team` 分工与选档**：
  - **Codex（`high`，`workspace-write` 限本包目录）**：实现 Windows Job Object 进程树管理、Mock/Codex/DSH 三个 Adapter、核心编排器与 `atree` CLI 完整命令。
  - **DSH（`high`，只读盲审）**：审查剪枝防孤儿进程/防濒死派生竞态、Codex 5 项环境变量清理是否完整、DSH `effort` 档位与写权限边界。
  - **Gemini（总负责人）**：端到端运行 Mock 树全链路验收，并在用户授权后执行一次真实 Codex / DSH 冒烟验证。

---

## 1. 文件范围约束

- **允许创建/修改**：
  - `src/agenttree/supervisor/job_windows.py`（Windows Job Object `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 封装，非 Windows 优雅回退进程组）
  - `src/agenttree/supervisor/adapters.py`（`MockAdapter`、`CodexAdapter`、`DshAdapter`）
  - `src/agenttree/supervisor/runner.py`（组合 `TreeStore` + `WorktreeManager` + `ProcessSupervisor`）
  - `src/agenttree/supervisor/__init__.py`
  - `src/agenttree/cli.py`（实现 `init-run`, `spawn`, `tree`, `escalate`, `merge`, `prune`）
  - `tests/test_supervisor_and_cli.py`
- **禁止修改**：
  - `src/agenttree/models.py`、`src/agenttree/state_machine.py`

---

## 2. 核心契约要求

1. **严格复用 `~/.agents/skills/` 已验证的本机启动参数**：
   - **CodexAdapter**：启动 `$env:APPDATA\npm\codex.cmd exec -c approval_policy="never" -c model_reasoning_effort=<effort> --ephemeral -s <read-only|workspace-write> -`，并且**必须清理以下 5 项环境变量**（参考 `~/.agents/skills/codex-subagent/SKILL.md`）：
     - `CODEX_APP_RUNTIME_CLI_PATH`
     - `CODEX_WINDOWS_REGISTERED_CORE`
     - `CODEX_APP_TOOLS_PIPE_PATH`
     - `CODEX_POWERSHELL_PATH`
     - `CODEX_INTERNAL_ORIGINATOR_OVERRIDE`
   - **DshAdapter**：设置 `ELECTRON_RUN_AS_NODE=1`，调用 `D:\DSH\DSH NEXT\DSH NEXT.exe` + `...\@deepseek-ai\dsh\lib\bin.js --profile headless --patch <account-low|account|account-max.yml>`；默认 `--permission-mode read-only`，仅当契约明确声明 `write_mode=worktree-write` 且节点处于独立 Worktree 时放开工作区写入；**禁止把 stderr 推理/凭据日志回显到结构化输出**。
   - **MockAdapter**：启动纯 Python 仿真脚本（支持参数化：正常改文件提交、越界写、制造合并冲突、休眠以便测试剪枝、触发 L2/L3/L4 异常、以及刻意派生子进程以验证 Job Object 强杀无孤儿）。
2. **确定性剪枝（防孤儿进程）**：
   - Windows 下每个节点进程归入独立或嵌套 Job Object；执行 `CANCEL` / `KILL` 时先写库锁住 `terminating=True`，再自底向上终止进程树，确认连孙子进程一起退出。
3. **`atree` CLI 输出契约**：
   - 所有命令支持 `--json` 输出紧凑机器可读 JSON（供入口 Agent 低 Token 消费，如 `atree tree --json`）。

---

## 3. 明确不做的事

- 不在自动化测试中调用真实付费模型（单元测试全程使用 `MockAdapter`，零 Token 消耗）。
- 不自动 `git push` 或修改用户全局 `~/.agents/` 目录。

---

## 4. 端到端验收样例（自举反馈点 #1 门槛）

1. **零 Token 完整树闭环**：`atree init-run` → `atree spawn` 两个 Mock 子节点 → 自动在各自 Worktree 提交 → `atree merge` 自动通过验收并合入 `root/buffer` → `main` 零污染。
2. **剪枝无孤儿验证**：启动会派生子进程的 Mock 节点，执行 `atree prune --node n-a --action KILL`，确认父子 OS 进程在 2 秒内全部退出且状态为 `CANCELLED`。
3. **异常分级闭环**：Mock 节点触发 L3（有/无 `can_escalate_root`）与 L4，`atree tree --json` 准确反映路由目标与自动 `PAUSED` 节点。
4. 验收通过后打 Git Tag `v0.1-kernel`，**Stage 2 正式使用 `atree` 的 Worktree 隔离机制展开自举开发**。
