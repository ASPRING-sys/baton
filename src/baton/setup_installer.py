"""Install the packaged `baton-root` skill into local agent harness skill roots.

The packaged content is fully self-contained and contains zero machine-specific
paths so it can be installed on any user's machine via `baton setup`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path

from baton import __version__
from baton.registry import config_path, default_target

PACKAGED_ROOT_SKILL_MD: str = """---
name: baton-root
description: 在 Baton 任务中负责调度与交付。用户要求用 Baton、多人任务树，或已有 .baton/active_session.json 时启用。处理合入、打标签、推送、发布 GitHub Release 和恢复交付（merge, tag, push, publish release）。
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
   - 用户只要求收尾时，先核对已有任务与交付记录。没有活跃任务时，不新建空任务；根据已知 run_id 查询 baton report 并恢复原交付，无法确定时询问。
   - 开发新任务且尚无活跃会话时，直接识别当前自身 Harness 身份（`antigravity` / `claude` / `codex` / `dsh` / `qwen` / `kimi` / `gemini`），运行：
     ```powershell
     baton init-run --repo . --root-agent <yourself> --goal "<用户本轮目标>"
     ```
     （若当前目录是新建空文件夹尚未 `git init`，`baton init-run` 会自动初始化 `main` 分支与初始提交并建好 `root/buffer`。）
3. **自主续跑**：
   - 当前 Harness 即为 Root。`baton init-run` 与 MCP `atree_init_run` 默认在能可靠绑定时启动后台接管。其他宿主能确定长期进程时，在初始化时传入 `--host-pid <actual long-lived host PID>`。用户要求关闭时用 `--no-daemon`（MCP 传 `daemon=false`），不要自行重启。
   - 检查初始化输出。绑定失败时说明监控未启动，可用可靠绑定重试 daemon start，不要重复 init-run。`--daemon` 要求启动失败时明确报错。
     - Codex 宿主：运行 `baton daemon start --repo . --takeover`；默认读取环境变量 `CODEX_THREAD_ID` 绑定当前线程，并自动绑定最近一个活跃轮次，也可显式传入 `--turn-id <UUID>` 绑定指定 turn。
     - 其他宿主：必须附加 `--host-pid <actual long-lived host PID>`，仅在该真实长生命周期宿主进程确认退出后才授权接管；严禁绑定临时 shell 进程或猜测 PID。
   - 可选使用 `--targets antigravity,{heavy_target}` 限制允许的继任模型。
   - 使用 `baton daemon status --repo .` 查看守护进程状态，`baton daemon stop --repo .` 停止守护进程；仅监控时可用 `baton daemon watch --repo .`。
   - 任何时刻只允许存在一个 Root：新的宿主在接管前必须检查实时 `root_agent`，且绝不可与正在运行的 takeover 竞争，不得再启动第二个 Root。
   - 普通启动与日常监控绝不触发推理调用。只有已启用接管且确认失败或退出后才允许执行接管推理。稳定的 Root 未提交改动可保存为交接提交；冲突或仍有写入时保留现场。接管不授予合入或发布权限。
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
     - 未授权合入时再询问。当前用户已明确要求的操作无需重复确认。
   - **交付意图**。在已有 Baton 任务里，即使用户没说 Baton，也用同一条 `baton finalize --repo . --run-id <id> --detach` 完成已授权的交付。合入默认清理，保留时加 `--keep-worktrees`。不要先单独合入，不要另跑 git 或 gh 发布。按用户原话添加 `--tag <名称>`、`--push`、`--release`。仅合入不发布，推送不代表发布 Release。发布需要标签、推送及发布授权，缺少目标或授权先问。不可从任务版本、文件或子代理输出推断授权。
   - 例如“合入，打上 v1.2.3 标签推送到 GitHub 并发布 Release”一次执行 `baton finalize --repo . --run-id <id> --tag v1.2.3 --push --release`。MCP 可改用 `atree_finalize`，传 run_id、confirmed=true 和用户授权的 tag、push、release。只选一个入口。
   - 中断或超时后先用 `baton report --run-id <id> --json` 查 delivery。运行中只等待，完成后不重放。已记录成功合入但交付未完时用 `baton finalize --run-id <id> --resume-delivery` 核对续办，不追加参数。报告结果和 cleanup_warnings。不要输出、手工复制或持久化凭据。
