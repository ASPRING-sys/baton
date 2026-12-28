[Baton](../../README.zh-CN.md) · [English](../en/handoff.md)

# 换帅与后台接管

## 对话内换帅

在 `baton chat` 中用 `/pool` 查看可用模型，输入 `/swap 2 balanced` 可把指挥权交给第 2 个目标。确认额度错误后，Baton 可选择合适的接班人。没有可用模型时，先检查冷却状态或手动恢复。

## 无人值守接管

当前宿主就是 Root。`baton init-run` 和 MCP `atree_init_run` 在能验证当前 Codex 轮次（`root_agent=codex` 且有 `CODEX_THREAD_ID` 或 `thread_id`）或已提供长期运行的宿主 PID（`--host-pid` / `host_pid`）时，默认启动后台接管。监控不会再启动一份 Root 推理。

查看初始化结果中的 `daemon`。无法可靠绑定时，任务继续，监控不开启。用 `--no-daemon`（MCP `daemon: false`）关闭监控。用 `--daemon`（`daemon: true`）要求启动失败时报错。失败后保留原任务，修正绑定后用 `baton daemon start --takeover` 重试。手动 `daemon start` 和 `daemon watch` 默认只观察，加 `--takeover` 才启用接管。

```powershell
# 新任务，Codex 环境提供 CODEX_THREAD_ID（默认启用后台接管）
baton init-run --root-agent codex --goal "修复失败的导入测试"
# 严格模式：--daemon | 关闭：--no-daemon
```

```sh
# 已有任务，限制接班顺序（手动 start/watch 仍需显式 --takeover）
baton daemon start --takeover --targets antigravity,dsh/deepseek-v4-pro
baton daemon status
```

用 `baton daemon stop` 停止监控。绑定 `--host-pid` 后，正常退出也可能触发接管。如果打算放弃任务，请先停止监控。

## 触发条件

- Codex 模式自动绑定当前线程的活跃轮次。也可指定 `--thread-id <UUID> --turn-id <UUID>`。连续两次确认常规额度受阻，且同一轮已结束、状态为 `failed`、原因为 `usageLimitExceeded`，才会触发。低额度、未知状态、单独的 `interrupted` 均不会触发。部分 Desktop 版本缺少最终错误，遇到这种情况可手动接手。完成或换轮后，需为新轮次重新启动观察。
- 若要在关闭宿主后继续，在启动命令上加 `--host-pid <PID>`，绑定真实的长生命周期宿主进程。只传 PID 时按进程身份监控，不自动绑定环境中的 Codex 线程。需要同时监控时显式传入线程和 PID。不要绑定临时 shell 或启动命令本身。**正常退出也代表授权接手**，有意中止时先执行 `baton daemon stop`。
- 其他宿主可用 PID 模式。若宿主有可靠的终止钩子，仅在原模型已经因额度失败停止时，才让钩子调用 `baton daemon notify --instance <service.instance> --event quota_exhausted`。仅接受本次启用接管的纯 PID 监控实例。不会自动安装钩子。
- 同一任务只运行一个观察进程。重复 start 返回现有实例，不覆盖绑定。更改绑定先 stop，等待 status 的 `running` 变为 false。默认监控 24 小时，纯 PID 间隔 5 秒，线程监控间隔 30 秒，可配置 `--duration`、`--interval`（秒）。stop 在采样或模型轮次之间生效。关闭系统、注销或平台强制终止进程组时不保证存活，不安装系统服务。

## 接班顺序与上下文

使用内置注册表时，默认按 `antigravity,dsh/deepseek-v4-pro,codex,dsh` 顺序选择已启用、已安装且不在冷却期的模型。跳过已尝试的模型及其同族，接班模型再遇额度失败时可继续顺序移交。没有可用接班人、工作进程忙或合并未完成时，首次接管会等待。

