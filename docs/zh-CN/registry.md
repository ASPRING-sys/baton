[Baton](../../README.zh-CN.md) · [English](../en/registry.md)

# 统一注册表

用 `baton pool --json` 查看已安装的目标。每个 ID 对应运行工具和模型。[内置注册表](../../src/baton/registry.json)提供默认数据。以下示例都写入 `~/.baton/config.yaml` 的同一个 `profiles` 表。

## 升级内置模型

在 `~/.baton/config.yaml` 的 `profiles` 下写新 ID，用 `replaces` 指向安装包里的原始 ID。下面的 `next-model` 是示例，请换成 CLI 实际支持的名称。

```yaml
profiles:
  agy/next-model:
    replaces: agy/gemini-4-neon
    model_format: "{model}"
```

这行配置会同时更新默认调用、额度探针和后台接管。若 CLI 仍要求在型号后拼接推理档位，可省略 `model_format` 继承原格式。可以覆盖 `model`、`tier`、`billing`、`quota_group`、`capabilities` 和 `weights`。再次升级时只改新 ID 和相关参数，保留原来的 `replaces`。需要保留两个版本供选择时，新增一行并省略 `replaces`。

原生绑定在进程启动时读取。修改后重新运行 CLI，重启常驻 Daemon 或 MCP 服务。用 `baton pool --json` 核对 `profile_id` 和 `provider_model_arg`。历史记录保留原 ID。此方式适用于支持显式选模的 agy、Codex 和 DSH。新工具可按下节填写命令，协议变化时仍需更新适配器。

## 用一张表注册模型和运行工具

`dsh/deepseek-v4-pro` 的前半段是运行工具 DSH NEXT，后半段才是模型。它和 Flash 共用一个程序。旧任务、冷却记录、费率表和命令中的 `dsh_pro` 仍能读取，新记录使用完整名称。

在本机的 `~/.baton/config.yaml` 中添加 `profiles`。下面用占位名称演示两种接法，请替换成真实可用的命令和模型 ID。

```yaml
profiles:
  dsh/extra:
    model: my-deepseek-model
    tier: 2
  local/small:
    command: ["my-agent", "--model", "{model}", "--effort", "{effort}", "--mode", "{write_mode}"]
    model: vendor/model-small
    tier: 2
    billing: subscription
    quota_patterns: ["daily ceiling"]
```

- `dsh`、`agy` 和 `codex` 支持直接复用原生选模参数。其他新工具提供非交互式命令，默认从标准输入读提示词，向标准输出写结果。需要参数传入时设 `stdin_mode: false`，可单独放置 `"{prompt}"`。还支持 `{workspace}`。
- `command` 是本机信任的程序和参数列表。工具需自行遵守 `{write_mode}` 或 `BATON_WRITE_MODE`。成功时退出码为 0，失败时可用 `quota_patterns` 匹配额度错误文本。没有用量或额度探针的工具不会凭空获得精确计量或实时监控。
- `baton doctor` 检查发现结果，`baton run --commander local/small "检查测试"` 运行一次任务。同一 ID 可用于 `spawn --model`、`handoff --to-model` 和守护进程 `--targets`。用 `enabled: false` 停用。编程模型默认使用 modality=code。图片、视频、音频也可填入同一张表，分别指定 modality 为 image、video、audio。旧表 custom_providers 和 media_providers 会按注册名合并读取，重名会报错。

## 推理档位

各家模型和思考档位叫法五花八门。Baton 统一展示为 `软件 / 模型`，并用 4 个通用档位自动翻译成目标 CLI 真实支持的参数：

| 你输入的档位 | DSH NEXT | Codex | Claude Code | Antigravity (`agy`) | 不支持调档的 CLI |
| --- | --- | --- | --- | --- | --- |
| `fast` | `low` | `low` | `low` | `low` | — |
| `balanced` | `low` | `medium` | `medium` | `medium` | — |
| `deep` | `high` | `high` | `high` | `high` | — |
| `extreme` | `max` | `xhigh` | `max` | `xhigh`（Neon/Helium/Hydrogen） | — |

自动换帅绝不会私自选用 `extreme` 防止过度思考超时；传入不支持的原生档位会当场拦下并列出合法选项。老简称（`dsh`、`dsh_pro`、`codex`、`neon`、`opus-5.5` 等）全部继续兼容。

## CLI 兼容性

下表记录开发期间验证过的配置。当前使用的型号和参数请以本机注册表为准。

| CLI | 无头调用参数 | Token 与缓存统计 | 状态 |
| --- | --- | --- | --- |
| DeepSeek DSH NEXT（V4.1-Flash / V4-Pro） | `--profile headless --patch <自包含配置> --approval-policy never --json -` | ✅ 实测 | **实测验证** |
| OpenAI Codex CLI | `codex exec [-m <model>] -c model_reasoning_effort=<e> --ephemeral --json -s <sandbox> -` | ✅ 实测 | **实测验证** |
| Google Antigravity CLI（`agy`） | `agy --input-format stream-json --output-format stream-json --model <id>-<effort> --effort <e> --mode <plan\|auto>` | ✅ 实测 | **实测验证** |
| Claude Code CLI | `claude -p --output-format json --permission-mode <acceptEdits\|plan>` | ✅ 解析 | 参数对齐 & 单测覆盖 |
| Gemini CLI（API Key / Vertex） | `gemini -p "" --output-format json [--yolo]` | ✅ 解析 | 参数对齐 & 单测覆盖 |
| Qwen Code | `qwen -p "" --output-format json [--yolo]` | ✅ 解析 | 参数对齐 & 单测覆盖 |
| Kimi Code CLI | `kimi --print --output-format stream-json [--auto]` | JSONL / 估算回退 | 参数对齐 & 单测覆盖 |

**实测验证** = 已在真实二进制上跑通完整任务并拿到实测 Token；**参数对齐 & 单测覆盖** = 参数与官方文档一致且单测覆盖，尚未做端到端真机跑分。缺失实测值时的估算数字会在报表里明确标出「估算」。
