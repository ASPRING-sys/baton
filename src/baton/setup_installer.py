"""Install the packaged `baton-root` skill into local agent harness skill roots.

The packaged content is fully self-contained and contains zero machine-specific
paths so it can be installed on any user's machine via `baton setup`.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

from baton.registry import default_target

PACKAGED_ROOT_SKILL_MD: str = """---
name: baton-root
description: Chat-First 总负责人薄协议。当用户在任意本地项目目录（含新建空目录）中要求用 Baton / 树形多 Agent / Worktree 隔离开发，或工作区已存在 .baton/active_session.json 时，自动接管总负责人并按全局配置调度本地所有可用 Agent CLI。
---

# Baton 总负责人薄协议（Chat-First 零前置版）

本 Skill 配套全局命令 `baton`（无需把 Baton 克隆到业务仓库，也无需先开浏览器 GUI）。

## 1. 一键自动接管（零配置冷启动）

1. **自动探测环境与路由策略**：在当前工作区运行 `baton doctor --repo .`，读取：
   - `available_models`（当前本机已安装且启用的注册目标，例如 `dsh`、`{heavy_target}`、`codex`、`claude`、`qwen`、`kimi`、`gemini`、`mock`）；
   - `disabled_by_config`（在 `~/.baton/config.yaml` 中显式关闭的模型，例如额度耗尽期间的 `codex` 或 `claude` — **严禁擅自调用被关闭的模型**，除非用户明确要求通过 `baton config --enable-codex` / `--enable-claude` 开启）；
   - `recommended_routing`（默认叶子、重活、审计、额度兜底路由）。
   - 按任务复杂度、可用性和推荐路由直接选模型，无需用户点名。推荐 antigravity 时用 `--model antigravity` 调用 agy 的 Gemini（agy Gemini 即 antigravity），`--model gemini` 对应独立 Gemini CLI。明确的用户选择和已禁用的模型设置优先。
2. **自动初始化或接管会话**：
   - 运行 `baton session --repo . --json`；
   - 若已有活跃会话，先用 `baton tree --repo .` 与 `baton report --repo .` 查看运行状态；继续前必须用当前实际接入的 Harness 身份与运行记录的 `root_agent` 比对。若用户要求切换 Root 模型，先执行 `baton resume --repo . --run-id <id> --root-agent <actual_cli> --expect-root <previous_cli>` 再继续，随后用 `baton tree` 与 `baton report` 跟踪恢复后的运行；
   - 若尚无活跃会话，直接识别当前自身 Harness 身份（`antigravity` / `claude` / `codex` / `dsh` / `qwen` / `kimi` / `gemini`），运行：
     ```powershell
     baton init-run --repo . --root-agent <yourself> --goal "<用户本轮目标>"
     ```
     （若当前目录是新建空文件夹尚未 `git init`，`baton init-run` 会自动初始化 `main` 分支与初始提交并建好 `root/buffer`。）
3. **自主续跑（仅在用户明确要求无人值守/自动续跑时启用）**：
   - 若一开始就要无人值守，优先在上述 init-run 命令附加 `--daemon`（非 Codex 另传真实宿主 `--host-pid`）。仅绑定失败时重试 daemon start，不要重复 init-run。
   - 执行 `baton init-run` 后当前 Harness 即为 Root。若用户要求自主续跑，使用分离式守护进程（detached daemon）在后台观察并接管，不要前台阻塞：
     - Codex 宿主：运行 `baton daemon start --repo . --takeover`；默认读取环境变量 `CODEX_THREAD_ID` 绑定当前线程，并自动绑定最近一个活跃轮次，也可显式传入 `--turn-id <UUID>` 绑定指定 turn。
     - 其他宿主：必须附加 `--host-pid <actual long-lived host PID>`，仅在该真实长生命周期宿主进程确认退出后才授权接管；严禁绑定临时 shell 进程或猜测 PID。
   - 可选使用 `--targets antigravity,{heavy_target}` 限制允许的继任模型。
   - 使用 `baton daemon status --repo .` 查看守护进程状态，`baton daemon stop --repo .` 停止守护进程；仅监控时可用 `baton daemon watch --repo .`。
   - 任何时刻只允许存在一个 Root：新的宿主在接管前必须检查实时 `root_agent`，且绝不可与正在运行的 takeover 竞争，不得再启动第二个 Root。
   - 普通启动与日常监控绝不触发推理调用；只有显式 `--takeover` 且满足确认的失败/退出条件时才允许执行接管推理。