确认绑定轮次因额度耗尽而终止或宿主退出后，Baton 会复核绑定和 Root 工作树，把稳定的未提交改动保存为本地交接提交。可从 `root_swapped` 事件的 `savepoint_commit` 查看提交号。仅绑定 PID 且宿主仍存活时，单凭通知不能自动保存。有文件仍在变动时延后接管。遇到冲突、同一文件部分暂存或 Git 操作未完成时，保留现场供人工检查。已认领的交接不会在崩溃后自动重放。

接班人使用原任务树、工作区和 Baton 日志，不读取桌面聊天全文。每位接班人默认最多执行三轮（`--max-turns 1..10`）。只有提交发生变化，且回复以单独一行 `[BATON_CONTINUE]` 结束才会继续。查看 `daemon status` 的 `root_agent`、`last_action`、`journal` 和 `events` 了解结果，合入仍由用户确认。原聊天窗口不会自动切换模型。

只观察可用 `baton daemon start`，前台模式仍可用 `baton daemon once`、`baton daemon watch`。前台 `watch --thread-id <UUID> --turn-id <UUID> --takeover` 保留原有 Codex 到 agy Gemini 单轮接管行为。额度查询使用 Codex App Server 和 `agy usage --json`，不发模型探测请求。事件日志不保存提示词、账号 ID 或原始错误。

## 收尾阶段的接管

用户确认合入后，运行 `baton finalize --detach`。如果已启用后台自动接管，CLI 的普通 `finalize` 也会自动使用独立进程。前台等候结果，独立进程负责验证、合入和清理。关闭聊天窗口或额度耗尽后，只要该进程仍在运行，收尾就能继续。此阶段由 Baton 执行固定步骤，无需额外调用模型。

如果用户同时批准了打标和推送，在同一条命令中指定目标，例如 `baton finalize --verify-cmd "python -m pytest -q" --tag v1.2.3 --push`。交付选项自动启用独立进程。

- `--tag` 创建本地附注标签。`--push` 向唯一的 origin 推送地址原子推送已验证的基础分支及指定的标签。目标变化、标签冲突或无法快进时停止。
- 另有发布授权时可加 `--release`，要求前两项和 github.com 仓库。Baton 依次检查 `GH_TOKEN`、`GITHUB_TOKEN` 和 Git Credential Manager 的已有登录。没有可用凭据时在合入前停止。发布说明由 GitHub 生成。普通 `finalize` 只合入和清理。
- 用 `baton report --run-id <id> --json` 或 `baton daemon status --run-id <id>` 查看 `delivery`。运行中请等待。已开启的 `daemon start --takeover` 可在交付进程意外退出、合入证据已落盘且没有新会话时接管剩余步骤。停止监控不会终止已经启动的交付进程。
- 若某一步报错，先排查原因。合入已完成时，用 `baton finalize --run-id <id> --resume-delivery` 重新核对原目标并补完交付。该命令不重跑验证或合入，也不能追加发布授权。如果没有匹配的合入记录，先核对分支和任务状态。

## 手动恢复

- `--keep-wip` 在交接时自动将未完成改动存为保存点；`--clean-rollback` 丢弃未完成改动；`--timeout` 限制单次等待时长。
- `baton resume` 用于崩溃恢复：跳过仍在运行的节点、保留中断文件、按父保存点回滚未完成合并、清理陈旧锁；`--root-agent` 可直接更换总负责人。
- 跨宿主接手已有任务时，先用 `baton report --repo . --json` 核对 `root_agent`。在新宿主执行 `baton resume --repo . --run-id <id> --root-agent antigravity --expect-root codex`，将同一棵树交给 agy 的 Gemini。手动切换默认记录为 `MANUAL_HANDOFF`，确认额度耗尽时可加 `--reason QUOTA_EXHAUSTED`。打开另一个聊天窗口不会自动转移所有权。

有待处理的合并或验证时，见[故障排查](troubleshooting.md)。
