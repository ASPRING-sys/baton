[Baton](../../README.zh-CN.md) · [English](../en/troubleshooting.md)

# 验证与故障排查

## 没有可用的智能体

依次运行 `baton doctor` 和 `baton pool`，检查可执行文件、登录状态、禁用开关和冷却时间。[手动接管](handoff.md)前用 `baton report --json` 确认当前负责人。

## 已有 pytest 失败用例

`baton init-run --goal "修复回归" --verify-timeout 900` 将每条验证命令的超时写入任务，跨进程生效。默认 600 秒。它和模型执行时限 `spawn --timeout` 分开计算。

对于本来就有失败项的 pytest 项目，先在旧版上放入回归测试，记录基线。然后在含修复和同一批测试的工作树里对照。两个命令要在各自仓库的根目录运行，使用相同的测试环境和参数。把示例改为自己的用例 ID 和工作树外的绝对路径，并使用装有 pytest 和 Baton 的 Python 环境。

```sh
baton pytest-gate --record /tmp/before.json -- -q tests
baton pytest-gate --baseline /tmp/before.json --require-red tests/test_api.py::test_limit -- -q tests
```

记录基线成功仅表示测试运行完整，可以包含失败。比较时按用例 ID 容许原有失败，拒绝新增失败、漏跑、通过或失败变成跳过、收集错误和不完整执行。可重复指定 `--require-red`，指定用例必须在基线失败并在本次通过。比较的是结果状态，同一用例失败原因的变化仍需人工复核。使用普通单进程 pytest，避免 `-x`、并行插件和只收集模式。比较命令可直接用作节点的 `--verify-cmd`。

## 验证失败

- 遇到 `VERIFY_FAILED`，按 `repairs` 在子工作树契约范围内修复，然后从仓库根目录运行 `baton merge --repo . --child <id> --retry-verify`。它会保存修改并重跑全部门禁，成功后原执行只计一次。若宿主不能直接写子工作树，改用 `delegate_repair` 命令在原节点启动新执行，等到 `READY_TO_MERGE` 后正常合并。两次独立执行分别计量。

`finalize` 在独立工作树中按合并顺序重跑已合入节点的验证命令，相同命令只运行一次。用 `baton finalize --verify-cmd "python -m pytest -q"` 追加联合验证。确认命令可重复执行、依赖可用，且没有发布等外部副作用。若目标分支已分叉且没有验证命令，Baton 会暂停并要求提供命令。测试失败不会推进目标分支或清理任务树。目标分支可快进且没有配置命令时，仍然只做 Git 检查。

## 任务中断与超时

- `--keep-wip` 在交接时自动将未完成改动存为保存点；`--clean-rollback` 丢弃未完成改动；`--timeout` 限制单次等待时长。
- `baton resume` 用于崩溃恢复：跳过仍在运行的节点、保留中断文件、按父保存点回滚未完成合并、清理陈旧锁；`--root-agent` 可直接更换总负责人。
- 跨宿主接手已有任务时，先用 `baton report --repo . --json` 核对 `root_agent`。在新宿主执行 `baton resume --repo . --run-id <id> --root-agent antigravity --expect-root codex`，将同一棵树交给 agy 的 Gemini。手动切换默认记录为 `MANUAL_HANDOFF`，确认额度耗尽时可加 `--reason QUOTA_EXHAUSTED`。打开另一个聊天窗口不会自动转移所有权。

- 临时网络波动会在同模型上带抖动短重试；额度耗尽或模型不可用则触发换帅/切池。
- Windows 原生优化：Job Object 进程树清理、`BATON_WORKTREES_ROOT` 短路径防 `MAX_PATH`、安全的 `mklink /J` 目录联接清理、全链路 UTF-8、`GIT_TERMINAL_PROMPT=0` 防交互卡死。

需要保留现场时，使用 `baton finalize --keep-worktrees` 或 `/finalize --keep-worktrees`。HTTP 接口使用 `POST /api/runs/{run_id}/finalize?cleanup=false`。旧脚本的 `--cleanup` 仍然有效。合入失败时不清理。无法安全移除的工作树会列在 `cleanup_warnings` 中。任务历史和统计数据始终保留。

缓存信息不完整或 Token 用量异常时，见[用量与费用估算](configuration.md)。