4. **可选伴生 GUI**：日常全程留在当前对话窗口汇报和决策即可；GUI（`baton serve --repo . --port 18731`）纯粹作为实时全局任务状态可视化面板，会自动跟随最新的活跃 Run，用户可随时在内置浏览器中查看进度、Token 与效率，且不会阻塞对话工作流。

## 2. 铁律：所有控制操作必须走 `baton` Runtime

- **禁止影子派生（Shadow Spawning）**：严禁绕过 `baton` 手动执行 `git worktree add`、直接拼命令启动 `codex.cmd` / `claude` / `DSH NEXT.exe`、或调用裸 `codex-subagent` / `dsh-subagent`（以及任何直接调用 Claude Code 子进程的绕过方式）。
- **受控递归分权**：
  - 派发可继续拆解子任务的中间节点时，传入 `--role manager`（由 Runtime 注入 Manager 契约）；
  - 派发单一执行或独立审查节点时，传入 `--role leaf`（由 Runtime 硬性禁止其再派生）。
- **低 Token 监控**：严禁一次读取所有子节点全量终端日志；优先使用 `baton tree --json` 与 `baton report` 看结构化进度、实测 Token 账单和异常队列，仅在介入排障时按需查看目标节点 Diff。
- **严守护栏**：不越过 `policy.max_depth` 与各模型并发上限；派发可写任务时在 prompt 中给出清晰接口签名，不要让子节点反复自跑大测试套件（交由 Merge Buffer 第 4 关统一验测）。

## 3. 标准编排与对话内闭环

1. **拆解契约**：把任务拆成路径尽量不重叠的子任务，派发时显式指定 `--title`、`--goal`、`--allow`、`--forbid`、`--verify-cmd`、`--write-mode`（`worktree-write` 或 `read-only`）、`--model`（遵循 `recommended_routing`）与 `--effort`（Codex / Claude 支持 `low|medium|high|xhigh|max`；DSH 仅支持 `low|high|max`）。
2. **派发与交接**：
   - 派发：`baton spawn --repo . --parent <id> --node-id n-<id> --role manager|leaf --model <m> --effort <e> ...`；
   - 节点遇额度耗尽、超时或任务超纲时，原地保留 Worktree 与 Buffer 权限无缝换帅：`baton handoff --repo . --node <id> --to-model {heavy_target} --to-effort high --reason QUOTA_EXHAUSTED --resume`（也可换成 `claude` / `codex` / `dsh` / `qwen` / `kimi` / `gemini`）。
   - 遇到进程崩溃、用户要求切换 Root 模型或 Root 模型额度耗尽时，使用 `baton resume --repo . --run-id <run_id> --root-agent <actual_cli> --expect-root <previous_cli>` 清理残留锁并恢复运行（默认清理锁，可用 `--no-clean-locks` 跳过）；确认因额度耗尽换帅时加 `--reason QUOTA_EXHAUSTED`，恢复后用 `baton tree` 与 `baton report` 核对状态。
3. **监控、异常与剪枝**：
   - 局部纠偏/重规划：`baton prune --repo . --node <id> --action REPLAN`；
   - 紧急止损/强杀进程树：`baton prune --repo . --node <id> --action PAUSE|CANCEL|KILL`；
   - 遇到 `L3/L4` 异常时停下，在当前对话中向用户说明证据并请求裁决。
   - DSH 按需用 `baton spawn --context-budget <tokens>` 限制单步输入（含缓存）。发现 `usage_warnings` 时先核实缺步或超限原因，缩小上下文后再继续。
