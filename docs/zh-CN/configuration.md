[Baton](../../README.zh-CN.md) · [English](../en/configuration.md)

# 路由与计量

Baton 从 `~/.baton/config.yaml` 读取机器级设置，也可以用 `BATON_CONFIG_PATH` 指向其他文件。多个项目共用配置时，先通过 `baton config` 和 `baton doctor` 核对当前设置。

## 路由策略

默认的 `smart_hybrid` 策略优先把重任务交给可用的订阅模型，批量任务优先用 DSH。运行 `baton config --routing-strategy subscription_first` 可让叶子任务也优先使用订阅。显式指定的 `--heavy-model` 和 `--default-leaf` 优先级最高。旧配置无法区分自动生成的 DSH 默认值和手动指定的同名模型。如需固定使用原来的 DSH 组合，升级后执行一次 `baton config --heavy-model dsh/deepseek-v4-pro --default-leaf dsh`。运行 `baton config --heavy-model auto --default-leaf auto` 恢复自动选择。

`preserve_flagship` 优先使用重任务与叶子任务的默认目标。需要停用 Codex 时执行 `baton config --disable-codex`。新 CLI 接入和模型升级见[注册表指南](registry.md)。

## 冷却与探针

- **解析真实重置时间**：自动识别中英文报错里的 `try again in 23 minutes`、`resets at 4:19 PM`、`Retry-After: 1800`、`将于 16:19 重置`、`25分钟后再试` 等提示；没有给时间则进入短周期软冷却（默认 15 分钟指数退避），不再盲封 5 小时。
- **0 Token 启动体检**：启动和 `baton pool` 只读本地状态文件，不发废话请求烧额度。
- **降级前先唤醒**：如果替补模型也撞墙，会先向此前冷却的同级/更强模型发一次极轻探针；若已恢复就立刻迎回池子，避免白白降级。

主动运行 `baton pool --probe` 时，支持探测的 CLI 可能会发起推理请求。没有专用探针的模型在冷却结束后可通过下一次实际任务确认可用性。

## 用量与费用估算

`baton report` 按每次执行计量，单列交接前尚未判定用途的消耗。不同供应商的缓存口径无法对齐时，命中率显示不可用。默认提示审查增删合计至少 100 行的已合入节点，可用 `--review-lines 200` 调整。提示不阻断合并。

`baton report` 会按模型分别列出缓存读取和全新输入。也可以选择传入 `baton report --rates rates.json` 指定费率 JSON，例如 `{"dsh/deepseek-v4-pro":{"input":1,"cached_input":0.1,"output":2}}`。这些数字只是示意性的每百万 Token 美元单价，并非内置价格。遇到未知费率或与缓存口径不兼容的用量时，不给出费用估算。

- DSH 可加 `spawn --context-budget 24000`。单步输入（含缓存）超过限额且仍有工具调用时停止，保留现场。默认不限额。`report --json` 的 `usage_warnings` 会提示缺步、用量冲突或超限，缺失用量不作精确账单。