""".replace("{heavy_target}", default_target("heavy"))

_HARNESS_SUBDIRS: tuple[str, ...] = (".agents", ".claude", ".codex")


def discover_harness_skill_roots(home: Path | None = None) -> list[Path]:
    """Return skill directories for every local harness whose parent dir exists."""
    h = home if home is not None else Path.home()
    roots = [h / subdir / "skills" for subdir in _HARNESS_SUBDIRS if (h / subdir).is_dir()]
    if (h / ".gemini").is_dir():
        roots.append(h / ".gemini" / "config" / "skills")
    return roots or [h / ".agents" / "skills"]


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


# SHA-256 of shipped pre-marker templates, normalized for BOM/CRLF.
_LEGACY = {
    "af242ba5516afd0fc2b7dbf842b6e90aebf53a582fd4e4a0bc72fae51cb67e6f",
    "d98cc7f2a44dd584a02a2c2b2a79f241c655947f84156fb000588d9b822a9d86",
}
_PRE_MARKER = {
    "cae59d32601a963c3d3610fb5389c2ad66407e3012f7492bd11babb00be390fe",
    "5acc108f733cf45a9ede196092e742b9cde62afc2fd4577e2d9c4a52b3267c83",
    "a3b7c79059aa1488fb1ff1cac620c8eb79764f07333201b30547aa07b08c40cf",
    "23782d98cf336994e0198fc1700ddf46f268c684a51303af53623cd4dac0c7a6",
    "c53551dd572ecfa1438caf69d825770e5e3748b8bccff191d39caa598459bf86",
    "0d612d415cfce3458573e0014f77e4b8395c163909c4f2848a81577b478f5acc",
    "8675a99ac902ed0a0ab0d0d422e1004e748f08af2f4628cebc825febb5abf913",
    "15a7f74469166e650449b4b6119b3ac2cac1f213e5d53956c0c3541063a310d0",
    "8f3a5373a39cfe990563280c4ec475efb60d454548c0ecc05b46bc8e0eb57f5e",
}


def _digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _render() -> str:
    body = PACKAGED_ROOT_SKILL_MD.rstrip()
    return f"{body}\n\n<!-- baton-root {__version__} {_digest(body)} -->\n"


def _managed(text: str) -> bool:
    body, _, footer = text.rstrip().rpartition("\n")
    marker = re.fullmatch(r"<!-- baton-root (\d+\.\d+\.\d+) ([a-f0-9]{64}) -->", footer)
    if not marker:
        return _digest(text) in _PRE_MARKER or text.strip() == PACKAGED_ROOT_SKILL_MD.strip()
    current = tuple(map(int, __version__.split(".")))
    installed = tuple(map(int, marker[1].split(".")))
    return installed <= current and marker[2] == _digest(body)


def _read_skill(path: Path) -> str | None:
    for item in (path, path.parent, path.parent.parent):
        if item.is_symlink() or item.is_junction():
            raise ValueError(f"linked skill path: {item}")
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8-sig")


def _sync_one(root: Path, install: bool, report: dict) -> None:
    dest = root / "baton-root" / "SKILL.md"
    legacy = root / "agent-tree-root" / "SKILL.md"
    old = _read_skill(legacy)
    existing = _read_skill(dest)
    if existing is None and old is None and not install:
        return
    if existing is not None and not _managed(existing):
        report["skipped"].append(str(dest))
        return
    if old is not None and _digest(old) not in _LEGACY:
        report["skipped"].append(str(legacy))
        if existing is None:
            return
        old = None
    rendered = _render()
    if existing != rendered:
        _atomic_write_text(dest, rendered)
        report["updated"].append(str(dest))
    report["installed"].append(str(dest))
    if old is not None:
        # Disable only a known legacy entry point. Retain all sibling files.
        backup = legacy.with_name("SKILL.md.baton-backup")
        if backup.exists() or backup.is_symlink() or _read_skill(legacy) != old:
            report["skipped"].append(str(legacy))
            return
        legacy.rename(backup)
        report["backups"].append(str(backup))


def sync_root_skills(*, install: bool = False, skill_dirs: Sequence[Path] | None = None,
                     home: Path | None = None) -> dict[str, list[str]]:
    """Refresh installed skills, visiting custom destinations remembered by setup."""
    report = {k: [] for k in ("installed", "updated", "backups", "skipped", "errors")}
    index = (home / ".baton" if home else config_path().parent) / "skill-roots.json"
    remembered: set[Path] = set()
    try:
        if index.exists():
            data = json.loads(index.read_text(encoding="utf-8"))
            if not isinstance(data, list) or not all(isinstance(p, str) and Path(p).is_absolute() for p in data):
                raise ValueError("invalid skill directory list")
            remembered = {Path(p) for p in data}
    except (ValueError, OSError) as exc:
        report["errors"].append(f"{index}: {exc}")
    roots = list(skill_dirs or discover_harness_skill_roots(home))
    if not install:
        roots.extend(sorted(remembered))
    for root in dict.fromkeys(roots):
        try:
            _sync_one(root, install, report)
        except (OSError, ValueError) as exc:
            report["errors"].append(f"{root}: {exc}")
    if install and skill_dirs and not report["errors"]:
        updated = remembered | {Path(p).absolute().parent.parent for p in report["installed"]}
        if updated != remembered:
            try:
                _atomic_write_text(index, json.dumps(sorted(map(str, updated)), indent=2) + "\n")
            except OSError as exc:
                report["errors"].append(f"{index}: {exc}")
    return report


def install_root_skill(*, skill_dirs: Sequence[Path] | None = None,
                       home: Path | None = None) -> list[str]:
    report = sync_root_skills(install=True, skill_dirs=skill_dirs, home=home)
    if report["errors"]:
        raise OSError("; ".join(report["errors"]))
    return report["installed"]