4. **逐级 4 关自动验收**：子节点干净退出后（Runtime 已自动提交改动），调用 `baton merge --repo . --child <child_id>` 合入父节点 Merge Buffer；仅在越界、冲突或 `verify_cmd` 失败时介入。
   - 对存在历史失败的 pytest 项目，可用 `baton pytest-gate --record` 记录修复前结果，`--baseline` 比较，`--require-red` 要求目标用例从失败转为通过。对报告提示的大改动检查边界行为。验证命令会在最终候选提交上重跑，应可重复执行。
   - `VERIFY_FAILED` 后，先按 `repairs` 在失败子节点工作树内仅修改契约允许的文件。回到仓库根目录执行 `baton merge --repo . --child <id> --retry-verify`，运行时会保存修改并重跑全部门禁。禁止手动合并到父分支、通过取消冒充成功或修改数据库。
   - 当前宿主不能直接写子工作树时，查看 `baton report --repo . --json` 的 `repairs[].delegate_repair`，在仓库根目录用 `baton handoff --keep-wip --resume` 派发到原节点自身的工作树。新执行到达 READY_TO_MERGE 后用普通 merge，无需 --retry-verify。
5. **对话内汇报与人工确认合入 `main`**：
   - 全部子节点收口后，Root 模型**必须**运行 `baton report --repo .`，并在给用户的回复中随任务交付物一并包含**全部**以下内容：
     - **任务交付结果**（改了什么、验证结果）；
     - **全局树形执行状态**（各节点模型、状态、交接轨迹）；
     - **分模型实测/估算 Token 账单与浪费统计**；
     - **Token 效率指标与跨版本趋势对比**（`Workflow Efficiency Trend`，验证“越用越省”飞轮效果）；
     - 明确询问用户是否确认执行 `baton finalize` 合入主分支。
   - **仅在用户明确确认后**，执行 `baton finalize --repo .` 将已验收的 `root/buffer` 合入主分支。成功后默认清理本次已合入的工作树及临时分支。用户要求保留时加 `--keep-worktrees`。如返回 `cleanup_warnings`，说明哪些节点未完全清理。
   - 收尾交接：用 `baton finalize --detach` 让后台负责验证、合入和清理。若用户还明确授权了打标、推送或创建 GitHub Release，在同一条 finalize 命令上按授权加 `--tag <名称>`、`--push`、`--release`（最后一项需前两项）。不得从版本号推定发布授权。宿主中断后先用 `baton report --run-id <id> --json` 查 delivery，运行中只等待；已合入但交付中断时用 `baton finalize --run-id <id> --resume-delivery` 核对并续办，禁止重新合入。
""".replace("{heavy_target}", default_target("heavy"))

_HARNESS_SUBDIRS: tuple[str, ...] = (".agents", ".claude", ".codex")


def discover_harness_skill_roots(home: Path | None = None) -> list[Path]:
    """Return skill directories for every local harness whose parent dir exists."""
    h = home if home is not None else Path.home()
    roots = [h / subdir / "skills" for subdir in _HARNESS_SUBDIRS if (h / subdir).is_dir()]
    if not roots:
        return [h / ".agents" / "skills"]
    return roots


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".skill-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def install_root_skill(
    *,
    skill_dirs: Sequence[Path] | None = None,
    home: Path | None = None,
) -> list[str]:
    """Atomically install `baton-root/SKILL.md` into each target skills directory."""
    targets = list(skill_dirs) if skill_dirs else discover_harness_skill_roots(home)
    written: list[str] = []
    for raw_dir in targets:
        target_dir = Path(raw_dir)
        skill_path = target_dir / "baton-root" / "SKILL.md"
        _atomic_write_text(skill_path, PACKAGED_ROOT_SKILL_MD)
        written.append(str(skill_path))
    return written
