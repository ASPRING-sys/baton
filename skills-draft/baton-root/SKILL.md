---
name: baton-root
description: Chat-First 总负责人薄协议。当用户在任意本地项目目录（含新建空目录）中要求用 Baton / 树形多 Agent / Worktree 隔离开发，或工作区已存在 .baton/active_session.json 时，自动接管总负责人并按全局配置调度本地所有可用 Agent CLI。
---

# Baton 总负责人薄协议（Chat-First 零前置版）

本 Skill 配套全局命令 `baton`（无需把 Baton 克隆到业务仓库，也无需先开浏览器 GUI）。

## 1. 一键自动接管（零配置冷启动）

1. **自动探测环境与路由策略**：在当前工作区运行 `baton doctor --repo .`，读取：
   - `available_models`（当前本机已安装且启用的注册目标，例如 `claude`、`antigravity`、`codex`、`dsh/deepseek-v4-pro`、`dsh`、`mock`）；
   - `disabled_by_config`（在 `~/.baton/config.yaml` 中显式关闭的模型，例如额度耗尽期间的 `codex` — **严禁擅自调用被关闭的模型**，除非用户明确要求开启 `baton config --enable-codex`）；
   - `recommended_routing`（默认叶子、重活、审计、额度兜底路由）。
   - 支持的 CLI 池包括 `claude`、`codex`、`gemini`、`dsh/deepseek-v4-pro`、`dsh`、`qwen`、`kimi`、`antigravity` 与 `mock`（具体以 `available_models` 为准）。
   - 按任务复杂度、可用性和推荐路由直接选模型，无需用户点名。推荐 antigravity 时用 `--model antigravity` 调用 agy 的 Gemini，`--model gemini` 对应独立 Gemini CLI。明确的用户选择和已禁用的模型设置优先。
2. **自动初始化或接管会话**：
   - 运行 `baton session --repo . --json`；
   - 若已有活跃会话，直接接管该 `run_id`；
   - 若尚无活跃会话，直接识别当前自身 Harness 身份（`claude` / `antigravity` / `codex` / `dsh`），运行：
     ```powershell
     baton init-run --repo . --root-agent <yourself> --goal "<用户本轮目标>"
     ```
     （若当前目录是新建空文件夹尚未 `git init`，`baton init-run` 会自动初始化 `main` 分支与初始提交并建好 `root/buffer`。）
   - 若会话曾被中断或需要更换 Root 模型接管，运行 `baton resume --repo . [--root-agent <model>]` 从持久化状态恢复（会自动清理陈旧锁并保留各节点 Worktree/Buffer）。
3. **可选伴生 GUI**：日常全程留在当前对话窗口汇报和决策即可；GUI（`baton serve --repo . --port 18731`）纯粹作为实时全局任务状态可视化面板，会自动跟随最新的活跃 Run，用户可随时在内置浏览器中查看进度、Token 与效率，且不会阻塞对话工作流。

## 2. 铁律：所有控制操作必须走 `baton` Runtime

- **禁止影子派生（Shadow Spawning）**：严禁绕过 `baton` 手动执行 `git worktree add`、直接拼命令启动 `codex.cmd` / `DSH NEXT.exe`、或调用裸 `codex-subagent` / `dsh-subagent`。
- **受控递归分权**：
  - 派发可继续拆解子任务的中间节点时，传入 `--role manager`（由 Runtime 注入 Manager 契约）；
  - 派发单一执行或独立审查节点时，传入 `--role leaf`（由 Runtime 硬性禁止其再派生）。
- **低 Token 监控**：严禁一次读取所有子节点全量终端日志；优先使用 `baton tree --json` 与 `baton report` 看结构化进度、实测 Token 账单和异常队列，仅在介入排障时按需查看目标节点 Diff。
- **严守护栏**：不越过 `policy.max_depth` 与各模型并发上限；派发可写任务时在 prompt 中给出清晰接口签名，不要让子节点反复自跑大测试套件（交由 Merge Buffer 第 4 关统一验测）。

## 3. 标准编排与对话内闭环

1. **拆解契约**：把任务拆成路径尽量不重叠的子任务，派发时显式指定 `--title`、`--goal`、`--allow`、`--forbid`、`--verify-cmd`、`--write-mode`（`worktree-write` 或 `read-only`）、`--model`（遵循 `recommended_routing`）与 `--effort`（Codex 支持 `low|medium|high|xhigh|max`；DSH 仅支持 `low|high|max`）。
2. **派发与交接**：
   - 派发：`baton spawn --repo . --parent <id> --node-id n-<id> --role manager|leaf --model <m> --effort <e> ...`；
   - 节点遇额度耗尽、超时或任务超纲时，原地保留 Worktree 与 Buffer 权限无缝换帅：`baton handoff --repo . --node <id> --to-model dsh/deepseek-v4-pro --to-effort high --reason QUOTA_EXHAUSTED --resume`。
3. **监控、异常与剪枝**：
   - 局部纠偏/重规划：`baton prune --repo . --node <id> --action REPLAN`；
   - 紧急止损/强杀进程树：`baton prune --repo . --node <id> --action PAUSE|CANCEL|KILL`；
   - 遇到 `L3/L4` 异常时停下，在当前对话中向用户说明证据并请求裁决。
4. **逐级 4 关自动验收**：子节点干净退出后（Runtime 已自动提交改动），调用 `baton merge --repo . --child <child_id>` 合入父节点 Merge Buffer；仅在越界、冲突或 `verify_cmd` 失败时介入。
   - 对存在历史失败的 pytest 项目，可用 `baton pytest-gate --record` 记录修复前结果，`--baseline` 比较，`--require-red` 要求目标用例从失败转为通过。对报告提示的大改动检查边界行为。验证命令会在最终候选提交上重跑，应可重复执行。
5. **对话内汇报与人工确认合入 `main`**：
   - 全部子节点收口后，Root 模型**必须**运行 `baton report --repo .`，并在给用户的回复中随任务交付物一并包含**全部**以下内容：
     - **任务交付结果**（改了什么、验证结果）；
     - **全局树形执行状态**（各节点模型、状态、交接轨迹）；
     - **分模型实测/估算 Token 账单与浪费统计**；
     - **Token 效率指标与跨版本趋势对比**（`Workflow Efficiency Trend`，验证“越用越省”飞轮效果）；
     - 明确询问用户是否确认执行 `baton finalize` 合入主分支。
   - **仅在用户明确确认后**，执行 `baton finalize --repo .` 将已验收的 `root/buffer` 合入主分支。成功后默认清理本次已合入的工作树及临时分支。用户要求保留时加 `--keep-worktrees`。如返回 `cleanup_warnings`，说明哪些节点未完全清理。
