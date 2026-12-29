[Baton](../../README.zh-CN.md) · [English](../en/cli-reference.md)

# 命令速查

| 命令 | 用途 |
| --- | --- |
| `baton chat` | 单终端交互式会话（自动 `git init`、自动发现 AI、同窗口活体换帅） |
| `baton run "<任务>"` | 一行直跑任务并输出最终汇报 |
| `baton pool [--modality all] [--probe] [--reset] [--json]` | 查看 / 主动探测 / 重置全局算力池（加 `--modality all` 可看代码 + 多媒体供应商） |
| `baton generate --modality image\|video\|audio --out <path> "<提示词>"` | 用当前最合适的供应商生成图片 / 视频 / 音频素材 |
| `baton verify-asset <文件>` | 校验生成素材的真实格式、大小与尺寸 |
| `baton setup [--install-mcp]` | 扫描本机 CLI、生成 `~/.baton/config.yaml`、可选注册 MCP |
| `baton mcp --repo .` | 供 IDE 聊天接入的 MCP Server |
| `baton init-run` · `spawn` · `merge` · `handoff` · `resume` · `finalize` | 底层编排与事务控制原语 |
| `baton report` · `tree` · `metrics` | 进度摘要、Token 账单、效率趋势 |
| `baton prune` · `escalate` · `config` · `doctor` · `session` | 子树控制、升级上报、配置与自检 |

运行 `baton --help` 查看命令列表，用 `baton spawn --help` 查看具体参数。另见[测试基线 pytest-gate](troubleshooting.md) 和[后台监控 daemon](handoff.md)。

`baton init-run` 和 MCP `atree_init_run` 在能验证 Codex 轮次或已指定宿主 PID（`--host-pid` / `host_pid`）时默认启用接管。用 `--no-daemon`（`daemon: false`）关闭。用 `--daemon`（`daemon: true`）要求监控启动失败时报错。两种模式都会保留已创建的任务。修正绑定后用 `baton daemon start --takeover` 重试。

## 处理待裁决事件

在 `baton report --json` 的 `pending_escalations` 中找到事件编号。只有用户明确批准该事件的处理方式后才能执行。例如，用户同意恢复时可运行

```sh
baton resolve --event <id> --decision APPROVE_CONTINUE --confirmed
```

`APPROVE_CONTINUE` 恢复符合条件的节点，仍受其他裁决阻塞的节点继续等待。`DISMISS` 关闭事件并保留暂停状态。子树控制可用 `PAUSE`、`CANCEL`、`REPLAN` 或 `KILL`。默认目标为事件来源，`--target` 只能指定事件范围内的节点或来源的祖先。裁决不代表授权合入。

## 对话内命令

`baton chat` 在执行期间也能收消息。普通消息按发送顺序排队，当前轮结束后再处理。Daemon 换帅后，已打开的会话会显示新负责人及其保存的回复，排队消息由接班者在空闲后处理。可用 `baton chat --resume` 重新连接。尚未发出的消息只保存在当前客户端内存中。

| 输入 | 效果 |
| --- | --- |
| `/status` | 查看当前负责人、本地或外部执行状态及队列长度 |
| `/interrupt [纠正内容]` | 中断本客户端正在执行的一轮，条件允许时将未完成改动保存到 Root 缓冲区。纠正内容会优先于排队消息执行。 |
| `/pool` | 打印带编号的本机可用 AI 列表与实时冷却状态 |
| `/swap 3` | 直接切到 `/pool` 里的第 3 号模型（后面可加 `fast` / `balanced` / `deep` / `extreme` 调思考深度） |
| `/tree` · `/report` | 查看任务进度、改了哪些文件、每个模型花了多少 Token |
| `/finalize` | 确认合入基础分支后，自动清理本次已合入的工作树和临时分支 |

执行时可用 `/tree`、`/report` 查看进度，等空闲后再用 `/swap` 或 `/finalize`。中断不会停止其他客户端的回合，也不会撤销已执行的操作。如果保存检查点失败，请先检查保留的改动。

`baton tree` 按父节点分组显示子任务。`baton tree --json` 和对话中的 `/tree` 保留原有 JSON 顺序。

## 合入与清理

以下三种入口共用同一条交付流程。用户已授权全部步骤时，选择一种即可。

| 入口 | 示例 |
| --- | --- |
| CLI | `baton finalize --tag v1.2.3 --push --release` |
| 终端对话 | `/finalize --tag v1.2.3 --push --release` |
| MCP | `atree_finalize` 传入 `{"run_id":"<id>","confirmed":true,"tag":"v1.2.3","push":true,"release":true}` |

MCP 沿用 `atree_` 工具名，要求用户明确批准所选操作。它不接受新增的任意验证命令。中断后先用 `atree_report` 查询原 run_id，已合入时只传 `run_id`、`confirmed: true` 和 `resume_delivery: true` 续办。

用 `baton finalize --detach` 让收尾独立运行。`--tag`、`--push`、`--release` 和 `--resume-delivery` 的使用条件见[收尾阶段的接管](handoff.md#收尾阶段的接管)。

需要保留现场时，使用 `baton finalize --keep-worktrees` 或 `/finalize --keep-worktrees`。旧脚本的 `--cleanup` 仍然有效。合入失败时不清理。无法安全移除的工作树会列在 `cleanup_warnings` 中。任务历史和统计数据始终保留。

`finalize` 在独立工作树中按合并顺序重跑已合入节点的验证命令，相同命令只运行一次。用 `baton finalize --verify-cmd "python -m pytest -q"` 追加联合验证。确认命令可重复执行、依赖可用，且没有发布等外部副作用。若目标分支已分叉且没有验证命令，Baton 会暂停并要求提供命令。测试失败不会推进目标分支或清理任务树。目标分支可快进且没有配置命令时，仍然只做 Git 检查。
